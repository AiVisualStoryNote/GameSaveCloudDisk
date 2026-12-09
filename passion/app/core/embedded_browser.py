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

import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
BROWSER_DIR = ROOT / "browser"
VERSION_FILE = BROWSER_DIR / "version.json"
# 首次 profile 预热标记：写进独立配置目录，只表示"本工具已完成一次完整启动初始化"
PROFILE_READY_MARK = ".gscd-profile-ready"
WARMUP_TIMEOUT_SECONDS = 25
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


def _as_int(value) -> int:
    try:
        n = int(value)
        return n if n > 0 else 0
    except (TypeError, ValueError):
        return 0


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
    """独立配置目录；GSCD_BROWSER_PROFILE_DIR 可覆盖，便于隔离复现首次启动。"""
    override = os.environ.get("GSCD_BROWSER_PROFILE_DIR", "").strip()
    if override:
        return Path(override).expanduser()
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
    # v1.59.1：首次使用先完成 profile 初始化，再打开可见应用窗口，
    # 避免 Chrome 把初始化与首次导航挤在同一次启动导致 about:blank 白屏
    _ensure_profile_initialized(exe, prof)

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
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": "启动浏览器失败：%s" % exc}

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
    return {
        "ok": bool(exe), "path": exe, "source": src,
        "version": ver, "via": via, "profile": str(profile_dir()),
        "bundled": src == "bundled",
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
    # CLI 直跑时包上下文不一定存在，手动把 passion/ 加进 sys.path
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    from app import config  # noqa: E402
    r = launch("http://127.0.0.1:%d/" % config.PORT, config.PORT)
    print(json.dumps(r, ensure_ascii=False, indent=2))
    return 0 if r.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(_cli())
