# -*- coding: utf-8 -*-
"""播放器目录源：本地目录 / 三家云盘备份目录，视频枚举与云盘视频流代理。

设计要点
--------
- 本地：直接扫描项目同步目录（根目录或一级子目录）里的常见视频文件，与
  已下载记录做元数据合并（标题 / 封面 / 标签），复用 media.py 的兼容转码与 Range 流式。
- 云盘：复用各 Provider 已有的登录态与列目录实现；通过 ``download_links()``
  取带鉴权的临时直链（百度 PCS/dlink、夸克 /file/download、迅雷 web_content_link），
  后端做 Range 代理，浏览器永远不接触 Cookie / Token。直链带签名会过期，
  故进程内缓存 5 分钟，失败时强制刷新并换下一条候选线路。
- 编码兼容：云盘源文件可开启「兼容转码」，由 ffmpeg 直接以 HTTP URL 为输入
  （注入 Cookie/UA/Referer）输出 fragmented MP4 流，无需先把整片下载到本地。
- 失败语义：凭据缺失 / 未设置备份目标目录 / 接口异常 → 返回 ``error`` 文本，
  前端在播放列表区域显示错误面板；目录为空 → ``items: []``，显示空列表。

参考资料（接口形态与鉴权头）
----------------------------
- 百度：pan.baidu.com/api/filemetas dlink + d.pcs.baidu.com/rest/2.0/pcs/file
  （BaiduPCS-Go / bdpan 开源实现；dlink 需 BDUSS Cookie + 客户端 UA）
- 夸克：drive-pc.quark.cn/1/clouddrive/file/sort 列目录、/file/download 换直链
  （OpenList quark_uc 驱动同源；直链需 Referer + Cookie + 客户端 UA）
- 迅雷：api-pan.xunlei.com/drive/v1/files 列目录、/files/{id} 取 web_content_link
  （AList/OpenList xunlei 驱动同源；直链需网页版 UA + Referer，多 CDN 节点轮换）
"""
from __future__ import annotations

import datetime
import re
import subprocess
import threading
import time
from pathlib import Path

import requests
from fastapi.responses import Response, StreamingResponse

from ... import config
from .. import project_store
from ..registry import get_provider
from ...providers.base import ProviderError
from . import store as dl_store
from . import tags
from . import media
from .engine import ffmpeg_path

# v1.36.0：网盘列表改为动态读取 —— 插件在启动时 install() 追加新网盘后，
# 播放器来源校验与显示名称也必须能自动识别，不能在模块 import 时就把列表定死。
def all_source_ids():
    return ("local",) + tuple(config.CLOUD_IDS)


SOURCE_IDS = all_source_ids()          # 兼容旧引用（内置来源的静态快照）
CLOUD_NAMES = config.CLOUD_NAMES       # 共享引用：插件新增网盘名称原地可见

PROVIDER_TTL = 300.0   # Provider 实例（含登录态会话）缓存 5 分钟
NODE_TTL = 30.0        # 云盘目录列表缓存 30 秒，避免 Range 请求反复打列目录接口
LINK_TTL = 300.0       # 直链缓存 5 分钟（签名有效期通常小时级，保守取值）

_CACHE_LOCK = threading.RLock()
_provider_cache: dict = {}
_node_cache: dict = {}
_link_cache: dict = {}

_RANGE_RE = re.compile(r"bytes=(\d*)-(\d*)$")


class MediaError(Exception):
    """播放器来源业务错误（message 面向用户）。"""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.message = message
        self.status = status


# ============ 缓存与凭据上下文 ============


def clear_source_cache(project: str | None = None, source: str | None = None) -> None:
    """「重试」按钮触发：清掉该项目/来源的 Provider、目录、直链缓存。"""
    def _match(key) -> bool:
        return (project is None or key[0] == project) and (source is None or key[1] == source)

    with _CACHE_LOCK:
        for cache in (_provider_cache, _node_cache, _link_cache):
            for k in list(cache.keys()):
                if _match(k):
                    cache.pop(k, None)


def _provider_for(project: str, source: str, refresh: bool = False):
    data = project_store.load(project)
    cfg = (data.get("clouds") or {}).get(source) or {}
    alias = cfg.get("credential_alias")
    key = (project, source, str(alias or ""))
    with _CACHE_LOCK:
        rec = _provider_cache.get(key)
        if not refresh and rec and rec[0] > time.time():
            return rec[1], cfg
        provider = get_provider(source, alias)
        _provider_cache[key] = (time.time() + PROVIDER_TTL, provider)
        return provider, cfg


def _cloud_context(project: str, source: str, refresh: bool = False):
    name = CLOUD_NAMES.get(source, source)
    data = project_store.load(project)
    cfg = (data.get("clouds") or {}).get(source) or {}
    if not cfg.get("target_dir"):
        raise ProviderError(
            f"{name}尚未设置备份目标目录：请先在项目的「备份目标目录」中选择该网盘文件夹，再切换到此来源。",
            "NEED_CONFIG",
        )
    provider, _ = _provider_for(project, source, refresh)
    return provider, cfg


def _nodes(project: str, source: str, handle: str, refresh: bool = False) -> list[dict]:
    key = (project, source, str(handle))
    with _CACHE_LOCK:
        rec = _node_cache.get(key)
        if not refresh and rec and rec[0] > time.time():
            return rec[1]
    provider, _ = _provider_for(project, source, refresh)
    nodes = provider.list_dir(handle) or []
    with _CACHE_LOCK:
        _node_cache[key] = (time.time() + NODE_TTL, nodes)
    return nodes


def _friendly_error(e: Exception, source: str) -> str:
    name = CLOUD_NAMES.get(source, source)
    code = getattr(e, "code", "")
    msg = getattr(e, "message", str(e))
    if code in ("NEED_CREDENTIAL", "CREDENTIAL_EXPIRED"):
        return f"{name}凭据未配置或已失效：{msg}\n请到「凭据 / Cookie 管理」重新配置并选用后再切换来源。"
    if code == "NEED_CONFIG":
        return str(msg)
    return f"{name}读取失败：{msg}\n可点击「重试」刷新，或检查网络与账号状态后重试。"


def _normalize_epoch(ts) -> float:
    """网盘时间戳统一为「秒」：夸克返回 13 位毫秒，百度 / 迅雷返回 10 位秒。

    实测：夸克 list_dir 的 updated_at=1796477700951，若不归一化会让
    fromtimestamp 溢出（表现为时间显示为空），也会让排序基准与本地不一致。
    """
    try:
        v = float(ts or 0)
    except (TypeError, ValueError):
        return 0.0
    if v <= 0:
        return 0.0
    return v / 1000.0 if v > 1e11 else v


def _fmt_time(ts) -> str:
    v = _normalize_epoch(ts)
    if not v:
        return ""
    try:
        return datetime.datetime.fromtimestamp(v).strftime("%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError, OSError, OverflowError):
        return ""


def _safe_local_rel(value: str) -> str:
    """本地目录 id = 相对同步目录的 posix 路径（支持多级），严格防穿越。"""
    v = str(value or "").replace("\\", "/").strip("/")
    if not v:
        return ""
    parts = [x for x in v.split("/") if x]
    if not parts or any(x in (".", "..") for x in parts):
        raise MediaError("非法的目录路径")
    return "/".join(parts)


def _local_dir_path(project: str, dir_id: str):
    """解析本地目录 id → (同步根, 相对路径, 绝对路径)，越界 / 不存在抛 MediaError。"""
    root, err = _local_root(project)
    if err:
        raise MediaError(err)
    rel = _safe_local_rel(dir_id)
    root_r = root.resolve()
    target = (root / rel).resolve() if rel else root_r
    try:
        target.relative_to(root_r)
    except ValueError:
        raise MediaError("非法的目录路径")
    if not target.is_dir():
        raise MediaError(f"目录不存在：{rel or '根目录'}")
    return root, rel, target


def _find_dir_trail(project: str, source: str, root_handle: str, wanted: str,
                    refresh: bool = False, max_depth: int = 3) -> str | None:
    """兼容兜底：在「备份目标目录树」内 BFS 查找 id == wanted 的目录，返回其合法 trail。

    旧版 _cloud_videos 把「已解析的目录 handle」当作 dir_id 回传，新版前端拿到后
    再传给 /player/stream 会无法按 trail 逐级解析。此处只在目标目录树内查找，
    绝不跨出备份目录，既兼容旧数据又不引入越权风险。
    """
    from collections import deque

    queue = deque([(root_handle, "", 0)])
    while queue:
        handle, trail, depth = queue.popleft()
        if depth >= max_depth:
            continue
        for n in _nodes(project, source, handle, refresh):
            if not n.get("is_dir") or not n.get("id"):
                continue
            child_trail = f"{trail}|{n['id']}" if trail else str(n["id"])
            if str(n["id"]) == str(wanted):
                return child_trail
            queue.append((str(n["id"]), child_trail, depth + 1))
    return None


def _resolve_cloud_dir(project: str, source: str, dir_id: str, refresh: bool = False):
    """解析云盘目录 trail → (provider, cfg, handle, trail)。

    trail 用 ``|`` 连接从备份目标目录开始的各级目录 id（根 = 空串）。百度目录 id 本身
    含 ``/`` 但不含 ``|``；夸克 / 迅雷为哈希，因此分隔符无歧义。逐级 list_dir 校验，
    任何一级被删除 / 改名都立即报错，杜绝伪造 handle 访问备份目录之外的文件。
    """
    provider, cfg = _cloud_context(project, source, refresh)
    root_handle = str(cfg["target_dir"])
    raw = str(dir_id or "")
    # 空串 = 根目录；等于备份目标目录自身 handle 时也视为根目录（兼容旧版把
    # 「已解析 handle」当 dir_id 回传的情况，避免把根 handle 误当成一级子目录）。
    if not raw or raw == root_handle:
        return provider, cfg, root_handle, ""
    parts = [x for x in raw.split("|") if x]
    current = root_handle
    walked: list[str] = []
    for part in parts:
        hit = next(
            (n for n in _nodes(project, source, current, refresh)
             if str(n.get("id") or "") == part and n.get("is_dir")),
            None,
        )
        if hit is None:
            trail = _find_dir_trail(project, source, root_handle, raw, refresh)
            if trail is None:
                raise MediaError(f"{CLOUD_NAMES.get(source, source)}该目录已不存在或已被移动，请重新选择目录", 404)
            return provider, cfg, raw, trail
        walked.append(str(hit["id"]))
        current = str(hit["id"])
    return provider, cfg, current, "|".join(walked)


def _safe_filename(value: str) -> str:
    v = str(value or "").replace("\\", "/")
    if not v or v in (".", "..") or "/" in v or ".." in v.split("/"):
        raise MediaError("非法的视频文件名")
    return v


def _local_root(project: str):
    data = project_store.load(project)
    sync = data.get("sync_path")
    if not sync or data.get("is_file"):
        return None, "项目尚未配置同步目录（目录型）：请先在项目上方选择本地同步目录。"
    root = Path(str(sync))
    if not root.is_dir():
        return None, f"本地同步目录不存在：{sync}"
    return root, ""


# ============ 目录清单 ============


def player_directories(project: str, cloud: str, source: str, refresh: bool = False) -> dict:
    """返回当前来源可切换的目录（根目录 + 一级子目录），失败返回 error 文本。"""
    if source not in all_source_ids():
        return {"dirs": [], "error": f"未知来源：{source}"}
    if refresh:
        clear_source_cache(project, source)
    if source == "local":
        root, err = _local_root(project)
        if err:
            return {"dirs": [], "error": err}
        dirs = [{"id": "", "label": "根目录（同步目录）", "name": "", "root": True}]
        try:
            for p in sorted(root.iterdir(), key=lambda x: x.name.lower()):
                if p.is_dir() and p.name != project_store.STAMP_DIR_NAME:
                    dirs.append({"id": p.name, "label": p.name, "name": p.name, "root": False})
        except OSError as e:
            return {"dirs": [], "error": f"读取本地同步目录失败：{e}"}
        return {"dirs": dirs, "error": ""}

    name = CLOUD_NAMES.get(source, source)
    try:
        provider, cfg = _cloud_context(project, source, refresh)
        root_handle = str(cfg["target_dir"])
        label = str(cfg.get("target_dir_label") or "").strip() or "备份目标目录"
        # 根目录 id 必须是空串（trail 语义），不能是 root_handle：
        # /player/videos 与 /player/stream 会把 dir 按「| 分隔的目录链路」逐级解析，
        # 若把备份目标目录自身的 handle 当作一级子目录 id，必然找不到而报错。
        dirs = [{"id": "", "label": f"根目录（{label}）", "name": "", "root": True}]
        for n in _nodes(project, source, root_handle, refresh):
            if n.get("is_dir") and n.get("id"):
                nm = str(n.get("name") or n["id"])
                dirs.append({"id": str(n["id"]), "label": nm, "name": nm, "root": False})
        return {"dirs": dirs, "error": ""}
    except ProviderError as e:
        return {"dirs": [], "error": _friendly_error(e, source)}
    except Exception as e:  # noqa: BLE001
        return {"dirs": [], "error": f"{name}读取目录失败：{str(e)[:200]}"}


def player_dir_children(project: str, cloud: str, source: str, dir_id: str,
                        refresh: bool = False) -> dict:
    """目录选择框懒加载：返回指定目录的直接子目录（仅目录，不含视频文件）。

    本地 id = 相对同步目录的多级路径；云盘 id = ``上级 trail|当前目录 id``。
    前端据此渲染多级目录树，任意层级选中后即可加载该目录的视频列表。
    """
    if source not in all_source_ids():
        return {"children": [], "error": f"未知来源：{source}"}
    if refresh:
        clear_source_cache(project, source)
    try:
        if source == "local":
            _root, rel, target = _local_dir_path(project, dir_id)
            children = []
            for p in sorted(target.iterdir(), key=lambda x: x.name.lower()):
                if not p.is_dir() or p.name == project_store.STAMP_DIR_NAME:
                    continue
                child_rel = f"{rel}/{p.name}" if rel else p.name
                children.append({
                    "id": child_rel, "label": p.name, "name": p.name,
                    "mtime": p.stat().st_mtime, "has_children": any(
                        x.is_dir() and x.name != project_store.STAMP_DIR_NAME for x in p.iterdir()
                    ),
                })
            return {"children": children, "error": "", "path": rel or "根目录（同步目录）"}

        provider, cfg, handle, trail = _resolve_cloud_dir(project, source, dir_id, refresh)
        children = []
        for n in _nodes(project, source, handle, refresh):
            if not n.get("is_dir") or not n.get("id"):
                continue
            nm = str(n.get("name") or n["id"])
            if nm == project_store.STAMP_DIR_NAME:  # 一致性时间戳目录不是媒体目录
                continue
            child_trail = f"{trail}|{n['id']}" if trail else str(n["id"])
            children.append({
                "id": child_trail, "label": nm, "name": nm,
                "mtime": _normalize_epoch(n.get("mtime")), "has_children": True,
            })
        return {
            "children": children, "error": "",
            "path": str(cfg.get("target_dir_label") or "备份目标目录"),
        }
    except MediaError as e:
        return {"children": [], "error": e.message}
    except ProviderError as e:
        return {"children": [], "error": _friendly_error(e, source)}
    except Exception as e:  # noqa: BLE001
        return {"children": [], "error": f"{CLOUD_NAMES.get(source, source)}读取目录失败：{str(e)[:200]}"}


# ============ 播放列表（只列视频文件） ============


def _local_videos(project: str, cloud: str, dir_id: str) -> dict:
    try:
        _root, sub, target = _local_dir_path(project, dir_id)
    except MediaError as e:
        return {"items": [], "error": e.message}

    rec_map: dict[str, dict] = {}
    try:
        records = dl_store.load_records(project, cloud).get("records") or []
        for r in tags.decorate_records(project, cloud, records):
            sd = str(r.get("sub_dir") or "")
            fn = str(r.get("file") or "")
            if fn:
                rec_map[(sd + "/" + fn) if sd else fn] = r
    except Exception:  # noqa: BLE001 - 记录损坏不应阻断目录扫描
        rec_map = {}

    items = []
    try:
        entries = sorted(target.iterdir(), key=lambda x: x.name.lower())
    except OSError as e:
        return {"items": [], "error": f"读取目录失败：{e}"}
    for p in entries:
        if not p.is_file() or not dl_store.is_video_file(p.name):
            continue
        try:
            st = p.stat()
        except OSError:
            continue
        rel = (sub + "/" if sub else "") + p.name
        rec = rec_map.get(rel) or {}
        items.append({
            "_key": rel,
            "file": p.name,
            "sub_dir": sub,
            "title": str(rec.get("title") or p.name),
            "size": int(st.st_size),
            "mtime": st.st_mtime,
            "downloaded_at": str(rec.get("downloaded_at") or "") or _fmt_time(st.st_mtime),
            "exists": True,
            "source": "local",
            "dir_id": sub,
            "thumbnail": str(rec.get("thumbnail") or ""),
            "tag_id": str(rec.get("tag_id") or ""),
            "tag_name": str(rec.get("tag_name") or ""),
        })
    return {"items": items, "error": ""}


def _cloud_videos(project: str, cloud: str, source: str, dir_id: str, refresh: bool = False) -> dict:
    name = CLOUD_NAMES.get(source, source)
    try:
        _provider, _cfg, handle, trail = _resolve_cloud_dir(project, source, dir_id, refresh)
        nodes = _nodes(project, source, handle, refresh)
        items = []
        for n in nodes:
            nm = str(n.get("name") or "")
            fid = str(n.get("id") or "")
            if n.get("is_dir") or not fid or not dl_store.is_video_file(nm):
                continue
            items.append({
                "_key": f"cloud:{source}:{handle}:{fid}",
                "id": fid,
                # 必须回传「目录链路 trail」而不是解析后的目录 handle：
                # /player/stream 会再次按 trail 逐级校验目录，返回 handle 会导致
                # 「该目录已不存在」→ 网盘视频全部无法播放（v1.31.0 修复）。
                "dir_id": trail,
                "dir_handle": handle,
                "file": nm,
                "sub_dir": "",
                "title": nm,
                "size": int(n.get("size") or 0),
                "mtime": _normalize_epoch(n.get("mtime")),
                "downloaded_at": _fmt_time(n.get("mtime")),
                "exists": True,
                "source": source,
                "tag_name": "",
            })
        return {"items": items, "error": ""}
    except ProviderError as e:
        return {"items": [], "error": _friendly_error(e, source)}
    except Exception as e:  # noqa: BLE001
        return {"items": [], "error": f"{name}读取视频列表失败：{str(e)[:200]}"}


def player_videos(project: str, cloud: str, source: str, dir_id: str, refresh: bool = False) -> dict:
    if source not in all_source_ids():
        return {"items": [], "error": f"未知来源：{source}"}
    if refresh:
        clear_source_cache(project, source)
    try:
        if source == "local":
            return _local_videos(project, cloud, dir_id)
        return _cloud_videos(project, cloud, source, dir_id, refresh)
    except MediaError as e:
        return {"items": [], "error": e.message}
    except Exception as e:  # noqa: BLE001
        return {"items": [], "error": f"读取播放列表失败：{str(e)[:200]}"}


# ============ 云盘直链流代理 ============


def _cloud_node(project: str, source: str, dir_id: str, file_id: str, filename: str):
    """校验 file_id 确实属于请求目录（含多级 trail），返回 (provider, node)。"""
    provider, _cfg, handle, _trail = _resolve_cloud_dir(project, source, dir_id)
    for n in _nodes(project, source, handle):
        if str(n.get("id") or "") == str(file_id) and not n.get("is_dir"):
            if str(n.get("name") or "") != str(filename):
                raise MediaError("云盘视频名称不匹配，请刷新目录后重试", 400)
            if not dl_store.is_video_file(str(n.get("name") or "")):
                raise MediaError("该文件不是受支持的视频格式", 400)
            return provider, n
    raise MediaError("云盘视频不存在或已被移动，请刷新目录后重试", 404)


def _links_for(project: str, source: str, file_id: str, provider, refresh: bool = False) -> list[dict]:
    key = (project, source, str(file_id))
    with _CACHE_LOCK:
        rec = _link_cache.get(key)
        if not refresh and rec and rec[0] > time.time():
            return rec[1]
    try:
        links = provider.download_links(file_id) or []
    except ProviderError as e:
        raise MediaError(_friendly_error(e, source), 502)
    except Exception as e:  # noqa: BLE001
        raise MediaError(f"{CLOUD_NAMES.get(source, source)}获取播放直链失败：{str(e)[:180]}", 502)
    if not links:
        raise MediaError(f"{CLOUD_NAMES.get(source, source)}未返回播放直链", 502)
    with _CACHE_LOCK:
        _link_cache[key] = (time.time() + LINK_TTL, links)
    return links


def _parse_range(header: str | None, size: int):
    if not header:
        return None, None
    m = _RANGE_RE.match(header.strip())
    if not m or not (m.group(1) or m.group(2)):
        return None, None
    if m.group(1):
        start = int(m.group(1))
        end = int(m.group(2)) if m.group(2) else None
    else:
        n = int(m.group(2))
        start = max(0, (size or 0) - n)
        end = None
    return start, end


def _media_type_for(filename: str, remote_ct: str | None) -> str:
    ext = Path(filename or "").suffix.lower()
    if ext in media._MEDIA_TYPE:
        return media._MEDIA_TYPE[ext]
    ct = (remote_ct or "").split(";")[0].strip().lower()
    if ct.startswith("video/"):
        return ct
    return "video/mp4" if ct in ("application/octet-stream", "binary/octet-stream") else "application/octet-stream"


def _open_remote(links: list[dict], range_header: str | None):
    last_err = ""
    for link in links:
        url = str(link.get("url") or "")
        if not url:
            continue
        headers = {str(k): str(v) for k, v in (link.get("headers") or {}).items()}
        headers.setdefault("Accept-Encoding", "identity")
        if range_header:
            headers["Range"] = range_header
        try:
            r = requests.get(url, headers=headers, stream=True, timeout=(10, 120), allow_redirects=True)
        except Exception as e:  # noqa: BLE001 - 换下一条 CDN 线路
            last_err = str(e)[:120]
            continue
        ct = (r.headers.get("Content-Type") or "").lower()
        if r.status_code not in (200, 206):
            last_err = f"HTTP {r.status_code}"
            r.close()
            continue
        # 非视频内容一律换线：JSON 错误页 / HTML 登录页 / 文本 / HLS 清单
        # （迅雷部分 medias 链接是 m3u8，<video> 不能直接播放，交给后续转码链路）
        if ("json" in ct or "text/html" in ct or ct.startswith("text/")
                or "mpegurl" in ct or "javascript" in ct):
            try:
                j = r.json()
                last_err = str(j.get("message") or j.get("error") or "接口返回非视频内容")
            except Exception:
                last_err = "接口返回非视频内容"
            r.close()
            continue
        return r
    raise MediaError(f"云盘直链不可用（{last_err or '无可用线路'}），请点击「重试」刷新后重播", 502)


# 浏览器 <video> 原生可播放的容器；其余容器（mkv/avi/ts/flv/rmvb…）自动转封装
_BROWSER_CONTAINERS = {".mp4", ".m4v", ".mov", ".webm"}


def _link_reachable(link: dict) -> bool:
    """转码前轻量探测：确认直链确实能返回视频字节，避免 ffmpeg 读到错误页后输出空流。"""
    url = str(link.get("url") or "")
    if not url:
        return False
    headers = {str(k): str(v) for k, v in (link.get("headers") or {}).items()}
    headers.setdefault("Accept-Encoding", "identity")
    headers["Range"] = "bytes=0-65535"
    try:
        r = requests.get(url, headers=headers, stream=True, timeout=(8, 20), allow_redirects=True)
    except Exception:  # noqa: BLE001 - 换下一条候选线路
        return False
    try:
        ct = (r.headers.get("Content-Type") or "").lower()
        if r.status_code not in (200, 206) or "json" in ct or "text/html" in ct:
            return False
        return bool(next(r.iter_content(1024), b""))
    except Exception:  # noqa: BLE001
        return False
    finally:
        try:
            r.close()
        except Exception:
            pass


def _ffmpeg_stream(links: list[dict], mode: int = 1) -> StreamingResponse:
    """云盘编码兜底：ffmpeg 直接读 HTTP 直链，输出 fragmented MP4 流。

    mode=1 完整重编码 H.264/AAC（兜底 HEVC / AC3 / DTS 等浏览器不能解码的编码）；
    mode=2 快速转封装（mkv/avi/ts/flv 等容器 → fMP4，视频流 copy、音频转 AAC），
    几乎不耗 CPU，用于浏览器不兼容容器的自动兜底。
    """
    ffmpeg = ffmpeg_path()
    if not ffmpeg:
        raise MediaError("未检测到 FFmpeg，无法启用兼容转码", 400)
    chosen = None
    for link in links:
        if _link_reachable(link):
            chosen = link
            break
    if not chosen:
        raise MediaError("网盘播放直链均不可用，无法启用兼容转码；请点击「重试」刷新后重播", 502)
    url = str(chosen.get("url") or "")
    hdr_lines = []
    for k, v in (chosen.get("headers") or {}).items():
        val = str(v).replace("\r", "").replace("\n", "")
        hdr_lines.append(f"{k}: {val}")
    header_arg = "\r\n".join(hdr_lines) + "\r\n"
    cmd = [
        ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin",
        # CDN 抖动 / 直链签名中途失效时让 ffmpeg 自己重连，避免播放几秒就断
        "-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "5",
        "-rw_timeout", "20000000",
        "-headers", header_arg,
        "-i", url,
        "-map", "0:v:0", "-map", "0:a:0?",
        "-sn", "-dn",
    ]
    if mode == 2:
        cmd += ["-c:v", "copy", "-c:a", "aac", "-b:a", "160k", "-ac", "2"]
    else:
        cmd += ["-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
                "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "128k"]
    cmd += ["-f", "mp4", "-movflags", "frag_keyframe+empty_moov", "pipe:1"]
    try:
        proc = subprocess.Popen(
            cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except OSError as e:
        raise MediaError(f"启动兼容转码失败：{e}", 500)

    def gen():
        try:
            while True:
                chunk = proc.stdout.read(64 * 1024)
                if not chunk:
                    break
                yield chunk
        finally:
            try:
                proc.kill()
            except Exception:
                pass
            try:
                proc.stdout.close()
            except Exception:
                pass

    return StreamingResponse(gen(), media_type="video/mp4", headers={"Cache-Control": "no-cache"})


def cloud_stream_response(links: list[dict], range_header: str | None,
                          filename: str, transcode: int = 0) -> StreamingResponse | Response:
    if transcode:
        return _ffmpeg_stream(links, int(transcode))
    r = _open_remote(links, range_header)
    status = 206 if r.status_code == 206 else 200
    size = int(r.headers.get("Content-Length") or 0)
    cr = r.headers.get("Content-Range") or ""
    out_headers = {"Accept-Ranges": "bytes", "Cache-Control": "no-cache"}
    if cr:
        out_headers["Content-Range"] = cr
    if size:
        out_headers["Content-Length"] = str(size)
    media_type = _media_type_for(filename, r.headers.get("Content-Type"))

    # 某些 CDN 忽略 Range 直接返回 200：手动跳过前缀并合成 206，保证拖动进度条可用
    req_start, req_end = _parse_range(range_header, size)
    if status == 200 and req_start is not None and req_start > 0 and size > 0:
        end = req_end if req_end is not None else size - 1
        end = min(end, size - 1)
        if req_start <= end:
            total = end - req_start + 1
            out_headers["Content-Range"] = f"bytes {req_start}-{end}/{size}"
            out_headers["Content-Length"] = str(total)
            status = 206

            def ranged_gen():
                try:
                    skip, remaining = req_start, total
                    for chunk in r.iter_content(256 * 1024):
                        if skip > 0:
                            drop = min(skip, len(chunk))
                            chunk, skip = chunk[drop:], skip - drop
                        if not chunk:
                            continue
                        take = min(remaining, len(chunk))
                        yield chunk[:take]
                        remaining -= take
                        if remaining <= 0:
                            break
                finally:
                    r.close()

            return StreamingResponse(ranged_gen(), status_code=206, media_type=media_type, headers=out_headers)

    def gen():
        try:
            for chunk in r.iter_content(512 * 1024):
                if chunk:
                    yield chunk
        finally:
            r.close()

    return StreamingResponse(gen(), status_code=status, media_type=media_type, headers=out_headers)


def player_stream(project: str, cloud: str, source: str, dir_id: str, file_id: str,
                  filename: str, range_header: str | None, transcode: int = 0,
                  refresh_links: bool = False):
    """播放器视频流：本地复用 media.py（含自动转码），云盘走直链 Range 代理。"""
    if source not in all_source_ids():
        raise MediaError(f"未知来源：{source}")
    if source == "local":
        sub = _safe_local_rel(dir_id)
        fn = _safe_filename(filename)
        rel = (sub + "/" if sub else "") + fn
        src = media.resolve_media_file(project, cloud, rel)
        served = media._resolve_stream_path(project, cloud, src)
        return media.stream_file_response(served, range_header)

    provider, _ = _cloud_node(project, source, dir_id, file_id, filename)
    # 浏览器 <video> 只原生支持 mp4/m4v/mov/webm 容器：mkv / avi / ts / flv / rmvb
    # 等即使编码兼容也播不出来，自动走「快速转封装」(mode=2)，保证音视频可解码。
    # 用户手动勾选「兼容转码」时 mode=1 完整重编码，兜底 HEVC / AC3 等编码。
    mode = int(transcode or 0)
    if not mode and Path(filename).suffix.lower() not in _BROWSER_CONTAINERS:
        mode = 2
    links = _links_for(project, source, file_id, provider, refresh_links)
    try:
        return cloud_stream_response(links, range_header, filename, mode)
    except MediaError:
        # 直链过期 / CDN 节点抖动：强制换链再试一次
        links = _links_for(project, source, file_id, provider, True)
        return cloud_stream_response(links, range_header, filename, mode)
