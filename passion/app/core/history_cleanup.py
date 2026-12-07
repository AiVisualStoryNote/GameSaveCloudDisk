"""备份历史批量删除：后台任务 + 进度/日志（三网盘统一）。

删除语义（顺序不可颠倒）：
  ① 先递归删除每条记录对应的本地快照文件夹（save_proj/<项目>/备份历史/<快照标签>/
     连同其全部子文件、子文件夹），
  ② 文件夹处理成功后再删除 project.json 中对应的备份历史记录。
文件夹删除失败（文件被占用 / 权限不足）时保留该条记录，便于用户关闭占用程序后重试；
整个任务逐条推进并实时上报进度与日志。
"""
import re
import shutil
import threading
import time
from pathlib import Path
from typing import Optional

from . import project_store
from .project_store import ProjectError

# 快照标签合法格式（与 project_store 约定一致）：YYYYMMDD_HHMMSS
_LABEL_RE = re.compile(r"^\d{8}_\d{6}$")

_jobs: dict[str, dict] = {}
_jobs_lock = threading.RLock()
# 同一项目同时只允许一个批量删除任务（避免与快照目录写入/并发删除互相踩踏）
_active_projects: set[str] = set()


class CleanupBusy(Exception):
    """该项目已有批量删除任务进行中。"""

    def __init__(self, message: str = "该项目已有备份历史删除任务进行中，请等待完成后再操作"):
        super().__init__(message)
        self.message = message


def _now() -> str:
    return time.strftime("%H:%M:%S")


def _log(job: dict, msg: str) -> None:
    with _jobs_lock:
        job["logs"].append(f"[{_now()}] {msg}")
        del job["logs"][:-300]


def _normalize_items(items) -> list[dict]:
    """校验并去重待删条目；非法条目直接拒绝，避免批量任务中途才发现参数问题。"""
    if not isinstance(items, list) or not items:
        raise ValueError("缺少待删除的历史记录（items）")
    out: list[dict] = []
    seen: set[tuple] = set()
    for raw in items:
        if not isinstance(raw, dict):
            raise ValueError("待删除记录格式不正确")
        t = str(raw.get("time") or "").strip()
        if not t:
            raise ValueError("待删除记录缺少 time 字段")
        snap = raw.get("snapshot")
        snap = str(snap).strip() if snap is not None else None
        # 旧记录可能无快照：允许 None/空串（只删记录）；非法标签也允许（跳过文件夹删除）
        key = (t, snap or None)
        if key in seen:
            continue
        seen.add(key)
        out.append({"time": t, "snapshot": snap or None})
    if not out:
        raise ValueError("待删除记录为空")
    if len(out) > 500:
        raise ValueError("单次最多删除 500 条记录，请分批操作")
    return out


def start_delete(project: str, cloud: str, items) -> Optional[str]:
    """启动批量删除任务，立即返回 job_id；项目已有任务时抛 CleanupBusy。"""
    normalized = _normalize_items(items)
    with _jobs_lock:
        if project in _active_projects:
            raise CleanupBusy()
        _active_projects.add(project)
        job_id = f"hist_del_{int(time.time())}_{len(_jobs) + 1}"
        job = {
            "job_id": job_id,
            "project": project,
            "cloud": cloud,
            "status": "running",
            "progress": 0,
            "logs": [],
            "error": "",
            "result": {
                "total": len(normalized), "deleted": 0, "failed": 0,
                "folders_deleted": 0, "folders_skipped": 0,
            },
        }
        _jobs[job_id] = job
        _log(job, f"批量删除任务已创建：共 {len(normalized)} 条记录，开始处理…")

    threading.Thread(
        target=_worker, args=(job_id, normalized), daemon=True, name="gscd-hist-del"
    ).start()
    return job_id


def delete_status(job_id: str) -> Optional[dict]:
    """查询任务状态（返回副本，避免与后台线程读写竞争）。"""
    with _jobs_lock:
        job = _jobs.get((job_id or "").strip())
        if not job:
            return None
        return {
            "job_id": job["job_id"],
            "status": job["status"],
            "progress": job["progress"],
            "logs": list(job["logs"]),
            "error": job.get("error", ""),
            "result": dict(job["result"]),
        }


def _worker(job_id: str, items: list[dict]) -> None:
    job = _jobs[job_id]
    project = job["project"]
    cloud = job["cloud"]
    result = job["result"]
    try:
        for idx, item in enumerate(items):
            time_key = item["time"]
            label = item["snapshot"]
            _log(job, f"[{idx + 1}/{len(items)}] 正在处理 {time_key}…")
            try:
                # ---------- ① 删除本地快照文件夹（先删文件夹） ----------
                if label and _LABEL_RE.match(label):
                    folder = project_store.snapshot_dir(project, label)
                    snap_root = (
                        project_store.project_path(project) / project_store.SNAP_DIR_NAME
                    ).resolve()
                    # 双保险：目标必须位于项目「备份历史」目录的直接子层
                    if folder.parent.resolve() != snap_root:
                        raise ProjectError(f"快照路径越界，已拒绝删除：{folder}")
                    refs = project_store.snapshot_ref_count(project, label)
                    if refs > 1:
                        result["folders_skipped"] += 1
                        _log(
                            job,
                            f"  快照 {label} 仍被另外 {refs - 1} 条历史记录引用，保留本地文件夹，仅删除当前记录",
                        )
                    elif folder.is_dir():
                        try:
                            files = sum(1 for p in folder.rglob("*") if p.is_file())
                        except OSError:
                            files = 0
                        shutil.rmtree(folder)
                        result["folders_deleted"] += 1
                        _log(
                            job,
                            f"  已删除本地快照文件夹 备份历史/{label}/（{files} 个文件及全部子目录）",
                        )
                    elif folder.exists():
                        # 同名项意外为文件：仅在其位于快照根目录内时清除
                        folder.unlink()
                        result["folders_deleted"] += 1
                        _log(job, f"  已清除本地快照同名文件 备份历史/{label}")
                    else:
                        result["folders_skipped"] += 1
                        _log(job, f"  本地快照文件夹不存在（可能已手动清理），跳过：{label}")
                elif label:
                    result["folders_skipped"] += 1
                    _log(job, f"  快照标签不合法（{label}），无对应本地文件夹，仅删除记录")

                # ---------- ② 文件夹处理成功后删除历史记录 ----------
                removed = project_store.remove_history_entry(project, cloud, time_key, label)
                if removed:
                    result["deleted"] += 1
                    _log(job, f"  已删除备份历史记录：{time_key}")
                else:
                    result["failed"] += 1
                    _log(job, f"  未找到该条历史记录（可能已刷新或被其他操作删除）：{time_key}")
            except Exception as e:  # 单条失败不中断后续条目
                result["failed"] += 1
                msg = getattr(e, "message", str(e))
                _log(job, f"  删除失败：{time_key} — {msg}（该条记录已保留，稍后可重试）")

            with _jobs_lock:
                job["progress"] = min(100, int((idx + 1) / len(items) * 100))

        failed = result["failed"]
        if failed == 0:
            job["status"] = "success"
            _log(job, "全部完成：本地快照文件夹与备份历史记录均已清理")
        elif result["deleted"]:
            job["status"] = "partial"
            _log(job, f"部分完成：成功 {result['deleted']} 条、失败 {failed} 条（失败记录已保留）")
        else:
            job["status"] = "failed"
            job["error"] = f"{failed} 条记录删除失败，请查看日志（记录均已保留）"
            _log(job, job["error"])
        with _jobs_lock:
            job["progress"] = 100
    except Exception as e:
        job["status"] = "failed"
        job["error"] = f"未预期错误：{e}"
        _log(job, job["error"])
    finally:
        with _jobs_lock:
            _active_projects.discard(project)
