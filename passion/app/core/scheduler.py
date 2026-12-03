"""调度任务状态机：每个项目-网盘页签一个工作线程，状态持久化、开机自恢复。"""
import threading
import time
from typing import Optional

from .. import config
from . import project_store
from .engine import engine
from .registry import get_provider


class ScheduleError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.message = message
        self.status = status


def parse_interval(interval: str) -> int:
    """HH:MM:SS -> 秒（兼容旧 MM:SS 两段格式），最小 10 秒，最大 24 小时。"""
    try:
        parts = [int(x) for x in (interval or "00:05:00").split(":")]
        if len(parts) == 3:
            hh, mm, ss = parts
        elif len(parts) == 2:
            hh, mm, ss = 0, parts[0], parts[1]
        else:
            raise ValueError
        sec = hh * 3600 + mm * 60 + ss
    except Exception:
        sec = 300
    return max(10, min(sec, 24 * 3600))


class Scheduler:
    def __init__(self):
        self._threads: dict[tuple, threading.Thread] = {}
        self._stops: dict[tuple, threading.Event] = {}
        self._guard = threading.Lock()

    # ---------- 状态查询 ----------
    def is_running(self, project: str, cloud: str) -> bool:
        key = (project, cloud)
        t = self._threads.get(key)
        return bool(t and t.is_alive())

    def status_map(self) -> dict:
        """全部页签的运行状态（前端轮询）。"""
        out = {}
        with self._guard:
            for (p, c), t in self._threads.items():
                if t.is_alive():
                    out[f"{p}::{c}"] = "running"
        return out

    # ---------- 启停 ----------
    def start(self, project: str, cloud: str) -> dict:
        """启动定时备份（幂等）：已在运行时直接返回，绝不创建第二个线程。

        多浏览器页签场景：另一页面可能已启动本任务，重复启动视为无效操作而非错误。
        """
        cfg = project_store.cloud_cfg(project, cloud)
        if not cfg.get("enabled"):
            raise ScheduleError("请先开启该网盘页签的定时备份开关")
        if cfg.get("target_dir") is None:
            raise ScheduleError("请先选择网盘备份目标文件夹")
        data = project_store.load(project)
        if not data.get("sync_path"):
            raise ScheduleError("请先为项目选择同步目录")
        # 凭据预检（不校验有效性，仅要求存在）
        get_provider(cloud, cfg.get("credential_alias"))
        key = (project, cloud)
        with self._guard:
            if self.is_running(project, cloud):
                return {
                    "run_state": "running",
                    "message": "任务已在运行中（可能由其他页面启动），未重复创建",
                    "already_running": True,
                }
            stop = threading.Event()
            t = threading.Thread(target=self._worker, args=(project, cloud, stop), daemon=True)
            self._threads[key] = t
            self._stops[key] = stop
            t.start()
        project_store.set_run_state(
            project, cloud, "running", time.strftime("%Y-%m-%d %H:%M:%S")
        )
        return {"run_state": "running", "message": "调度任务已启动", "already_running": False}

    def stop(self, project: str, cloud: str) -> dict:
        """停止定时备份（幂等）：已停止时返回提示而不报错，绝不误伤其他状态。

        检查 / 置停止事件 / join / 清理全程持锁，消除竞态：
        否则 stop 的 join 期间另一页面 start 会因线程仍存活而误判"已在运行中"。
        """
        key = (project, cloud)
        was_running = False
        with self._guard:
            stop = self._stops.get(key)
            t = self._threads.get(key)
            was_running = bool(t and t.is_alive())
            if stop:
                stop.set()
            # join 放锁内：join 完成前其他启停请求在锁上排队，看到的一定是干净状态
            if t and t.is_alive():
                t.join(timeout=5)
            self._threads.pop(key, None)
            self._stops.pop(key, None)
        project_store.set_run_state(project, cloud, "stopped", None)
        if was_running:
            return {"run_state": "stopped", "message": "调度任务已停止", "already_stopped": False}
        return {
            "run_state": "stopped",
            "message": "任务未在运行（可能已在其他页面停止），无需重复停止",
            "already_stopped": True,
        }

    def stop_for_project(self, project: str):
        """删除项目前停止其全部页签任务。"""
        for cloud in config.CLOUD_IDS:
            try:
                if self.is_running(project, cloud):
                    self.stop(project, cloud)
            except Exception:
                pass

    def on_enabled_changed(self, project: str, cloud: str, enabled: bool):
        """关闭定时开关时联动停止任务。"""
        if not enabled and self.is_running(project, cloud):
            self.stop(project, cloud)

    # ---------- 工作线程 ----------
    def _worker(self, project: str, cloud: str, stop: threading.Event):
        while not stop.is_set():
            cfg = project_store.cloud_cfg(project, cloud)
            interval = parse_interval(cfg.get("interval", "05:00"))
            # 执行一次备份（页签忙时跳过本轮）
            lock = engine.tab_lock(project, cloud)
            if lock.acquire(blocking=False):
                lock.release()
                try:
                    job_id = engine.start_backup(project, cloud, source="scheduled")
                    # 等待备份结束（轮询 job 状态）
                    while not stop.is_set():
                        job = engine.jobs.get(job_id)
                        if not job or job["status"] != "running":
                            break
                        stop.wait(1.0)
                except Exception:
                    pass  # 失败不中断调度，下一轮重试
            # 按间隔分片休眠（可被 stop 打断），间隔配置实时生效
            deadline = time.time() + interval
            while not stop.is_set() and time.time() < deadline:
                stop.wait(min(1.0, max(0.1, deadline - time.time())))

    # ---------- 服务启动自恢复 ----------
    def boot_restore(self):
        """后端重启：恢复上次运行中且开关仍开启的调度任务。"""
        restored, skipped = [], []
        for p in project_store.list_projects():
            for cloud in config.CLOUD_IDS:
                cfg = p.get("clouds", {}).get(cloud, {})
                if cfg.get("enabled") and cfg.get("run_state") == "running":
                    try:
                        self.start(p["name"], cloud)
                        restored.append(f"{p['name']}/{cloud}")
                    except Exception as e:
                        # 恢复失败（如凭据缺失）：回写为 stopped
                        project_store.set_run_state(p["name"], cloud, "stopped", None)
                        skipped.append(f"{p['name']}/{cloud}: {e}")
        return {"restored": restored, "skipped": skipped}


scheduler = Scheduler()
