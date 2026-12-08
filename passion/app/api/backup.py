"""备份 API：立即备份 / 调度启停 / 任务进度 / 历史。"""
import time

from fastapi import APIRouter, HTTPException

from .. import config
from ..core import history_cleanup, project_store
from ..core.downloader.engine import downloader as downloader_mod
from ..core.engine import engine
from ..core.project_store import ProjectError
from ..core.registry import get_provider
from ..core.scheduler import ScheduleError, scheduler
from ..providers.base import ProviderError

router = APIRouter(tags=["backup"])


def _err(e: Exception):
    code = getattr(e, "code", getattr(e, "code", "API_ERROR"))
    status = getattr(e, "status", None)
    if status is None:
        if code in ("NEED_CREDENTIAL", "CREDENTIAL_EXPIRED"):
            status = 401
        elif code == "NOT_FOUND":
            status = 404
        else:
            status = 400
    raise HTTPException(status_code=status, detail={"code": code, "message": getattr(e, "message", str(e))})


@router.post("/projects/{name}/backup")
def backup_now(name: str, body: dict):
    try:
        cloud = body.get("cloud", "")
        if cloud not in config.CLOUD_IDS:
            raise ProjectError("cloud 参数必须为 " + " / ".join(config.CLOUD_IDS))
        job_id = engine.start_backup(name, cloud, source="manual")
        if job_id is None:
            raise HTTPException(status_code=409, detail={"code": "BUSY", "message": "该页签已有备份任务进行中"})
        return {"job_id": job_id}
    except ProviderError as e:
        _err(e)
    except ProjectError as e:
        _err(e)


@router.post("/projects/{name}/restore")
def restore_now(name: str, body: dict):
    """网盘覆盖本地（下载恢复）：把网盘备份目标内容下载覆盖到本地同步目录。"""
    try:
        cloud = body.get("cloud", "")
        if cloud not in config.CLOUD_IDS:
            raise ProjectError("cloud 参数必须为 " + " / ".join(config.CLOUD_IDS))
        job_id = engine.start_restore(name, cloud)
        if job_id is None:
            raise HTTPException(status_code=409, detail={"code": "BUSY", "message": "该页签已有任务进行中"})
        return {"job_id": job_id}
    except ProviderError as e:
        _err(e)
    except ProjectError as e:
        _err(e)


@router.get("/projects/{name}/snapshot-info")
def snapshot_info(name: str, snapshot: str):
    """备份快照内容预览：是否存在、文件数、总字节（还原对话框展示用）。"""
    try:
        return project_store.snapshot_info(name, snapshot)
    except ProjectError as e:
        _err(e)


@router.post("/projects/{name}/snapshot-restore")
def snapshot_restore(name: str, body: dict):
    """备份历史快照还原：把某次备份存档覆盖回本地同步目录（项目忙时 409）。

    预检：先刷新本地文件状态，再比对本地与该次备份的时间戳——完全一致时直接返回
    {"skipped": true, "message": "备份历史与本地完全一致，无需还原"}，不创建还原任务。
    """
    try:
        snapshot = (body.get("snapshot") or "").strip()
        if not snapshot:
            raise ProjectError("缺少 snapshot 参数")
        if not project_store.snapshot_exists(name, snapshot):
            raise ProjectError(f"备份快照不存在或已被删除：{snapshot}", status=404, code="NOT_FOUND")
        skip_msg = engine.precheck_snapshot_restore(name, snapshot)
        if skip_msg:
            return {"skipped": True, "message": skip_msg}
        job_id = engine.start_snapshot_restore(name, snapshot)
        if job_id is None:
            raise HTTPException(status_code=409, detail={"code": "BUSY", "message": "该项目已有任务进行中，请等待完成后再还原"})
        return {"job_id": job_id}
    except ProviderError as e:
        _err(e)
    except ProjectError as e:
        _err(e)


@router.post("/projects/{name}/schedule/{cloud}/start")
def schedule_start(name: str, cloud: str):
    try:
        return scheduler.start(name, cloud)
    except ScheduleError as e:
        _err(e)
    except ProviderError as e:
        _err(e)
    except ProjectError as e:
        _err(e)


@router.post("/projects/{name}/schedule/{cloud}/stop")
def schedule_stop(name: str, cloud: str):
    try:
        project_store.cloud_cfg(name, cloud)
    except ProjectError as e:
        _err(e)
    return scheduler.stop(name, cloud)


@router.post("/backup/cancel")
def cancel_task(body: dict):
    """请求取消运行中的任务（文件粒度协作式取消：当前文件完成后中断）。"""
    job_id = body.get("job_id", "")
    if not job_id:
        raise HTTPException(status_code=400, detail={"code": "API_ERROR", "message": "缺少 job_id 参数"})
    if not engine.cancel_job(job_id):
        raise HTTPException(status_code=404, detail={"code": "NOT_FOUND", "message": "任务不存在或已结束，无需取消"})
    return {"ok": True}


@router.get("/backup/tasks")
def tasks():
    """进行中任务 + 调度状态 + 文件扫描信息 + 下载器任务（前端自适应轮询）。"""
    schedules = []
    file_scans = {}
    for p in project_store.list_projects():
        for cloud, cfg in p.get("clouds", {}).items():
            running = scheduler.is_running(p["name"], cloud)
            schedules.append(
                {
                    "project": p["name"],
                    "cloud": cloud,
                    "run_state": "running" if running else "stopped",
                    "persisted_state": cfg.get("run_state"),
                    "enabled": cfg.get("enabled"),
                    "interval": cfg.get("interval"),
                }
            )
        file_scans[p["name"]] = {"last_scan": p.get("last_file_scan")}
    # v1.42.1：先取快照再遍历，避免前端高频轮询期间新建任务导致
    # "dictionary changed size during iteration"（多网盘同时启动备份时更易触发）
    all_jobs = engine.jobs_snapshot()
    # v1.54.0：已请求取消的任务不再下发进度，前端进度条立即消失且刷新后不恢复；
    # worker 仍在后台完成收尾（写历史 / 释放锁），status 保持 running 直到真正结束。
    jobs = [j for j in all_jobs if j["status"] == "running" and not j.get("cancel")]
    # 下载器任务：全量快照（含刚结束的，供前端恢复任务对话框 / 收尾刷新）
    dl_jobs = []
    for (project, cloud), job in downloader_mod.jobs.items():
        dl_jobs.append({
            "job_id": job["job_id"],
            "project": project,
            "cloud": cloud,
            "status": job["status"],
            "url": job.get("url"),
            "platform": job.get("platform"),
            "sub_dir": job.get("sub_dir"),
            "cloud_upload": job.get("cloud_upload"),
            "finished": job["status"] != "running",
        })
    # 近期结束任务（15 秒内）：前端据此做一次性结果提示（如"完全一致，无需备份"）
    now = time.time()
    recent = [
        {
            "job_id": j["job_id"],
            "project": j["project"],
            "cloud": j["cloud"],
            "direction": j.get("direction"),
            "source": j["source"],
            "status": j["status"],
            "message": j["message"],
            "logs": (j.get("logs") or [])[-15:],  # 日志尾部：失败对话框一键复制用
        }
        for j in all_jobs
        if j["status"] != "running" and j.get("_done_ts") and now - j["_done_ts"] < 15
    ]
    return {"jobs": jobs, "recent": recent, "schedules": schedules, "file_scans": file_scans, "dl_jobs": dl_jobs}


@router.get("/projects/{name}/backup/history")
def history(name: str, cloud: str):
    try:
        cfg = project_store.cloud_cfg(name, cloud)
        return {"history": cfg.get("history", [])}
    except ProjectError as e:
        _err(e)


@router.patch("/projects/{name}/backup/history")
def patch_history(name: str, body: dict):
    """更新某条备份历史的收藏开关 / 别名（收藏条目永久保留，不被自动裁剪）。"""
    try:
        entry = project_store.update_history_entry(
            name,
            body.get("cloud", ""),
            body.get("time", ""),
            body.get("snapshot"),
            favorite=body.get("favorite"),
            alias=body.get("alias"),
        )
        return {"ok": True, "entry": entry}
    except ProjectError as e:
        _err(e)


@router.post("/projects/{name}/backup/history/delete")
def delete_history(name: str, body: dict):
    """批量删除备份历史：先删本地快照文件夹，再删对应的本地历史记录。

    body: {cloud, items: [{time, snapshot}, ...]}；启动后台任务并立即返回 job_id。
    项目有备份/恢复/下载任务进行中时拒绝（409），避免与快照写入互相踩踏。
    """
    cloud = str(body.get("cloud") or "")
    if cloud not in config.CLOUD_IDS:
        raise HTTPException(status_code=400, detail={"code": "API_ERROR", "message": "cloud 参数必须为 " + " / ".join(config.CLOUD_IDS)})
    try:
        project_store.project_path(name)  # 项目不存在 → 404
    except ProjectError as e:
        _err(e)
    if engine.active_for(name) or downloader_mod.any_running_for_project(name):
        raise HTTPException(status_code=409, detail={"code": "BUSY", "message": "该项目有备份/恢复/下载任务进行中，请等待完成后再删除备份历史"})
    try:
        job_id = history_cleanup.start_delete(name, cloud, body.get("items"))
        return {"job_id": job_id}
    except history_cleanup.CleanupBusy as e:
        raise HTTPException(status_code=409, detail={"code": "BUSY", "message": e.message})
    except ValueError as e:
        raise HTTPException(status_code=400, detail={"code": "API_ERROR", "message": str(e)})


@router.get("/backup/history/delete/status")
def delete_history_status(job_id: str):
    """查询批量删除任务进度 / 日志 / 结果。"""
    job = history_cleanup.delete_status(job_id)
    if not job:
        raise HTTPException(status_code=404, detail={"code": "NOT_FOUND", "message": "删除任务不存在或已失效"})
    return job
