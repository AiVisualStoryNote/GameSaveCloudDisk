# -*- coding: utf-8 -*-
"""内置独立 Chromium 启动器（v1.45.0）。

为什么不是字面意义的 ``--headless``：真正的 headless 没有可见窗口，既不能播放
视频、也没有可捕获的画面，Windows 窗口滤镜更无从附着。这里采用 Chrome 的
**应用窗口模式**（``--app=``）：无地址栏、无标签栏、无浏览器菜单，独立进程、
独立配置目录、独立任务栏图标，视觉与行为就是一个 Windows 应用，同时具备完整
GPU 合成能力，正好是滤镜需要的「独立可管理的打开方式」。

优先级：
  1. 工程内 ``browser/chrome-win64/chrome.exe``（通过 ``下载内置浏览器.bat`` 获取）
  2. 系统已安装的 Chrome / Edge（同样用独立配置目录启动，不污染用户浏览器）
  3. 都没有 → 返回明确错误，由界面提示运行下载脚本

下载源为 Chrome for Testing 官方稳定版（Google 官方 CDN），不含任何第三方改包。
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import urllib.request
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
BROWSER_DIR = ROOT / "browser"
VERSION_FILE = BROWSER_DIR / "version.json"

CFT_INDEX = "https://googlechromelabs.github.io/chrome-for-testing/last-known-good-versions-with-downloads.json"

_SYSTEM_CANDIDATES = (
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
)


def _bundled_candidates() -> list[Path]:
    return [
        BROWSER_DIR / "chrome-win64" / "chrome.exe",
        BROWSER_DIR / "chrome.exe",
    ]


def resolve() -> tuple[str, str]:
    """返回 ``(可执行文件路径, 来源)``；找不到返回 ``("", "")``。"""
    for p in _bundled_candidates():
        if p.is_file():
            return str(p), "bundled"
    for p in _SYSTEM_CANDIDATES:
        if Path(p).is_file():
            return p, "system"
    # PATH 兜底（便携版 / 用户自定义安装位置）
    for name in ("chrome.exe", "msedge.exe"):
        hit = shutil.which(name)
        if hit:
            return hit, "system"
    return "", ""


def profile_dir() -> Path:
    base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    return Path(base) / "GameSaveCloudDisk" / "browser-profile"


def ensure_downloaded(progress=print) -> dict:
    """下载并解包 Chrome for Testing 稳定版到 ``browser/``。

    幂等：已有可用浏览器时直接返回。下载中断时保留 ``.download`` 里的临时文件，
    下次继续覆盖写，不会留下半解压的目录。
    """
    exe, src = resolve()
    if exe and src == "bundled":
        return {"ok": True, "path": exe, "source": "bundled", "note": "内置浏览器已存在"}

    try:
        progress("正在查询 Chrome for Testing 稳定版…")
        with urllib.request.urlopen(CFT_INDEX, timeout=25) as r:
            meta = json.loads(r.read().decode("utf-8"))
        stable = meta["channels"]["Stable"]
        version = stable["version"]
        url = next(x["url"] for x in stable["downloads"]["chrome"] if x["platform"] == "win64")

        BROWSER_DIR.mkdir(parents=True, exist_ok=True)
        dl = BROWSER_DIR / ".download"
        dl.mkdir(exist_ok=True)
        zip_path = dl / "chrome-win64.zip"
        progress("正在下载内置 Chromium %s（约 150 MB，仅首次需要）…" % version)
        req = urllib.request.Request(url, headers={"User-Agent": "GameSaveCloudDisk/1.45"})
        with urllib.request.urlopen(req, timeout=60) as r, open(zip_path, "wb") as f:
            total = int(r.headers.get("Content-Length") or 0)
            done = 0
            while True:
                chunk = r.read(1024 * 512)
                if not chunk:
                    break
                f.write(chunk)
                done += len(chunk)
                if total and done % (1024 * 1024 * 20) < 1024 * 512:
                    progress("  已下载 %.1f / %.1f MB" % (done / 1048576, total / 1048576))
        progress("正在解压…")
        with zipfile.ZipFile(zip_path) as z:
            z.extractall(BROWSER_DIR)
        zip_path.unlink(missing_ok=True)
        VERSION_FILE.write_text(
            json.dumps({"version": version, "source": url}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        exe2, src2 = resolve()
        if not exe2 or src2 != "bundled":
            return {"ok": False, "error": "解压后未找到 chrome.exe，请检查 browser/ 目录"}
        progress("内置 Chromium %s 就绪：%s" % (version, exe2))
        return {"ok": True, "path": exe2, "source": "bundled", "version": version}
    except Exception as exc:  # noqa: BLE001 - 下载失败要给出可操作提示
        return {"ok": False, "error": "下载内置浏览器失败：%s" % exc}


def _preferred_monitor_geometry(prefer: str):
    """返回目标显示器的 ``(x, y, w, h)`` 物理像素（虚拟桌面坐标）。

    DLSS 5 全屏滤镜需要把播放器固定在一块屏幕上做整屏捕获；双显示器环境下
    默认放到「非主显示器」，这样主显示器可以照常做别的事、摄像头/滤镜只对准
    副屏。可用环境变量 ``GSCD_BROWSER_MONITOR`` 覆盖：
      secondary（默认）: 优先副显示器，没有则退回主显示器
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
            for m in found:
                if not m[4]:
                    return m[:4]
        elif prefer == "primary":
            for m in found:
                if m[4]:
                    return m[:4]
        return found[0][:4]
    except Exception:
        return None


def launch(url: str, port: int) -> dict:
    """启动（或复用）独立应用窗口；返回 ``{ok, pid, source, note}``。"""
    exe, src = resolve()
    if not exe:
        return {"ok": False, "error": "未找到可用的 Chromium，请运行工程根目录的「下载内置浏览器.bat」"}

    prof = profile_dir()
    try:
        prof.mkdir(parents=True, exist_ok=True)
    except Exception:
        pass

    args = [
        exe,
        "--app=" + url,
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
    # 多显示器：默认把应用窗口开在副显示器，配合 DLSS 5 的整屏捕获，
    # 主显示器留给日常使用。单显示器环境会自动退回主屏。
    mon_pref = (os.environ.get("GSCD_BROWSER_MONITOR", "secondary") or "secondary").strip().lower()
    geo = _preferred_monitor_geometry(mon_pref) if mon_pref in ("primary", "secondary", "auto") else None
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
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": "启动浏览器失败：%s" % exc}

    note = "内置独立 Chromium" if src == "bundled" else "系统 Chromium（独立配置目录，不污染用户浏览器）"
    return {"ok": True, "pid": proc.pid, "source": src, "note": note, "path": exe}


def status() -> dict:
    exe, src = resolve()
    ver = ""
    if VERSION_FILE.is_file():
        try:
            ver = json.loads(VERSION_FILE.read_text(encoding="utf-8")).get("version", "")
        except Exception:
            pass
    return {
        "ok": bool(exe), "path": exe, "source": src,
        "version": ver, "profile": str(profile_dir()),
        "bundled": src == "bundled",
    }


def _cli() -> int:
    args = sys.argv[1:]
    if "--download" in args:
        r = ensure_downloaded()
        print(json.dumps(r, ensure_ascii=False, indent=2))
        return 0 if r.get("ok") else 1
    if "--status" in args:
        print(json.dumps(status(), ensure_ascii=False, indent=2))
        return 0
    # CLI 直跑时包上下文不一定存在，手动把 passion/ 加进 sys.path
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    from app import config  # noqa: E402
    r = launch("http://127.0.0.1:%d/" % config.PORT, config.PORT)
    print(json.dumps(r, ensure_ascii=False, indent=2))
    return 0 if r.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(_cli())
