# -*- coding: utf-8 -*-
"""macOS 运行时引导：创建 .venv 并按锁定的 requirements.txt 安装依赖。

由 一键启动_mac.command 在找不到可用运行时时自动调用，也可手动执行：
    python3 passion/bootstrap_macos.py

设计原则：
- 不修改工程内任何被 .gitignore 忽略的目录以外的文件；
- 不联网升级依赖版本（requirements.txt 全部为 == 锁定）；
- 不触碰 save_proj/ 用户数据；
- Windows 用户永远不会走到这里。
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
VENV = ROOT / ".venv"
REQUIREMENTS = ROOT / "passion" / "requirements.txt"
PY = VENV / "bin" / "python"


def main() -> int:
    if sys.platform != "darwin":
        print("本脚本仅用于 macOS。", file=sys.stderr)
        return 1
    # requirements.txt 中的 curl_cffi / fastapi 等要求 Python 3.10+；
    # macOS 自带的 /usr/bin/python3 可能是 3.9，必须先给出明确指引。
    if sys.version_info < (3, 10):
        print("Python 版本过低：需要 3.10+（推荐 3.13），当前为 " + sys.version.split()[0],
              file=sys.stderr)
        print("请安装新版 Python 后重试，或把 python-build-standalone 解压到 python/ 目录。",
              file=sys.stderr)
        return 1
    if not REQUIREMENTS.is_file():
        print("缺少依赖清单：" + str(REQUIREMENTS), file=sys.stderr)
        return 1
    if not PY.is_file():
        print("[bootstrap] 创建虚拟环境：" + str(VENV))
        r = subprocess.run([sys.executable, "-m", "venv", str(VENV)])
        if r.returncode != 0:
            return r.returncode
    print("[bootstrap] 安装锁定依赖（仅首次需要联网）...")
    base = [str(PY), "-m", "pip", "install", "--disable-pip-version-check",
            "--timeout", "15", "--retries", "1", "-r", str(REQUIREMENTS)]
    try:
        r = subprocess.run(base, cwd=str(ROOT), timeout=180)
        ok = r.returncode == 0
    except subprocess.TimeoutExpired:
        ok = False
    if not ok:
        # 国内网络下官方 PyPI 可能长时间无响应：自动回退清华镜像（依赖仍按 == 锁定）
        print("[bootstrap] 默认源不可用，回退清华镜像源...")
        mirror = [str(PY), "-m", "pip", "install", "--disable-pip-version-check",
                  "--timeout", "15", "--retries", "2",
                  "-i", "https://pypi.tuna.tsinghua.edu.cn/simple",
                  "-r", str(REQUIREMENTS)]
        try:
            r = subprocess.run(mirror, cwd=str(ROOT), timeout=300)
            ok = r.returncode == 0
        except subprocess.TimeoutExpired:
            ok = False
    if not ok:
        print("[bootstrap] 依赖安装失败，请检查网络后重试。", file=sys.stderr)
        return 1
    print("[bootstrap] 完成：" + str(PY))
    return 0


if __name__ == "__main__":
    sys.exit(main())
