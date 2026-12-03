"""应用自动更新：GitHub Release 检查、下载、解压与静默部署。

仅发布目录（安装根存在 .packaged 标记）支持自动更新；开发目录仅提供版本检查。

整体流程（用户视角）：
1. 启动应用 → 前端调 GET /api/update/check → 有新版本时在版本号旁显示"可更新"标签
2. 点击标签 → 更新对话框（自动更新 / 手动更新两个选项）
3. 选择自动更新 → POST /api/update/download 后台线程下载 ZIP（进度经 status 轮询）
4. 下载+解压校验完成后前端自动 POST /api/update/apply →
   生成部署脚本并脱离启动 → 本进程 1.5 秒后退出
5. 部署脚本等待本进程退出 → 逐项覆盖安装目录 → 拉起启动器 exe → 清理并自删

安全约束：
- 部署脚本只覆盖更新包内存在的顶层项，绝不整目录镜像（robocopy /MIR），
  避免误删安装目录内的 save_proj 用户数据（项目记录/Cookie 凭据）。
- 安装更新前检查引擎任务：有备份/还原任务进行中时拒绝部署。
"""
import json
import os
import shutil
import subprocess
import threading
import time
import urllib.request
import zipfile
from pathlib import Path

from .. import config
from . import version
from .engine import engine

# GitHub 仓库与最新 Release API（公开仓库匿名访问；GitHub 要求携带 User-Agent）
GITHUB_REPO = "AiVisualStoryNote/GameSaveCloudDisk"
LATEST_API = f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest"
_HTTP_HEADERS = {"User-Agent": "GameSaveCloudDisk-Updater", "Accept": "application/vnd.github+json"}

# 启动脚本名称（部署完成后由脚本直接以新控制台拉起，跳过启动器 exe）
_START_BAT = "一键启动.bat"

# 启动器 exe 名称（更新包内容之一，部署时最后覆盖）
_LAUNCHER_EXE = "启动游戏存档云备份.exe"

# 更新工作目录（TEMP 下独立目录：下载的 ZIP / 解压结果 / 部署脚本都放这里）
WORK_DIR = Path(os.environ.get("TEMP", str(config.ROOT_DIR))) / "gscd_update"

# 版本检查缓存：5 分钟内复用结果，避免每次刷新页面都请求 GitHub（匿名限速 60 次/小时）
_CACHE_TTL = 300
_cache = {"ts": 0.0, "data": None}

# 下载/部署状态机（模块级单例；前端经 /api/update/download/status 轮询）
# state: idle(空闲) → downloading(下载中) → extracting(解压校验) → ready(就绪待安装)
#        → deploying(已触发部署、进程即将退出) / error(失败)
_state = {
    "state": "idle",
    "percent": 0,           # 下载进度 0-100
    "downloaded": 0,        # 已下载字节
    "total": 0,             # 总字节
    "message": "",
    "error": "",
    "latest_version": "",
    "bat_path": "",         # 部署脚本路径（ready 后有效；不下发给前端）
}
_lock = threading.Lock()


class UpdateError(Exception):
    """更新业务错误：message 面向用户展示。"""


def _newer(a: str, b: str) -> bool:
    """语义版本比较：a 是否比 b 新（忽略 v 前缀，按数字逐段比较）。"""
    try:
        return version._semver_key(a) > version._semver_key(b)
    except Exception:
        return False


def check_latest() -> dict:
    """查询 GitHub 最新 Release 并与本地版本比较（5 分钟缓存）。

    网络失败不抛错：返回 offline=True，前端静默处理不打扰用户。
    """
    current = version.current()["version"]
    now = time.time()
    if _cache["data"] and now - _cache["ts"] < _CACHE_TTL:
        data = dict(_cache["data"])
        data["current_version"] = current
        data["has_update"] = _newer(data["latest_version"], current)
        return data
    try:
        req = urllib.request.Request(LATEST_API, headers=_HTTP_HEADERS)
        with urllib.request.urlopen(req, timeout=15) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except Exception as e:
        return {
            "has_update": False,
            "offline": True,
            "current_version": current,
            "latest_version": "",
            "notes": "",
            "published_at": "",
            "asset": None,
            "can_auto_update": config.PACKAGED,
            "message": f"无法连接 GitHub（{e.__class__.__name__}），请检查网络后重试",
        }
    latest = str(payload.get("tag_name") or "").strip().lstrip("vV")
    asset = None
    for a in payload.get("assets") or []:
        if str(a.get("name") or "").lower().endswith(".zip"):
            asset = {
                "name": a.get("name"),
                "size": int(a.get("size") or 0),
                "download_url": a.get("browser_download_url"),
            }
            break
    result = {
        "has_update": _newer(latest, current),
        "offline": False,
        "current_version": current,
        "latest_version": latest,
        "notes": str(payload.get("body") or "")[:1200],  # Release 说明（markdown），前端滚动展示
        "published_at": payload.get("published_at") or "",
        "asset": asset,
        "can_auto_update": config.PACKAGED,
    }
    _cache.update(ts=now, data=result)
    return dict(result)


def status() -> dict:
    """当前下载/部署状态快照（bat_path 仅内部使用，不下发）。"""
    return {k: v for k, v in _state.items() if k != "bat_path"}


def _require_packaged() -> None:
    """自动更新仅限发布目录（存在 .packaged 标记）。"""
    if not config.PACKAGED:
        raise UpdateError("开发目录运行不支持自动更新，请通过 Git 拉取源码更新")


def start_download() -> dict:
    """开始下载最新 Release ZIP（后台线程）；返回初始状态快照。

    前端不传下载参数：此处重新查询 latest 并选取 ZIP 附件，避免伪造。
    """
    _require_packaged()
    info = check_latest()
    if info.get("offline"):
        raise UpdateError(info.get("message") or "无法连接 GitHub，请检查网络")
    if not info.get("has_update"):
        raise UpdateError(f"当前已是最新版本 v{info.get('current_version')}，无需更新")
    asset = info.get("asset")
    if not asset or not asset.get("download_url"):
        raise UpdateError("最新 Release 未提供 ZIP 附件，请使用手动更新")
    with _lock:
        if _state["state"] in ("downloading", "extracting", "ready", "deploying"):
            raise UpdateError("更新已在进行中，请勿重复操作")
        _state.update({
            "state": "downloading",
            "percent": 0,
            "downloaded": 0,
            "total": asset["size"],
            "message": f"正在下载 v{info['latest_version']} 更新包…",
            "error": "",
            "latest_version": info["latest_version"],
            "bat_path": "",
        })
        threading.Thread(
            target=_worker,
            args=(asset["download_url"], info["latest_version"]),
            daemon=True,
        ).start()
    return status()


def _worker(download_url: str, latest_version: str) -> None:
    """下载线程：下载 ZIP（带进度）→ 解压校验 → 生成部署脚本（推进状态机）。"""
    try:
        # 清理旧工作目录，准备本次下载
        shutil.rmtree(WORK_DIR, ignore_errors=True)
        WORK_DIR.mkdir(parents=True, exist_ok=True)
        zip_path = WORK_DIR / f"GameSaveCloudDisk_v{latest_version}.zip"
        extract_dir = WORK_DIR / f"v{latest_version}"

        _state.update(message=f"正在下载 v{latest_version} 更新包…")
        req = urllib.request.Request(download_url, headers=_HTTP_HEADERS)
        with urllib.request.urlopen(req, timeout=30) as resp, open(zip_path, "wb") as f:
            total = int(resp.headers.get("Content-Length") or 0)
            if total:
                _state["total"] = total
            while True:
                chunk = resp.read(512 * 1024)
                if not chunk:
                    break
                f.write(chunk)
                _state["downloaded"] += len(chunk)
                if _state["total"]:
                    _state["percent"] = min(100, round(_state["downloaded"] * 100 / _state["total"]))

        _state.update(state="extracting", percent=100, message="下载完成，正在解压校验更新包…")
        with zipfile.ZipFile(zip_path) as zf:
            names = zf.namelist()
            if not any(n.startswith("GameSaveCloudDisk/") for n in names):
                raise UpdateError("更新包结构异常（缺少 GameSaveCloudDisk 顶层目录），请改用手动更新")
            zf.extractall(extract_dir)

        bat = _write_updater_bat(extract_dir, os.getpid())
        _state.update(state="ready", message="更新包已就绪，正在自动安装…", bat_path=str(bat))
    except UpdateError as e:
        _state.update(state="error", error=str(e), message="更新失败")
    except Exception as e:
        _state.update(state="error", error=f"{e.__class__.__name__}: {e}", message="更新失败")


def _write_updater_bat(new_pkg_dir: Path, wait_pid: int) -> Path:
    """生成部署脚本（GBK 编码：cmd 默认代码页 CP936 可正确解析中文路径）。

    脚本职责：等待服务进程退出 → 逐项覆盖安装目录 → 直接以新控制台拉起一键启动.bat →
    清理 TEMP 下载缓存与解压目录 → 自删。
    覆盖范围为更新包内存在的顶层项（目录用 robocopy /E，文件用 copy /Y），
    绝不整目录镜像（/MIR），避免误删安装目录内的 save_proj 用户数据。
    """
    pkg_root = new_pkg_dir / "GameSaveCloudDisk"
    install_root = config.ROOT_DIR
    if not pkg_root.is_dir():
        raise UpdateError("更新包解压后缺少 GameSaveCloudDisk 目录")

    # 目录项在前（robocopy 耗时，趁早执行）；exe 排在文件最后（确保旧启动器进程已退出解锁）
    dirs = [p for p in pkg_root.iterdir() if p.is_dir()]
    files = [p for p in pkg_root.iterdir() if not p.is_dir()]
    files.sort(key=lambda p: p.name == _LAUNCHER_EXE)  # False 在前，exe 排到最后

    lines = [
        "@echo off",
        "rem GameSaveCloudDisk 自动更新部署脚本（自动生成，完成后自删）",
        f'set "NEW={new_pkg_dir}"',
        f'set "INST={install_root}"',
        f'set "WAIT_PID={wait_pid}"',
        "",
        ":wait_loop",
        'tasklist /FI "PID eq %WAIT_PID%" 2>nul | findstr /i "%WAIT_PID%" >nul',
        "if %errorlevel%==0 (",
        "  ping -n 2 127.0.0.1 >nul",
        "  goto wait_loop",
        ")",
        "",
    ]
    for d in dirs:
        lines.append(
            f'robocopy "%NEW%\\GameSaveCloudDisk\\{d.name}" "%INST%\\{d.name}" '
            f"/E /IS /IT /R:2 /W:2 /NFL /NDL /NJH /NJS /NP >nul"
        )
    for f_ in files:
        lines.append(f'copy /Y "%NEW%\\GameSaveCloudDisk\\{f_.name}" "%INST%\\{f_.name}" >nul')
    lines += [
        "",
        # 直接以新控制台运行一键启动.bat：等价"双击启动器 exe"的最终效果（exe 仅是转发到该 bat），
        # 但跳过 PyInstaller onefile 的自我解压环节——实测"文件刚被覆盖即重新拉起 exe"时
        # 偶发 python DLL 加载失败弹窗（进程驻留、服务不重启），直启 bat 无此脆弱性且更快。
        # /D 显式设定工作目录（部署脚本工作目录在 TEMP，启动脚本需在安装根内运行）。
        f'start "" /D "%INST%" "%INST%\\{_START_BAT}"',
        'rd /s /q "%NEW%"',
        "del /q \"%~dp0GameSaveCloudDisk_*.zip\" >nul 2>&1",
        'del "%~f0"',
    ]
    bat_path = WORK_DIR / "updater.bat"
    bat_path.write_text("\r\n".join(lines), encoding="gbk")
    return bat_path


def trigger_restart() -> None:
    """触发部署：校验就绪与无进行中任务 → 脱离启动部署脚本 → 本进程稍后自动退出。"""
    _require_packaged()
    with _lock:
        if _state["state"] != "ready" or not _state["bat_path"]:
            raise UpdateError("更新包尚未就绪，请先完成下载")
        bat_path = Path(_state["bat_path"])
        if not bat_path.exists():
            raise UpdateError("部署脚本丢失，请重新下载更新")
        running = [j for j in engine.jobs.values() if j.get("status") == "running"]
        if running:
            raise UpdateError(f"有 {len(running)} 个备份/还原任务正在进行，请等待完成后再安装更新")
        _state["state"] = "deploying"
        _state["message"] = "正在部署更新，服务即将自动重启…"
    # 脱离父进程启动部署脚本：本进程退出后脚本继续等待→覆盖→重启服务
    subprocess.Popen(
        ["cmd", "/c", str(bat_path)],
        cwd=str(WORK_DIR),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP,
    )
    # 给 HTTP 响应留出返回时间后立即退出（部署脚本按 PID 等待本进程消失）
    threading.Timer(1.5, os._exit, args=(0,)).start()
