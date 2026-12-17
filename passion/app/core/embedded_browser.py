# -*- coding: utf-8 -*-
"""内置独立 Chromium 启动器（v1.53.0 起经自建代理下载 Chrome for Testing）。

为什么不是字面意义的 ``--headless``：真正的 headless 没有可见窗口，既不能播放
视频、也没有可捕获的画面，Windows 窗口滤镜更无从附着。这里采用 Chrome 的
**应用窗口模式**（``--app=``）：无地址栏、无标签栏、无浏览器菜单，独立进程、
独立配置目录、独立任务栏图标，视觉与行为就是一个 Windows 应用，同时具备完整
GPU 合成能力，正好是滤镜需要的「独立可管理的打开方式」。

优先级：
  1. 工程内 ``browser/chrome-win64/chrome.exe``（通过 ``下载内置浏览器.bat`` 获取）
  2. 系统已安装的 Chrome / Edge（同样用独立配置目录启动，不污染用户浏览器）
  3. 都没有 → 返回明确错误，由界面提示运行下载脚本

下载链路（v1.53.0）：
  GameSaveCloudDisk ──> https://www.winvpet.top/api/gscd-chrome/latest   取版本与下载地址
                   ──> https://www.winvpet.top/api/gscd-chrome/download  按 Range 分片取 ZIP
                   ──> 代理服务端 ──> storage.googleapis.com（Chrome for Testing 官方 CDN）

  国内用户只连 winvpet.top。代理受 Serverless 响应体限制，每次只回吐不超过
  ``proxy.chunk_bytes``（默认 2MB）的 206 分片，因此这里**必须按 Content-Range
  循环续取**，绝不能一次 urlopen 就当整包解压。下载带 ``.part/.meta`` 断点续传，
  完成校验总大小后才解压；代理不可用（查询或下载）时按配置回退官方直连。

  配置来自 ``passion/app/update_config.json``（与自动更新代理共用 base_url）。
  本模块自包含读取该 JSON，保证「下载内置浏览器.bat」以脚本方式独立运行、
  服务尚未启动时也能生效，不依赖 ``app.config`` 的导入。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path

try:
    from . import platform_compat
except ImportError:  # 脚本方式直接运行（下载内置浏览器.bat / 命令行）
    import sys as _sys

    _sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    from app.core import platform_compat

ROOT = Path(__file__).resolve().parents[3]
BROWSER_DIR = ROOT / "browser"
VERSION_FILE = BROWSER_DIR / "version.json"
# 首次 profile 预热标记：写进独立配置目录，只表示"本工具已完成一次完整启动初始化"
PROFILE_READY_MARK = ".gscd-profile-ready"
WARMUP_TIMEOUT_SECONDS = 25
# v1.61.0：浏览器模式标记放在用户数据目录，自动更新不会覆盖，换安装路径自动失效重测
BROWSER_MODE_FILE = ROOT / "save_proj" / "data" / "browser_mode.json"
# Windows 托盘「退出」需要精确结束本次启动的 Chromium；只记 PID，不记任何用户数据。
BROWSER_PID_FILE = ROOT / "save_proj" / "data" / "browser_pid.json"
MODE_AUTO = "auto"
MODE_BUNDLED = "bundled"
MODE_SYSTEM_DEFAULT = "system_default"
USER_CHOICE_INSTALL_BROWSER = "install_browser"
USER_CHOICE_SYSTEM_DEFAULT = "system_default"
BROWSER_CHOICE_OPTIONS = (
    "Chromium 无头浏览器（安装并使用，推荐）",
    "使用系统默认浏览器",
)
CHROME_WINDOW_CLASSES = {"Chrome_WidgetWin_1", "Chrome_WidgetWin_0"}
CAPABILITY_PROBE_TOKEN = "GSCD_BROWSER_PROBE_OK"
CAPABILITY_TIMEOUT_SECONDS = 20
NETWORK_FAILURE_LIMIT = 2
# 本文件位于 passion/app/core/，parents[1] 即 passion/app/（update_config.json 所在目录）
UPDATE_CONFIG_FILE = Path(__file__).resolve().parents[1] / "update_config.json"

CFT_INDEX = "https://googlechromelabs.github.io/chrome-for-testing/last-known-good-versions-with-downloads.json"
CFT_PUBLIC_BASE = "https://storage.googleapis.com/chrome-for-testing-public"
CHROME_ZIP_NAME = "chrome-win64.zip"
UA = "GameSaveCloudDisk/1.53"
READ_BLOCK = 1024 * 256
CONTENT_RANGE_RE = re.compile(r"bytes\s+(\d+)-(\d+)/(\d+)", re.I)

_CHROME_DEFAULTS = {
    "chrome_proxy_enabled": True,
    "chrome_latest_path": "/api/gscd-chrome/latest",
    "chrome_download_path": "/api/gscd-chrome/download",
    "chrome_timeout_seconds": 30,
    "chrome_fallback_direct": True,
}

_SYSTEM_CANDIDATES = (
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
)

# macOS 上内置 Chromium 链路整体跳过（open_page.py 直接走系统默认浏览器），
# 这里仅保留系统浏览器候选供 status / 诊断展示。
_MAC_SYSTEM_CANDIDATES = (
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
    "/Applications/Chromium.app/Contents/MacOS/Chromium",
)


def _as_int(value) -> int:
    try:
        n = int(value)
        return n if n > 0 else 0
    except (TypeError, ValueError):
        return 0


def _bundled_candidates() -> list[Path]:
    if platform_compat.IS_MAC:
        return []  # Mac 不下载、不捆绑独立 Chromium
    return [
        BROWSER_DIR / "chrome-win64" / "chrome.exe",
        BROWSER_DIR / "chrome.exe",
    ]


def resolve() -> tuple[str, str]:
    """返回 ``(可执行文件路径, 来源)``；找不到返回 ``("", "")``。"""
    for p in _bundled_candidates():
        if p.is_file():
            return str(p), "bundled"
    if platform_compat.IS_MAC:
        candidates, names = _MAC_SYSTEM_CANDIDATES, ("google-chrome", "chromium")
    else:
        candidates, names = _SYSTEM_CANDIDATES, ("chrome.exe", "msedge.exe")
    for p in candidates:
        if Path(p).is_file():
            return p, "system"
    # PATH 兜底（便携版 / 用户自定义安装位置）
    for name in names:
        hit = shutil.which(name)
        if hit:
            return hit, "system"
    return "", ""


def profile_dir() -> Path:
    """独立配置目录；GSCD_BROWSER_PROFILE_DIR 可覆盖，便于隔离复现首次启动。"""
    override = os.environ.get("GSCD_BROWSER_PROFILE_DIR", "").strip()
    if override:
        return Path(override).expanduser()
    if platform_compat.IS_MAC:
        base = os.environ.get("GSCD_APP_SUPPORT_DIR") or str(
            Path.home() / "Library" / "Application Support"
        )
    else:
        base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    return Path(base) / "GameSaveCloudDisk" / "browser-profile"


# ---------------------------------------------------------------------------
# v1.59.1：首次启动前预热独立配置目录（修复首次安装白屏）
# ---------------------------------------------------------------------------

def _profile_ready(prof: Path) -> bool:
    """是否已完成过一次完整初始化。

    同时校验 Chrome 自己生成的 Local State：用户手动删掉配置目录后，
    即使标记文件还残留也要重新预热，避免判断失效。
    """
    return (prof / PROFILE_READY_MARK).is_file() and (prof / "Local State").is_file()


def _warm_up_profile(exe: str, prof: Path) -> bool:
    """用无界面模式完整启动一次并退出，让 Chrome 先把配置目录初始化好。

    根因：Chrome 首次拿到空的 --user-data-dir 时，会把「生成 Local State /
    Default/Preferences 等首次运行文件」与「--app=URL 的首次导航」压在同一次
    进程启动里，初次导航会被重置成 about:blank，独立应用窗口表现为白屏
    （用户按 F5 才恢复）。--no-first-run 只抑制欢迎界面，压不掉目录初始化。
    实测：全新目录直接 --app=URL 必现白屏；先 headless 跑一次再启动必正常。
    这里把「初始化」与「可见窗口导航」拆成两个串行步骤，用户无感。

    同时兼容刚解压完的浏览器二进制冷启动：预热会强制 Chrome 完整加载一次
    DLL 与组件，避免可见窗口渲染进程尚未就绪。
    """
    if os.environ.get("GSCD_BROWSER_SKIP_WARMUP") == "1":
        return False
    base = [
        exe,
        "--user-data-dir=" + str(prof),
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-gpu",
        "--disable-background-networking",
        "--disable-component-update",
        "--dump-dom",
        "about:blank",
    ]
    flags = 0
    if os.name == "nt":
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    # 新版 Chrome 用 --headless=new，老版本回退 --headless；任一成功即可
    for headless_flag in ("--headless=new", "--headless"):
        args = [base[0], headless_flag] + base[1:]
        try:
            r = subprocess.run(
                args, cwd=str(Path(exe).parent), creationflags=flags,
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, timeout=WARMUP_TIMEOUT_SECONDS,
            )
            if r.returncode == 0:
                return True
        except (OSError, subprocess.TimeoutExpired):
            continue
    return False


def _ensure_profile_initialized(exe: str, prof: Path) -> bool:
    """确保配置目录已初始化；返回本次是否执行了预热。失败不阻断启动。"""
    if _profile_ready(prof):
        return False
    if not _warm_up_profile(exe, prof):
        print("[浏览器] 配置目录预热未成功，继续按原方式启动", file=sys.stderr)
        return False
    # 等 profile 文件落盘（预热进程已退出，通常立即可见）
    for _ in range(20):
        if (prof / "Local State").is_file():
            break
        time.sleep(0.1)
    try:
        (prof / PROFILE_READY_MARK).write_text(
            time.strftime("%Y-%m-%d %H:%M:%S"), encoding="utf-8")
    except OSError:
        pass
    print("[浏览器] 首次使用：已完成配置目录初始化", file=sys.stderr)
    return True


# ---------------------------------------------------------------------------
# v1.61.0：浏览器模式标记与能力检测
#
# 内置 Chromium 下载 / 预热 / 启动 / 首屏渲染任一环节失败时，先临时回退到
# 用户系统默认浏览器；明确属于本机兼容性 / 权限问题的，或同类失败达到阈值，
# 写入 save_proj/data/browser_mode.json，以后启动直接跳过内置 Chromium。
# 设计目标：保证弱环境一定能打开页面，同时不因一次偶发网络抖动永久降级。
# ---------------------------------------------------------------------------

def _install_key() -> str:
    """安装目录哈希：换目录 / 换机器后旧标记自动失效，避免把旧环境问题带过去。"""
    return hashlib.sha1(str(ROOT).encode("utf-8")).hexdigest()[:8]


def _default_browser_mode() -> dict:
    return {
        "mode": MODE_AUTO,
        "source": "default",
        "choice_made": False,
        "user_choice": "",
        "choice_at": "",
        "choice_source": "",
        "failure_count": 0,
        "last_error": "",
        "last_reason": "",
        "last_category": "",
        "last_checked": "",
        "browser_version": "",
        "install_key": _install_key(),
    }


def load_browser_mode() -> dict:
    """读取浏览器模式；文件损坏 / 安装路径变化 / 环境变量覆盖均安全降级。"""
    state = _default_browser_mode()
    try:
        if BROWSER_MODE_FILE.is_file():
            raw = json.loads(BROWSER_MODE_FILE.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                mode = str(raw.get("mode") or MODE_AUTO).strip().lower()
                if mode in (MODE_AUTO, MODE_BUNDLED, MODE_SYSTEM_DEFAULT):
                    state.update(raw)
                    state["mode"] = mode
    except (OSError, ValueError):
        pass
    if state.get("install_key") != _install_key():
        return _default_browser_mode()
    try:
        state["failure_count"] = max(0, int(state.get("failure_count") or 0))
    except (TypeError, ValueError):
        state["failure_count"] = 0
    state["choice_made"] = bool(state.get("choice_made"))
    env_mode = os.environ.get("GSCD_BROWSER_MODE", "").strip().lower()
    if env_mode in (MODE_AUTO, MODE_BUNDLED, MODE_SYSTEM_DEFAULT):
        state["mode"] = env_mode
        state["source"] = "environment"
    return state


def save_browser_mode(state: dict) -> bool:
    """写回模式标记；save_proj 不可写时只影响降级记忆，不阻断程序。"""
    try:
        BROWSER_MODE_FILE.parent.mkdir(parents=True, exist_ok=True)
        data = dict(state)
        data["install_key"] = _install_key()
        BROWSER_MODE_FILE.write_text(
            json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        return True
    except OSError:
        return False


def reset_browser_mode(reason: str = "manual reset") -> dict:
    """恢复自动检测模式；供 CLI / 后续设置界面调用。"""
    state = _default_browser_mode()
    state["last_reason"] = reason
    state["last_checked"] = time.strftime("%Y-%m-%d %H:%M:%S")
    save_browser_mode(state)
    return state


def classify_browser_error(error, default: str = "local") -> str:
    """把浏览器失败粗分类，决定临时回退还是写永久降级标记。"""
    text = str(error or "").lower()
    network_marks = (
        "timeout", "timed out", "urlopen", "connection", "network", "dns",
        "ssl", "http error", "代理", "下载内置浏览器失败", "查询 chrome",
        "查询版本", "网络", "超时", "无法连接", "远程主机", "分片",
    )
    if any(mark in text for mark in network_marks):
        return "network"
    permission_marks = ("permission", "access is denied", "拒绝访问", "权限")
    if any(mark in text for mark in permission_marks):
        return "permission"
    corrupt_marks = ("bad zip", "corrupt", "not a valid win32", "0xc000007b",
                     "不是有效的 win32", "解压", "损坏")
    if any(mark in text for mark in corrupt_marks):
        return "corrupt"
    return default


def _browser_version_hint() -> str:
    try:
        data = json.loads(VERSION_FILE.read_text(encoding="utf-8"))
        return str(data.get("version") or "")
    except (OSError, ValueError):
        return ""


def record_browser_failure(reason: str, error="", category: str = "") -> dict:
    """记录一次内置 Chromium 失败；按错误类型决定是否永久切到默认浏览器。"""
    state = load_browser_mode()
    # 用户 / 运维显式指定 bundled 时只做本次回退，不改写用户意图
    if state.get("source") == "environment" and state.get("mode") in (
            MODE_BUNDLED, MODE_SYSTEM_DEFAULT):
        return state
    if state.get("mode") == MODE_SYSTEM_DEFAULT:
        return state
    category = (category or classify_browser_error(error)).strip().lower() or "local"
    state["failure_count"] = int(state.get("failure_count") or 0) + 1
    state["last_reason"] = reason
    state["last_error"] = str(error or "")[:500]
    state["last_category"] = category
    state["last_checked"] = time.strftime("%Y-%m-%d %H:%M:%S")
    state["browser_version"] = _browser_version_hint()
    immediate = {"corrupt", "permission", "unsupported", "profile_unwritable"}
    # 网络问题可能是临时抖动，允许一次重试；本地能力 / 启动 / 白屏问题两次即降级。
    limit = NETWORK_FAILURE_LIMIT if category == "network" else 2
    if category in immediate or state["failure_count"] >= limit:
        state["mode"] = MODE_SYSTEM_DEFAULT
        state["source"] = "auto"
    save_browser_mode(state)
    return state


def note_browser_success() -> dict:
    """内置 Chromium 正常打开页面后清零临时失败记录；已永久降级时不自动恢复。"""
    state = load_browser_mode()
    if state.get("mode") == MODE_SYSTEM_DEFAULT:
        return state
    if not state.get("failure_count") and not state.get("last_error"):
        return state
    state["failure_count"] = 0
    state["last_error"] = ""
    state["last_reason"] = ""
    state["last_category"] = ""
    state["last_checked"] = time.strftime("%Y-%m-%d %H:%M:%S")
    save_browser_mode(state)
    return state


def browser_mode_skip_embedded() -> bool:
    return load_browser_mode().get("mode") == MODE_SYSTEM_DEFAULT


def _bundled_executable() -> str:
    """只看工程内置 Chromium；系统 Chrome / Edge 不算“已安装内置浏览器”。"""
    for p in _bundled_candidates():
        if p.is_file():
            return str(p)
    return ""


def should_prompt_browser_choice(mode_state: dict | None = None) -> bool:
    """没有内置 Chromium、且用户尚未做过选择时，需要在终端询问一次。"""
    state = mode_state or load_browser_mode()
    if state.get("source") == "environment":
        return False
    if state.get("choice_made"):
        return False
    if state.get("mode") == MODE_SYSTEM_DEFAULT:
        return False
    return not _bundled_executable()


def record_browser_choice(choice: str) -> dict:
    """记录用户在终端做出的浏览器选择；以后启动不再重复询问。"""
    state = load_browser_mode()
    if choice not in (USER_CHOICE_INSTALL_BROWSER, USER_CHOICE_SYSTEM_DEFAULT):
        return state
    state["choice_made"] = True
    state["user_choice"] = choice
    state["choice_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
    state["choice_source"] = "console"
    state["failure_count"] = 0
    state["last_error"] = ""
    state["last_reason"] = "console choice: " + choice
    state["last_category"] = ""
    state["last_checked"] = state["choice_at"]
    if choice == USER_CHOICE_SYSTEM_DEFAULT:
        state["mode"] = MODE_SYSTEM_DEFAULT
        state["source"] = "user_choice"
    else:
        # 用户已明确同意安装并使用内置 Chromium：后续缺文件时直接补装，不再询问
        state["mode"] = MODE_AUTO
        state["source"] = "user_choice"
    save_browser_mode(state)
    return state


def _browser_choice_lines(selected: int) -> list[str]:
    """终端菜单固定三行；用 [*] / [ ] 明确标出当前选项，不再用单行覆盖。"""
    lines = ["未检测到内置 Chromium，请选择启动方式（↑ / ↓ 选择，回车确认）："]
    for idx, label in enumerate(BROWSER_CHOICE_OPTIONS):
        mark = "[*]" if idx == selected else "[ ]"
        lines.append("  %s %s" % (mark, label))
    return lines


def _console_cursor_info():
    """返回 (光标行号, 控制台列数)；拿不到就返回 None，走无光标定位降级。"""
    if os.name != "nt":
        return None
    try:
        import ctypes
        from ctypes import wintypes

        class COORD(ctypes.Structure):
            _fields_ = [("X", wintypes.SHORT), ("Y", wintypes.SHORT)]

        class SMALL_RECT(ctypes.Structure):
            _fields_ = [("Left", wintypes.SHORT), ("Top", wintypes.SHORT),
                        ("Right", wintypes.SHORT), ("Bottom", wintypes.SHORT)]

        class CONSOLE_SCREEN_BUFFER_INFO(ctypes.Structure):
            _fields_ = [
                ("dwSize", COORD), ("dwCursorPosition", COORD),
                ("wAttributes", wintypes.WORD), ("srWindow", SMALL_RECT),
                ("dwMaximumWindowSize", COORD),
            ]

        kernel32 = ctypes.windll.kernel32
        kernel32.GetStdHandle.argtypes = [wintypes.DWORD]
        kernel32.GetStdHandle.restype = wintypes.HANDLE
        kernel32.GetConsoleScreenBufferInfo.argtypes = [
            wintypes.HANDLE, ctypes.POINTER(CONSOLE_SCREEN_BUFFER_INFO)]
        kernel32.GetConsoleScreenBufferInfo.restype = wintypes.BOOL
        handle = kernel32.GetStdHandle(wintypes.DWORD(-11 & 0xFFFFFFFF))
        info = CONSOLE_SCREEN_BUFFER_INFO()
        if not kernel32.GetConsoleScreenBufferInfo(handle, ctypes.byref(info)):
            return None
        width = int(info.srWindow.Right) - int(info.srWindow.Left) + 1
        return int(info.dwCursorPosition.Y), width
    except Exception:
        return None


def _set_console_cursor(row: int, col: int = 0) -> bool:
    """把光标移到指定控制台缓冲区坐标；失败返回 False，由调用方降级。"""
    if os.name != "nt" or row < 0 or col < 0:
        return False
    try:
        import ctypes
        from ctypes import wintypes

        class COORD(ctypes.Structure):
            _fields_ = [("X", wintypes.SHORT), ("Y", wintypes.SHORT)]

        kernel32 = ctypes.windll.kernel32
        kernel32.GetStdHandle.argtypes = [wintypes.DWORD]
        kernel32.GetStdHandle.restype = wintypes.HANDLE
        kernel32.SetConsoleCursorPosition.argtypes = [wintypes.HANDLE, COORD]
        kernel32.SetConsoleCursorPosition.restype = wintypes.BOOL
        handle = kernel32.GetStdHandle(wintypes.DWORD(-11 & 0xFFFFFFFF))
        return bool(kernel32.SetConsoleCursorPosition(handle, COORD(col, row)))
    except Exception:
        return False


def _read_console_choice():
    """Windows 控制台 ↑/↓ + 回车选择；无控制台或非交互环境返回 None，绝不阻塞。"""
    if os.name != "nt":
        return None
    try:
        import msvcrt
        if not sys.stdin.isatty():
            return None
    except Exception:
        return None

    selected = 0
    lines = _browser_choice_lines(selected)
    try:
        print("", flush=True)
        for line in lines:
            print(line, flush=True)
        pos = _console_cursor_info()
        top_row = None
        if pos and pos[1] >= max(len(line) for line in lines) + 2:
            top_row = max(0, pos[0] - len(lines))

        def redraw():
            current = _browser_choice_lines(selected)
            if top_row is not None and _set_console_cursor(top_row, 0):
                pad = max(len(line) for line in current)
                for line in current:
                    sys.stdout.write(line.ljust(pad) + "\r\n")
                sys.stdout.flush()
            else:
                # 控制台 API 不可用时宁可向下重打一块，也不用 \r 覆盖造成遮挡
                sys.stdout.write("\n" + "\n".join(current) + "\n")
                sys.stdout.flush()

        while True:
            ch = msvcrt.getch()
            if ch in (b"\x00", b"\xe0"):
                key = msvcrt.getch()
                new_selected = selected
                if key in (b"H", b"K"):  # 上箭头 / 左箭头
                    new_selected = 0
                elif key in (b"P", b"M"):  # 下箭头 / 右箭头
                    new_selected = 1
                if new_selected != selected:
                    selected = new_selected
                    redraw()
            elif ch in (b"\r", b"\n"):
                if top_row is not None:
                    _set_console_cursor(top_row + len(lines), 0)
                return selected + 1
            elif ch in (b"1", b"2"):
                if selected != int(ch) - 1:
                    selected = int(ch) - 1
                    redraw()
    except (KeyboardInterrupt, OSError):
        print("", flush=True)
        return None
    except Exception:
        print("", flush=True)
        return None


def prompt_browser_choice() -> str:
    """终端询问一次，返回用户选择值；无法交互时返回空串，不写标记。"""
    number = _read_console_choice()
    if number == 1:
        state = record_browser_choice(USER_CHOICE_INSTALL_BROWSER)
        print("[浏览器] 已选择：Chromium 无头浏览器（安装并使用）；以后启动不再询问", file=sys.stderr)
        return state.get("user_choice", "")
    if number == 2:
        state = record_browser_choice(USER_CHOICE_SYSTEM_DEFAULT)
        print("[浏览器] 已选择：使用系统默认浏览器；以后启动不再询问", file=sys.stderr)
        return state.get("user_choice", "")
    return ""


def check_capability(exe: str = "", timeout: int = CAPABILITY_TIMEOUT_SECONDS) -> dict:
    """用临时 profile + 无头 dump-dom 检测 Chromium 是否真的能启动并渲染页面。"""
    src = ""
    if not exe:
        exe, src = resolve()
    if not exe or not Path(exe).is_file():
        return {"ok": False, "error": "未找到可执行的 Chromium", "category": "missing"}
    probe_html = "<html><body>%s</body></html>" % CAPABILITY_PROBE_TOKEN
    data_url = "data:text/html," + urllib.parse.quote(probe_html, safe="")
    try:
        prof = tempfile.mkdtemp(prefix="gscd-browser-probe-")
    except OSError as exc:
        return {"ok": False, "error": "无法创建浏览器检测目录：%s" % exc,
                "category": "profile_unwritable"}
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    last_error = "未知检测失败"
    try:
        for headless_flag in ("--headless=new", "--headless"):
            args = [
                exe, headless_flag,
                "--user-data-dir=" + prof,
                "--no-first-run",
                "--no-default-browser-check",
                "--disable-gpu",
                "--disable-background-networking",
                "--disable-component-update",
                "--disable-extensions",
                "--noerrdialogs",
                "--dump-dom", data_url,
            ]
            try:
                r = subprocess.run(
                    args, cwd=str(Path(exe).parent), creationflags=flags,
                    stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE, text=True, encoding="utf-8",
                    errors="ignore", timeout=timeout,
                )
                if r.returncode == 0 and CAPABILITY_PROBE_TOKEN in (r.stdout or ""):
                    return {"ok": True, "path": exe, "source": src,
                            "category": "", "error": ""}
                last_error = "Chromium 检测未返回预期页面（退出码 %s）" % r.returncode
            except subprocess.TimeoutExpired:
                last_error = "Chromium 检测超时（%s 秒）" % timeout
            except PermissionError as exc:
                return {"ok": False, "error": "Chromium 检测被拒绝访问：%s" % exc,
                        "category": "permission", "path": exe, "source": src}
            except OSError as exc:
                return {"ok": False, "error": "Chromium 检测无法启动：%s" % exc,
                        "category": classify_browser_error(exc, "launch"),
                        "path": exe, "source": src}
    finally:
        shutil.rmtree(prof, ignore_errors=True)
    return {"ok": False, "error": last_error, "category": "capability",
            "path": exe, "source": src}


# ---------------------------------------------------------------------------
# v1.53.0：Chrome 下载代理配置 / 版本查询 / 分片下载
# ---------------------------------------------------------------------------

def _load_chrome_proxy() -> dict:
    """读取 Chrome 下载代理配置（与 config.py 同源同优先级，但零依赖）。

    环境变量：
      GSCD_UPDATE_BASE_URL        覆盖 base_url（本地联调代理时指向 127.0.0.1:3000）
      GSCD_UPDATE_DISABLE_PROXY=1 关闭全部代理（兼容自动更新的总开关）
      GSCD_CHROME_DISABLE_PROXY=1 仅关闭 Chrome 代理，回退官方直连
    """
    data = dict(_CHROME_DEFAULTS)
    base = "https://www.winvpet.top"
    update_enabled = True
    try:
        raw = json.loads(UPDATE_CONFIG_FILE.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            for key in _CHROME_DEFAULTS:
                if key in raw and raw[key] is not None:
                    data[key] = raw[key]
            base = str(raw.get("base_url") or base).rstrip("/")
            update_enabled = bool(raw.get("enabled", True))
    except (OSError, ValueError):
        pass
    env_base = os.environ.get("GSCD_UPDATE_BASE_URL", "").strip()
    if env_base:
        base = env_base.rstrip("/")
    data["base_url"] = base
    if (not update_enabled
            or os.environ.get("GSCD_UPDATE_DISABLE_PROXY") == "1"
            or os.environ.get("GSCD_CHROME_DISABLE_PROXY") == "1"):
        data["chrome_proxy_enabled"] = False
    try:
        data["_timeout"] = max(10, int(data["chrome_timeout_seconds"]))
    except (TypeError, ValueError):
        data["_timeout"] = 30
    return data


def _query_proxy_latest(cfg: dict, version: str) -> dict:
    """通过自建代理查询版本与本站下载地址；失败由调用方决定回退。"""
    url = "%s%s" % (cfg["base_url"], cfg["chrome_latest_path"])
    if version:
        url += "?version=" + urllib.parse.quote(version, safe="")
    req = urllib.request.Request(url, headers={
        "User-Agent": UA,
        "Accept": "application/json",
    })
    with urllib.request.urlopen(req, timeout=cfg["_timeout"]) as r:
        payload = json.loads(r.read().decode("utf-8"))
    v = str(payload.get("version") or "").strip()
    dl = str(payload.get("download_url") or "").strip()
    if not v or not dl:
        raise ValueError("代理返回缺少 version / download_url")
    proxy = payload.get("proxy") or {}
    chunk = _as_int(proxy.get("chunk_bytes"))
    return {
        "version": v,
        "download_url": dl,
        "size": _as_int(payload.get("size")),
        "chunk": chunk if chunk > 0 else 2 * 1024 * 1024,
        "mode": str(proxy.get("mode") or "stream"),
        "via": "proxy",
        "source": dl,
    }


def _query_official_latest(version: str) -> dict:
    """回退链路：直连官方 CFT 索引查稳定版与官方 CDN 下载地址（旧行为）。"""
    with urllib.request.urlopen(CFT_INDEX, timeout=25) as r:
        meta = json.loads(r.read().decode("utf-8"))
    stable = meta["channels"]["Stable"]
    v = (version or str(stable["version"])).strip()
    if version:
        url = "%s/%s/win64/%s" % (CFT_PUBLIC_BASE, v, CHROME_ZIP_NAME)
    else:
        url = next(x["url"] for x in stable["downloads"]["chrome"]
                   if x["platform"] == "win64")
    return {
        "version": v,
        "download_url": url,
        "size": 0,
        "chunk": 4 * 1024 * 1024,
        "mode": "direct",
        "via": "direct",
        "source": url,
    }


def _download_zip(info: dict, cfg: dict, progress) -> Path:
    """按 Range / Content-Range 循环续取完整 ZIP，带 .part/.meta 断点续传。

    - 代理每次只回 2MB 的 206 分片，客户端按 Content-Range 推进偏移直到 total；
    - 若上游忽略 Range 返回 200 整包（无 Content-Range），流式写完整个包后结束；
    - 账本记录 version / url / total / done，来源不一致时不复用旧分片，
      绝不把代理与直连两个来源的字节拼接到一起。
    """
    dl = BROWSER_DIR / ".download"
    dl.mkdir(parents=True, exist_ok=True)
    zip_path = dl / CHROME_ZIP_NAME
    part = dl / (CHROME_ZIP_NAME + ".part")
    meta = dl / (CHROME_ZIP_NAME + ".meta")
    url = info["download_url"]
    version = info["version"]
    total = int(info["size"] or 0)
    chunk = max(64 * 1024, int(info["chunk"]))
    timeout = max(60, int(cfg["_timeout"]) * 3)  # 单片 2MB 经代理可能较慢，单独放宽

    # ---- 断点续传账本：版本 / 地址 / 总大小三者完全一致才复用 ----
    done = 0
    if part.is_file() and meta.is_file():
        try:
            m = json.loads(meta.read_text(encoding="utf-8"))
            if (m.get("version") == version and m.get("url") == url
                    and int(m.get("total") or 0) == total):
                done = part.stat().st_size
        except (OSError, ValueError):
            done = 0
    if total and done > total:
        done = 0
    if total and done == total:
        progress("  检测到上次已下载完成，跳过下载")
        part.replace(zip_path)
        meta.unlink(missing_ok=True)
        return zip_path
    if done == 0 and part.is_file():
        part.unlink(missing_ok=True)  # 账本不匹配：残留分片绝不拼接
    if done:
        progress("  断点续传：从 %.1f MB 继续" % (done / 1048576))

    def save_meta(n: int) -> None:
        meta.write_text(json.dumps({
            "version": version, "url": url, "total": total, "done": n,
        }, ensure_ascii=False), encoding="utf-8")

    def report(n: int) -> None:
        if total and (n >= total or n % (10 * 1024 * 1024) < chunk):
            progress("  已下载 %.1f / %.1f MB" % (n / 1048576, total / 1048576))
        elif not total and n % (20 * 1024 * 1024) < READ_BLOCK:
            progress("  已下载 %.1f MB" % (n / 1048576))

    while True:
        if total and done >= total:
            break
        if total:
            end = min(done + chunk - 1, total - 1)
            rng = "bytes=%d-%d" % (done, end)
        else:
            rng = "bytes=%d-" % done
        req = urllib.request.Request(url, headers={
            "User-Agent": UA,
            "Range": rng,
            "Accept": "application/octet-stream",
            "Accept-Encoding": "identity",
        })
        try:
            resp = urllib.request.urlopen(req, timeout=timeout)
        except urllib.error.HTTPError as e:
            if e.code == 416 and total:
                break  # 上游认为区间已完成
            raise

        with resp:
            cr = resp.headers.get("Content-Range")
            m = CONTENT_RANGE_RE.search(cr or "")
            if m:
                s, e, t = int(m.group(1)), int(m.group(2)), int(m.group(3))
                if not total:
                    total = t
                if s > done:
                    raise IOError("分片起点不连续：期望 %d，上游返回 %d" % (done, s))
                skip = done - s
                want = max(0, e - done + 1)
                before = done
                with open(part, "ab") as f:
                    remaining = skip + want
                    while remaining > 0:
                        b = resp.read(min(READ_BLOCK, remaining))
                        if not b:
                            break
                        remaining -= len(b)
                        if skip:
                            drop = min(skip, len(b))
                            b = b[drop:]
                            skip -= drop
                        if b:
                            f.write(b)
                            done += len(b)
                if done == before:
                    raise IOError("分片未返回任何数据（Range %s）" % rng)
                save_meta(done)
                report(done)
                if done < total:
                    continue
                break

            # 上游忽略 Range 返回整包（无 Content-Range）：无法续传，重头流式落盘
            if done:
                progress("  上游不支持 Range，重新开始完整下载")
                done = 0
                open(part, "wb").close()
            with open(part, "ab") as f:
                while True:
                    b = resp.read(READ_BLOCK)
                    if not b:
                        break
                    f.write(b)
                    done += len(b)
            if not total:
                total = done
            save_meta(done)
            report(done)
            break

    final = part.stat().st_size
    if total and final != total:
        raise IOError("下载不完整：%d / %d 字节（分片已保留，下次自动续传）" % (final, total))
    part.replace(zip_path)
    meta.unlink(missing_ok=True)
    return zip_path


def ensure_downloaded(progress=print, version: str = "") -> dict:
    """下载并解包 Chrome for Testing 稳定版到 ``browser/``。

    幂等：已有可用浏览器时直接返回。``version`` 可指定版本（代理会带
    ``?version=``）；留空则取官方最新 Stable。下载中断时保留 ``.download``
    里的 ``.part/.meta``，下次自动续传，不会留下半解压的目录。
    """
    exe, src = resolve()
    if exe and src == "bundled":
        return {"ok": True, "path": exe, "source": "bundled", "note": "内置浏览器已存在"}
    if platform_compat.IS_MAC:
        return {"ok": False,
                "error": "macOS 不支持内置 Chromium，请使用系统默认浏览器（Safari / Chrome / Edge 均可）"}
    cfg = _load_chrome_proxy()
    info = None
    proxy_err = ""
    if cfg.get("chrome_proxy_enabled"):
        try:
            progress("正在通过自建代理查询 Chrome for Testing 版本…")
            info = _query_proxy_latest(cfg, version)
            progress("  代理返回版本 %s：%s" % (info["version"], info["download_url"]))
        except Exception as e:  # noqa: BLE001 - 代理失败要按配置回退，不直接抛给用户
            proxy_err = str(e)
            progress("  自建代理不可用：%s" % e)

    if info is None:
        if not cfg.get("chrome_fallback_direct"):
            return {"ok": False, "error": "自建代理不可用且未开启直连回退：%s"
                                          % (proxy_err or "代理已禁用")}
        progress("正在回退查询官方 Chrome for Testing 版本索引…")
        try:
            official = _query_official_latest(version)
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "error": "查询 Chrome 版本失败：%s" % e}
        # 关键：官方索引只是几 KB 的小 JSON，国内通常可达；拿到版本号后
        # 再试一次「带 version 的代理查询」——代理此时无需访问 github.io 索引，
        # 206MB 的 ZIP 下载仍可走国内站点，不让查索引失败把整包拖回直连。
        if cfg.get("chrome_proxy_enabled") and proxy_err:
            try:
                progress("  已取得版本 %s，重试代理下载地址…" % official["version"])
                info = _query_proxy_latest(cfg, official["version"])
                progress("  代理下载地址可用：%s" % info["download_url"])
            except Exception as e2:  # noqa: BLE001
                progress("  代理仍不可用（%s），改用官方直连下载" % e2)
                info = official
        else:
            info = official

    try:
        size_mb = (info["size"] or 215816316) / 1048576
        progress("正在下载内置 Chromium %s（约 %.0f MB，仅首次需要）…"
                 % (info["version"], size_mb))
        zip_path = _download_zip(info, cfg, progress)
    except Exception as e:  # noqa: BLE001
        if info["via"] == "proxy" and cfg.get("chrome_fallback_direct"):
            progress("  代理下载失败（%s），回退官方直连…" % e)
            try:
                info = _query_official_latest(version)
                zip_path = _download_zip(info, cfg, progress)
            except Exception as e2:  # noqa: BLE001
                return {"ok": False,
                        "error": "下载内置浏览器失败：%s（直连回退亦失败：%s）" % (e, e2)}
        else:
            return {"ok": False, "error": "下载内置浏览器失败：%s" % e}

    try:
        progress("正在解压…")
        with zipfile.ZipFile(zip_path) as z:
            z.extractall(BROWSER_DIR)
        zip_path.unlink(missing_ok=True)
        VERSION_FILE.write_text(json.dumps({
            "version": info["version"],
            "source": info["source"],
            "via": info["via"],
            "size": info["size"],
        }, ensure_ascii=False, indent=2), encoding="utf-8")
        exe2, src2 = resolve()
        if not exe2 or src2 != "bundled":
            return {"ok": False, "error": "解压后未找到 chrome.exe，请检查 browser/ 目录"}
        progress("内置 Chromium %s 就绪：%s" % (info["version"], exe2))
        return {
            "ok": True, "path": exe2, "source": "bundled",
            "version": info["version"], "via": info["via"],
        }
    except Exception as exc:  # noqa: BLE001 - 下载失败要给出可操作提示
        return {"ok": False, "error": "下载内置浏览器失败：%s" % exc}


# ---------------------------------------------------------------------------
# 启动 / 状态 / CLI（以下逻辑保持不变）
# ---------------------------------------------------------------------------

def _preferred_monitor_geometry(prefer: str):
    """返回目标显示器的 ``(x, y, w, h)`` 物理像素（虚拟桌面坐标）。

    这是「按显示器角色硬性指定」的定位方式，供环境变量强制覆盖的高级场景使用
    （例如 DLSS 5 整屏捕获要把播放器固定在副屏）。日常使用请走 launch() 的
    默认路径——按用户在设置里选的显示器设备名定位，默认主显示器。
    可用环境变量 ``GSCD_BROWSER_MONITOR`` 覆盖：
      （不设置）       : 用持久化选择，默认主显示器
      terminal         : 跟随服务终端所在显示器，拿不到终端时回退主显示器
      secondary        : 优先副显示器，没有则退回主显示器
      primary          : 强制主显示器
      auto             : 第一枚举到的显示器
      off              : 不指定位置，沿用 Chrome 默认
    """
    if os.name != "nt":
        return None
    try:
        import ctypes
        from ctypes import wintypes

        class RECT(ctypes.Structure):
            _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long),
                        ("right", ctypes.c_long), ("bottom", ctypes.c_long)]

        class MONITORINFO(ctypes.Structure):
            _fields_ = [("cbSize", wintypes.DWORD), ("rcMonitor", RECT),
                        ("rcWork", RECT), ("dwFlags", wintypes.DWORD)]

        u = ctypes.windll.user32
        CB = ctypes.WINFUNCTYPE(ctypes.c_int, ctypes.c_ulonglong,
                                ctypes.c_ulonglong, ctypes.POINTER(RECT),
                                ctypes.c_ulonglong)
        found = []

        def cb(hmon, hdc, lprc, data):
            mi = MONITORINFO()
            mi.cbSize = ctypes.sizeof(MONITORINFO)
            u.GetMonitorInfoW(hmon, ctypes.byref(mi))
            r = mi.rcMonitor
            found.append((r.left, r.top, r.right - r.left, r.bottom - r.top,
                          bool(mi.dwFlags & 1)))
            return 1

        u.EnumDisplayMonitors(0, 0, CB(cb), 0)
        if not found:
            return None
        if prefer == "secondary":
            for mo in found:
                if not mo[4]:
                    return mo[:4]
        elif prefer == "primary":
            for mo in found:
                if mo[4]:
                    return mo[:4]
        return found[0][:4]
    except Exception:
        return None


def _console_monitor_geometry():
    """返回「服务终端窗口所在显示器」的 (x, y, w, h) 物理像素。

    启动链路是「一键启动.bat → run.py → 打开浏览器」：run.py 作为 bat 的
    子进程继承同一个控制台，所以本进程 GetConsoleWindow() 拿到的 HWND 就是
    用户眼前那个跑服务的终端窗口。再用 MonitorFromWindow 定位它所在的显示器，
    浏览器窗口就会跟着终端走——终端在副屏就开在副屏，在主屏就开在主屏。

    若以无控制台方式启动（如 pythonw、第三方启动器隐藏了控制台）拿不到 HWND，
    返回 None，由调用方回退到主显示器，保证一定能开出一个可见窗口。
    """
    if os.name != "nt":
        return None
    try:
        import ctypes
        from ctypes import wintypes

        class RECT(ctypes.Structure):
            _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long),
                        ("right", ctypes.c_long), ("bottom", ctypes.c_long)]

        class MONITORINFO(ctypes.Structure):
            _fields_ = [("cbSize", wintypes.DWORD), ("rcMonitor", RECT),
                        ("rcWork", RECT), ("dwFlags", wintypes.DWORD)]

        hwnd = ctypes.windll.kernel32.GetConsoleWindow()
        if not hwnd:
            return None
        u = ctypes.windll.user32
        hmon = u.MonitorFromWindow(hwnd, 2)  # MONITOR_DEFAULTTONEAREST
        if not hmon:
            return None
        mi = MONITORINFO()
        mi.cbSize = ctypes.sizeof(MONITORINFO)
        if not u.GetMonitorInfoW(hmon, ctypes.byref(mi)):
            return None
        r = mi.rcMonitor
        return (r.left, r.top, r.right - r.left, r.bottom - r.top)
    except Exception:
        return None


def _maximize_process_window(pid: int, timeout_seconds: float = 12.0) -> bool:
    """等待并最大化本次启动的 Chromium 可见窗口；按显示器工作区最大化，保留任务栏。"""
    if os.name != "nt" or not pid:
        return False
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        SW_MAXIMIZE = 3
        enum_proc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        deadline = time.time() + timeout_seconds
        while time.time() < deadline:
            hits = []

            def on_window(hwnd, _lparam):
                try:
                    process_id = wintypes.DWORD()
                    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(process_id))
                    if int(process_id.value) != int(pid):
                        return True
                    cls = ctypes.create_unicode_buffer(128)
                    user32.GetClassNameW(hwnd, cls, 128)
                    if cls.value not in CHROME_WINDOW_CLASSES:
                        return True
                    if not user32.IsWindowVisible(hwnd):
                        return True
                    hits.append(hwnd)
                except Exception:
                    pass
                return True

            user32.EnumWindows(enum_proc(on_window), 0)
            for hwnd in hits:
                try:
                    if user32.ShowWindow(hwnd, SW_MAXIMIZE):
                        return True
                except Exception:
                    pass
            time.sleep(0.2)
        return False
    except Exception:
        return False


def _maximize_window_async(pid: int) -> None:
    """窗口可能晚于 Popen 出现，用后台线程等待并最大化，不阻塞启动流程。"""
    if os.name != "nt" or not pid:
        return
    threading.Thread(target=_maximize_process_window, args=(pid,), daemon=True).start()


def launch(url: str, port: int) -> dict:
    """启动（或复用）独立应用窗口；返回 ``{ok, pid, source, note}``。"""
    exe, src = resolve()
    if not exe:
        hint = ("请安装任意现代浏览器（系统默认浏览器即可）"
                if platform_compat.IS_MAC else "请运行工程根目录的「下载内置浏览器.bat」")
        return {"ok": False, "error": "未找到可用的 Chromium，" + hint,
                "category": "missing"}

    prof = profile_dir()
    try:
        prof.mkdir(parents=True, exist_ok=True)
    except Exception:
        pass
    # v1.59.1：首次使用先完成 profile 初始化，再打开可见应用窗口，
    # 避免 Chrome 把初始化与首次导航挤在同一次启动导致 about:blank 白屏
    _ensure_profile_initialized(exe, prof)

    args = [
        exe,
        "--app=" + url,
        # 启动即按当前显示器工作区最大化；Windows 下另有窗口 API 兜底
        "--start-maximized",
        "--user-data-dir=" + str(prof),
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-default-apps",
        "--disable-background-networking",
        "--disable-component-update",
        # Chrome for Testing 专属：去掉顶部「仅用于自动化测试，请下载正式版 Chrome」提示条。
        # 见 crbug 1476789 / GoogleChromeLabs/chrome-for-testing#56，2023-11 起在 CfT 生效。
        "--disable-infobars",
        # 其余首启/推广类横条一并抑制，避免窗口顶部冒出任何浏览器自带区域
        "--disable-search-engine-choice-screen",
        "--disable-sync",
        "--disable-features=Translate,MediaRouter,OptimizationHints,ChromeWhatsNewUI,"
        "PrivacySandboxSettings4,AutofillServerCommunication,PasswordManagerOnboarding",
        "--noerrdialogs",
    ]
    # 多显示器定位策略（v1.56.0）：默认读取用户在「设置」对话框里选择的显示器，
    # 选择持久化到 save_proj/data/display_settings.json，未设置时为主显示器——
    # 这样窗口开在哪块屏由用户决定，与终端窗口所在屏无关。
    # 环境变量 GSCD_BROWSER_MONITOR 仅供高级场景强制覆盖：
    #   （不设置）    : 用持久化的选择，默认主显示器
    #   terminal     : 跟随服务终端所在显示器（历史需求，可显式指定）
    #   secondary    : 强制副显示器（DLSS 5 整屏捕获场景）
    #   primary      : 强制主显示器
    #   auto         : 第一枚举到的显示器
    #   off          : 不指定位置，沿用 Chrome 默认
    mon_pref = (os.environ.get("GSCD_BROWSER_MONITOR", "") or "").strip().lower()
    geo = None
    if mon_pref == "terminal":
        geo = _console_monitor_geometry()
    elif mon_pref in ("primary", "secondary", "auto"):
        geo = _preferred_monitor_geometry(mon_pref)
    elif mon_pref != "off":
        # 默认路径：按用户选择的显示器设备名取几何，保证设置里改了就生效
        try:
            from app.core import display_settings

            geo = display_settings.geometry_of(display_settings.load_target_id())
        except Exception:  # noqa: BLE001 - 独立运行 / 模块不可用时不阻断启动
            geo = None
        if geo is None:
            geo = _preferred_monitor_geometry("primary")
    if geo:
        mx, my, mw, mh = geo
        args.append("--window-size=%d,%d" % (mw, mh))
        args.append("--window-position=%d,%d" % (mx, my))
    else:
        args.append("--window-size=1360,860")
    flags = 0
    if os.name == "nt":
        flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    try:
        proc = subprocess.Popen(
            args, cwd=str(Path(exe).parent), creationflags=flags, close_fds=True,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
    except PermissionError as exc:
        return {"ok": False, "error": "启动浏览器失败：%s" % exc, "category": "permission"}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": "启动浏览器失败：%s" % exc,
                "category": classify_browser_error(exc, "launch")}
    _maximize_window_async(proc.pid)
    # Windows 任务栏托盘「退出」据此只结束本次启动的浏览器进程树
    if os.name == "nt":
        try:
            BROWSER_PID_FILE.parent.mkdir(parents=True, exist_ok=True)
            BROWSER_PID_FILE.write_text(
                json.dumps({"pid": proc.pid, "started_at": time.strftime("%Y-%m-%d %H:%M:%S")}),
                encoding="utf-8",
            )
        except Exception:
            pass

    note = "内置独立 Chromium" if src == "bundled" else "系统 Chromium（独立配置目录，不污染用户浏览器）"
    return {"ok": True, "pid": proc.pid, "source": src, "note": note, "path": exe}


def status() -> dict:
    exe, src = resolve()
    ver, via = "", ""
    if VERSION_FILE.is_file():
        try:
            d = json.loads(VERSION_FILE.read_text(encoding="utf-8"))
            ver = d.get("version", "")
            via = d.get("via", "")
        except Exception:
            pass
    mode_state = load_browser_mode()
    return {
        "ok": bool(exe), "path": exe, "source": src,
        "version": ver, "via": via, "profile": str(profile_dir()),
        "bundled": src == "bundled",
        "mode": mode_state.get("mode", MODE_AUTO),
        "mode_file": str(BROWSER_MODE_FILE),
        "mode_reason": mode_state.get("last_reason", ""),
        "choice_made": bool(mode_state.get("choice_made")),
        "user_choice": mode_state.get("user_choice", ""),
    }


def _cli() -> int:
    args = sys.argv[1:]
    version = ""
    for a in args:
        if a.startswith("--version="):
            version = a.split("=", 1)[1].strip()
    if "--download" in args:
        r = ensure_downloaded(version=version)
        print(json.dumps(r, ensure_ascii=False, indent=2))
        return 0 if r.get("ok") else 1
    if "--status" in args:
        print(json.dumps(status(), ensure_ascii=False, indent=2))
        return 0
    if "--reset-mode" in args:
        print(json.dumps(reset_browser_mode("cli reset"), ensure_ascii=False, indent=2))
        return 0
    if "--mode" in args:
        wanted = ""
        for a in args:
            if a.startswith("--mode="):
                wanted = a.split("=", 1)[1].strip().lower()
        if wanted:
            if wanted not in (MODE_AUTO, MODE_BUNDLED, MODE_SYSTEM_DEFAULT):
                print("invalid mode: " + wanted, file=sys.stderr)
                return 2
            state = load_browser_mode()
            state["mode"] = wanted
            state["source"] = "cli"
            state["choice_made"] = True
            state["user_choice"] = (USER_CHOICE_SYSTEM_DEFAULT if wanted == MODE_SYSTEM_DEFAULT
                                    else USER_CHOICE_INSTALL_BROWSER)
            state["choice_source"] = "cli"
            state["choice_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
            state["failure_count"] = 0
            state["last_error"] = ""
            state["last_reason"] = "cli set " + wanted
            state["last_checked"] = state["choice_at"]
            save_browser_mode(state)
        print(json.dumps(load_browser_mode(), ensure_ascii=False, indent=2))
        return 0
    if "--check" in args:
        r = check_capability()
        print(json.dumps(r, ensure_ascii=False, indent=2))
        return 0 if r.get("ok") else 1
    # CLI 直跑时包上下文不一定存在，手动把 passion/ 加进 sys.path
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    from app import config  # noqa: E402
    r = launch("http://127.0.0.1:%d/" % config.PORT, config.PORT)
    print(json.dumps(r, ensure_ascii=False, indent=2))
    return 0 if r.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(_cli())
