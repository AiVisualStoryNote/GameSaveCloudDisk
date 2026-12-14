#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""创建 macOS「应用程序」启动器。

生成的 DLVPlayer.app 是轻量启动器：双击后由 macOS 打开 Terminal 并运行
项目根目录的「一键启动_mac.command」，因此保留现有启动脚本的全部行为，
包括「关闭 Terminal 窗口即停止服务」。应用本身不复制 Python 运行时，也不改变
工具包目录结构；后续工具包升级仍在原安装目录完成。

默认安装到 /Applications/DLVPlayer.app，也可用 --output 指定其它位置：
    ./安装到应用程序.command
    ./安装到应用程序.command --output "$HOME/Applications/DLVPlayer.app"
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import plistlib
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ICON = ROOT / "macos_assets" / "dlvp_icon.icns"
COMMAND = "一键启动_mac.command"
MARKER = "gscd_launcher.json"


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="创建 DLVPlayer macOS 应用程序启动器")
    parser.add_argument("--output", default="/Applications/DLVPlayer.app",
                        help=".app 输出路径（默认 /Applications/DLVPlayer.app）")
    parser.add_argument("--project-root", default=str(ROOT),
                        help="一键启动_mac.command 所在目录（默认当前工程根目录）")
    return parser.parse_args()


def _owned_app(app: Path) -> bool:
    return (app / "Contents" / "Resources" / MARKER).is_file()


def _write_executable(app: Path, project_root: Path) -> None:
    command = project_root / COMMAND
    if not command.is_file():
        raise RuntimeError("未找到启动脚本：" + str(command))
    message = "未找到 DLVPlayer 启动脚本。\n\n请确认原工具包文件夹仍位于：\n" + str(project_root)
    applescript = 'display alert "DLVPlayer" message ' + json.dumps(message, ensure_ascii=False) + " as critical"
    script = "\n".join([
        "#!/bin/sh",
        "# DLVPlayer macOS 轻量启动器（由 create_launcher_app.py 生成）",
        "set -u",
        "PROJECT_ROOT=" + shlex.quote(str(project_root)),
        "COMMAND=\"$PROJECT_ROOT/" + COMMAND + "\"",
        'if [ ! -f "$COMMAND" ]; then',
        "  /usr/bin/osascript -e " + shlex.quote(applescript),
        "  exit 1",
        "fi",
        '# 用系统 Terminal 打开现有启动脚本，保留日志窗口与“关闭窗口即停止服务”的习惯。',
        'exec /usr/bin/open -a Terminal "$COMMAND"',
        "",
    ])
    exe = app / "Contents" / "MacOS" / "DLVPlayer"
    exe.write_text(script, encoding="utf-8")
    exe.chmod(0o755)


def _write_info_plist(app: Path) -> None:
    info = {
        "CFBundleExecutable": "DLVPlayer",
        "CFBundleIdentifier": "com.dlvplayer.launcher",
        "CFBundleName": "DLVPlayer",
        "CFBundleDisplayName": "DLVPlayer",
        "CFBundlePackageType": "APPL",
        "CFBundleShortVersionString": "1.0",
        "CFBundleVersion": "1",
        "CFBundleIconFile": "dlvp_icon.icns",
        "NSHighResolutionCapable": True,
        "NSPrincipalClass": "NSApplication",
        "LSUIElement": False,
    }
    with open(app / "Contents" / "Info.plist", "wb") as f:
        plistlib.dump(info, f, sort_keys=False)


def create_app(output: Path, project_root: Path) -> None:
    project_root = project_root.expanduser().resolve()
    output = output.expanduser().resolve()
    if not (project_root / COMMAND).is_file():
        raise RuntimeError("未找到启动脚本：" + str(project_root / COMMAND))
    if not ICON.is_file():
        raise RuntimeError("缺少应用图标：" + str(ICON))
    if output.exists() and not _owned_app(output):
        raise RuntimeError("目标已存在且不是本工具生成的启动器，拒绝覆盖：" + str(output))

    output.parent.mkdir(parents=True, exist_ok=True)
    contents = output / "Contents"
    resources = contents / "Resources"
    macos = contents / "MacOS"
    resources.mkdir(parents=True, exist_ok=True)
    macos.mkdir(parents=True, exist_ok=True)

    _write_info_plist(output)
    _write_executable(output, project_root)
    shutil.copy2(ICON, resources / "dlvp_icon.icns")
    marker = {
        "kind": "DLVPlayer macOS launcher",
        "project_root": str(project_root),
        "command": COMMAND,
        "created_at": dt.datetime.now().isoformat(timespec="seconds"),
    }
    (resources / MARKER).write_text(
        json.dumps(marker, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )

    # 本地生成的 .app 通常没有隔离属性；只做 best-effort 清理，失败不影响启动。
    subprocess.run(
        ["xattr", "-dr", "com.apple.quarantine", str(output)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    subprocess.run(["touch", str(output)], check=False)


def main() -> int:
    args = parse_args()
    output = Path(args.output)
    project_root = Path(args.project_root)
    try:
        create_app(output, project_root)
    except Exception as exc:  # noqa: BLE001
        print("[错误] " + str(exc), file=sys.stderr)
        return 1
    print("已创建：" + str(output))
    print("启动器指向：" + str(project_root / COMMAND))
    print("现在可以在「应用程序」中双击 DLVPlayer 图标启动。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
