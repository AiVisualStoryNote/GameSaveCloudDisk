"""本地文件状态监控：定时扫描同步目录、与基线比对、变化时刷新一致性时间戳。

与定时备份（scheduler.py）同模式：项目级后台线程 + boot_restore 启动恢复。
"""
import threading
import time

from . import project_store
from .scheduler import parse_interval


class FileMonitor:
    def __init__(self):
        self._threads: dict[str, threading.Thread] = {}
        self._stops: dict[str, threading.Event] = {}
        self._lock = threading.RLock()

    def is_running(self, project: str) -> bool:
        with self._lock:
            t = self._threads.get(project)
            return bool(t and t.is_alive())

    def status_map(self) -> dict:
        """项目 → 是否运行中（供 tasks 接口展示）。"""
        with self._lock:
            return {p: t.is_alive() for p, t in self._threads.items() if t}

    def start(self, project: str, interval: str | None = None) -> dict:
        """开启自动刷新（幂等）：项目级唯一监控线程，已运行时仅更新配置，绝不重复创建。"""
        cfg = project_store.set_auto_refresh(project, enabled=True, interval=interval)
        with self._lock:
            if self.is_running(project):
                cfg["already_running"] = True  # 已在跑（可能由其他页面开启）：仅更新间隔配置
                return cfg
            stop = threading.Event()
            t = threading.Thread(target=self._worker, args=(project, stop), daemon=True)
            self._threads[project] = t
            self._stops[project] = stop
            t.start()
        cfg["already_running"] = False
        return cfg

    def stop(self, project: str, interval: str | None = None) -> dict:
        """关闭自动刷新（幂等）：本就未运行时返回提示而不报错。"""
        cfg = project_store.set_auto_refresh(project, enabled=False, interval=interval)
        with self._lock:
            stop = self._stops.pop(project, None)
            self._threads.pop(project, None)
        was_running = stop is not None
        if stop:
            stop.set()
        cfg["already_stopped"] = not was_running
        return cfg

    def stop_for_project(self, project: str):
        with self._lock:
            stop = self._stops.pop(project, None)
            self._threads.pop(project, None)
        if stop:
            stop.set()

    def boot_restore(self):
        """服务启动时恢复所有 auto_refresh.enabled=True 的项目。"""
        try:
            for p in project_store.list_projects():
                ar = p.get("auto_refresh") or {}
                if ar.get("enabled"):
                    self.start(p["name"])
        except Exception:
            pass

    def _worker(self, project: str, stop: threading.Event):
        while not stop.is_set():
            try:
                cfg = project_store.load(project).get("auto_refresh") or {}
                interval_s = max(10, parse_interval(cfg.get("interval") or "00:05:00"))
            except Exception:
                interval_s = 300
            # 分片睡眠，便于及时响应停止
            waited = 0
            while waited < interval_s and not stop.wait(1):
                waited += 1
            if stop.is_set():
                break
            try:
                data = project_store.load(project)
                sp = data.get("sync_path")
                if not sp or data.get("is_file"):
                    continue
                engine_busy = self._engine_busy(project)
                if engine_busy:
                    continue  # 备份/恢复进行中，本轮跳过
                result = project_store.scan_file_states(project)
                if result.get("changed") or result.get("removed"):
                    # 有变化：TST 已刷新；记录扫描时间
                    project_store.note_scan(project, result)
            except Exception:
                continue

    def _engine_busy(self, project: str) -> bool:
        try:
            from .engine import engine

            return engine.active_for(project)
        except Exception:
            return True  # 无法判断时保守跳过


# 模块级单例
file_monitor = FileMonitor()
