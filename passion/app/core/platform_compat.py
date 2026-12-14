# -*- coding: utf-8 -*-
"""平台能力抽象层（macOS 移植专用，Windows 分支保持原行为）。

设计约束：
1. Windows 分支的返回值 / 调用顺序必须与改造前逐字一致，避免回归；
2. macOS 分支只新增路径，不修改任何共享业务数据格式；
3. 本模块只依赖标准库，可在服务启动的任何阶段安全导入。

引入背景见 docs/10-macOS跨平台支持技术方案.md。
"""
from __future__ import annotations

import os
import platform
import signal
import subprocess
import sys
import tempfile
from pathlib import Path

IS_WINDOWS = os.name == "nt"
IS_MAC = sys.platform == "darwin"

if IS_WINDOWS:
    PLATFORM_KEY = "windows"
elif IS_MAC:
    PLATFORM_KEY = "macos"
else:
    PLATFORM_KEY = "unsupported"


def machine_arch() -> str:
    """返回归一化的架构名：arm64 / x86_64 / 其它原始值。"""
    m = (platform.machine() or "").lower()
    if m in ("arm64", "aarch64"):
        return "arm64"
    if m in ("x86_64", "amd64"):
        return "x86_64"
    return m or "unknown"


def platform_info() -> dict:
    """给前端 / 诊断接口使用的平台信息（字段稳定，Windows 上仍可用）。"""
    return {
        "os": PLATFORM_KEY,
        "arch": machine_arch(),
        "is_mac": IS_MAC,
        "is_windows": IS_WINDOWS,
        "python": sys.version.split()[0],
    }


# ---------------------------------------------------------------------------
# 插件平台过滤：DLSS 5 依赖 Magpie / D3D12 / nvngx_dlssnr.dll / gscd_filter.exe，
# 属 Windows 专属。Mac 端既不加载其模块，也不在插件管理器里展示安装 / 更新项。
# ---------------------------------------------------------------------------
WINDOWS_ONLY_PLUGINS = frozenset({"dlss5"})


def plugin_supported(pid: str) -> bool:
    if IS_WINDOWS:
        return True
    return str(pid or "").strip().lower() not in WINDOWS_ONLY_PLUGINS


# ---------------------------------------------------------------------------
# 临时目录：Windows 仍优先 TEMP；Mac 没有 TEMP，用 tempfile.gettempdir()
# （它尊重 TMPDIR），避免把下载缓存写进只读的 .app 包或工程根目录。
# ---------------------------------------------------------------------------
def temp_root(fallback: Path | str) -> Path:
    if IS_WINDOWS:
        return Path(os.environ.get("TEMP") or str(fallback))
    return Path(tempfile.gettempdir())


def plugin_state_root() -> Path:
    """插件私有配置根目录（不放工程目录，不进 save_proj）。"""
    if IS_WINDOWS:
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    else:
        # 允许环境变量覆盖，便于 .app 沙箱化后重定向到可写位置
        base = os.environ.get("GSCD_APP_SUPPORT_DIR") or str(
            Path.home() / "Library" / "Application Support"
        )
    return Path(base) / "GameSaveCloudDisk" / "plugins"


# ---------------------------------------------------------------------------
# 子进程标志：Mac 没有 CREATE_NO_WINDOW / DETACHED_PROCESS 等 Win32 常量。
# ---------------------------------------------------------------------------
def no_window_flags() -> int:
    return getattr(subprocess, "CREATE_NO_WINDOW", 0) if IS_WINDOWS else 0


def detach_flags() -> int:
    if not IS_WINDOWS:
        return 0
    return (getattr(subprocess, "DETACHED_PROCESS", 0)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0))


def terminate(pid: int) -> None:
    """结束本工具刚启动的进程；Windows 仍走 taskkill /T /F。"""
    if not pid:
        return
    if IS_WINDOWS:
        try:
            subprocess.run(
                ["taskkill", "/PID", str(pid), "/T", "/F"],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, timeout=10,
                creationflags=no_window_flags(),
            )
        except Exception:
            pass
        return
    try:
        os.kill(int(pid), signal.SIGTERM)
    except (OSError, ValueError, TypeError):
        pass


def open_local_dir(path: Path | str) -> None:
    """用系统文件管理器打开本地目录（非阻塞）。"""
    p = str(path)
    if IS_WINDOWS:
        subprocess.Popen(["explorer", p])
    elif IS_MAC:
        subprocess.Popen(["open", p])
    else:
        subprocess.Popen(["xdg-open", p])


def reveal_path(path: Path | str) -> None:
    """在文件管理器中打开目录并选中文件（单文件项目「打开同步目录」）。"""
    p = str(path)
    if IS_WINDOWS:
        # 原写法逐字保留：命令行字符串形式，explorer /select 才能选中文件
        subprocess.Popen(f'explorer /select,"{p}"')
    elif IS_MAC:
        # 访达：-R 表示在 Finder 中显示并选中该文件
        subprocess.Popen(["open", "-R", p])
    else:
        subprocess.Popen(["xdg-open", str(Path(p).parent)])


def hide_dir(p: Path | str) -> None:
    """设置隐藏属性；Mac 下点号开头目录天然隐藏，无需调用 attrib。"""
    if not IS_WINDOWS:
        return
    try:
        subprocess.run(
            ["attrib", "+h", str(p)], capture_output=True, timeout=5, check=False
        )
    except Exception:
        pass


# ---------------------------------------------------------------------------
# ffmpeg 候选路径：Windows 顺序完全不变；Mac 额外探测插件目录、Homebrew 与 PATH。
# ---------------------------------------------------------------------------
def mac_ffmpeg_binary() -> Path:
    """macOS 专用托管 FFmpeg 路径（由 macos_ffmpeg.prepare() 校验并落盘）。

    放在「应用支持目录」而非工程根目录：.app 分发时工程目录可能只读，
    也避免把 50 MiB 二进制写进 save_proj/ 用户数据或发布包内。
    Windows 永不调用本函数。
    """
    base = os.environ.get("GSCD_APP_SUPPORT_DIR") or str(
        Path.home() / "Library" / "Application Support"
    )
    return Path(base) / "GameSaveCloudDisk" / "ffmpeg" / "ffmpeg"


def ffmpeg_candidates(root: Path) -> list[Path]:
    if IS_WINDOWS:
        return [
            Path(root) / "plugins" / "ffmpeg" / "ffmpeg.exe",
            Path(root) / "ffmpeg" / "ffmpeg.exe",
            Path(root) / "ffmpeg.exe",
            Path(root) / "python" / "ffmpeg.exe",
        ]
    names = ("ffmpeg", "ffmpeg-arm64", "ffmpeg-x86_64")
    out: list[Path] = []
    # 首选 Mac 专用托管二进制：首次启动已实测过架构适配与可执行性，
    # 用户无需自行安装 ffmpeg，也不依赖 Homebrew / 插件包。
    out.append(mac_ffmpeg_binary())
    # 其次 Mac 专用 FFmpeg 插件包安装后的目录（id 带平台/架构后缀，
    # 与 Windows 的 plugins/ffmpeg/ffmpeg.exe 完全隔离）。
    mac_plugin_dir = Path(root) / "plugins" / ("ffmpeg_macos_%s" % machine_arch())
    for name in names:
        out.append(mac_plugin_dir / name)
    for name in names:
        out.append(Path(root) / "plugins" / "ffmpeg" / name)
        out.append(Path(root) / "ffmpeg" / name)
    out.append(Path(root) / "ffmpeg")
    return out


def ffmpeg_system_paths() -> list[str]:
    if IS_WINDOWS:
        return []
    return ["/opt/homebrew/bin/ffmpeg", "/usr/local/bin/ffmpeg"]


def yt_windows_filenames() -> bool:
    """yt-dlp 文件名清洗规则：Windows 需要，macOS 不需要（会误删合法字符）。"""
    return IS_WINDOWS
