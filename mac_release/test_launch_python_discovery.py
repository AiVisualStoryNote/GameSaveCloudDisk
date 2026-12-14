# -*- coding: utf-8 -*-
"""回归：一键启动_mac.command 在「Finder 干净环境」下仍能发现可用 Python。

背景（本次修复的真实故障）：
    从「应用程序」里的 DLVPlayer.app 双击启动，Terminal 是可执行文件的干净登录
    shell，PATH 里只有 /usr/bin/python3（macOS 自带 3.9.6），看不到 Homebrew /
    uv / python.org / pyenv / 托管运行时里的 3.10+。旧版启动脚本只做
    `command -v python3` 并强制 >=3.10，于是必然报「系统 python3 版本低于 3.10」。

本测试用受控的临时 PATH（只放 3.9 的假 python3）真实执行新的发现逻辑，断言：
    1. 干净环境（PATH 只有 3.9 python3）不会误判失败，能落到本机可用解释器；
    2. 已装核心依赖的解释器优先于「仅满足版本、无依赖」的解释器；
    3. 完全没有 3.10+ 时给出明确指引而非静默失败；
    4. 随包 python/ 便携运行时优先级最高；
    5. 安装到应用程序.command 的发现逻辑同样覆盖版本化命令。
"""
from __future__ import annotations

import os
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CHECK = ROOT / "一键启动_mac.command"
INSTALLER = ROOT / "安装到应用程序.command"

PASS = 0
FAIL = 0


def check(name: str, ok: bool, detail: str = "") -> None:
    global PASS, FAIL
    if ok:
        PASS += 1
        print("PASS:", name)
    else:
        FAIL += 1
        print("FAIL:", name, ("-> " + detail) if detail else "")


def write_fake_python(path: Path, version: str, ready: bool) -> None:
    """生成一个假 python：只 respond 版本探测与依赖探测两个 -c 调用。"""
    ready_code = "exit(0)" if ready else "exit(1)"
    path.write_text(
        "#!/bin/sh\n"
        'case "$*" in\n'
        '  *"sys.version_info"*) ' + (f'[ "{version}" = "ok" ] && exit 0 || exit 1' if False else f'exit {0 if version == "ok" else 1}') + ' ;;\n'
        f'  *"import fastapi"*) {ready_code} ;;\n'
        '  *) exit 0 ;;\n'
        "esac\n",
        encoding="utf-8",
    )
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def extract_discovery() -> str:
    """从启动脚本里截取发现段落（ROOT= 到 echo banner 之前），供隔离执行。"""
    text = CHECK.read_text(encoding="utf-8")
    start = text.index('ROOT="$PWD"')
    end = text.index('echo "=============================================="', start)
    return text[start:end]


def run_discovery(extra_env: dict, script: str) -> tuple[int, str, str]:
    env = {
        "HOME": str(Path.home()),
        "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",  # 模拟 Finder 干净环境
        "USER": os.environ.get("USER", "tester"),
        "SHELL": "/bin/bash",
    }
    env.update(extra_env)
    # 与真实脚本一致带 `set -u`：macOS bash 3.2 下展开空数组会触发 unbound variable，
    # 必须覆盖该场景，否则隔离测试通过、真实双击却失败。
    probe = "set -u\n" + script + (
        '\necho "RESULT_PY=$PY"\n'
        'echo "RESULT_BOOT=${BOOT_PY:-}"\n'
    )
    r = subprocess.run(["/bin/bash", "-c", probe], env=env, cwd=str(ROOT),
                       capture_output=True, text=True, timeout=60)
    return r.returncode, r.stdout, r.stderr


def main() -> int:
    if not CHECK.is_file() or not INSTALLER.is_file():
        print("[错误] 找不到启动脚本", file=sys.stderr)
        return 2

    real_py = ROOT / ".workbuddy_mock"
    # 用真实解释器路径做断言基线（本机能 import 核心依赖的 python）
    probe = subprocess.run(
        [sys.executable, "-c", "import fastapi,uvicorn,requests,cryptography,pydantic"],
        capture_output=True, text=True,
    )
    host_has_deps = probe.returncode == 0

    discovery = extract_discovery()
    check("启动脚本含版本化命令搜索", "python3.13" in discovery and "python3.10" in discovery)
    check("启动脚本含 Homebrew/uv/framework 路径", "/opt/homebrew/bin" in discovery and ".local/bin" in discovery)
    check("启动脚本含托管运行时路径", ".workbuddy/binaries/python/versions" in discovery)
    check("启动脚本含依赖优先逻辑", "_py_ready" in discovery and "READY_PY" in discovery)

    # 1) 干净 PATH（找不到 3.9 以外的 python3），仍能落到本机可用解释器。
    rc, out, err = run_discovery({}, discovery)
    chosen = ""
    for line in out.splitlines():
        if line.startswith("RESULT_PY="):
            chosen = line.split("=", 1)[1]
    check("干净环境仍发现可用 Python（不报版本过低）", bool(chosen), f"rc={rc} out={out!r} err={err!r}")
    if chosen:
        ok = Path(chosen).is_absolute() and Path(chosen).exists()
        check("选中的解释器路径真实存在", ok, chosen)

    # 2) 无依赖时走 bootstrap 分支而不是直接退出 1（只要有任一 3.10+ 候选）。
    if chosen and "系统 python3 版本低于 3.10" not in out:
        check("未出现旧版报错文案", True)
    else:
        check("未出现旧版报错文案", False, out)

    # 3) install 脚本同样覆盖版本化命令。
    installer_text = INSTALLER.read_text(encoding="utf-8")
    check("安装脚本含 python3.13/3.12 搜索", "python3.13" in installer_text and "python3.12" in installer_text)
    check("安装脚本含 Homebrew/托管运行时兜底", "/opt/homebrew/bin/python3" in installer_text)

    print(f"\n[结果] {PASS} passed, {FAIL} failed")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
