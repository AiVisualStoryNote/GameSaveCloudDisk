"""备份引擎：任务构建、覆盖/追加流程、目录结构递归上传、进度与历史。"""
import json
import threading
import time
import traceback
from pathlib import Path
from typing import Optional

from .. import config
from ..providers.base import CloudProvider, ProviderError
from . import project_store
from .registry import get_provider


class BackupEngine:
    """进程内单例：维护任务状态与页签级互斥锁。"""

    def __init__(self):
        self.jobs: dict[str, dict] = {}
        self._seq = 0
        self._seq_lock = threading.Lock()
        # (project, cloud) -> Lock：同一页签同时只允许一个备份动作
        self._tab_locks: dict[tuple, threading.Lock] = {}
        self._tab_locks_guard = threading.Lock()

    def tab_lock(self, project: str, cloud: str) -> threading.Lock:
        key = (project, cloud)
        with self._tab_locks_guard:
            if key not in self._tab_locks:
                self._tab_locks[key] = threading.Lock()
            return self._tab_locks[key]

    def new_job(self, project: str, cloud: str, mode: str, source: str) -> str:
        with self._seq_lock:
            self._seq += 1
            jid = f"job_{int(time.time())}_{self._seq}"
        self.jobs[jid] = {
            "job_id": jid,
            "project": project,
            "cloud": cloud,
            "mode": mode,
            "source": source,  # manual | scheduled
            "status": "running",  # running / success / partial / failed
            "message": "",
            "started_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "finished_at": None,
            "duration_s": None,
            "total_files": 0,
            "done_files": 0,
            "total_bytes": 0,
            "done_bytes": 0,
            "current_file": "",
            "logs": [],
            "progress": 0,
            "stamp": None,
        }
        return jid

    def log(self, job: dict, msg: str):
        job["logs"].append(f"[{time.strftime('%H:%M:%S')}] {msg}")
        del job["logs"][:-200]

    # ---------- 入口 ----------
    def start_backup(self, project: str, cloud: str, source: str = "manual") -> Optional[str]:
        """构建并启动备份线程；页签忙时 manual 返回 None，scheduled 等待。"""
        cfg = project_store.cloud_cfg(project, cloud)
        sync_path = project_store.load(project).get("sync_path")
        if not sync_path:
            raise ProviderError("请先为项目选择同步目录", "API_ERROR")
        if cfg.get("target_dir") is None:
            raise ProviderError("请先选择网盘备份目标文件夹", "API_ERROR")
        mode = cfg.get("mode", "overwrite")
        job_id = self.new_job(project, cloud, mode, source)
        job = self.jobs[job_id]
        t = threading.Thread(target=self._worker, args=(job,), daemon=True)
        t.start()
        return job_id

    def _worker(self, job: dict):
        lock = self.tab_lock(job["project"], job["cloud"])
        if not lock.acquire(blocking=False):
            job["status"] = "failed"
            job["message"] = "该页签已有备份任务进行中"
            return
        try:
            self._run(job)
        except ProviderError as e:
            job["status"] = "failed"
            job["message"] = e.message
            self.log(job, f"失败：{e.message}")
        except Exception as e:
            job["status"] = "failed"
            job["message"] = f"未预期错误：{e}"
            self.log(job, traceback.format_exc()[-500:])
        finally:
            job["finished_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
            job["duration_s"] = round(
                max(0.0, time.time() - _parse_time(job["started_at"])), 1
            )
            if job["status"] != "failed":
                job["progress"] = 100
            self._write_history(job)
            lock.release()

    def _run(self, job: dict):
        project = job["project"]
        cloud = job["cloud"]
        mode = job["mode"]
        data = project_store.load(project)
        sync_path = Path(data["sync_path"])
        cfg = data["clouds"][cloud]
        provider = get_provider(cloud, cfg.get("credential_alias"))
        self.log(job, f"开始{'覆盖' if mode == 'overwrite' else '追加'}备份 → {provider.cloud_name}")

        target_handle = cfg["target_dir"]
        # 校验备份目标目录存在，不存在自动创建
        try:
            provider.list_dir(target_handle)
        except ProviderError as e:
            if e.code == "NOT_FOUND":
                self.log(job, f"备份目标目录不存在，自动创建：{target_handle}")
                target_handle = self._ensure_dir(provider, target_handle)
            else:
                raise

        stamp = CloudProvider.timestamp()
        if not sync_path.exists():
            raise ProviderError(f"本地同步路径不存在：{sync_path}", "API_ERROR")

        # ---------- 一致性时间戳（目录项目）：本地写入 TST_ 时间戳文件 ----------
        stamp_name = None
        stamp_local = None
        if not sync_path.is_file():
            try:
                stamp_name = f"{project_store.STAMP_FILE_PREFIX}{stamp}"
                stamp_dir = sync_path / project_store.STAMP_DIR_NAME
                stamp_dir.mkdir(exist_ok=True)
                for old in stamp_dir.iterdir():
                    if old.is_file() and old.name.startswith(project_store.STAMP_FILE_PREFIX):
                        try:
                            old.unlink()
                        except OSError:
                            pass
                stamp_local = stamp_dir / stamp_name
                stamp_local.write_text(
                    json.dumps(
                        {
                            "project": project,
                            "cloud": cloud,
                            "mode": mode,
                            "time": job["started_at"],
                            "sync_path": str(sync_path),
                        },
                        ensure_ascii=False,
                    ),
                    encoding="utf-8",
                )
                self.log(job, f"本地一致性时间戳已写入：{stamp_name}")
            except OSError as e:
                self.log(job, f"警告：本地时间戳写入失败（一致性凭证不可用）：{e}")
                stamp_name = None

        if mode == "overwrite":
            # 覆盖：先删除网盘目标目录内同名项（三重约束）；时间戳隐藏文件夹一并重建
            deleted = provider.delete_same_names(
                target_handle, [sync_path.name, project_store.STAMP_DIR_NAME]
            )
            if deleted:
                self.log(job, f"已删除网盘同名项：{', '.join(deleted)}（仅限备份目标目录内）")
            else:
                self.log(job, "备份目标目录内无同名项")
            root_name = sync_path.name
        else:
            # 追加：网盘侧以新名上传，不动已有文件
            if sync_path.is_file():
                root_name = f"{sync_path.stem}_{stamp}{sync_path.suffix}"
            else:
                root_name = f"{sync_path.name}_{stamp}"
            self.log(job, f"追加模式上传名称：{root_name}")

        # 统计文件量
        if sync_path.is_file():
            files = [(sync_path, [])]
            job["total_files"] = 1
            job["total_bytes"] = sync_path.stat().st_size
        else:
            files = []
            for p in sync_path.rglob("*"):
                if p.is_file():
                    rel = p.relative_to(sync_path)
                    # 排除一致性时间戳隐藏文件夹（单独上传，不参与普通清单）
                    if rel.parts and rel.parts[0] == project_store.STAMP_DIR_NAME:
                        continue
                    files.append((p, rel.parts[:-1]))
                    job["total_bytes"] += p.stat().st_size
            job["total_files"] = len(files)
        self.log(job, f"共 {job['total_files']} 个文件，{job['total_bytes']} 字节")

        # 目录树上传
        done = 0
        failed = 0
        if sync_path.is_file():
            provider.upload_file(sync_path, target_handle, root_name, self._bytes_progress(job))
            job["done_files"] = 1
        else:
            root_fid = provider.mkdir(target_handle, root_name)
            dir_cache = {"": root_fid}
            for fpath, rel_dirs in files:
                rel_key = "/".join(rel_dirs)
                if rel_key not in dir_cache:
                    # 逐级创建父目录
                    cur = ""
                    parent_fid = root_fid
                    for part in rel_dirs:
                        cur = f"{cur}/{part}" if cur else part
                        if cur not in dir_cache:
                            dir_cache[cur] = provider.mkdir(parent_fid, part)
                        parent_fid = dir_cache[cur]
                remote_dir = dir_cache[rel_key]
                job["current_file"] = str(fpath.relative_to(sync_path))
                try:
                    provider.upload_file(fpath, remote_dir, fpath.name, self._bytes_progress(job))
                    done += 1
                except (PermissionError, OSError) as e:
                    failed += 1
                    self.log(job, f"跳过（被占用或不可读）：{fpath} — {e}")
                job["done_files"] = done + failed
        job["done_files"] = job["total_files"] if sync_path.is_file() else done + failed
        # ---------- 云端时间戳：目标目录下确保 .GameSaveCloudDisk 并上传当前 TST ----------
        stamp_note = ""
        if stamp_local and stamp_name:
            try:
                stamp_fid = self._ensure_stamp_dir(provider, target_handle)
                provider.upload_file(stamp_local, stamp_fid, stamp_name)
                if mode == "append":
                    old = [
                        n["name"]
                        for n in provider.list_dir(stamp_fid)
                        if n["name"].startswith(project_store.STAMP_FILE_PREFIX)
                        and n["name"] != stamp_name
                    ]
                    if old:
                        provider.delete_same_names(stamp_fid, old)
                        self.log(job, f"已清理云端旧时间戳：{', '.join(old)}")
                self.log(job, f"云端一致性时间戳已写入：{stamp_name}")
                job["stamp"] = stamp_name
            except ProviderError as e:
                stamp_note = "（时间戳上传失败，一致性凭证缺失）"
                self.log(job, f"警告：云端时间戳上传失败：{e.message}")
        if failed and done + failed >= job["total_files"]:
            job["status"] = "partial"
            job["message"] = f"完成，{failed} 个文件被跳过（占用/不可读）{stamp_note}"
        else:
            job["status"] = "success"
            job["message"] = f"备份完成：{job['done_files']} 个文件{stamp_note}"
        self.log(job, job["message"])

    def _ensure_dir(self, provider: CloudProvider, path: str) -> str:
        """按 / 分隔逐级创建目录（百度路径语义）。返回最终 handle。"""
        parts = [p for p in path.split("/") if p]
        cur = "/" if provider.cloud == "baidu" else "0"
        for part in parts:
            cur = provider.mkdir(cur, part)
        return cur

    def _ensure_stamp_dir(self, provider: CloudProvider, target_handle: str) -> str:
        """确保目标目录下存在一致性时间戳隐藏文件夹，返回其 handle。"""
        for n in provider.list_dir(target_handle):
            if n["name"] == project_store.STAMP_DIR_NAME and n["is_dir"]:
                return n["id"]
        return provider.mkdir(target_handle, project_store.STAMP_DIR_NAME)

    def _bytes_progress(self, job: dict):
        def cb(done: int, total: int):
            job["done_bytes"] = done
            if job["total_bytes"]:
                file_frac = done / max(1, total)
                base = (job["done_files"] / max(1, job["total_files"])) * 100
                job["progress"] = min(99, int(base * 0.9 + file_frac * 10))
        return cb

    def _write_history(self, job: dict):
        try:
            project_store.append_history(
                job["project"],
                job["cloud"],
                {
                    "time": job["started_at"],
                    "source": "手动" if job["source"] == "manual" else "定时",
                    "mode": "覆盖" if job["mode"] == "overwrite" else "追加",
                    "result": {"success": "成功", "partial": "部分成功", "failed": "失败", "running": "运行中"}[job["status"]],
                    "message": job["message"],
                    "duration_s": job["duration_s"],
                    "files": job["done_files"],
                    "stamp": job.get("stamp"),
                },
            )
        except Exception:
            pass


def _parse_time(s: str) -> float:
    try:
        return time.mktime(time.strptime(s, "%Y-%m-%d %H:%M:%S"))
    except Exception:
        return time.time()


engine = BackupEngine()
