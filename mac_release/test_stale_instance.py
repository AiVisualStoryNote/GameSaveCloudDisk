#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""v1.70.1 回归：端口探测必须区分「本实例」与「陈旧实例」。

背景缺陷：旧 probe_port() 只比对 app_id（全局常量）。用户把旧包删除 / 移到
废纸篓但旧进程仍在后台运行时，新版本启动器误判为「服务已启动」，只重开页面；
而旧进程的 StaticFiles 目录已随文件夹消失，于是页面显示 ``{"detail":"Not Found"}``。

本脚本用真实的监听 socket + HTTP identify 应答覆盖四类判定：
  1) 同 app_id + 不同 instance_id → stale（陈旧实例，需清理）
  2) 同 app_id + 相同 instance_id → ours（本实例）
  3) 同 app_id + 对方无 instance_id（老服务）→ ours（保持旧行为）
  4) 不同 app_id → foreign（别的程序）
  5) 无法连接 → down
并验证 stop_stale_instance() 只结束本应用实例、不误杀 foreign 进程。

运行：python3 mac_release/test_stale_instance.py
"""
from __future__ import annotations

import json
import socket
import sys
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "passion"))

from open_page import probe_port, stop_stale_instance, PROBE_STALE  # noqa: E402
from app import config  # noqa: E402

APP_ID = "GameSaveCloudDisk"

_failures: list[str] = []


def check(name: str, cond: bool, detail="") -> None:
    mark = "PASS" if cond else "FAIL"
    print(f"  {mark} {name}" + (f" | {detail}" if detail else ""))
    if not cond:
        _failures.append(name)


class _IdentifyServer:
    """在本机随机端口起一个只应答 /api/app/identify 的极简 HTTP 服务。"""

    def __init__(self, app_id: str, instance_id: str):
        self.app_id = app_id
        self.instance_id = instance_id
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(8)
        self.port = self.sock.getsockname()[1]
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)

    def _serve(self) -> None:
        payload = json.dumps({
            "app_id": self.app_id,
            "instance_id": self.instance_id,
            "port": self.port,
        }).encode("utf-8")
        while not self._stop.is_set():
            try:
                self.sock.settimeout(0.3)
                conn, _ = self.sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            try:
                conn.recv(4096)
                body = (
                    b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                    b"Connection: close\r\nContent-Length: " + str(len(payload)).encode() + b"\r\n\r\n" + payload
                )
                conn.sendall(body)
            except OSError:
                pass
            finally:
                conn.close()

    def start(self) -> "_IdentifyServer":
        self._thread.start()
        return self

    def close(self) -> None:
        self._stop.set()
        try:
            self.sock.close()
        except OSError:
            pass
        self._thread.join(timeout=2)


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def main() -> int:
    print("=== 1) probe_port 四类判定（真实监听端口）===")
    servers: list[_IdentifyServer] = []
    try:
        stale = _IdentifyServer(APP_ID, "old-install-instance").start()
        servers.append(stale)
        check("同 app_id + 不同 instance_id → stale",
              probe_port(stale.port, APP_ID, "new-install-instance") == "stale",
              f"port={stale.port}")

        ours = _IdentifyServer(APP_ID, "same-instance").start()
        servers.append(ours)
        check("同 app_id + 相同 instance_id → ours",
              probe_port(ours.port, APP_ID, "same-instance") == "ours")

        legacy = _IdentifyServer(APP_ID, "").start()
        servers.append(legacy)
        check("老服务无 instance_id → ours（保持旧行为）",
              probe_port(legacy.port, APP_ID, "same-instance") == "ours")

        foreign = _IdentifyServer("SomeOtherApp", "x").start()
        servers.append(foreign)
        check("不同 app_id → foreign",
              probe_port(foreign.port, APP_ID, "same-instance") == "foreign")

        check("无人监听 → down",
              probe_port(free_port(), APP_ID, "any") == "down")
    finally:
        for s in servers:
            s.close()

    print("\n=== 2) stop_stale_instance 安全边界 ===")
    # 对方不是本应用 → 绝不结束（服务仍在）
    foreign = _IdentifyServer("SomeOtherApp", "x").start()
    try:
        check("foreign 服务不被清理",
              stop_stale_instance(foreign.port, APP_ID, "any") is False)
        check("foreign 服务仍存活",
              probe_port(foreign.port, "SomeOtherApp", "x") == "ours")
    finally:
        foreign.close()

    # 同实例 → 不结束
    ours = _IdentifyServer(APP_ID, "same-instance").start()
    try:
        check("本实例不会自我清理",
              stop_stale_instance(ours.port, APP_ID, "same-instance") is False)
    finally:
        ours.close()

    print("\n=== 3) 常量 ===")
    check("PROBE_STALE 不与既有码冲突",
          PROBE_STALE not in (0, 2, 3, 4), f"PROBE_STALE={PROBE_STALE}")

    if _failures:
        print(f"\n[结果] {len(_failures)} failed: {', '.join(_failures)}")
        return 1
    print("\n全部断言通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
