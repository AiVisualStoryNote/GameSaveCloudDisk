"""下载器 API：设置 / 平台凭证 / 下载子目录 / 下载任务 / URL 历史 / 下载记录。"""
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import FileResponse

from .. import config
from ..core import project_store
from ..core.downloader import cloud_media
from ..core.downloader import store as dl_store
from ..core.downloader import favorites, list_sources, schemes, tags, vod_series
from ..core.downloader.engine import downloader as dl_engine
from ..core.downloader.engine import ffmpeg_path
from ..core.downloader.list_sources import ListSourceError
from ..core.downloader.media import MediaError, media_status, resolve_media_file, stream_file_response, _resolve_stream_path
from ..core.downloader.platforms import COOKIE_DOMAINS, FIELD_DEFINITIONS, PLATFORMS, PLATFORM_LABELS, detect_platform, validate_cookies, write_netscape_cookiefile
from ..core import plugins as plugin_hub
from ..core.downloader.store import DownloaderError
from ..core.project_store import ProjectError
from ..providers.base import ProviderError

router = APIRouter(prefix="/projects/{name}/downloader/{cloud}", tags=["downloader"])


def _err(e: Exception):
    status = getattr(e, "status", None) or 400
    code = getattr(e, "code", "DOWNLOADER_ERROR")
    raise HTTPException(status_code=status, detail={"code": code, "message": getattr(e, "message", str(e))})


def _require(name: str, cloud: str):
    if cloud not in config.CLOUD_IDS:
        raise HTTPException(status_code=400, detail={"code": "BAD_REQUEST", "message": f"未知网盘 {cloud}"})
    try:
        project_store.project_path(name)
    except ProjectError as e:
        _err(e)


# ============ 平台元信息 ============


@router.get("/platforms")
def platforms_meta(name: str, cloud: str):
    """平台清单 + 各平台字段定义（凭证编辑表单渲染用）。"""
    return {
        "platforms": [
            {"id": p, "label": PLATFORM_LABELS.get(p, p), "fields": FIELD_DEFINITIONS.get(p, [])}
            for p in PLATFORMS
        ],
        "ffmpeg_available": bool(ffmpeg_path()),
    }


# ============ 设置 ============


@router.get("/settings")
def get_settings(name: str, cloud: str):
    _require(name, cloud)
    settings = dl_store.load_settings(name, cloud)
    data = dl_store.list_cookies(name, cloud)
    return {
        "settings": settings,
        "credential_summary": {
            p: {"current": data.get("selected_global"), "count": len(data["cookies"][p]["cookies"])}
            for p in PLATFORMS
        },
        "selected_global": data.get("selected_global"),
        "selected_name": data.get("selected_name", ""),
        "ffmpeg_available": bool(ffmpeg_path()),
    }


@router.put("/settings")
def put_settings(name: str, cloud: str, body: dict):
    _require(name, cloud)
    try:
        return {"settings": dl_store.save_settings(name, cloud, body)}
    except DownloaderError as e:
        _err(e)


# ============ 平台凭证 ============


@router.get("/cookies")
def get_cookies(name: str, cloud: str):
    _require(name, cloud)
    data = dl_store.list_cookies(name, cloud)
    return {
        "cookies": data["cookies"],
        "selected": data["selected"],
        "all_cookies": data.get("all_cookies", []),
        "selected_global": data.get("selected_global"),
        "selected_name": data.get("selected_name", ""),
    }


@router.post("/cookies")
def post_cookie(name: str, cloud: str, body: dict):
    _require(name, cloud)
    try:
        rec = dl_store.add_cookie(name, cloud, body.get("platform", ""), body.get("name", ""), body.get("cookie_text", ""))
        return {"ok": True, "record": rec}
    except DownloaderError as e:
        _err(e)


@router.put("/cookies/{cookie_id}")
def put_cookie(name: str, cloud: str, cookie_id: str, body: dict):
    _require(name, cloud)
    try:
        rec = dl_store.update_cookie(
            cookie_id,
            name=body.get("name"), cookie_text=body.get("cookie_text"),
        )
        return {"ok": True, "record": rec}
    except DownloaderError as e:
        _err(e)


@router.delete("/cookies/{cookie_id}")
def delete_cookie(name: str, cloud: str, cookie_id: str):
    _require(name, cloud)
    try:
        dl_store.delete_cookie(cookie_id)
        return {"ok": True}
    except DownloaderError as e:
        _err(e)


@router.get("/cookies/{cookie_id}/full")
def get_cookie_full(name: str, cloud: str, cookie_id: str):
    """编辑凭证用：返回完整记录（Cookie 原文 + 明文解析字段）。"""
    _require(name, cloud)
    rec = dl_store.get_cookie_full(cookie_id)
    if rec is None:
        raise HTTPException(status_code=404, detail={"code": "NOT_FOUND", "message": "凭证不存在"})
    return {"record": {
        "id": rec.get("id", ""),
        "platform": rec.get("platform", ""),
        "name": rec.get("name", ""),
        "cookie_text": rec.get("cookie_text", ""),
        "fields": dict(rec.get("fields") or {}),
        "missing_required": rec.get("missing_required", []),
    }}


@router.post("/cookies/{cookie_id}/select")
def select_cookie(name: str, cloud: str, cookie_id: str):
    _require(name, cloud)
    try:
        platform = dl_store.select_cookie(name, cloud, cookie_id)
        return {"ok": True, "platform": platform}
    except DownloaderError as e:
        _err(e)


@router.post("/cookies/{cookie_id}/check")
def check_cookie(name: str, cloud: str, cookie_id: str):
    """平台 Cookie 登录态检测（B站/抖音实测，其余返回中性提示）。"""
    _require(name, cloud)
    full = dl_store.get_cookie_full(cookie_id)
    if full is None:
        raise HTTPException(status_code=404, detail={"code": "NOT_FOUND", "message": "凭证不存在"})
    platform = full["platform"]
    fields = full.get("fields") or {}
    # v1.70.0：平台校验逻辑已抽离到插件；插件未接管时用宿主中性兜底。
    result = plugin_hub.validate_cookie_for(platform, fields)
    if result is None:
        result = validate_cookies(platform, fields)
    ok = result.get("ok")
    dl_store.set_cookie_validate_result(cookie_id, ok is True, str(result.get("uname") or ""))
    return {"ok": ok, "uname": result.get("uname", ""), "message": result.get("message", "")}


# ============ 下载子目录 ============


@router.get("/directories")
def get_directories(name: str, cloud: str):
    """同步目录下的一级子目录列表（下载子目录候选）。"""
    _require(name, cloud)
    data = project_store.load(name)
    sync_path = data.get("sync_path")
    if not sync_path or data.get("is_file"):
        return {"sync_path": sync_path, "exists": False, "dirs": []}
    root = Path(sync_path)
    if not root.is_dir():
        return {"sync_path": sync_path, "exists": False, "dirs": []}
    dirs = []
    for p in sorted(root.iterdir(), key=lambda x: x.name):
        if p.is_dir() and p.name != project_store.STAMP_DIR_NAME:
            dirs.append({"name": p.name, "mtime": p.stat().st_mtime})
    return {"sync_path": sync_path, "exists": True, "dirs": dirs}


@router.post("/directories")
def post_directory(name: str, cloud: str, body: dict):
    """在同步目录下新建一级子目录。"""
    _require(name, cloud)
    try:
        sub = dl_store.validate_sub_dir(body.get("name", ""))
        data = project_store.load(name)
        sync_path = data.get("sync_path")
        if not sync_path or data.get("is_file"):
            raise DownloaderError("请先为项目选择同步目录（目录型）")
        root = Path(sync_path)
        if not root.is_dir():
            raise DownloaderError(f"本地同步目录不存在：{sync_path}")
        target = root / sub
        if target.exists():
            raise DownloaderError(f"目录已存在：{sub}")
        target.mkdir(parents=True)
        return {"ok": True, "name": sub}
    except DownloaderError as e:
        _err(e)


@router.post("/directories/delete")
def delete_directory(name: str, cloud: str, body: dict):
    """删除同步目录下的一级子目录（连同目录内所有本地文件/子孙目录一并删除）。

    前端已弹二次确认，后端仍做严格校验：目录名必须通过 validate_sub_dir、禁止删除
    一致性时间戳目录、路径必须落在同步目录根之下（防穿越/防 junction 越界）。
    若被删目录正是当前下载子目录设置，则自动清空该设置，避免后续下载落到失效路径。
    """
    from ..core import explorer
    from ..core.explorer import ExplorerError

    _require(name, cloud)
    try:
        sub = dl_store.validate_sub_dir(body.get("name", ""))
        if sub == project_store.STAMP_DIR_NAME:
            raise DownloaderError("不能删除一致性时间戳目录")
        data = project_store.load(name)
        sync_path = data.get("sync_path")
        if not sync_path or data.get("is_file"):
            raise DownloaderError("请先为项目选择同步目录（目录型）")
        root = Path(sync_path).resolve()
        if not root.is_dir():
            raise DownloaderError(f"本地同步目录不存在：{sync_path}")
        target = (root / sub).resolve()
        try:
            target.relative_to(root)
        except ValueError:
            raise DownloaderError("非法的子目录路径，已拒绝删除")
        if target == root:
            raise DownloaderError("不能删除同步目录本身")
        if not target.exists():
            raise DownloaderError(f"目录不存在：{sub}")
        if not target.is_dir():
            raise DownloaderError(f"不是目录：{sub}")
        explorer.delete_entry(str(target))
    except (DownloaderError, ExplorerError) as e:
        _err(e)

    cleared = False
    try:
        if dl_store.load_settings(name, cloud).get("sub_dir") == sub:
            dl_store.save_settings(name, cloud, {"sub_dir": None})
            cleared = True
    except DownloaderError:
        pass
    return {"ok": True, "name": sub, "cleared_sub_dir": cleared}


# ============ 下载任务 ============


def _plugin_fields(name: str, cloud: str, platform: str) -> dict:
    """给插件钩子用的凭证字段（不需要 Cookie 的插件忽略即可）。"""
    try:
        rec = dl_store.get_active_cookie(name, cloud, platform)
        if rec:
            return dict(rec.get("fields") or {})
    except Exception:  # noqa: BLE001 - 凭证不可读不应阻断插件解析
        pass
    return {}


def _generic_web_info(url: str) -> dict | None:
    """通用模式下 yt-dlp 失败时，用 TS 分片列表解析合并方案解析接口链/直链。

    返回与 video_info 相同结构的 info；不适用时返回 None。
    """
    from ..core.downloader import generic_web

    plan = generic_web.resolve(url, timeout=30)
    if plan.get("status") != "ok":
        return None
    media_url = plan["media_url"]
    title = (plan.get("title") or "").strip() or Path(urlsplit(media_url).path).name or "未命名视频"
    ext = str(plan.get("ext") or "").lstrip(".")
    playlist = plan.get("playlist") or {}
    segments = playlist.get("segments") or 0
    encrypted = bool(playlist.get("encrypted"))
    label = "TS 分片" if plan.get("kind") == "ts_list" else "HLS"
    if encrypted:
        label += " · AES-128"
    return {
        "title": title[:200],
        "uploader": "",
        "duration": 0,
        "thumbnail": "",
        "webpage_url": plan.get("page_url") or url,
        "direct_url": media_url[:2000],
        "ext": ext,
        "resolution": f"{label} · {segments} 分片" if segments else label,
        "scheme": "generic_web",
    }


def _generic_web_list(url: str) -> dict | None:
    """普通列表兜底失败时，用通用解析方案解析页面里的媒体链接 / 单视频接口链。"""
    from ..core.downloader import generic_web

    result = generic_web.resolve_list(url, timeout=30)
    if not result:
        return None
    return {
        "kind": "generic_web", "title": result["title"],
        "videos": result["videos"], "has_more": False,
        "context": {"url": url, "generic_web": True},
    }


def _pluginize(start_url: str, items, fields: dict):
    """v1.36.0：把命中插件的「页面地址」转成插件返回的真实媒体直链。

    - 单视频模式（items=None）：插件给出直链时构造单条 items，交给引擎按直链下载；
      传给引擎的 start_url 仍是用户粘贴的页面地址，历史记录不受影响。
    - 列表 / 剧集模式：并发转换（插件解析多为网络请求，串行会明显拖慢「开始下载」）；
      已是直链或插件不接管时原样保留。
    - 插件异常 / 返回空一律静默跳过，交给 yt-dlp 原有兜底，绝不阻断下载。
    """
    from concurrent.futures import ThreadPoolExecutor

    from ..core import plugins as plugin_hub

    def _looks_media(u: str) -> bool:
        low = u.lower()
        return any(k in low for k in (".m3u8", ".mp4", ".mkv", ".m3u", ".ts?"))

    def _resolve(u: str) -> str:
        if not u.startswith(("http://", "https://")) or _looks_media(u):
            return ""
        try:
            info = plugin_hub.dispatch("resolve_media", u, fields)
        except Exception:  # noqa: BLE001
            return ""
        if isinstance(info, dict) and info.get("direct_url"):
            direct = str(info["direct_url"])[:2000]
            return "" if direct == u else direct
        return ""

    if items is None:
        direct = _resolve(start_url)
        if direct:
            return [{"url": direct, "title": start_url}]
        return None

    candidates = []
    for it in items:
        if isinstance(it, dict):
            u = str(it.get("url") or "")
            if u.startswith(("http://", "https://")) and not _looks_media(u):
                candidates.append(u)
    resolved: dict[str, str] = {}
    unique = list(dict.fromkeys(candidates))
    if unique:
        workers = min(8, len(unique))
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="gscd-plugin") as pool:
            futures = {pool.submit(_resolve, u): u for u in unique}
            for future, u in futures.items():
                try:
                    resolved[u] = future.result()
                except Exception:  # noqa: BLE001
                    resolved[u] = ""
    out = []
    for it in items:
        if not isinstance(it, dict):
            out.append(it)
            continue
        u = str(it.get("url") or "")
        direct = resolved.get(u, "")
        if direct:
            new_it = dict(it)
            new_it["url"] = direct
            out.append(new_it)
        else:
            out.append(it)
    return out


@router.post("/start")
def start_download(name: str, cloud: str, body: dict):
    _require(name, cloud)
    url = (body.get("url") or "").strip()
    parsed = None
    try:
        from urllib.parse import urlsplit

        parsed = urlsplit(url)
    except ValueError:
        parsed = None
    if not url or parsed is None or parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise HTTPException(status_code=400, detail={"code": "BAD_REQUEST", "message": "请输入有效的 HTTP/HTTPS 视频链接"})
    try:
        items = body.get("items")
        if items is not None and not isinstance(items, list):
            items = None
        platform = str(body.get("platform") or "auto")
        # 下载器已独立：开启「下载到网盘」时可一次下载、上传到多个目标网盘。
        # 旧请求不带 upload_clouds 时由引擎回退为当前 cloud，行为完全不变。
        raw_targets = body.get("upload_clouds")
        upload_clouds = [str(x) for x in raw_targets if str(x) in config.CLOUD_IDS] if isinstance(raw_targets, list) else None
        # v1.36.0：插件站点在真正下载前把页面地址解析为可下载直链（去广告 / 免登录公开流）
        items = _pluginize(url, items, _plugin_fields(name, cloud, platform))
        job_id = dl_engine.start(
            name, cloud, url,
            platform=platform,
            skip_existing=bool(body.get("skip_existing")),
            cloud_upload=bool(body.get("cloud_upload")),
            items=items,
            concurrency=body.get("concurrency", 1),
            upload_clouds=upload_clouds,
        )
        dl_store.append_history(name, cloud, url)
        return {"job_id": job_id}
    except ProviderError as e:
        _err(e)
    except ProjectError as e:
        _err(e)


# ============ 列表下载（列表解析预览 / 翻页） ============


def _yt_cookiefile_for(fields: dict | None, platform: str | None, domain: str | None = None) -> str | None:
    """把全局选用凭证的字段写成临时 Netscape cookiefile（yt-dlp 用）。

    domain 优先取凭证自身的平台域（用户已不再分平台，URL 自动识别解析方案），
    未声明域时退回调用方探测到的平台域；两者都无则视为无需 cookiefile。
    """
    from ..core.downloader.platforms import COOKIE_DOMAINS

    cookie_domain = domain or COOKIE_DOMAINS.get(platform or "", "")
    if not fields or not cookie_domain:
        return None
    import os
    import tempfile

    fd, tmp_path = tempfile.mkstemp(prefix="gscd-yt-", suffix=".txt")
    os.close(fd)
    try:
        write_netscape_cookiefile(Path(tmp_path), fields, cookie_domain)
        return tmp_path
    except OSError:
        return None


def _list_credentials(name: str, cloud: str, platform: str | None = None):
    """取全局选用凭证的字段 dict 与（yt-dlp 用）Netscape cookiefile。"""
    rec = dl_store.get_active_cookie(name, cloud, platform)
    if not rec or not rec.get("fields"):
        return None, None
    fields = dict(rec.get("fields") or {})
    rec_platform = str(rec.get("platform") or platform or "")
    return fields, _yt_cookiefile_for(fields, platform, COOKIE_DOMAINS.get(rec_platform) or None)


@router.post("/parse_list")
def parse_list(name: str, cloud: str, body: dict):
    """解析列表地址首页（列表下载模式）。"""
    _require(name, cloud)
    url = (body.get("url") or "").strip()
    if not url.startswith(("http://", "https://")):
        raise HTTPException(status_code=400, detail={"code": "BAD_REQUEST", "message": "请输入有效的视频列表链接"})
    platform = str(body.get("platform") or "auto")
    if platform not in PLATFORMS:
        platform = detect_platform(url) or ""
    cookiefile = None
    flat_error: Exception | None = None
    try:
        fields, cookiefile = _list_credentials(name, cloud, platform)
        kind = list_sources.detect_list_kind(url) or {"kind": "flat", "url": url}
        if kind.get("kind") != "flat" or platform:
            # 专用列表（平台 / 插件）保持原链路，不被通用方案覆盖
            return {"result": list_sources.preview(kind, cookies=fields, cookiefile=cookiefile)}
        try:
            result = list_sources.preview(kind, cookies=fields, cookiefile=cookiefile)
            if result.get("videos"):
                return {"result": result}
            flat_error = ListSourceError("通用列表解析未找到视频条目")
        except ListSourceError as exc:
            flat_error = exc
        # vNext：通用模式下的 flat 兜底失败 → 用 download_video.py 方案解析页面媒体链接
        generic = _generic_web_list(url)
        if generic and generic.get("videos"):
            return {"result": generic}
        raise flat_error or ListSourceError("未解析到任何视频条目")
    except ListSourceError as e:
        raise HTTPException(status_code=400, detail={"code": "LIST_SOURCE_ERROR", "message": str(e)})
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=500, detail={"code": "LIST_SOURCE_ERROR", "message": str(e)[:300]})
    finally:
        if cookiefile:
            try:
                Path(cookiefile).unlink(missing_ok=True)
            except OSError:
                pass


@router.post("/parse_list_more")
def parse_list_more(name: str, cloud: str, body: dict):
    """列表翻页（滚动加载更多）。"""
    _require(name, cloud)
    kind = str(body.get("kind") or "")
    context = body.get("context")
    if not kind or not isinstance(context, dict):
        raise HTTPException(status_code=400, detail={"code": "BAD_REQUEST", "message": "缺少列表翻页上下文"})
    url = str(context.get("url") or "")
    platform = detect_platform(url) or ""
    cookiefile = None
    try:
        fields, cookiefile = _list_credentials(name, cloud, platform)
        result = list_sources.more(kind, context, cookies=fields, cookiefile=cookiefile)
        return {"result": result}
    except ListSourceError as e:
        raise HTTPException(status_code=400, detail={"code": "LIST_SOURCE_ERROR", "message": str(e)})
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=500, detail={"code": "LIST_SOURCE_ERROR", "message": str(e)[:300]})
    finally:
        if cookiefile:
            try:
                Path(cookiefile).unlink(missing_ok=True)
            except OSError:
                pass


@router.post("/video_info")
def video_info(name: str, cloud: str, body: dict):
    """单视频信息解析（下载预览对话框用）：标题/封面/时长/UP主/媒体直链。"""
    _require(name, cloud)
    url = (body.get("url") or "").strip()
    if not url.startswith(("http://", "https://")):
        raise HTTPException(status_code=400, detail={"code": "BAD_REQUEST", "message": "请输入有效的视频链接"})
    platform = str(body.get("platform") or "auto")
    if platform not in PLATFORMS:
        platform = detect_platform(url) or ""
    # v1.36.0：插件站点优先用插件解析（预览对话框直接展示插件返回的标题 / 直链）；
    # 插件不接管时 dispatch 返回 None，以下 yt-dlp 原有链路原样执行。
    from ..core import plugins as plugin_hub

    plugin_info = plugin_hub.dispatch("resolve_media", url, _plugin_fields(name, cloud, platform))
    if plugin_info:
        return {"info": plugin_info}
    cookiefile = None
    try:
        import yt_dlp

        from ..core.downloader.engine import _friendly_error
        from ..core.downloader.list_sources import _yt_dlp_js_runtime_options

        fields, cookiefile = _list_credentials(name, cloud, platform)
        opts = {
            "quiet": True, "no_warnings": True, "skip_download": True,
            "noplaylist": True, "socket_timeout": 15, "retries": 3,
        }
        if cookiefile:
            opts["cookiefile"] = cookiefile
        opts.update(_yt_dlp_js_runtime_options())
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=False)
        entry = info
        if isinstance(info, dict) and info.get("entries") is not None:
            entry = next((e for e in info["entries"] if e), None)
        if not entry:
            raise HTTPException(status_code=400, detail={"code": "VIDEO_INFO_ERROR", "message": "未能解析出视频信息"})
        formats = entry.get("formats") or []
        direct = entry.get("url") or ""
        if not direct:
            for f in reversed(formats):
                if f.get("url") and f.get("vcodec") != "none":
                    direct = f["url"]
                    break
            if not direct:
                for f in reversed(formats):
                    if f.get("url"):
                        direct = f["url"]
                        break
        thumb = entry.get("thumbnail") or ""
        if not thumb:
            for cand in (entry.get("thumbnails") or []):
                if isinstance(cand, dict) and cand.get("url"):
                    thumb = str(cand["url"])
                    break
        return {"info": {
            "title": str(entry.get("title") or "未命名视频")[:200],
            "uploader": str(entry.get("uploader") or entry.get("channel") or entry.get("creator") or "")[:80],
            "duration": int(entry.get("duration") or 0),
            "thumbnail": thumb,
            "webpage_url": str(entry.get("webpage_url") or url)[:1000],
            "direct_url": direct[:2000],
            "ext": str(entry.get("ext") or ""),
            "resolution": str(entry.get("resolution") or ""),
        }}
    except HTTPException:
        # vNext：通用模式（platform 为空）下 yt-dlp 未解析出条目 → download_video.py 方案兜底
        generic = _generic_web_info(url) if not platform else None
        if generic:
            return {"info": generic}
        raise
    except yt_dlp.utils.DownloadError as e:  # noqa: BLE001
        generic = _generic_web_info(url) if not platform else None
        if generic:
            return {"info": generic}
        raise HTTPException(status_code=400, detail={"code": "VIDEO_INFO_ERROR", "message": _friendly_error(e)})
    except Exception as e:  # noqa: BLE001
        generic = _generic_web_info(url) if not platform else None
        if generic:
            return {"info": generic}
        raise HTTPException(status_code=500, detail={"code": "VIDEO_INFO_ERROR", "message": str(e)[:300]})
    finally:
        if cookiefile:
            try:
                Path(cookiefile).unlink(missing_ok=True)
            except OSError:
                pass


# ============ 视频播放（观看：兼容探测 / 转码进度 / Range 流式） ============


@router.get("/media/status")
def media_status_api(name: str, cloud: str, file: str):
    """编码检测 + 转码代理进度（播放器"视频、音频解码中"进度条轮询用）。"""
    _require(name, cloud)
    try:
        source = resolve_media_file(name, cloud, file)
        return media_status(name, cloud, source)
    except MediaError as e:
        raise HTTPException(status_code=e.status, detail={"code": "MEDIA_ERROR", "message": e.message})


@router.get("/media/stream")
def media_stream_api(name: str, cloud: str, file: str, request: Request):
    """视频流（Range 断点支持）；音频/视频编码浏览器不兼容时自动转码代理。"""
    _require(name, cloud)
    try:
        source = resolve_media_file(name, cloud, file)
        served = _resolve_stream_path(name, cloud, source)
        return stream_file_response(served, request.headers.get("range"))
    except MediaError as e:
        raise HTTPException(status_code=e.status, detail={"code": "MEDIA_ERROR", "message": e.message})


# ============ 播放器目录源：本地目录 / 三家云盘备份目录（v1.28.0） ============


@router.get("/player/directories")
def player_directories_api(name: str, cloud: str, source: str = "local", refresh: int = 0):
    """播放器「目录」下拉：根目录 + 该来源下的一级子目录。

    本地根目录 = 项目同步目录；云盘根目录 = 该网盘设置的备份目标目录。
    凭据缺失 / 未设置目标目录 / 接口异常统一以 error 字段返回，由前端展示错误面板。
    """
    _require(name, cloud)
    return cloud_media.player_directories(name, cloud, source, bool(refresh))


@router.get("/player/dir/children")
def player_dir_children_api(name: str, cloud: str, source: str = "local", dir: str = "", refresh: int = 0):
    """播放器目录选择框：懒加载指定目录的直接子目录（本地多级路径 / 云盘目录 trail）。"""
    _require(name, cloud)
    return cloud_media.player_dir_children(name, cloud, source, dir, bool(refresh))


@router.get("/player/videos")
def player_videos_api(name: str, cloud: str, source: str = "local", dir: str = "", refresh: int = 0):
    """播放器播放列表：只返回当前来源、当前目录下的常见视频文件。"""
    _require(name, cloud)
    return cloud_media.player_videos(name, cloud, source, dir, bool(refresh))


@router.get("/player/stream")
def player_stream_api(
    name: str, cloud: str, request: Request,
    source: str = "local", dir: str = "", id: str = "",
    file_name: str = Query("", alias="name"), transcode: int = 0,
):
    """播放器视频流：本地复用兼容转码 + Range；云盘走鉴权直链 Range 代理 / ffmpeg 转码流。"""
    _require(name, cloud)
    try:
        return cloud_media.player_stream(
            name, cloud, source, dir, id, file_name,
            request.headers.get("range"), int(transcode or 0),
        )
    except (cloud_media.MediaError, MediaError) as e:
        raise HTTPException(status_code=e.status, detail={"code": "PLAYER_STREAM_ERROR", "message": e.message})
    except ProviderError as e:
        raise HTTPException(status_code=502, detail={"code": e.code, "message": e.message})


@router.get("/task")
def get_task(name: str, cloud: str):
    _require(name, cloud)
    return {"task": dl_engine.snapshot(name, cloud)}


@router.post("/stop")
def stop_task(name: str, cloud: str):
    _require(name, cloud)
    if not dl_engine.cancel(name, cloud):
        raise HTTPException(status_code=409, detail={"code": "BUSY", "message": "当前没有正在运行的下载任务"})
    return {"ok": True}


# ============ URL 历史 ============


@router.get("/history")
def get_history(name: str, cloud: str):
    _require(name, cloud)
    return {"history": dl_store.list_history(name, cloud)}


@router.post("/history/delete")
def delete_history(name: str, cloud: str, body: dict):
    _require(name, cloud)
    ids = body.get("ids")
    if not isinstance(ids, list) or not ids:
        raise HTTPException(status_code=400, detail={"code": "BAD_REQUEST", "message": "请先勾选要删除的记录"})
    removed = dl_store.delete_history(name, cloud, ids)
    return {"ok": True, "removed": removed}


# ============ 下载记录 ============


@router.get("/records")
def get_records(name: str, cloud: str):
    """下载记录（实时附加本地文件存在状态与标签绑定，兼容旧数据）。"""
    _require(name, cloud)
    data = dl_store.load_records(name, cloud)
    data["records"] = tags.decorate_records(name, cloud, data.get("records") or [])
    return data


@router.post("/records/delete")
def delete_records(name: str, cloud: str, body: dict):
    """删除勾选的已下载记录（仅删列表记录，不删除本地视频文件 / 封面）。"""
    _require(name, cloud)
    keys = body.get("keys")
    if not isinstance(keys, list) or not keys:
        raise HTTPException(status_code=400, detail={"code": "BAD_REQUEST", "message": "请先勾选要删除的记录"})
    removed = dl_store.delete_records(name, cloud, keys)
    tags.remove_assignments(name, cloud, removed)
    return {"ok": True, "removed": len(removed)}


@router.post("/records/cleanup_invalid")
def cleanup_invalid_records(name: str, cloud: str):
    """清理「文件已丢失」等无效记录：后端实时 stat 判定，不信任前端传参。

    仅删除记录元数据与对应标签绑定，绝不删除本地视频文件；无法判定文件状态
    （未配置同步目录 / 目录不存在）时直接跳过，避免把全部记录误清空。
    """
    _require(name, cloud)
    try:
        sync = project_store.load(name).get("sync_path")
    except Exception:  # noqa: BLE001 - 项目数据异常时保守跳过
        sync = None
    if not sync or not Path(str(sync)).is_dir():
        return {"ok": True, "removed": 0, "skipped": True,
                "message": "未配置同步目录或目录不存在，无法判断文件是否丢失，已跳过清理"}
    data = dl_store.load_records(name, cloud)
    decorated = tags.decorate_records(name, cloud, data.get("records") or [])
    keys = [
        {"sub_dir": str(r.get("sub_dir") or ""), "file": str(r.get("file") or "")}
        for r in decorated
        if r.get("exists") is False and str(r.get("file") or "").strip()
    ]
    removed = dl_store.delete_records(name, cloud, keys)
    tags.remove_assignments(name, cloud, removed)
    return {"ok": True, "removed": len(removed)}


@router.get("/thumbnail")
def get_thumbnail(name: str, cloud: str, file: str):
    """封面缩略图（file 为记录中的相对路径，防穿越）。"""
    _require(name, cloud)
    root = dl_store.thumbnails_root(name, cloud).resolve()
    target = (root / file).resolve()
    try:
        target.relative_to(root)
    except ValueError:
        raise HTTPException(status_code=400, detail={"code": "BAD_REQUEST", "message": "非法的缩略图路径"})
    if not target.is_file():
        raise HTTPException(status_code=404, detail={"code": "NOT_FOUND", "message": "缩略图不存在"})
    return FileResponse(str(target), media_type="image/jpeg")


@router.post("/records/upload")
def upload_records(name: str, cloud: str):
    """手动把下载记录 JSON 上传到网盘备份目标目录（或所选下载子目录）存档。"""
    _require(name, cloud)
    data = project_store.load(name)
    cfg = data["clouds"][cloud]
    if cfg.get("target_dir") is None:
        raise HTTPException(status_code=400, detail={"code": "BAD_REQUEST", "message": "请先选择网盘备份目标文件夹"})
    settings = dl_store.load_settings(name, cloud)
    # v1.35.0：子目录允许为空，空时记录 JSON 直接落在备份目标目录根
    sub_dir = str(settings.get("sub_dir") or "").strip().strip("\\/")
    from ..core.registry import get_provider

    try:
        provider = get_provider(cloud, cfg.get("credential_alias"))
        remote_dir = dl_engine._ensure_remote_path(provider, cfg["target_dir"], sub_dir)
        local = dl_store._records_file(name, cloud)
        if not local.is_file():
            raise HTTPException(status_code=404, detail={"code": "NOT_FOUND", "message": "暂无下载记录可上传"})
        provider.upload_file(local, remote_dir, "下载记录.json")
        return {"ok": True}
    except ProviderError as e:
        _err(e)


# ============ 线路 / 剧集解析（VOD 影视站，线路优先两阶段） ============


@router.post("/resolve_vod")
def resolve_vod(name: str, cloud: str, body: dict):
    """线路优先统一入口：不带 line_id 返回线路清单（stage=lines），
    带 line_id 返回该线路的季分组 / 扁平列表 / 单视频直链（stage=content）。
    非此类站点或探测失败返回 stage=fallback，前端无缝回退到原有解析链路。
    """
    _require(name, cloud)
    url = (body.get("url") or "").strip()
    if not url.startswith(("http://", "https://")):
        raise HTTPException(status_code=400, detail={"code": "BAD_REQUEST", "message": "请输入有效的视频链接"})
    mode = str(body.get("mode") or "series")
    if mode not in ("single", "list", "series"):
        mode = "series"
    line_id = str(body.get("line_id") or "").strip() or None
    try:
        return {"result": vod_series.resolve(url, mode, line_id)}
    except Exception as e:  # noqa: BLE001 - 探测失败一律回退，不阻断原有下载
        return {"result": {"stage": "fallback", "scheme": "", "reason": str(e)[:200]}}


@router.get("/parse_schemes")
def parse_schemes(name: str, cloud: str):
    """「查看解析方案」抽屉：已有 URL 解析方案清单（仅名称与描述，不含代码）。"""
    _require(name, cloud)
    return schemes.scheme_list()


# ============ 播放列表标签（书签） ============


@router.get("/tags")
def get_tags(name: str, cloud: str):
    """全局共享的标签清单。"""
    _require(name, cloud)
    return {"tags": tags.list_tags()}


@router.post("/tags")
def post_tag(name: str, cloud: str, body: dict):
    """新增标签（名称唯一，不可重复）。"""
    _require(name, cloud)
    try:
        return {"tag": tags.add_tag(str(body.get("name") or ""))}
    except tags.TagError as e:
        raise HTTPException(status_code=400, detail={"code": "TAG_ERROR", "message": str(e)})


@router.post("/tags/assign")
def assign_tag(name: str, cloud: str, body: dict):
    """为一条已下载视频记录绑定 / 清除标签。"""
    _require(name, cloud)
    file = str(body.get("file") or "").strip()
    if not file:
        raise HTTPException(status_code=400, detail={"code": "BAD_REQUEST", "message": "缺少视频记录文件名"})
    try:
        return tags.set_assignment(
            name, cloud,
            str(body.get("sub_dir") or "").strip(), file,
            str(body.get("tag_id") or "").strip() or None,
        )
    except tags.TagError as e:
        raise HTTPException(status_code=400, detail={"code": "TAG_ERROR", "message": str(e)})


@router.delete("/tags/{tag_id}")
def delete_tag(name: str, cloud: str, tag_id: str):
    """删除标签（级联清除所有项目 / 视频上对该标签的绑定）。"""
    _require(name, cloud)
    try:
        return tags.delete_tag(tag_id)
    except tags.TagError as e:
        raise HTTPException(status_code=400, detail={"code": "TAG_ERROR", "message": str(e)})


# ============ 收藏夹（v1.34.0：全局数据；下载历史 → 收藏 → 还原） ============


@router.get("/favorites")
def get_favorites(name: str, cloud: str):
    """全局收藏夹清单：所有项目 × 所有网盘共用同一份数据。"""
    _require(name, cloud)
    return {"favorites": favorites.list_favorites()}


@router.post("/favorites")
def post_favorite(name: str, cloud: str, body: dict):
    """把当前项目 / 网盘的一条下载历史加入收藏夹，并**从下载历史删除**。

    收藏记录会带上来源 project / cloud / source_id / created_at，
    移除收藏时可精确还原到原来的那一个下载历史列表。
    """
    _require(name, cloud)
    hid = str(body.get("history_id") or "").strip()
    if not hid:
        raise HTTPException(status_code=400, detail={"code": "BAD_REQUEST", "message": "缺少要收藏的下载历史"})
    rec = next(
        (r for r in dl_store.list_history(name, cloud)
         if str(r.get("id") or "") == hid),
        None,
    )
    if not rec:
        raise HTTPException(status_code=400, detail={"code": "BAD_REQUEST", "message": "该下载历史不存在或已被删除，请刷新后重试"})
    try:
        fav = favorites.add_favorite(
            str(body.get("alias") or ""), rec.get("url"), rec.get("created_at"),
            name, cloud, rec.get("id"),
        )
    except favorites.FavoriteError as e:
        raise HTTPException(status_code=400, detail={"code": "FAVORITE_ERROR", "message": str(e)})
    dl_store.delete_history(name, cloud, [hid])
    return {"favorite": fav, "history": dl_store.list_history(name, cloud)}


@router.put("/favorites/{fav_id}/alias")
def put_favorite_alias(name: str, cloud: str, fav_id: str, body: dict):
    """修改收藏别名：不能为空，且全局唯一不可重复。"""
    _require(name, cloud)
    try:
        return {"favorite": favorites.rename_favorite(fav_id, str(body.get("alias") or ""))}
    except favorites.FavoriteError as e:
        raise HTTPException(status_code=400, detail={"code": "FAVORITE_ERROR", "message": str(e)})


@router.delete("/favorites/{fav_id}")
def delete_favorite(name: str, cloud: str, fav_id: str):
    """移除收藏：从全局收藏夹删除，并还原到原项目 / 原网盘的下载历史。"""
    _require(name, cloud)
    try:
        fav = favorites.remove_favorite(fav_id)
    except favorites.FavoriteError as e:
        raise HTTPException(status_code=400, detail={"code": "FAVORITE_ERROR", "message": str(e)})
    project = str(fav.get("project") or "")
    src_cloud = str(fav.get("cloud") or "")
    cloud_label = {"baidu": "百度网盘", "quark": "夸克网盘", "xunlei": "迅雷云盘"}.get(
        src_cloud, src_cloud or "原网盘"
    )
    restored = False
    try:
        project_store.project_path(project)
    except ProjectError:
        message = f"原项目「{project}」已不存在，无法还原到下载历史，该收藏已直接移除"
    else:
        restored = dl_store.restore_history(project, src_cloud, {
            "id": fav.get("source_id") or "",
            "url": fav.get("url"),
            "created_at": fav.get("created_at"),
        })
        message = (f"已还原到原项目「{project}」/ {cloud_label} 的下载历史"
                   if restored else "该记录已在下载历史中，无需重复还原")
    return {"ok": True, "restored": restored, "message": message,
            "project": project, "cloud": src_cloud}
