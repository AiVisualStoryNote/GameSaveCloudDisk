"""下载器 API：设置 / 平台凭证 / 下载子目录 / 下载任务 / URL 历史 / 下载记录。"""
from pathlib import Path

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse

from .. import config
from ..core import project_store
from ..core.downloader import store as dl_store
from ..core.downloader.engine import downloader as dl_engine
from ..core.downloader.engine import ffmpeg_path
from ..core.downloader.platforms import FIELD_DEFINITIONS, PLATFORMS, PLATFORM_LABELS, detect_platform, validate_cookies
from ..core.downloader.store import DownloaderError
from ..core.project_store import ProjectError
from ..providers.base import ProviderError

router = APIRouter(prefix="/projects/{name}/downloader/{cloud}", tags=["downloader"])


def _err(e: Exception):
    status = getattr(e, "status", None) or getattr(e, "status", 400)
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
            {"id": p, "label": PLATFORM_LABELS[p], "fields": FIELD_DEFINITIONS[p]}
            for p in PLATFORMS
        ],
        "ffmpeg_available": bool(ffmpeg_path()),
    }


# ============ 设置 ============


@router.get("/settings")
def get_settings(name: str, cloud: str):
    _require(name, cloud)
    settings = dl_store.load_settings(name, cloud)
    cookies = dl_store.list_cookies(name, cloud)
    return {
        "settings": settings,
        "credential_summary": {
            p: {"current": cookies[p]["current"], "count": len(cookies[p]["cookies"])}
            for p in PLATFORMS
        },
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
    return {"cookies": dl_store.list_cookies(name, cloud)}


@router.post("/cookies")
def post_cookie(name: str, cloud: str, body: dict):
    _require(name, cloud)
    try:
        rec = dl_store.add_cookie(name, cloud, body.get("platform", ""), body.get("name", ""), body.get("cookie_text", ""))
        return {"ok": True, "record": rec, "current": dl_store.list_cookies(name, cloud)}
    except DownloaderError as e:
        _err(e)


@router.put("/cookies/{cookie_id}")
def put_cookie(name: str, cloud: str, cookie_id: str, body: dict):
    _require(name, cloud)
    try:
        rec = dl_store.update_cookie(
            name, cloud, cookie_id,
            name=body.get("name"), cookie_text=body.get("cookie_text"),
        )
        return {"ok": True, "record": rec}
    except DownloaderError as e:
        _err(e)


@router.delete("/cookies/{cookie_id}")
def delete_cookie(name: str, cloud: str, cookie_id: str):
    _require(name, cloud)
    try:
        dl_store.delete_cookie(name, cloud, cookie_id)
        return {"ok": True}
    except DownloaderError as e:
        _err(e)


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
    full = dl_store.get_cookie_full(name, cloud, cookie_id)
    if full is None:
        raise HTTPException(status_code=404, detail={"code": "NOT_FOUND", "message": "凭证不存在"})
    result = validate_cookies(full["platform"], full.get("fields") or {})
    ok = result.get("ok")
    dl_store.set_cookie_validate_result(
        name, cloud, cookie_id, ok is True, str(result.get("uname") or "")
    )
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


# ============ 下载任务 ============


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
        job_id = dl_engine.start(
            name, cloud, url,
            platform=str(body.get("platform") or "auto"),
            skip_existing=bool(body.get("skip_existing")),
            cloud_upload=bool(body.get("cloud_upload")),
        )
        dl_store.append_history(name, cloud, url)
        return {"job_id": job_id}
    except ProviderError as e:
        _err(e)
    except ProjectError as e:
        _err(e)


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
    _require(name, cloud)
    return dl_store.load_records(name, cloud)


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
    """手动把下载记录 JSON 上传到网盘备份目标目录 / 下载子目录（存档）。"""
    _require(name, cloud)
    data = project_store.load(name)
    cfg = data["clouds"][cloud]
    if cfg.get("target_dir") is None:
        raise HTTPException(status_code=400, detail={"code": "BAD_REQUEST", "message": "请先选择网盘备份目标文件夹"})
    settings = dl_store.load_settings(name, cloud)
    sub_dir = settings.get("sub_dir")
    if not sub_dir:
        raise HTTPException(status_code=400, detail={"code": "BAD_REQUEST", "message": "请先选择下载子目录"})
    from ..core.registry import get_provider

    try:
        provider = get_provider(cloud, cfg.get("credential_alias"))
        remote_dir = dl_engine._ensure_remote_dir(provider, cfg["target_dir"], sub_dir)
        local = dl_store._records_file(name, cloud)
        if not local.is_file():
            raise HTTPException(status_code=404, detail={"code": "NOT_FOUND", "message": "暂无下载记录可上传"})
        provider.upload_file(local, remote_dir, "下载记录.json")
        return {"ok": True}
    except ProviderError as e:
        _err(e)
