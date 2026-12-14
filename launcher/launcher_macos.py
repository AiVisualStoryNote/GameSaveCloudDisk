# -*- coding: utf-8 -*-
"""macOS 启动器（供后续 .app 打包复用；当前阶段也可直接 python 运行）。

与 Windows launcher.py 的区别：
- 不使用 Win32 COM / 快捷方式 / cmd.exe；
- 不依赖 PyInstaller onefile；
- 运行时按「工程内 python/bin/python3 → .venv/bin/python → PATH python3」探测；
- 首次运行可通过 passion/bootstrap_macos.py 创建 .venv。

当前实验阶段请优先使用工程根目录的 一键启动_mac.command（可双击）。
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

LAUNCHER_DIR = Path(__file__).resolve().parent
ROOT = LAUNCHER_DIR.parent


def find_python() -> str | None:
    for candidate in (
        ROOT / "python" / "bin" / "python3",
        ROOT / ".venv" / "bin" / "python",
        ROOT / ".venv" / "bin" / "python3",
    ):
        if candidate.is_file() and os.access(str(candidate), os.X_OK):
            return str(candidate)
    for name in ("python3", "python"):
        hit = subprocess.run(["which", name], capture_output=True, text=True)
        if hit.returncode == 0 and hit.stdout.strip():
            return hit.stdout.strip()
    return None


def main() -> int:
    if sys.platform != "darwin":
        print("本启动器仅用于 macOS。", file=sys.stderr)
        return 1
    py = find_python()
    if not py:
        print("[错误] 未找到 Python 3，请先安装或使用 python-build-standalone。", file=sys.stderr)
        return 1
    # 依赖缺失时先引导（幂等；已安装时 pip 会快速校验）
    guard = subprocess.run([py, str(ROOT / "passion" / "runtime_guard.py")], cwd=str(ROOT))
    if guard.returncode != 0:
        print("[提示] 依赖不完整，尝试引导安装...")
        boot = subprocess.run(
            [py, str(ROOT / "passion" / "bootstrap_macos.py")], cwd=str(ROOT)
        )
        if boot.returncode != 0:
            return boot.returncode
    probe = subprocess.run([py, str(ROOT / "passion" / "open_page.py"), "--probe"], cwd=str(ROOT))
    if probe.returncode == 2:
        print("[错误] 端口 8765 已被其他程序占用。", file=sys.stderr)
        return 1
    if probe.returncode == 0:
        subprocess.run([py, str(ROOT / "passion" / "open_page.py")], cwd=str(ROOT))
        return 0
    return subprocess.run([py, str(ROOT / "passion" / "run.py")], cwd=str(ROOT)).returncode


if __name__ == "__main__":
    sys.exit(main())
