"""备份引擎：任务构建、覆盖式备份流程、目录结构递归上传、进度与历史。"""
import json
import shutil
import tempfile
import threading
import time
import traceback
from concurrent.futures import CancelledError, ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Optional

from .. import config
from ..providers.base import CloudProvider, ProviderError
from . import project_store
from .downloader.engine import downloader
from .registry import get_provider


class _Cancelled(Exception):
    """任务被用户取消：循环检查点抛出，由 _worker 转为 cancelled 状态。"""


class BackupEngine:
    """进程内单例：维护任务状态与页签级互斥锁。"""

    def __init__(self):
        self.jobs: dict[str, dict] = {}
        self._seq = 0
        self._seq_lock = threading.Lock()
        # (project, cloud) -> Lock：同一页签同时只允许一个备份动作
        self._tab_locks: dict[tuple, threading.Lock] = {}
        self._tab_locks_guard = threading.Lock()
        # jobs 字典结构变更与遍历保护：前端高频轮询 /api/backup/tasks 时遍历字典，
        # 若恰逢新任务写入会抛 "dictionary changed size during iteration"
        self._jobs_lock = threading.RLock()
        # 项目级共享本地状态锁：同一项目多网盘并发备份时，串行化
        # 本地文件状态扫描 / 一致性时间戳写入 / 快照生成 / 基线重建，避免互相踩踏
        self._proj_locks: dict[str, threading.RLock] = {}
        self._proj_locks_guard = threading.Lock()
        # 任务日志追加/裁剪保护（上传工作线程、API 线程可能同时写同一 job 的 logs）
        self._log_lock = threading.RLock()

    def tab_lock(self, project: str, cloud: str) -> threading.Lock:
        key = (project, cloud)
        with self._tab_locks_guard:
            if key not in self._tab_locks:
                self._tab_locks[key] = threading.Lock()
            return self._tab_locks[key]

    def project_lock(self, project: str) -> threading.RLock:
        """同一项目内共享本地资源（时间戳/基线/快照）的串行化锁。

        只包住本地文件读写段，绝不包住网盘 API 调用——不同网盘页签仍可并行上传。
        """
        with self._proj_locks_guard:
            if project not in self._proj_locks:
                self._proj_locks[project] = threading.RLock()
            return self._proj_locks[project]

    def jobs_snapshot(self) -> list[dict]:
        """任务字典浅拷贝快照：供轮询接口安全遍历，避免与新建任务并发修改字典。"""
        with self._jobs_lock:
            return list(self.jobs.values())

    def new_job(self, project: str, cloud: str, mode: str, source: str) -> str:
        with self._seq_lock:
            self._seq += 1
            jid = f"job_{int(time.time())}_{self._seq}"
        job = {
            "job_id": jid,
            "project": project,
            "cloud": cloud,
            "mode": mode,
            "direction": "upload",  # upload=本地覆盖网盘 / download=网盘覆盖本地
            "source": source,  # manual | scheduled | restore
            "status": "running",  # running / success / partial / failed / skipped（一致跳过）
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
            "cancel": False,  # 用户取消请求：各执行循环在文件粒度检查点发现后中断任务
            "stamp": None,
            "snapshot": None,  # 备份：生成的快照标签 / 快照还原：正在还原的快照标签
        }
        with self._jobs_lock:
            self.jobs[jid] = job
        return jid

    def cancel_job(self, job_id: str) -> bool:
        """请求取消运行中的任务。

        v1.54.0：只置 cancel 标志、不改 status（worker 仍需收尾并释放页签锁），
        但 /backup/tasks 不再把「已请求取消」的任务下发给前端，进度条会立即消失；
        刷新页面也不会重新出现。重复点取消做幂等处理，避免残留按钮报 404。
        """
        with self._jobs_lock:
            job = self.jobs.get(job_id)
        if not job or job["status"] != "running":
            return False
        if job.get("cancel"):
            # 已请求取消但 worker 尚在收尾：幂等成功，不重复写日志
            return True
        job["cancel"] = True
        job["cancel_at"] = time.time()
        self.log(job, "收到取消请求，将在当前文件完成后中断任务…")
        return True

    def _check_cancel(self, job: dict):
        """取消检查点：在循环中调用，用户已请求取消时中断本次任务。"""
        if job.get("cancel"):
            raise _Cancelled()

    def log(self, job: dict, msg: str):
        with self._log_lock:
            job["logs"].append(f"[{time.strftime('%H:%M:%S')}] {msg}")
            del job["logs"][:-200]

    def active_for(self, project: str) -> bool:
        """该项目是否存在运行中的任务（备份/恢复）。"""
        return any(j["project"] == project and j["status"] == "running" for j in self.jobs_snapshot())

    def snapshot_running_for(self, project: str) -> bool:
        """该项目是否有运行中的快照还原任务（还原期间禁止备份/下载恢复，避免互相踩踏）。"""
        return any(
            j["project"] == project and j["status"] == "running" and j.get("direction") == "snapshot"
            for j in self.jobs_snapshot()
        )

    def refresh_baseline_async(self, project: str):
        """备份/恢复完成后在后台线程重建文件状态基线（失败静默）。"""
        def _do():
            try:
                with self.project_lock(project):
                    project_store.update_baseline(project)
            except Exception:
                pass
        threading.Thread(target=_do, daemon=True).start()

    # ---------- 入口 ----------
    def start_backup(self, project: str, cloud: str, source: str = "manual") -> Optional[str]:
        """构建并启动备份线程；页签忙时 manual 返回 None，scheduled 等待。"""
        if self.snapshot_running_for(project):
            raise ProviderError("备份快照还原进行中，请等待完成后再备份", "API_ERROR")
        if downloader.running_for(project, cloud):
            raise ProviderError("下载任务进行中，请等待完成或停止下载后再备份", "API_ERROR")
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

    def start_restore(self, project: str, cloud: str) -> Optional[str]:
        """网盘覆盖本地（下载恢复）：构建并启动下载任务；页签忙时返回 None。"""
        if self.snapshot_running_for(project):
            raise ProviderError("备份快照还原进行中，请等待完成后再操作", "API_ERROR")
        if downloader.running_for(project, cloud):
            raise ProviderError("下载任务进行中，请等待完成或停止下载后再操作", "API_ERROR")
        data = project_store.load(project)
        cfg = data["clouds"][cloud]
        sync_path = data.get("sync_path")
        if not sync_path:
            raise ProviderError("请先为项目选择同步目录", "API_ERROR")
        if data.get("is_file"):
            raise ProviderError("同步对象为单个文件，暂不支持网盘覆盖本地", "API_ERROR")
        if cfg.get("target_dir") is None:
            raise ProviderError("请先选择网盘备份目标文件夹", "API_ERROR")
        if not Path(sync_path).is_dir():
            raise ProviderError(f"本地同步目录不存在：{sync_path}", "API_ERROR")
        job_id = self.new_job(project, cloud, cfg.get("mode", "overwrite"), "restore")
        job = self.jobs[job_id]
        job["direction"] = "download"
        t = threading.Thread(target=self._worker, args=(job,), daemon=True)
        t.start()
        return job_id

    def start_snapshot_restore(self, project: str, snapshot: str) -> Optional[str]:
        """备份历史快照还原：把某次备份的本地存档覆盖回同步目录；项目忙时返回 None。

        还原是项目级操作（跨两个网盘页签），用 active_for 做全项目忙检查。
        """
        data = project_store.load(project)
        sync_path = data.get("sync_path")
        if not sync_path:
            raise ProviderError("请先为项目选择同步目录", "API_ERROR")
        if not project_store.snapshot_exists(project, snapshot):
            raise ProviderError(f"备份快照不存在或已被删除：{snapshot}", "NOT_FOUND")
        if self.active_for(project):
            return None
        if downloader.any_running_for_project(project):
            raise ProviderError("下载任务进行中，请等待完成或停止下载后再还原", "API_ERROR")
        job_id = self.new_job(project, "snapshot", "snapshot", "snapshot_restore")
        job = self.jobs[job_id]
        job["direction"] = "snapshot"
        job["snapshot"] = snapshot
        t = threading.Thread(target=self._worker, args=(job,), daemon=True)
        t.start()
        return job_id

    def precheck_snapshot_restore(self, project: str, snapshot: str) -> Optional[str]:
        """快照还原预检（还原任务创建前）：先刷新本地文件状态，再比对本地与该次备份的一致性时间戳。

        完全一致 → 返回提示文案（无需还原）；不一致或无法确认 → 返回 None，照常还原。
        """
        try:
            project_store.scan_file_states(project)  # 第一步：刷新本地文件状态（失败不阻断）
        except Exception:
            pass
        data = project_store.load(project)
        sync_path = data.get("sync_path")
        if not sync_path or data.get("is_file") or not Path(sync_path).is_dir():
            return None
        local_stamp = project_store.local_stamp(sync_path)
        snap_stamp = project_store.snapshot_restore_stamp(project, snapshot)
        if local_stamp and snap_stamp and local_stamp == snap_stamp:
            return "备份历史与本地完全一致，无需还原"
        return None

    def _worker(self, job: dict):
        lock = self.tab_lock(job["project"], job["cloud"])
        if not lock.acquire(blocking=False):
            job["status"] = "failed"
            job["message"] = "该页签已有备份任务进行中"
            return
        try:
            if job.get("direction") == "download":
                self._run_download(job)
            elif job.get("direction") == "snapshot":
                self._run_snapshot_restore(job)
            else:
                self._run(job)
        except ProviderError as e:
            job["status"] = "failed"
            job["message"] = e.message
            self.log(job, f"失败：{e.message}")
        except (_Cancelled, CancelledError):
            # CancelledError 双保险：被 cancel() 的排队 Future 若从工作线程冒出，
            # 也一律按「用户取消」处理，绝不再落到下面的「未预期错误」。
            job["status"] = "cancelled"
            job["message"] = "任务已取消（已完成的部分保留，重新执行会自动补齐）"
            self.log(job, "任务已由用户取消")
        except Exception as e:
            job["status"] = "failed"
            job["message"] = f"未预期错误：{e}"
            self.log(job, traceback.format_exc()[-500:])
        finally:
            job["finished_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
            job["duration_s"] = round(
                max(0.0, time.time() - _parse_time(job["started_at"])), 1
            )
            job["_done_ts"] = time.time()  # 结束时刻（/backup/tasks 近期结束任务提示用）
            if job["status"] not in ("failed", "cancelled"):
                job["progress"] = 100
            self._write_history(job)
            lock.release()

    def _run(self, job: dict):
        project = job["project"]
        cloud = job["cloud"]
        data = project_store.load(project)
        sync_path = Path(data["sync_path"])
        cfg = data["clouds"][cloud]
        provider = get_provider(cloud, cfg.get("credential_alias"))
        self.log(job, f"开始备份（覆盖上传）→ {provider.cloud_name}")
        # v1.42.1：取消检查点前移——任务刚启动就收到取消时立即中断，不做任何后续操作
        self._check_cancel(job)

        target_handle = cfg["target_dir"]

        # ---------- 第一步：刷新本地文件状态（统一备份逻辑，手动/定时一致） ----------
        # 先扫描同步目录并与基线比对：有变化 → 重写本地一致性时间戳并更新基线，
        # 保证第二步预检读到的时间戳一定反映本地最新状态；扫描失败不阻断备份。
        self._refresh_local_states(job)

        # ---------- 第二步：一致性预检：本地与云端完全一致 → 跳过本次备份（不删云端、不上传） ----------
        if self._precheck_consistent(job, data, cfg, provider, target_handle):
            job["status"] = "skipped"
            job["message"] = "网盘和本地文件完全一致，无需备份"
            self.log(job, f"一致性预检通过，{job['message']}")
            return

        # 一致性预检（多为网络请求）之后再次响应取消
        self._check_cancel(job)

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
        # v1.42.1：两个网盘并发备份同一项目时，写入与第一步扫描 / 快照生成共用项目级锁，
        # 避免互相删除对方刚写入的 TST；云端上传改用任务私有临时副本（见下方）。
        stamp_name = None
        stamp_local = None
        stamp_payload = None
        if not sync_path.is_file():
            with self.project_lock(project):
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
                    stamp_payload = json.dumps(
                        {
                            "project": project,
                            "cloud": cloud,
                            "time": job["started_at"],
                            "sync_path": str(sync_path),
                        },
                        ensure_ascii=False,
                    )
                    stamp_local.write_text(stamp_payload, encoding="utf-8")
                    self.log(job, f"本地一致性时间戳已写入：{stamp_name}")
                except OSError as e:
                    self.log(job, f"警告：本地时间戳写入失败（一致性凭证不可用）：{e}")
                    stamp_name = None

        # ---------- v1.39.0 跳过已有同名文件（默认关闭；定时 / 立即备份统一在引擎层读取） ----------
        # 语义对齐 rsync --ignore-existing：只要「文件实际要上传到的那个网盘目录」下
        # 已有同名文件就跳过，不比较内容 / 大小 / 时间；目录本身不参与判定，仍照常下钻。
        # 关键：开启时必须保留云端原有内容（不能执行下面的覆盖式清空），
        # 否则云端根本不存在同名文件，跳过逻辑永远不生效。
        skip_existing = bool(cfg.get("skip_existing", False))
        cloud_index: dict[tuple, set] = {}
        if skip_existing:
            try:
                cloud_index = self._cloud_file_index(provider, target_handle, job)
                self.log(job, "已开启「跳过已有同名文件」：保留网盘目标目录原有内容，仅上传云端缺少的文件")
            except Exception as e:
                # 容错：拿不到完整云端清单时绝不「误跳过」（宁可重复上传，绝不漏备），
                # 直接回退到原有覆盖式逻辑，保证结果与关闭开关时完全一致。
                skip_existing = False
                cloud_index = {}
                self.log(job, f"警告：云端已有文件清单读取失败（{e}），本次按原覆盖逻辑备份，跳过同名不生效")
        job["skip_existing"] = skip_existing

        # ---------- v1.41.0 备份模式：mirror=强制一致（默认）/ fill=填补，三网盘与定时/立即备份统一 ----------
        # 强制一致：每次备份让网盘备份目标目录与本地同步目录保持一致——
        #   · 跳过同名关：清空目标目录全部内容后全量上传（与 v1.40 及之前的覆盖式行为一致）
        #   · 跳过同名开：云端与本地「同名」的顶层条目保留不动（不删、不重传），仅删除
        #     云端多余项（本地已不存在的顶层文件/文件夹），再补传本地新增文件
        # 填补：绝不删除网盘目录任何已有内容，仅追加 / 覆盖上传本地文件——
        #   · 跳过同名关：全量上传，同名文件以本地新版本覆盖，本地已删除的文件在云端保留
        #   · 跳过同名开：云端已有同名文件原样保留，仅追加本地新增文件
        mode = str(cfg.get("backup_mode", "mirror") or "mirror").strip().lower()
        if mode not in ("mirror", "fill"):
            mode = "mirror"
        job["backup_mode"] = mode
        root_name = sync_path.name

        # v1.42.1：破坏性操作前必须响应取消——已取消时绝不能再清空网盘目标目录，
        # 否则「云端被清空 + 本地时间戳已更新」会让一致性状态错乱，且用户取消后数据被删。
        self._check_cancel(job)

        if mode == "mirror" and not skip_existing:
            # 强制一致 + 覆盖重下：清空目标目录内全部子项（含一致性时间戳目录，
            # 稍后由 _ensure_stamp_dir 重建），保证云端与本地逐项一致。
            # 删除范围由各 Provider 的 delete_same_names 限制在目标目录内，绝不越界。
            existing = provider.list_dir(target_handle) or []
            existing_names = [str(n["name"]) for n in existing if n.get("name")]
            deleted = provider.delete_same_names(target_handle, existing_names)
            if deleted:
                self.log(job, f"已清空网盘备份目标目录内 {len(deleted)} 项（强制一致模式，仅限该目录内）")
            else:
                self.log(job, "网盘备份目标目录为空，无需清理")
        elif mode == "mirror" and skip_existing:
            # 强制一致 + 跳过同名：云端顶层与本地同名的条目保留（不删不重传），
            # 仅删除云端「多余」的顶层条目（本地同步目录顶层不存在的名字）。
            local_top = {sync_path.name} if sync_path.is_file() else {p.name for p in sync_path.iterdir()}
            existing = provider.list_dir(target_handle) or []
            all_names = [str(n["name"]) for n in existing if n.get("name")]
            kept = sum(1 for n in all_names if n in local_top)
            stale_names = [n for n in all_names if n not in local_top]
            deleted = provider.delete_same_names(target_handle, stale_names) if stale_names else []
            if deleted:
                self.log(job, f"强制一致（跳过同名）：已删除云端多余 {len(deleted)} 项，同名保留 {kept} 项（仅限目标目录内）")
            else:
                self.log(job, f"强制一致（跳过同名）：云端无多余项，同名保留 {kept} 项")
        else:
            # 填补模式：保留网盘目录全部已有内容，仅追加 / 覆盖上传本地文件
            self.log(job, "填补模式：保留网盘备份目标目录全部已有内容，仅追加 / 覆盖上传本地文件")

        # 统计文件量（v1.39.0：先收集全部本地文件，再按云端同名清单过滤出待上传集合）
        all_files = []
        if sync_path.is_file():
            all_files = [(sync_path, ())]
        else:
            for p in sync_path.rglob("*"):
                if p.is_file():
                    rel = p.relative_to(sync_path)
                    # 排除一致性时间戳隐藏文件夹（单独上传，不参与普通清单）
                    if rel.parts and rel.parts[0] == project_store.STAMP_DIR_NAME:
                        continue
                    all_files.append((p, tuple(rel.parts[:-1])))

        skipped_files = 0
        files = all_files
        if skip_existing:
            files = []
            for fpath, rel_dirs in all_files:
                if fpath.name in cloud_index.get(rel_dirs, ()):
                    skipped_files += 1
                else:
                    files.append((fpath, rel_dirs))
            self.log(job, f"跳过同名：云端已存在 {skipped_files} 个同名文件，本次需上传 {len(files)} 个")
        job["skipped_files"] = skipped_files
        job["total_files"] = len(files)
        job["total_bytes"] = 0
        for fpath, _rel in files:
            job["total_bytes"] += fpath.stat().st_size
        self.log(job, f"共 {job['total_files']} 个文件，{job['total_bytes']} 字节")
        # v1.42.1：提交任何上传任务之前响应取消，避免取消后仍排队上传一堆文件
        self._check_cancel(job)

        # 目录树上传（v1.20.0：文件级并发，仅对声明并发能力的网盘启用）
        done = 0
        failed = 0
        if not files:
            # 全部文件在云端已有同名：不上传任何内容（仍照常写时间戳 / 快照 / 基线）
            self.log(job, "云端已存在全部同名文件，本次无需上传")
        elif sync_path.is_file():
            self._check_cancel(job)
            provider.upload_file(sync_path, target_handle, root_name, self._bytes_progress(job))
            job["done_files"] = 1
        else:
            # 网盘备份目标目录 == 本地同步目录的内容根：不再 mkdir(sync_path.name)
            # 外壳文件夹，本地目录下所有子文件/子文件夹/子孙内容直接落在目标目录下。
            root_fid = target_handle
            dir_cache = {"": root_fid}
            # ① 先单线程建好整棵目录树：mkdir 串行互不竞争，并发上传时只读缓存
            for _fpath, rel_dirs in files:
                cur = ""
                parent_fid = root_fid
                for part in rel_dirs:
                    cur = f"{cur}/{part}" if cur else part
                    if cur not in dir_cache:
                        dir_cache[cur] = provider.mkdir(parent_fid, part)
                    parent_fid = dir_cache[cur]
            # ② 并发上传：进度按「累计已完成字节 / 总字节」聚合，全部写操作加锁
            workers = max(1, int(getattr(provider, "parallel_upload_files", 1)))
            state_lock = threading.Lock()
            file_progress = [0] * len(files)
            total_done = [0]
            cancelled = [False]

            def make_progress(idx: int, fsize: int):
                def cb(cur_bytes: int, _total_bytes: int):
                    with state_lock:
                        target = min(cur_bytes, fsize) if fsize else cur_bytes
                        if target > file_progress[idx]:
                            total_done[0] += target - file_progress[idx]
                            file_progress[idx] = target
                        job["done_bytes"] = total_done[0]
                        if job["total_bytes"]:
                            job["progress"] = min(99, int(total_done[0] / job["total_bytes"] * 100))
                return cb

            # 单文件级重试：网络抖动 / 分片超时只影响该文件，不再让整次备份中止。
            # 百度 Provider 内部已做分片级重试；这里再包一层文件级重试兜底。
            file_retries = 3

            def upload_one(item):
                idx, (fpath, rel_dirs) = item
                if job.get("cancel"):
                    return ("skipped", fpath, None)
                if workers == 1:
                    job["current_file"] = str(fpath.relative_to(sync_path))
                remote_dir = dir_cache["/".join(rel_dirs)]
                last_err = None
                for attempt in range(file_retries):
                    if job.get("cancel"):
                        return ("skipped", fpath, None)
                    try:
                        provider.upload_file(
                            fpath, remote_dir, fpath.name,
                            make_progress(idx, fpath.stat().st_size),
                        )
                        return ("ok", fpath, None)
                    except (PermissionError, OSError) as e:
                        last_err = e
                        break  # 文件被占用 / 不可读：重试无意义
                    except ProviderError as e:
                        last_err = e
                        if e.code in ("NEED_CREDENTIAL", "CREDENTIAL_EXPIRED") or attempt == file_retries - 1:
                            break
                        with state_lock:
                            self.log(
                                job,
                                f"上传重试 {attempt + 1}/{file_retries - 1}：{fpath.name} — {e.message}",
                            )
                        time.sleep(1.5 * (attempt + 1))
                return ("failed", fpath, last_err)

            items = list(enumerate(files))
            if workers > 1:
                job["current_file"] = f"并发上传 {len(files)} 个文件…"
            with ThreadPoolExecutor(max_workers=min(workers, max(1, len(items)))) as pool:
                futures = [pool.submit(upload_one, it) for it in items]
                for fut in as_completed(futures):
                    # v1.42.1：as_completed 会把「已被 cancel() 的 Future」也当作完成项
                    # yield 出来，对其 result() 必然抛 concurrent.futures.CancelledError
                    # （异常无消息文本 → 旧版被兜底捕获成「未预期错误：」）。
                    # 先判 cancelled 状态再取结果，并保留 try/except 双保险。
                    if fut.cancelled():
                        continue
                    try:
                        status, fpath, err = fut.result()
                    except CancelledError:
                        continue
                    with state_lock:
                        if status == "ok":
                            done += 1
                        elif status == "failed":
                            failed += 1
                            self.log(job, f"上传失败（已重试 {file_retries} 次）：{fpath} — {err}")
                        job["done_files"] = done + failed
                    if job.get("cancel") and not cancelled[0]:
                        cancelled[0] = True
                        for f in futures:
                            if not f.done():
                                f.cancel()  # 仅丢弃尚未开始的任务，已开始的跑完即中断
                if cancelled[0]:
                    raise _Cancelled()
        job["done_files"] = job["total_files"] if sync_path.is_file() else done + failed
        # ---------- 云端时间戳：目标目录下确保 .GameSaveCloudDisk 并上传当前 TST ----------
        stamp_note = ""
        if stamp_local and stamp_name and stamp_payload:
            tmp_stamp_dir = None
            try:
                stamp_fid = self._ensure_stamp_dir(provider, target_handle)
                # v1.39.0：跳过同名模式不清空目标目录，需单独清掉隐藏时间戳目录里的
                # 旧 TST 避免无限累积；仅删 TST_ 前缀项，绝不触碰用户文件。
                if skip_existing:
                    try:
                        old_tst = [
                            str(n["name"]) for n in (provider.list_dir(stamp_fid) or [])
                            if str(n.get("name") or "").startswith(project_store.STAMP_FILE_PREFIX)
                            and n.get("name") != stamp_name
                        ]
                        if old_tst:
                            provider.delete_same_names(stamp_fid, old_tst)
                    except ProviderError:
                        pass  # 清理失败不影响一致性判定（预检取字典序最大的 TST）
                # v1.42.1：上传任务私有临时副本。同一项目两个网盘并发备份时，
                # 共享同步目录下的 TST_ 文件会被另一任务刷新/删除，直接读 stamp_local
                # 会抛 FileNotFoundError（旧版同样表现为「未预期错误」）。
                tmp_stamp_dir = Path(tempfile.mkdtemp(prefix="gscd_stamp_"))
                stamp_upload = tmp_stamp_dir / stamp_name
                stamp_upload.write_text(stamp_payload, encoding="utf-8")
                provider.upload_file(stamp_upload, stamp_fid, stamp_name)
                self.log(job, f"云端一致性时间戳已写入：{stamp_name}")
                job["stamp"] = stamp_name
            except ProviderError as e:
                stamp_note = "（时间戳上传失败，一致性凭证缺失）"
                self.log(job, f"警告：云端时间戳上传失败：{e.message}")
            finally:
                if tmp_stamp_dir is not None:
                    shutil.rmtree(tmp_stamp_dir, ignore_errors=True)
        # ---------- 备份历史快照：把同步目录实际文件按本次时间戳存档到项目目录 ----------
        # v1.42.1：两个网盘同秒备份会生成同一快照标签，用项目级锁串行化生成，
        # 避免 make_snapshot 的 rmtree 与另一任务的复制过程互相踩踏。
        with self.project_lock(project):
            try:
                label = project_store.snap_label(job["started_at"])
                job["current_file"] = "正在生成备份历史快照…"
                info = project_store.make_snapshot(project, label, str(sync_path))
                job["snapshot"] = label
                self.log(job, f"备份快照已存档到 备份历史/{label}（{info['files']} 个文件）")
                if info.get("skipped"):
                    self.log(job, f"警告：{info['skipped']} 个文件被占用/不可读，未纳入快照")
            except Exception as e:
                job["snapshot"] = None
                self.log(job, f"警告：备份快照生成失败（不影响本次备份）：{e}")

        skip_note = f"，跳过 {skipped_files} 个同名文件" if skipped_files else ""
        if not files and skipped_files:
            job["status"] = "success"
            job["message"] = f"网盘已存在全部 {skipped_files} 个同名文件，本次无需上传{stamp_note}"
        elif failed and done + failed >= job["total_files"]:
            job["status"] = "partial"
            job["message"] = f"完成，{failed} 个文件被跳过（占用/不可读）{skip_note}{stamp_note}"
        else:
            job["status"] = "success"
            job["message"] = f"备份完成：{job['done_files']} 个文件{skip_note}{stamp_note}"
        self.log(job, job["message"])
        # 云端已与本地一致：后台重建文件状态基线（下次扫描从此刻算变化）
        self.refresh_baseline_async(project)

    def _refresh_local_states(self, job: dict) -> None:
        """备份第一步：刷新本地文件状态（手动/定时统一，替代独立自动刷新线程）。

        扫描同步目录并与基线比对：有变化 → 重写本地一致性时间戳（TST_*）并更新基线；
        无变化 → 时间戳与基线保持不变。失败仅记日志，不阻断备份（预检按现有时间戳校验）。
        """
        try:
            # v1.42.1：与同项目另一网盘的扫描/基线刷新串行，避免并发写同一状态文件与 TST
            with self.project_lock(job["project"]):
                scan = project_store.scan_file_states(job["project"])
            if scan.get("baseline"):
                self.log(job, "第一步·本地文件状态：首次扫描，基线已建立")
            elif scan.get("changed") or scan.get("removed"):
                self.log(
                    job,
                    f"第一步·本地文件状态：检出变化 {len(scan.get('changed') or [])} 项、"
                    f"删除 {len(scan.get('removed') or [])} 项，一致性时间戳已刷新",
                )
            else:
                self.log(job, "第一步·本地文件状态：无变化")
        except project_store.ProjectError as e:
            self.log(job, f"第一步·本地文件状态：跳过（{e.message}）")
        except Exception as e:
            self.log(job, f"第一步·本地文件状态：扫描失败（{e}），按现有时间戳继续校验一致性")

    def _precheck_consistent(
        self, job: dict, data: dict, cfg: dict, provider: CloudProvider, target_handle: str
    ) -> bool:
        """备份预检（第二步）：判断本地与云端是否完全一致，一致则跳过备份。

        调用前 _refresh_local_states 已完成本地变化检出并刷新时间戳。同时满足以下条件才判定"完全一致"：
        ① 目录项目（单文件项目无一致性凭证，照常备份）；
        ② 本地存在一致性时间戳（首次备份/旧版本备份过 → 照常备份）；
        ③ 云端时间戳与本地一致（云端没有上次备份内容 → 照常备份）；
        ④ 本地文件与基线逐项一致（兜底：第一步扫描失败时仍能拦住漏备）。

        任一环节无法确认（预检接口失败、无基线等）都按"不一致"处理，照常备份。
        """
        sync_path = Path(data["sync_path"])
        if data.get("is_file") or not sync_path.is_dir():
            return False
        local_stamp = project_store.local_stamp(str(sync_path))
        if not local_stamp:
            return False
        # 云端时间戳（备份目标目录下的 .GameSaveCloudDisk/TST_* 字典序最大者）
        try:
            stamp_handle = None
            for n in provider.list_dir(target_handle):
                if n["name"] == project_store.STAMP_DIR_NAME and n["is_dir"]:
                    stamp_handle = n["id"]
                    break
            if stamp_handle is None:
                return False
            names = [
                n["name"]
                for n in provider.list_dir(stamp_handle)
                if n["name"].startswith(project_store.STAMP_FILE_PREFIX)
            ]
            cloud_stamp = max(names) if names else None
        except ProviderError as e:
            self.log(job, f"预检：云端时间戳读取失败（{e.message}），按不一致处理，照常备份")
            return False
        if not cloud_stamp or cloud_stamp != local_stamp:
            return False
        # 本地文件与上次备份基线逐项比对（size + mtime）
        baseline = project_store.load_baseline(job["project"], str(sync_path))
        if not baseline:
            self.log(job, "预检：无文件状态基线，无法确认本地未变化，照常备份")
            return False
        cur = project_store.current_file_states(str(sync_path))
        if cur.keys() != baseline.keys():
            return False
        for k, v in cur.items():
            o = baseline[k]
            if v["size"] != (o or {}).get("size") or v["mtime"] != (o or {}).get("mtime"):
                return False
        # v1.41.0 强制一致模式：即使时间戳与基线一致，还需确认云端目标目录顶层
        # 没有「本地不存在」的多余项（例如用户在网盘侧手动放置的文件会破坏镜像）。
        # 发现多余项 → 视为不一致，照常备份（由模式分支负责清理）。
        # 强制一致+覆盖重下还要求云端顶层不缺项；跳过同名模式下缺项会由上传补齐，无需拦截。
        mode = str(cfg.get("backup_mode", "mirror") or "mirror").strip().lower()
        if mode == "mirror":
            skip_existing = bool(cfg.get("skip_existing"))
            local_top = ({sync_path.name} if data.get("is_file")
                         else {p.name for p in sync_path.iterdir()})
            cloud_names = {str(n["name"]) for n in provider.list_dir(target_handle) if n.get("name")}
            extra = cloud_names - local_top
            if extra:
                self.log(job, f"预检：云端存在 {len(extra)} 个本地没有的多余项（如 {sorted(extra)[0]}），执行强制一致清理")
                return False
            if not skip_existing:
                missing = local_top - cloud_names
                if missing:
                    self.log(job, f"预检：云端缺少 {len(missing)} 个本地顶层项（如 {sorted(missing)[0]}），照常备份")
                    return False
        return True

    def _run_download(self, job: dict):
        """网盘覆盖本地（下载恢复）：云端递归列目录 → 逐文件下载覆盖 → 清理本地多余 → 时间戳对齐。"""
        project = job["project"]
        cloud = job["cloud"]
        data = project_store.load(project)
        sync_path = Path(data["sync_path"])
        cfg = data["clouds"][cloud]
        provider = get_provider(cloud, cfg.get("credential_alias"))
        self.log(job, f"开始网盘覆盖本地 ← {provider.cloud_name}")
        # v1.42.1：取消检查点前移，任务刚启动就取消时不再列目录 / 下载 / 删本地文件
        self._check_cancel(job)
        if not sync_path.is_dir():
            raise ProviderError(f"本地同步目录不存在：{sync_path}", "API_ERROR")

        target_handle = cfg["target_dir"]
        # 剥壳判定（仅兼容旧版备份）：旧版以同步目录名整体上传
        # （target/MySaveDir/...），目标目录下只有该外壳与时间戳目录；此时下载
        # 外壳内部内容映射到 sync_path。新版备份内容直接位于目标目录下，故只有
        # 「除时间戳目录外，目标目录内恰好仅剩同名目录」时才剥壳，避免把新版
        # 里一个正常的同名子文件夹误判为旧版外壳。
        root_handle = target_handle
        peel = ""
        top_nodes = provider.list_dir(target_handle)
        shell = next(
            (n for n in top_nodes if n["name"] == sync_path.name and n["is_dir"]), None
        )
        others = [
            n for n in top_nodes
            if n["name"] != project_store.STAMP_DIR_NAME
            and (not shell or n["id"] != shell["id"])
        ]
        if shell and not others:
            root_handle = shell["id"]
            peel = sync_path.name
            self.log(job, f"检测到旧版云端同步目录 {sync_path.name}/，恢复其内部内容到本地同步目录")

        # 递归收集云端文件/目录清单（跳过时间戳文件夹，stamp 单独对齐）
        remote_files: list[dict] = []
        remote_dirs: list[str] = []
        stack: list[tuple[str, str]] = [("", root_handle)]
        while stack:
            self._check_cancel(job)  # v1.42.1：深层目录递归列目录期间也能及时响应取消
            rel, handle = stack.pop()
            for n in provider.list_dir(handle):
                if n["name"] == project_store.STAMP_DIR_NAME:
                    continue
                child_rel = f"{rel}/{n['name']}" if rel else n["name"]
                if n["is_dir"]:
                    remote_dirs.append(child_rel)
                    stack.append((child_rel, n["id"]))
                else:
                    remote_files.append(
                        {"rel": child_rel, "id": n["id"], "size": int(n.get("size") or 0)}
                    )
        if not remote_files:
            raise ProviderError("网盘备份目标目录内没有任何文件，无法恢复", "API_ERROR")

        job["total_files"] = len(remote_files)
        job["total_bytes"] = sum(f["size"] for f in remote_files)
        self.log(job, f"云端共 {job['total_files']} 个文件，{job['total_bytes']} 字节")

        # 先按云端目录结构建好本地目录
        for rel in remote_dirs:
            (sync_path / rel).mkdir(parents=True, exist_ok=True)

        # 逐文件下载覆盖（v1.20.0：文件级并发 + 累计字节进度，全部写操作加锁）
        done = 0
        failed = 0
        workers = max(1, int(getattr(provider, "parallel_download_files", 1)))
        state_lock = threading.Lock()
        file_progress = [0] * len(remote_files)
        total_done = [0]
        cancelled = [False]

        def make_dl_progress(idx: int, fsize: int):
            def cb(cur_bytes: int, _total_bytes: int):
                with state_lock:
                    target = min(cur_bytes, fsize) if fsize else cur_bytes
                    if target > file_progress[idx]:
                        total_done[0] += target - file_progress[idx]
                        file_progress[idx] = target
                    job["done_bytes"] = total_done[0]
                    if job["total_bytes"]:
                        job["progress"] = min(99, int(total_done[0] / job["total_bytes"] * 100))
            return cb

        def download_one(item):
            idx, f = item
            if job.get("cancel"):
                return ("skipped", f, None)
            with state_lock:
                self.log(job, f"下载 {f['rel']}")
                if workers == 1:
                    job["current_file"] = f["rel"]
            try:
                provider.download_file(f["id"], sync_path / f["rel"], make_dl_progress(idx, f["size"]))
                return ("ok", f, None)
            except ProviderError as e:
                return ("failed", f, e)

        self._check_cancel(job)  # v1.42.1：提交下载任务之前响应取消
        items = list(enumerate(remote_files))
        if workers > 1:
            job["current_file"] = f"并发下载 {len(remote_files)} 个文件…"
        with ThreadPoolExecutor(max_workers=min(workers, max(1, len(items)))) as pool:
            futures = [pool.submit(download_one, it) for it in items]
            for fut in as_completed(futures):
                # v1.42.1：与上传同理——被 cancel() 的排队 Future 会被 as_completed
                # yield，result() 抛 CancelledError；跳过即可，末尾统一转 _Cancelled。
                if fut.cancelled():
                    continue
                try:
                    status, f, err = fut.result()
                except CancelledError:
                    continue
                with state_lock:
                    if status == "ok":
                        done += 1
                    elif status == "failed":
                        failed += 1
                        self.log(job, f"下载失败 {f['rel']}：{err.message}")
                    job["done_files"] = done + failed
                if job.get("cancel") and not cancelled[0]:
                    cancelled[0] = True
                    for fut2 in futures:
                        if not fut2.done():
                            fut2.cancel()  # 仅丢弃尚未开始的任务，已开始的跑完即中断
            if cancelled[0]:
                raise _Cancelled()
        job["done_files"] = done + failed

        # v1.42.1：破坏性操作前响应取消，取消后不再删除本地多余文件
        self._check_cancel(job)

        # 清理本地多余文件（云端没有、本地有的 → 删除，确保与云端一致；排除时间戳文件夹）
        cloud_rels = {f["rel"] for f in remote_files}
        removed = 0
        for p in sorted(sync_path.rglob("*"), reverse=True):
            if project_store.STAMP_DIR_NAME in p.relative_to(sync_path).parts[:1]:
                continue
            if p.is_file():
                rel = p.relative_to(sync_path).as_posix()
                if rel not in cloud_rels:
                    try:
                        p.unlink()
                        removed += 1
                        self.log(job, f"删除本地多余 {rel}")
                    except OSError:
                        pass

        # 时间戳对齐：取云端最新 TST 写回本地（文件名即凭证）
        cloud_stamp = None
        try:
            stamp_handle = None
            for n in provider.list_dir(target_handle):
                if n["name"] == project_store.STAMP_DIR_NAME and n["is_dir"]:
                    stamp_handle = n["id"]
                    break
            if stamp_handle:
                names = [
                    n["name"]
                    for n in provider.list_dir(stamp_handle)
                    if n["name"].startswith(project_store.STAMP_FILE_PREFIX)
                ]
                cloud_stamp = max(names) if names else None
            if cloud_stamp:
                stamp_dir = sync_path / project_store.STAMP_DIR_NAME
                stamp_dir.mkdir(exist_ok=True)
                for old in stamp_dir.iterdir():
                    if old.is_file() and old.name.startswith(project_store.STAMP_FILE_PREFIX):
                        try:
                            old.unlink()
                        except OSError:
                            pass
                (stamp_dir / cloud_stamp).write_text(
                    json.dumps({"project": project, "cloud": cloud, "restored_from_cloud": True}, ensure_ascii=False),
                    encoding="utf-8",
                )
        except Exception:
            cloud_stamp = None
        job["stamp"] = cloud_stamp

        # ---------- 备份历史快照：记录恢复完成后的本地状态（可再次还原到该时刻） ----------
        # v1.42.1：与备份任务共用项目级锁，避免并发任务同标签快照互相 rmtree
        with self.project_lock(project):
            try:
                label = project_store.snap_label(job["started_at"])
                job["current_file"] = "正在生成备份历史快照…"
                info = project_store.make_snapshot(project, label, str(sync_path))
                job["snapshot"] = label
                self.log(job, f"备份快照已存档到 备份历史/{label}（{info['files']} 个文件）")
                if info.get("skipped"):
                    self.log(job, f"警告：{info['skipped']} 个文件被占用/不可读，未纳入快照")
            except Exception as e:
                job["snapshot"] = None
                self.log(job, f"警告：备份快照生成失败（不影响本次恢复）：{e}")

        if failed and done + failed > 0 and failed >= (job["total_files"] or 1):
            job["status"] = "partial" if done else "failed"
            job["message"] = f"恢复{'部分完成' if done else '失败'}：{done} 成功 / {failed} 失败"
        else:
            job["status"] = "success" if failed == 0 else "partial"
            extra = f"，清理本地多余 {removed} 个" if removed else ""
            job["message"] = f"恢复完成：{done} 个文件{extra}，已与网盘保持一致"
        self.log(job, job["message"])
        # 恢复完成：本地已与云端一致，重建基线
        self.refresh_baseline_async(project)

    def _run_snapshot_restore(self, job: dict):
        """备份历史快照还原：快照文件覆盖同步目录 → 删除快照没有的本地多余文件 → 时间戳回滚为该次备份的版本。

        还原后本地与云端不一致属预期行为（用户可再点立即备份覆盖云端）。
        """
        project = job["project"]
        label = job["snapshot"]
        data = project_store.load(project)
        sync_path = Path(data["sync_path"])
        self.log(job, f"开始还原备份快照：备份历史/{label}")
        if not sync_path.is_dir():
            raise ProviderError(f"本地同步目录不存在：{sync_path}", "API_ERROR")
        snap_dir = project_store.snapshot_dir(project, label)
        if not snap_dir.is_dir():
            raise ProviderError(f"备份快照不存在或已被删除：{label}", "NOT_FOUND")

        # ---------- 单文件项目：快照内同名文件直接覆盖回去 ----------
        if data.get("is_file"):
            srcs = [p for p in snap_dir.rglob("*") if p.is_file()]
            if not srcs:
                raise ProviderError("备份快照为空，无法还原", "API_ERROR")
            src = srcs[0]
            job["total_files"] = 1
            try:
                job["total_bytes"] = src.stat().st_size
            except OSError:
                job["total_bytes"] = 0
            job["current_file"] = src.name
            shutil.copy2(src, sync_path)
            job["done_files"] = 1
            job["progress"] = 100
            job["status"] = "success"
            job["message"] = f"快照还原完成：{src.name}"
            self.log(job, job["message"])
            self.refresh_baseline_async(project)
            return

        # ---------- 目录项目：收集快照文件清单（排除时间戳文件夹） ----------
        snap_files: list[tuple] = []
        for p in snap_dir.rglob("*"):
            if p.is_file():
                rel_parts = p.relative_to(snap_dir).parts
                if rel_parts[0] == project_store.STAMP_DIR_NAME:
                    continue
                snap_files.append((p, p.relative_to(snap_dir).as_posix()))
        job["total_files"] = len(snap_files)
        job["total_bytes"] = 0
        for src, _rel in snap_files:
            try:
                job["total_bytes"] += src.stat().st_size
            except OSError:
                pass
        self.log(job, f"快照共 {job['total_files']} 个文件，{job['total_bytes']} 字节")

        # 逐文件复制覆盖（进度按文件数推进）
        done = failed = 0
        for src, rel in snap_files:
            self._check_cancel(job)
            job["current_file"] = rel
            self.log(job, f"还原 {rel}")
            dst = sync_path / rel
            try:
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dst)
                done += 1
            except OSError as e:
                failed += 1
                self.log(job, f"还原失败 {rel}：{e}")
            job["done_files"] = done + failed
            job["progress"] = min(99, int((done + failed) / max(1, job["total_files"]) * 100))
        job["done_files"] = done + failed

        # v1.42.1：破坏性操作前响应取消，取消后不再删除本地多余文件
        self._check_cancel(job)

        # 清理本地多余文件（快照没有、本地有的 → 删除，确保回滚到该时刻；排除时间戳文件夹）
        snap_rels = {rel for _src, rel in snap_files}
        removed = 0
        for p in sorted(sync_path.rglob("*"), reverse=True):
            if p.relative_to(sync_path).parts[0] == project_store.STAMP_DIR_NAME:
                continue
            if p.is_file() and p.relative_to(sync_path).as_posix() not in snap_rels:
                try:
                    p.unlink()
                    removed += 1
                    self.log(job, f"删除本地多余 {p.relative_to(sync_path).as_posix()}")
                except OSError:
                    pass

        # 时间戳回滚：把该次备份历史记录的 TST 写回本地（删旧 TST_*，写该次凭证）
        stamp_name = project_store.snapshot_restore_stamp(project, label)
        if stamp_name:
            stamp_dir = sync_path / project_store.STAMP_DIR_NAME
            stamp_dir.mkdir(exist_ok=True)
            for old in stamp_dir.iterdir():
                if old.is_file() and old.name.startswith(project_store.STAMP_FILE_PREFIX):
                    try:
                        old.unlink()
                    except OSError:
                        pass
            (stamp_dir / stamp_name).write_text(
                json.dumps({"project": project, "restored_from_snapshot": label}, ensure_ascii=False),
                encoding="utf-8",
            )
            self.log(job, f"一致性时间戳已回滚：{stamp_name}")
        else:
            # 历史条目缺失（如时间戳凭证原本就缺失）：生成本地新时间戳兜底
            project_store.refresh_tstamp(project, "snapshot_restore_fallback")
            self.log(job, "未找到该次备份的时间戳记录，已生成本地新时间戳")
        job["stamp"] = stamp_name

        if failed and done == 0:
            job["status"] = "failed"
            job["message"] = "快照还原失败：所有文件还原失败（可能被游戏占用）"
        elif failed:
            extra = f"，删除本地多余 {removed} 个" if removed else ""
            job["status"] = "partial"
            job["message"] = f"快照还原完成：{done} 成功 / {failed} 失败{extra}"
        else:
            extra = f"，删除本地多余 {removed} 个" if removed else ""
            job["status"] = "success"
            job["message"] = f"快照还原完成：{done} 个文件{extra}，本地已回滚到该次备份"
        self.log(job, job["message"])
        # 还原完成：重建文件状态基线（下次扫描从此刻算变化）
        self.refresh_baseline_async(project)

    def _ensure_dir(self, provider: CloudProvider, path: str) -> str:
        """按 / 分隔逐级创建目录（百度路径语义）。返回最终 handle。"""
        parts = [p for p in path.split("/") if p]
        root = getattr(provider, "root_handle", None)
        cur = root if root is not None else ("/" if provider.cloud == "baidu" else "0")
        for part in parts:
            cur = provider.mkdir(cur, part)
        return cur

    def _ensure_stamp_dir(self, provider: CloudProvider, target_handle: str) -> str:
        """确保目标目录下存在一致性时间戳隐藏文件夹，返回其 handle。"""
        for n in provider.list_dir(target_handle):
            if n["name"] == project_store.STAMP_DIR_NAME and n["is_dir"]:
                return n["id"]
        return provider.mkdir(target_handle, project_store.STAMP_DIR_NAME)

    def _cloud_file_index(
        self, provider: CloudProvider, target_handle: str, job: dict, max_dirs: int = 300
    ) -> dict[tuple, set]:
        """v1.39.0：递归快照云端备份目标目录树，返回 {相对目录元组: 该目录下已有文件名集合}。

        - 只把 is_dir=False 的条目当作「已有同名文件」：目录名不参与判定，目录本身
          仍会被下钻（与 rsync --ignore-existing 的目录语义一致）。
        - 一致性时间戳隐藏目录 .GameSaveCloudDisk 不下钻（内部凭证不参与普通文件判定）。
        - 任一目录读取失败即抛异常，由调用方降级为「不启用跳过」，绝不在信息不完整时
          误跳过文件（宁可重复上传，绝不漏备）。max_dirs 防止目录过多导致请求风暴。
        """
        out: dict[tuple, set] = {}
        queue: list[tuple[tuple, str]] = [((), target_handle)]
        visited: set[str] = set()
        while queue:
            rel, handle = queue.pop(0)
            if handle in visited:
                continue
            visited.add(handle)
            if len(visited) > max_dirs:
                raise ProviderError(f"云端目录超过 {max_dirs} 个，无法安全建立同名清单", "API_ERROR")
            entries = provider.list_dir(handle) or []
            names = set()
            for n in entries:
                nm = str(n.get("name") or "")
                if not nm:
                    continue
                if n.get("is_dir"):
                    if rel == () and nm == project_store.STAMP_DIR_NAME:
                        continue  # 隐藏时间戳目录：不下钻、不计入
                    if n.get("id"):
                        queue.append((rel + (nm,), str(n["id"])))
                else:
                    names.add(nm)
            out[rel] = names
        return out

    def _bytes_progress(self, job: dict):
        def cb(done: int, total: int):
            job["done_bytes"] = done
            if job["total_bytes"]:
                file_frac = done / max(1, total)
                base = (job["done_files"] / max(1, job["total_files"])) * 100
                job["progress"] = min(99, int(base * 0.9 + file_frac * 10))
        return cb

    def _write_history(self, job: dict):
        if job.get("direction") == "snapshot":
            return  # 快照还原是项目级操作，不写入网盘页签备份历史
        try:
            project_store.append_history(
                job["project"],
                job["cloud"],
                {
                    "time": job["started_at"],
                    "source": {"manual": "手动", "scheduled": "定时", "restore": "恢复"}.get(job["source"], job["source"]),
                    "mode": ("跳过同名" if job.get("skip_existing")
                             else ("下载恢复" if job.get("direction") == "download"
                                   else ("强制一致" if job.get("backup_mode", "mirror") == "mirror" else "填补"))),
                    "result": {
                        "success": "成功",
                        "partial": "部分成功",
                        "failed": "失败",
                        "skipped": "无变化",
                        "running": "运行中",
                        "cancelled": "已取消",
                    }[job["status"]],
                    "message": job["message"],
                    "duration_s": job["duration_s"],
                    "files": job["done_files"],
                    "stamp": job.get("stamp"),
                    "snapshot": job.get("snapshot"),  # 对应本地快照目录 备份历史/<snapshot>/；为 null 时该行无还原按钮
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
