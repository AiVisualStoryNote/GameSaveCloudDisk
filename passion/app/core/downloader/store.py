# -*- coding: utf-8 -*-
"""项目级下载器数据存取：设置 / 全局凭证（加密落盘）/ URL 历史 / 下载记录。

目录布局（随 save_proj/ 整体被 .gitignore 忽略，属用户数据）::

    save_proj/data/
        downloader_cookies.bin   # 全局凭证库（Fernet 加密）：
                                 #   {<platform>: {cookies: [记录…]}, "__selected__": {id}}
    save_proj/<项目名>/下载器/<cloud>/
        settings.json      # {sub_dir, skip_existing, cloud_upload, last_platform,
                           #  credential_ids: 旧版按平台选用（只读兼容）, player: 播放器状态}
        url_history.json   # [{id, url, created_at}]，上限 500
        records.json       # {version, records: [...]}，上限 500
        thumbnails/        # FFmpeg 抽帧封面（可选存在）
        media_cache/       # 播放器音频/视频转码代理缓存（可选存在）

v1.23 起凭证库全局共用；现行界面不再按平台分页签，选用指针也从
「项目 × 网盘 × 平台」收敛为**全局唯一一条**（记录在凭证库的 __selected__）。
旧 settings.credential_ids 保留字段只为兼容存量数据，不再参与生效判定。
未显式选用时默认使用全局列表中的第一条凭证。
"""
from __future__ import annotations

import json
import re
import threading
import time
import uuid
from pathlib import Path
from typing import Optional

from ... import config
from ...security import decrypt_from_file, encrypt_to_file, mask_value
from .platforms import COOKIE_DOMAINS, PLATFORMS, parse_cookie_text

_LOCK_GUARD = threading.Lock()
_LOCKS: dict[tuple, threading.RLock] = {}

_ILLEGAL = re.compile(r'[\\/:*?"<>|\r\n\t]')
_RESERVED_NAMES = {
    "con", "prn", "aux", "nul",
    *(f"com{i}" for i in range(1, 10)),
    *(f"lpt{i}" for i in range(1, 10)),
}
URL_HISTORY_CAP = 500
RECORDS_CAP = 500


class DownloaderError(Exception):
    """下载器业务错误（message 面向用户）。"""

    def __init__(self, message: str, status: int = 400, code: str = "DOWNLOADER_ERROR"):
        super().__init__(message)
        self.message = message
        self.status = status
        self.code = code


def _lock(project: str, cloud: str) -> threading.RLock:
    key = (project, cloud)
    with _LOCK_GUARD:
        if key not in _LOCKS:
            _LOCKS[key] = threading.RLock()
        return _LOCKS[key]


def root_dir(project: str, cloud: str) -> Path:
    """某项目某页签的下载器数据根目录（不存在则创建）。"""
    d = config.SAVE_PROJ_DIR / project / "下载器" / cloud
    d.mkdir(parents=True, exist_ok=True)
    return d


def _settings_file(project: str, cloud: str) -> Path:
    return root_dir(project, cloud) / "settings.json"


def _history_file(project: str, cloud: str) -> Path:
    return root_dir(project, cloud) / "url_history.json"


def _records_file(project: str, cloud: str) -> Path:
    return root_dir(project, cloud) / "records.json"


def thumbnails_root(project: str, cloud: str) -> Path:
    d = root_dir(project, cloud) / "thumbnails"
    d.mkdir(parents=True, exist_ok=True)
    return d


def media_cache_root(project: str, cloud: str) -> Path:
    """播放器音/视频转码代理缓存目录。"""
    d = root_dir(project, cloud) / "media_cache"
    d.mkdir(parents=True, exist_ok=True)
    return d


# 视频文件扩展名（已下载记录「观看」入口与播放列表过滤用）
VIDEO_EXTS = (
    ".mp4", ".mkv", ".webm", ".flv", ".avi", ".mov", ".m4v",
    ".ts", ".m2ts", ".mts", ".3gp", ".wmv", ".mpg", ".mpeg", ".m2v",
    ".vob", ".f4v", ".asf", ".ogv", ".ogm", ".rmvb", ".rm", ".divx", ".qt",
)


def is_video_file(name: str) -> bool:
    return Path(name or "").suffix.lower() in VIDEO_EXTS


def _write_json(path: Path, data) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def _read_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


# ============ 下载子目录名与文件名安全校验 ============


def sanitize_name(name: str, label: str = "名称") -> str:
    """把名称转成可用于 Windows 文件名的安全片段。"""
    text = (name or "").strip()
    text = _ILLEGAL.sub("_", text)
    text = re.sub(r"\s+", " ", text).strip(" .")
    if not text:
        raise DownloaderError(f"{label}不能为空")
    if text.lower() in _RESERVED_NAMES:
        text = "_" + text
    return text[:80]


def validate_sub_dir(sub_dir: str) -> str:
    """校验下载子目录名：非空、无非法字符、防路径穿越，返回净化后的名称。"""
    text = (sub_dir or "").strip().strip("\\/")
    if not text:
        raise DownloaderError("请先选择下载子目录")
    if "/" in text or "\\" in text or ".." in text:
        raise DownloaderError("下载子目录只能是同步目录下的一级目录名，不能包含路径分隔符")
    if _ILLEGAL.search(text):
        raise DownloaderError('下载子目录名不能包含 \\ / : * ? " < > | 等字符')
    if text in (".", "..") or text.lower() in _RESERVED_NAMES:
        raise DownloaderError("下载子目录名不合法")
    if len(text) > 80:
        raise DownloaderError("下载子目录名长度不能超过 80 个字符")
    return text


# ============ 设置 ============


def _normalize_player_last(raw) -> dict | None:
    """规范化「上次播放记录」；非法或不完整输入返回 None（不落盘脏数据）。

    记录随 ``settings`` 按「项目 × 网盘」独立存储，天然实现不同项目互不影响。
    """
    if not isinstance(raw, dict):
        return None
    key = str(raw.get("key") or "").strip()
    if not key:
        return None
    source = str(raw.get("source") or "local").strip()
    if source not in ("local", "baidu", "quark", "xunlei"):
        source = "local"

    def _num(value, cap):
        try:
            v = float(value or 0)
        except (TypeError, ValueError):
            return 0.0
        if v < 0 or v != v:  # 负数 / NaN
            return 0.0
        return min(v, float(cap))

    return {
        "source": source,
        "dir": str(raw.get("dir") or "")[:500],
        "key": key[:500],
        "file": str(raw.get("file") or "")[:300],
        "title": str(raw.get("title") or "")[:300],
        "cur_time": _num(raw.get("cur_time"), 86400 * 30),
        "duration": _num(raw.get("duration"), 86400 * 30),
        "updated_at": str(raw.get("updated_at") or "")[:40],
    }


def _default_settings() -> dict:
    return {
        "sub_dir": None,          # 下载子目录名（相对同步目录一级；None = 未选择）
        "skip_existing": False,   # 跳过已有同名文件
        "cloud_upload": False,    # 下载到网盘（每文件下载完成后自动上传）
        "last_platform": "auto",  # 上次平台选项（auto = 自动识别）
        "credential_ids": {},     # 旧版按平台选用（只读兼容）；现役选用指针在全局凭证库
        "player": None,           # 播放器状态 {sort, order, play_mode, last}；None = 未自定义
    }


def load_settings(project: str, cloud: str) -> dict:
    with _lock(project, cloud):
        data = _read_json(_settings_file(project, cloud), None)
        if not isinstance(data, dict):
            data = {}
        out = _default_settings()
        out.update({k: v for k, v in data.items() if k in out})
        return out


def save_settings(project: str, cloud: str, patch: dict) -> dict:
    """合并保存设置；sub_dir 传 None 表示清空，传字符串则校验合法性。"""
    with _lock(project, cloud):
        cur = load_settings(project, cloud)
        for k in ("sub_dir", "skip_existing", "cloud_upload", "last_platform",
                  "credential_ids", "player"):
            if k not in patch:
                continue
            v = patch[k]
            if k == "sub_dir":
                cur[k] = validate_sub_dir(v) if v else None
            elif k in ("skip_existing", "cloud_upload"):
                cur[k] = bool(v)
            elif k == "credential_ids":
                cur[k] = {
                    str(p): str(cid) for p, cid in (v or {}).items()
                    if p in PLATFORMS and cid
                }
            elif k == "player":
                if isinstance(v, dict):
                    sort = str(v.get("sort") or "name")
                    if sort not in ("name", "time", "custom"):
                        sort = "name"
                    play_mode = str(v.get("play_mode") or "list")
                    if play_mode not in ("list", "loop_list", "loop_one"):
                        play_mode = "list"
                    # v1.54.0：时间排序方向 asc=最早在前 / desc=最晚在前（默认 desc 兼容旧数据）
                    time_dir = str(v.get("time_dir") or "desc").lower()
                    if time_dir not in ("asc", "desc"):
                        time_dir = "desc"
                    order = [str(x) for x in (v.get("order") or []) if x][:500]
                    # 排序/播放模式的保存不带上 last 时，必须沿用已有记录，
                    # 否则 playerPersist() 会把「上次播放记录」抹掉。
                    prev = cur.get(k) if isinstance(cur.get(k), dict) else {}
                    last_raw = v.get("last", prev.get("last"))
                    cur[k] = {
                        "sort": sort, "order": order, "play_mode": play_mode,
                        "time_dir": time_dir,
                        "last": _normalize_player_last(last_raw),
                    }
                else:
                    cur[k] = None
            else:
                cur[k] = str(v or "auto")
        _write_json(_settings_file(project, cloud), cur)
        return dict(cur)


# ============ 平台凭证（全局共享库，Fernet 加密落盘） ============

_GLOCK = threading.RLock()          # 全局凭证库锁（跨项目/页签共用）
_GLOBAL_MIGRATED = False            # 旧分片合并只执行一次
_SELECTED_KEY = "__selected__"      # 全局唯一选用指针（凭证库内的保留键）
_GLOBAL_BUCKET = "__global__"       # 新界面新增凭证不再分平台，统一存此桶


def global_cookies_file() -> Path:
    return config.DATA_DIR / "downloader_cookies.bin"


def _load_global_db_raw() -> dict:
    data = decrypt_from_file(global_cookies_file(), default=None)
    if not isinstance(data, dict):
        data = {}
    for p in tuple(PLATFORMS) + (_GLOBAL_BUCKET,):
        item = data.setdefault(p, {"cookies": []})
        if not isinstance(item.get("cookies"), list):
            item["cookies"] = []
    sel = data.get(_SELECTED_KEY)
    if not isinstance(sel, dict):
        data[_SELECTED_KEY] = {"id": ""}
    else:
        sel["id"] = str(sel.get("id") or "")
    return data


def _save_global_db(db: dict) -> None:
    encrypt_to_file(global_cookies_file(), db)


def _ensure_global_migrated() -> None:
    """首次访问全局库时，把旧的「项目 × 页签」分片凭证合并进来。

    按 id 去重（同 id 保留 updated_at 较新的一条）；旧分片文件保留不删，便于回退。
    """
    global _GLOBAL_MIGRATED
    if _GLOBAL_MIGRATED or global_cookies_file().is_file():
        _GLOBAL_MIGRATED = True
        return
    _GLOBAL_MIGRATED = True
    db = _load_global_db_raw()
    merged = False
    # 旧分片位置：save_proj/<项目>/下载器/<cloud>/cookies.bin（三层通配）
    for shard in sorted(config.SAVE_PROJ_DIR.glob(f"*/*/*/cookies.bin")):
        if shard.parent.name not in ("baidu", "quark", "xunlei"):
            continue
        old = decrypt_from_file(shard, default=None)
        if not isinstance(old, dict):
            continue
        for p in PLATFORMS:
            item = old.get(p)
            if not isinstance(item, dict):
                continue
            existing = {c.get("id"): i for i, c in enumerate(db[p]["cookies"]) if c.get("id")}
            for rec in item.get("cookies") or []:
                if not isinstance(rec, dict) or not rec.get("id"):
                    continue
                idx = existing.get(rec["id"])
                if idx is None:
                    db[p]["cookies"].append(rec)
                    existing[rec["id"]] = len(db[p]["cookies"]) - 1
                    merged = True
                else:
                    cur = db[p]["cookies"][idx]
                    if str(rec.get("updated_at", "")) > str(cur.get("updated_at", "")):
                        db[p]["cookies"][idx] = rec
                        merged = True
    if merged:
        _save_global_db(db)


def _load_cookie_db() -> dict:
    _ensure_global_migrated()
    return _load_global_db_raw()


def _cookie_view(rec: dict, mask: bool = True) -> dict:
    out = {
        "id": rec.get("id", ""),
        "platform": rec.get("platform", ""),
        "name": rec.get("name", ""),
        "cookie_text": rec.get("cookie_text", "") or "",
        "uname": rec.get("uname", ""),
        "last_validate": rec.get("last_validate", ""),
        "created_at": rec.get("created_at", ""),
        "updated_at": rec.get("updated_at", ""),
        "missing_required": rec.get("missing_required", []),
    }
    fields = rec.get("fields", {}) or {}
    out["fields_masked"] = {k: mask_value(v) for k, v in fields.items()} if mask else dict(fields)
    return out


def _all_buckets(db: dict):
    """凭证库中承载记录的桶：旧平台桶 + 新界面统一桶。"""
    for p in tuple(PLATFORMS) + (_GLOBAL_BUCKET,):
        item = db.get(p)
        if isinstance(item, dict):
            yield p, item


def _all_cookie_records(db: dict):
    """遍历全局凭证库中的全部记录（旧记录保留内部平台，新记录统一无平台）。"""
    for _bucket, item in _all_buckets(db):
        for rec in item.get("cookies") or []:
            if isinstance(rec, dict):
                yield rec


def _global_selected_id(db: dict) -> Optional[str]:
    """全局唯一生效凭证 id：显式选用优先，无有效指针时回退全局第一条。"""
    sid = str((db.get(_SELECTED_KEY) or {}).get("id") or "")
    if sid and any(r.get("id") == sid for r in _all_cookie_records(db)):
        return sid
    return next((r.get("id") for r in _all_cookie_records(db) if r.get("id")), None)


def list_cookies(project: str, cloud: str) -> dict:
    """全部凭证（全局平铺）+ 全局唯一选用指针。

    兼容字段 ``cookies`` / ``selected`` 仍按平台返回，供旧调用方读取；
    新界面统一使用 ``all_cookies`` / ``selected_global`` / ``selected_name``。
    """
    with _GLOCK:
        db = _load_cookie_db()
        gid = _global_selected_id(db)
        out, flat = {}, []
        for rec in _all_cookie_records(db):
            view = _cookie_view(rec)
            view["is_current"] = bool(gid) and rec.get("id") == gid
            flat.append(view)
        for p in PLATFORMS:
            out[p] = {"cookies": [dict(v) for v in flat if v.get("platform") == p]}
        selected_name = next((v["name"] for v in flat if v.get("id") == gid), "")
        return {
            "cookies": out,
            "selected": {p: gid for p in PLATFORMS},
            "all_cookies": flat,
            "selected_global": gid,
            "selected_name": selected_name,
        }


def get_active_cookie(project: str, cloud: str, platform: str | None = None) -> Optional[dict]:
    """当前全局选用的凭证完整记录（含明文字段，供下载引擎生成 cookiefile）。

    不再按项目 / 网盘 / 平台分片：用户当前选用哪一条就用哪一条；
    参数保留只为兼容旧调用方。未选用且库为空时返回 None。
    """
    with _GLOCK:
        db = _load_cookie_db()
        gid = _global_selected_id(db)
        if not gid:
            return None
        return next((r for r in _all_cookie_records(db) if r.get("id") == gid), None)


def get_cookie_full(cookie_id: str) -> Optional[dict]:
    """按 id 取全局凭证完整记录（含明文原文与解析字段，编辑回填/登录态校验用）；无则 None。"""
    with _GLOCK:
        db = _load_cookie_db()
        return next((r for r in _all_cookie_records(db) if r.get("id") == cookie_id), None)


def add_cookie(project: str, cloud: str, platform: str, name: str, cookie_text: str) -> dict:
    # 新界面不再分平台：前端可传空 platform，统一落到 __global__ 桶；
    # 旧平台值仍按原桶保存，保证存量数据与插件校验逻辑可用。
    bucket = platform if platform in PLATFORMS else _GLOBAL_BUCKET
    platform = platform if platform in PLATFORMS else ""
    name = sanitize_name(name, "凭证名称")
    text = (cookie_text or "").strip()
    if not text:
        raise DownloaderError("请粘贴完整的 Cookie 字符串")
    with _GLOCK:
        db = _load_cookie_db()
        # 别名全局唯一（界面已不分平台，重复别名无法区分）
        if any(r.get("name") == name for r in _all_cookie_records(db)):
            raise DownloaderError(f"已存在同名凭证：{name}")
        now = time.strftime("%Y-%m-%d %H:%M:%S")
        rec = {
            "id": "dc_" + uuid.uuid4().hex[:16],
            "platform": platform,
            "name": name,
            "cookie_text": text,
            "fields": parse_cookie_text(text),
            "uname": "",
            "last_validate": "",
            "created_at": now,
            "updated_at": now,
        }
        from .platforms import missing_required

        rec["missing_required"] = missing_required(platform, rec["fields"])
        db[bucket]["cookies"].append(rec)
        _save_global_db(db)
        return _cookie_view(rec)


def update_cookie(cookie_id: str, name=None, cookie_text=None) -> dict:
    with _GLOCK:
        db = _load_cookie_db()
        rec = next((r for r in _all_cookie_records(db) if r.get("id") == cookie_id), None)
        if rec is None:
            raise DownloaderError("凭证不存在", status=404, code="NOT_FOUND")
        platform = rec["platform"]
        if isinstance(name, str) and name.strip() and name.strip() != rec.get("name"):
            new_name = sanitize_name(name, "凭证名称")
            if any(r.get("name") == new_name and r.get("id") != cookie_id
                   for r in _all_cookie_records(db)):
                raise DownloaderError(f"已存在同名凭证：{new_name}")
            rec["name"] = new_name
        if isinstance(cookie_text, str) and cookie_text.strip():
            rec["cookie_text"] = cookie_text.strip()
            rec["fields"] = parse_cookie_text(rec["cookie_text"])
            from .platforms import missing_required

            rec["missing_required"] = missing_required(platform, rec["fields"])
            rec["uname"] = ""
            rec["last_validate"] = ""
        rec["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
        _save_global_db(db)
        return _cookie_view(rec)


def delete_cookie(cookie_id: str) -> None:
    with _GLOCK:
        db = _load_cookie_db()
        removed = False
        for _bucket, item in _all_buckets(db):
            before = len(item["cookies"])
            item["cookies"] = [c for c in item["cookies"] if c.get("id") != cookie_id]
            removed = removed or len(item["cookies"]) != before
        if not removed:
            raise DownloaderError("凭证不存在", status=404, code="NOT_FOUND")
        # 删除当前选用的凭证后清空指针；下次读取会回退到全局第一条。
        if str((db.get(_SELECTED_KEY) or {}).get("id") or "") == cookie_id:
            db[_SELECTED_KEY] = {"id": ""}
        _save_global_db(db)


def select_cookie(project: str, cloud: str, cookie_id: str) -> str:
    """全局唯一选用某条凭证，返回其内部所属平台（仅供兼容旧调用方展示）。"""
    with _GLOCK:
        db = _load_cookie_db()
        for rec in _all_cookie_records(db):
            if rec.get("id") == cookie_id:
                db[_SELECTED_KEY] = {"id": cookie_id}
                _save_global_db(db)
                return str(rec.get("platform") or "")
        raise DownloaderError("凭证不存在", status=404, code="NOT_FOUND")


def set_cookie_validate_result(cookie_id: str, ok: bool, uname: str) -> None:
    """回写登录态检测结果（uname / 检测时间；失败时清空 uname）。"""
    with _GLOCK:
        db = _load_cookie_db()
        rec = next((r for r in _all_cookie_records(db) if r.get("id") == cookie_id), None)
        if rec is not None:
            rec["uname"] = uname if ok else ""
            rec["last_validate"] = time.strftime("%Y-%m-%d %H:%M:%S") + (
                "（通过）" if ok else "（未通过）"
            )
            _save_global_db(db)


def cookie_domains() -> dict:
    return dict(COOKIE_DOMAINS)


# ============ URL 历史（仅记录 URL 与时间） ============


def list_history(project: str, cloud: str) -> list:
    with _lock(project, cloud):
        data = _read_json(_history_file(project, cloud), [])
        return data if isinstance(data, list) else []


def append_history(project: str, cloud: str, url: str) -> dict:
    with _lock(project, cloud):
        records = list_history(project, cloud)
        rec = {
            "id": "uh_" + uuid.uuid4().hex[:12],
            "url": url,
            "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        }
        records.insert(0, rec)
        _write_json(_history_file(project, cloud), records[:URL_HISTORY_CAP])
        return rec


def delete_history(project: str, cloud: str, ids: list) -> int:
    idset = {str(i) for i in (ids or [])}
    with _lock(project, cloud):
        records = list_history(project, cloud)
        kept = [r for r in records if r.get("id") not in idset]
        removed = len(records) - len(kept)
        if removed:
            _write_json(_history_file(project, cloud), kept)
        return removed


def restore_history(project: str, cloud: str, rec: dict) -> bool:
    """收藏夹「移除」时把记录还原到原项目 / 原网盘的下载历史（v1.34.0）。

    按原记录 id 去重，避免重复还原同一条；返回是否真的插入了新记录。
    """
    if not isinstance(rec, dict) or not rec.get("url"):
        return False
    with _lock(project, cloud):
        records = list_history(project, cloud)
        rid = str(rec.get("id") or "")
        if rid and any(str(r.get("id") or "") == rid for r in records):
            return False
        item = {
            "id": rid or ("uh_" + uuid.uuid4().hex[:12]),
            "url": str(rec["url"]),
            "created_at": str(rec.get("created_at") or time.strftime("%Y-%m-%d %H:%M:%S")),
        }
        records.insert(0, item)
        _write_json(_history_file(project, cloud), records[:URL_HISTORY_CAP])
        return True


# ============ 下载记录（文件元数据 + 封面） ============


def load_records(project: str, cloud: str) -> dict:
    with _lock(project, cloud):
        data = _read_json(_records_file(project, cloud), None)
        if not isinstance(data, dict):
            data = {"version": 1, "records": []}
        data.setdefault("version", 1)
        data.setdefault("records", [])
        return data


def save_record(project: str, cloud: str, record: dict) -> None:
    """增量插入/更新一条下载记录（按 file+sub_dir 去重），并截断上限。"""
    with _lock(project, cloud):
        data = load_records(project, cloud)
        records = data["records"]
        key = (record.get("sub_dir", ""), record.get("file", ""))
        records = [r for r in records if (r.get("sub_dir", ""), r.get("file", "")) != key]
        records.insert(0, record)
        data["records"] = records[:RECORDS_CAP]
        _write_json(_records_file(project, cloud), data)


def delete_records(project: str, cloud: str, keys: list) -> list[dict]:
    """按 (sub_dir, file) 批量删除下载记录，返回实际命中的记录键。

    只修改 records.json 元数据，**绝不删除本地视频文件 / 封面文件**；
    加锁 + 临时文件原子替换，保留 version 等其它字段以兼容旧数据。
    """
    wanted = set()
    for k in keys or []:
        if not isinstance(k, dict):
            continue
        f = str(k.get("file") or "").strip()
        if not f:
            continue
        wanted.add((str(k.get("sub_dir") or ""), f))
    if not wanted:
        return []
    with _lock(project, cloud):
        data = load_records(project, cloud)
        records = data.get("records") or []
        kept, removed = [], []
        for r in records:
            if not isinstance(r, dict):
                kept.append(r)
                continue
            key = (str(r.get("sub_dir") or ""), str(r.get("file") or ""))
            if key in wanted:
                removed.append({"sub_dir": key[0], "file": key[1]})
            else:
                kept.append(r)
        if removed:
            data["records"] = kept
            _write_json(_records_file(project, cloud), data)
        return removed


def export_payload(project: str, cloud: str) -> dict:
    """导出明文载荷（导入导出用）：全局凭证解密后与 settings/历史/记录一并输出。"""
    with _lock(project, cloud):
        db = _load_cookie_db()
        return {
            "cookies": db,
            "settings": load_settings(project, cloud),
            "history": list_history(project, cloud),
            "records": load_records(project, cloud),
        }


def import_payload(project: str, cloud: str, payload: dict) -> None:
    """导入（合并规则）：凭证按 id 去重 / 同名覆盖合并进全局库、现有选用指针不动；
    settings 覆盖；URL 历史与下载记录按 URL / 文件名去重合并。"""
    if not isinstance(payload, dict):
        return
    with _lock(project, cloud):
        incoming = payload.get("cookies")
        if isinstance(incoming, dict):
            with _GLOCK:
                db = _load_cookie_db()
                for p in PLATFORMS:
                    src = incoming.get(p) or {}
                    existing_by_name = {
                        c.get("name"): i for i, c in enumerate(db[p]["cookies"]) if c.get("name")
                    }
                    existing_by_id = {c.get("id"): i for i, c in enumerate(db[p]["cookies"]) if c.get("id")}
                    for rec in src.get("cookies") or []:
                        if not isinstance(rec, dict) or not rec.get("name"):
                            continue
                        idx = existing_by_id.get(rec.get("id"))
                        if idx is not None:
                            rec["id"] = db[p]["cookies"][idx]["id"]  # 同 id 覆盖
                            db[p]["cookies"][idx] = rec
                            continue
                        old = existing_by_name.get(rec["name"])
                        if old is not None:
                            rec["id"] = db[p]["cookies"][old]["id"]  # 同名覆盖：保留现有 id，选用指针不受影响
                            db[p]["cookies"][old] = rec
                        else:
                            rec.setdefault("id", "dc_" + uuid.uuid4().hex[:16])
                            db[p]["cookies"].append(rec)
                            existing_by_name[rec["name"]] = len(db[p]["cookies"]) - 1
                _save_global_db(db)
        if isinstance(payload.get("settings"), dict):
            save_settings(project, cloud, payload["settings"])
        hist = payload.get("history")
        if isinstance(hist, list):
            merged = list_history(project, cloud)
            seen = {r.get("url") for r in merged}
            for r in hist:
                if isinstance(r, dict) and r.get("url") and r.get("url") not in seen:
                    r.setdefault("id", "uh_" + uuid.uuid4().hex[:12])
                    merged.append(r)
            _write_json(_history_file(project, cloud), merged[:URL_HISTORY_CAP])
        recs = payload.get("records")
        if isinstance(recs, dict) and isinstance(recs.get("records"), list):
            cur = load_records(project, cloud)
            seen = {(r.get("sub_dir", ""), r.get("file", "")) for r in cur["records"]}
            for r in recs["records"]:
                if isinstance(r, dict) and (r.get("sub_dir", ""), r.get("file", "")) not in seen:
                    cur["records"].append(r)
            cur["records"] = cur["records"][:RECORDS_CAP]
            _write_json(_records_file(project, cloud), cur)
