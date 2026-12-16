"""应用自动更新：GitHub Release 检查、极速下载、解压与静默部署。

仅发布目录（安装根存在 .packaged 标记）支持自动更新；开发目录仅提供版本检查。

整体流程（用户视角）：
1. 启动应用 → 前端调 GET /api/update/check → 有新版本时在版本号旁显示"可更新"标签
2. 点击标签 → 更新对话框（自动更新 / 手动更新两个选项）
3. 选择自动更新 → POST /api/update/download 后台线程下载 ZIP（进度经 status 轮询）
4. 下载+解压校验完成后前端自动 POST /api/update/apply →
   生成部署脚本并脱离启动 → 本进程 1.5 秒后退出
5. 部署脚本等待本进程退出 → 逐项覆盖安装目录 → 拉起启动器 exe → 清理并自删

v1.24.0 极速下载（本轮优化重点）：
旧实现是「urlopen 单连接 + read(512KB) 阻塞循环」从头读到尾，78MB 包在 60% 后
明显掉速——GitHub Release 直链（release-assets.githubusercontent.com，实测
Accept-Ranges: bytes / 206）与跨境代理普遍存在「单连接突发配额」，连接越久越慢，
且中断必须从头重来。本版改为：
- 解析一次 302 签名直链并全局复用（每段不再重复重定向），修正下载 Accept 头为
  application/octet-stream（旧版误用 API 的 vnd.github+json）；
- 8 连接工作池按 4MB 段动态领段：每条连接只跑 4MB 即回收，始终处于高速窗口期，
  从根上避开长连接衰减；实测 8×4MB 聚合比单连接快约 60%，12 连接以上反被代理压制；
- 稀疏文件按偏移并发写、段内断点续取、签名过期自动重解析、指数退避重试；
- 跨次断点账本（.part + .resume_*.json）：同版本中断后跳过已完成段；
- 按 Release API 的 digest(sha256) 校验完整性，失败自动重下；
- 实时速度 / ETA / 连接数写入 message（前端零改动即可显示）；
- Range 不支持时自动回退单连接流式（带续传与重试）。
并发数与段大小可用环境变量 GSCD_UPDATE_CONNECTIONS / GSCD_UPDATE_SEG_MB 调整；
GSCD_UPDATE_MIRROR 可由用户自行指定镜像前缀（默认不启用，避免更新包经不可信第三方）。

v1.29.0 国内更新代理（本轮改动重点）：
版本检查与包下载默认不再直连 GitHub，而是经 https://www.winvpet.top 上部署的
simple_saas 代理接口中转，解决国内访问 api.github.com / github.com release 不通的问题。
- 域名与接口路径统一由 passion/app/update_config.json 配置、config.py 读取，
  不在本文件硬编码；更换站点只需改配置文件。
- 版本检查优先请求代理的 /api/gscd-release/latest（返回结构与 GitHub 兼容），
  代理不可用时按 fallback_to_github 自动回退 GitHub 直连，旧版更新能力完整保留。
- 代理把 assets[].browser_download_url 重写为本站 /api/gscd-release/download，
  该端点自身即可作为可复用直链：代理内部负责解析 GitHub 302 签名直链并透传 Range，
  因此本文件的 8 连接分段下载引擎、断点续传、sha256 校验均无需改动即可继续工作。
- 环境变量 GSCD_UPDATE_BASE_URL 可临时覆盖基址，GSCD_UPDATE_DISABLE_PROXY=1 可临时关闭代理。

v1.49.0 三渠道更新（GitHub / 百度网盘 / 夸克网盘）：
自动更新不再只有 GitHub 一条路。用户点击「自动更新」后先进入渠道选择（三张单选卡片），
GitHub 走原有 Release 下载；百度 / 夸克走「网盘转存」链路（core/update_netdisk.py）：
验证 Cookie → 解析官方分享 → 转存到用户网盘根目录 → 定位版本 ZIP → 下载 →
复用同一套解压 / 校验 / 部署逻辑。网盘链路的前半段（凭证与转存）会写入阶段日志，
前端进度对话框同时展示进度条与日志，两条链路的最终画面一致。
同时 GitHub 渠道支持「完整 ZIP」与「.zip.NNN 分卷」两种资产：发布包约 475 MiB，
分卷后单卷约 95 MiB，上传 / 下载中断只需重传该卷，规避大文件单次传输失败。

安全约束：
- 部署脚本只覆盖更新包内存在的顶层项，绝不整目录镜像（robocopy /MIR），
  避免误删安装目录内的 save_proj 用户数据（项目记录/Cookie 凭据）。
- 安装更新前检查引擎任务：有备份/还原任务进行中时拒绝部署。
"""
import hashlib
import json
import os
import re
import shutil
import subprocess
import threading
import time
import urllib.parse
import urllib.request
import uuid
import zipfile
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import requests
from requests.adapters import HTTPAdapter

from .. import config
from . import platform_compat
from . import update_netdisk
from . import version
from .engine import engine

# GitHub 仓库与最新 Release API（公开仓库匿名访问；GitHub 要求携带 User-Agent）
# 保留为「直连兜底」：代理不可用且配置允许回退时仍走这条原有链路
GITHUB_REPO = "AiVisualStoryNote/GameSaveCloudDisk"
LATEST_API = f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest"
_API_HEADERS = {"User-Agent": "GameSaveCloudDisk-Updater", "Accept": "application/vnd.github+json"}

# v1.29.0 更新代理：全部来自 passion/app/update_config.json（经 config.py 读取），
# 站点域名 / 接口路径不在代码中写死，便于后续维护
PROXY_ENABLED = config.UPDATE_PROXY_ENABLED
PROXY_LATEST_API = config.UPDATE_LATEST_API
PROXY_DOWNLOAD_API = config.UPDATE_DOWNLOAD_API
PROXY_TIMEOUT = config.UPDATE_TIMEOUT
FALLBACK_TO_GITHUB = config.UPDATE_FALLBACK_TO_GITHUB
# 下载二进制必须用 octet-stream；vnd.github+json 是 REST API 的 JSON 媒体类型
_DL_HEADERS = {"User-Agent": "GameSaveCloudDisk-Updater", "Accept": "application/octet-stream"}

# 启动脚本名称（部署完成后由脚本直接以新控制台拉起，跳过启动器 exe）
_START_BAT = "一键启动.bat"
# 启动器 exe 名称（更新包内容之一，部署时最后覆盖）
# v1.57.2 改名并换品牌图标为「DLVPlayer启动器.exe」；旧名称仅用于兼容历史包与部署排序
_LAUNCHER_EXE = "DLVPlayer启动器.exe"
_LEGACY_LAUNCHER_EXES = ("启动器.exe", "启动游戏存档云备份.exe")
# 更新工作目录（TEMP 下独立目录：下载的 ZIP / 解压结果 / 部署脚本都放这里）
WORK_DIR = platform_compat.temp_root(config.ROOT_DIR) / "gscd_update"

# ---- 极速下载参数（环境变量可调；默认值来自真实资产实测）----
# 4MB/段：摊薄 TLS 握手开销；256KB/512KB 小段实测反而更慢
SEG_SIZE = max(1, int(os.environ.get("GSCD_UPDATE_SEG_MB", "4"))) * 1024 * 1024
# 8 连接：8×4MB 聚合最快；12 连接以上单段速度被代理压制
MAX_CONN = min(32, max(1, int(os.environ.get("GSCD_UPDATE_CONNECTIONS", "8"))))
SEG_RETRIES = 4
CONNECT_TIMEOUT = 10
READ_TIMEOUT = 45
# 可选镜像前缀：默认空（官方直链）。设置后自动禁用分段（镜像常不支持 Range）
MIRROR = os.environ.get("GSCD_UPDATE_MIRROR", "").strip().rstrip("/")

# 版本检查缓存：5 分钟内复用结果，避免每次刷新页面都请求 GitHub（匿名限速 60 次/小时）
_CACHE_TTL = 300
_cache = {"ts": 0.0, "data": None}

# 下载/部署状态机（模块级单例；前端经 /api/update/download/status 轮询）
# state: idle(空闲) → downloading(下载中) → extracting(解压校验) → ready(就绪待安装)
#        → deploying(已触发部署、进程即将退出) / error(失败)
_state = {
    "state": "idle",
    "percent": 0,           # 下载进度 0-100
    "downloaded": 0,        # 已完成字节（含断点续传已跳过的段）
    "total": 0,             # 总字节
    "message": "",
    "error": "",
    "latest_version": "",
    "speed": 0,             # 实时速度 B/s（滑动窗口）
    "eta": 0,               # 预计剩余秒数
    "connections": 0,       # 本次并行连接数
    "source": "",           # v1.49.0：github / baidu / quark
    "logs": [],             # v1.49.0：阶段日志（验证凭证 / 转存 / 定位 / 下载 / 解压）
    "bat_path": "",         # 部署脚本路径（ready 后有效；不下发给前端）
}
_lock = threading.Lock()

# 本次下载的共享上下文（直链、测速样本、文案节流），统一由 _lock 保护
_dl = {
    "direct": "",
    "samples": deque(),
    "last_msg": 0.0,
    "speed": 0.0,
    "version": "",
    "conn": 0,
}


class UpdateError(Exception):
    """更新业务错误：message 面向用户展示。"""


def _newer(a: str, b: str) -> bool:
    """语义版本比较：a 是否比 b 新（忽略 v 前缀，按数字逐段比较）。"""
    try:
        return version._semver_key(a) > version._semver_key(b)
    except Exception:
        return False


def _query_release() -> tuple[dict, str]:
    """查询最新 Release 原始 JSON，返回 (payload, source)。

    v1.29.0：优先请求 simple_saas 更新代理（www.winvpet.top），代理失败且
    fallback_to_github=true 时自动回退 GitHub 直连，保证旧版更新能力不丢失。
    代理返回结构与 GitHub releases/latest 兼容，故后续解析逻辑无需区分来源。

    macOS（v1.65.0）：代理目前只镜像 Windows 资产（实测只返回
    ``GameSaveCloudDisk_vX.Y.Z.zip``），Mac 客户端若先走代理会拿不到自己的包。
    因此 Mac 改成「GitHub 直连优先、代理兜底」，等代理侧支持 Mac 资产后无需再改。
    """
    errors: list[str] = []
    order = ("github", "proxy") if platform_compat.IS_MAC else ("proxy", "github")
    for kind in order:
        if kind == "proxy":
            if not PROXY_ENABLED:
                continue
            try:
                req = urllib.request.Request(PROXY_LATEST_API, headers=_API_HEADERS)
                with urllib.request.urlopen(req, timeout=PROXY_TIMEOUT) as resp:
                    return json.loads(resp.read().decode("utf-8")), "proxy"
            except Exception as e:
                errors.append(f"代理 {e.__class__.__name__}")
            continue
        if not platform_compat.IS_MAC and not (FALLBACK_TO_GITHUB or not PROXY_ENABLED):
            continue
        try:
            req = urllib.request.Request(LATEST_API, headers=_API_HEADERS)
            with urllib.request.urlopen(req, timeout=15) as resp:
                return json.loads(resp.read().decode("utf-8")), "github"
        except Exception as e:
            errors.append(f"GitHub {e.__class__.__name__}")
    raise UpdateError("、".join(errors) if errors else "更新服务不可用")


def _proxy_download_url(version_label: str, name: str) -> str:
    """把 GitHub 原始下载地址重写为本站代理下载端点（tag 需带 v 前缀）。"""
    tag = version_label if version_label.lower().startswith("v") else f"v{version_label}"
    q = urllib.parse.urlencode({"tag": tag, "file": name})
    return f"{PROXY_DOWNLOAD_API}?{q}"


def _is_proxy_download_url(url: str) -> bool:
    """判断下载地址是否指向已配置的代理端点（用于跳过无意义的 302 解析）。"""
    if not PROXY_ENABLED or not url:
        return False
    try:
        u = urllib.parse.urlparse(url)
        base = urllib.parse.urlparse(PROXY_DOWNLOAD_API)
        return u.scheme == base.scheme and u.netloc == base.netloc and u.path == base.path
    except ValueError:
        return False


def _asset_entry(a: dict, latest: str, source: str) -> dict:
    """把 Release 的一个附件整理为下载条目；直连兜底时改写为国内代理下载端点。"""
    name = str(a.get("name") or "")
    download_url = str(a.get("browser_download_url") or "")
    # 直连兜底时若代理仍启用，把下载地址重写为代理端点：
    # 即使版本查询被迫走 GitHub 直连，下载流量依旧经国内可访问的站点中转。
    # macOS 例外：代理目前只镜像 Windows 资产，重写后必然 404，Mac 一律用 GitHub 原址。
    if (source == "github" and PROXY_ENABLED and not platform_compat.IS_MAC
            and download_url.startswith("https://github.com/")):
        download_url = _proxy_download_url(latest, name)
    return {
        "name": name,
        "size": int(a.get("size") or 0),
        "download_url": download_url,
        "id": a.get("id"),                 # asset API / 直链备用
        "digest": a.get("digest") or "",   # "sha256:..."，下载完整性校验
    }


# v1.68.0：Windows 工具包改名为 DLVPlayer_Windows_v<版本>.zip，与 Mac 的
# DLVPlayer_macOS_v<版本>_<架构>.zip 对称；历史版本仍是 GameSaveCloudDisk_v<版本>.zip。
# 两个前缀都认，确保老 Release / 老网盘分享里的工具包仍可被升级客户端识别。
_WIN_TOOL_PREFIXES = ("dlvplayer_windows_v", "gamesaveclouddisk_v")
_MAC_TOOL_MARK = "macos"
_MAC_TOOL_RE = re.compile(
    r"^dlvplayer_macos_v[0-9][0-9a-z.\-]*_(arm64|x86_64|universal)\.zip$", re.I
)
_MAC_TOOL_TOP_RE = re.compile(
    r"^DLVPlayer_macOS_v[0-9][0-9A-Za-z.\-]*_(arm64|x86_64|universal)$", re.I
)


def _is_mac_package(name: str) -> bool:
    return _MAC_TOOL_MARK in str(name or "").lower()


def _is_win_package(name: str) -> bool:
    low = str(name or "").lower()
    return (not _is_mac_package(low)) and low.endswith(".zip") and low.startswith(_WIN_TOOL_PREFIXES)


def _is_foreign_package(name: str) -> bool:
    """资产是否明确属于**另一个平台**（选包时严格隔离，Windows 绝不取 Mac 包，反之亦然）。"""
    low = str(name or "").lower()
    if not low.endswith(".zip"):
        return False
    if platform_compat.IS_MAC:
        # Mac 端：Windows 包（新名 / 旧名）一律视为外部包
        return (not _is_mac_package(low)) and low.startswith(_WIN_TOOL_PREFIXES)
    # Windows 端：带 macos 标记的一律视为外部包
    return _is_mac_package(low)


def _is_own_package(name: str) -> bool:
    """判断该资产是否是**本平台**的工具包。

    同一个 Release 会同时挂 Windows 与 macOS 两个工具包，而 GitHub 返回的
    ``assets`` 是**按文件名升序**排列的：``DLVPlayer_*`` 同前缀下若按「取第一个 .zip」，
    Windows 客户端可能拿到 Mac 包（解压后顶层目录不符，安装校验失败）。因此先按平台
    特征精确挑包；v1.68.0 起 Windows 包与 Mac 包统一以 ``DLVPlayer_<平台>_`` 开头，
    靠 ``windows`` / ``macos`` 标记区分，字符串完全可机器判别。
    """
    low = name.lower()
    if not low.endswith(".zip"):
        return False
    if platform_compat.IS_MAC:
        # 必须同时满足「Mac 工具包命名 + 本机架构」；不能只凭文件名里出现 macos
        # 就接受，避免未来误传的 Mac 插件包 / 校验文件被当成本体升级包。
        match = _MAC_TOOL_RE.match(low)
        if not match:
            return False
        arch = match.group(1).lower()
        return arch == "universal" or arch == platform_compat.machine_arch()
    # Windows：新名 DLVPlayer_Windows_v<版本>.zip 或旧名 GameSaveCloudDisk_v<版本>.zip，
    # 且不带 macos 标记。
    return _is_win_package(low)


def _name_version(name: str) -> str:
    """从资产文件名里提取版本号（1.70.1），提取不到返回空串。"""
    m = re.search(r"(?:^|[^0-9])v?(\d+(?:\.\d+){1,3})", str(name or ""), re.I)
    return m.group(1) if m else ""


def _name_rank(name: str) -> int:
    """同名同版本时的命名优先级（数字越小越优先），v1.70.1 起显式区分。

    Windows 新名 ``DLVPlayer_Windows_v*`` = 0（首选），旧名
    ``GameSaveCloudDisk_v*`` = 1（兼容老 Release / 老网盘分享兜底）。
    Mac 包只有一种命名，非上述两种前缀时统一返回 0，不影响 Mac 选包。
    这样同一版本同时挂了新旧两个包时，新客户端必定选新命名包，
    不再依赖 GitHub assets 恰好按文件名升序返回这一实现细节。
    """
    low = str(name or "").lower()
    if low.startswith("gamesaveclouddisk_v"):
        return 1
    return 0


def _collect_assets(payload: dict, latest: str, source: str) -> list:
    """收集升级包资产：优先单个完整 ZIP，否则按序号收集 .zip.NNN 分卷。

    v1.49.0：发布包约 475 MiB，单文件上传 / 下载易中断，因此 Release 支持分卷
    （GameSaveCloudDisk_vX.Y.Z.zip.001…）。客户端两种形态通吃，自动合并后解压。

    v1.70.1：Release / 网盘里可能同时存在新名（DLVPlayer_Windows_v）与旧名
    （GameSaveCloudDisk_v）两个同版本工具包。本函数把**所有**本平台完整 ZIP 收进
    候选，按「版本与 latest 一致 → 新名优先 → 文件名」排序取第一：既能让新包优先，
    旧包又能在只有它的老 Release 里正常兜底，不需要客户端区分新旧版本。

    多平台：优先取「本平台」的完整 ZIP（见 ``_is_own_package``）。Windows 在没有
    本平台特征时回退「第一个 .zip」，与 v1.64.0 之前的行为完全一致；macOS **绝不
    跨平台回退**——拿到 Windows 包只会解压出 ``GameSaveCloudDisk_*`` 顶层目录，
    安装校验必然失败，宁可返回空让上层提示「暂无 macOS 安装包」。
    """
    whole: list = []
    fallback = None
    parts = []
    for a in payload.get("assets") or []:
        name = str(a.get("name") or "")
        low = name.lower()
        # v1.68.0：严格平台隔离——Windows 绝不把 Mac 包当兜底，Mac 也绝不回退到 Windows 包。
        if _is_foreign_package(name):
            continue
        if low.endswith(".zip"):
            if fallback is None:
                fallback = _asset_entry(a, latest, source)
            if _is_own_package(name):
                whole.append(_asset_entry(a, latest, source))
        elif re.search(r"\.zip\.\d{3,4}$", low):
            parts.append(_asset_entry(a, latest, source))
    if whole:
        # v1.70.1：同版本下新命名包优先；版本与 latest 不符的排在后面（异常 Release 兜底）。
        want = version._semver_key(latest) if latest else None
        def _key(e):
            got = _name_version(e["name"])
            ver_rank = 0 if (got and want and version._semver_key(got) == want) else (1 if want else 0)
            return (ver_rank, _name_rank(e["name"]), e["name"])
        whole.sort(key=_key)
        return [whole[0]]
    if platform_compat.IS_MAC:
        # Mac 包不做分卷；这里留空即「本 Release 还没有 macOS 包」
        return []
    if fallback:
        return [fallback]
    parts.sort(key=lambda x: x["name"])
    return parts


def check_latest() -> dict:
    """查询最新 Release 并与本地版本比较（5 分钟缓存）。

    v1.29.0：优先经 www.winvpet.top 更新代理查询，失败按配置回退 GitHub 直连。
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
        payload, source = _query_release()
    except UpdateError as e:
        return {
            "has_update": False,
            "offline": True,
            "current_version": current,
            "latest_version": "",
            "notes": "",
            "published_at": "",
            "asset": None,
            "assets": [],
            "can_auto_update": config.PACKAGED,
            "message": f"无法连接更新服务器（{e}），请检查网络后重试",
        }
    latest = str(payload.get("tag_name") or "").strip().lstrip("vV")
    assets = _collect_assets(payload, latest, source)
    asset = assets[0] if assets else None
    result = {
        "has_update": _newer(latest, current),
        "offline": False,
        "current_version": current,
        "latest_version": latest,
        "notes": str(payload.get("body") or "")[:1200],  # Release 说明（markdown），前端滚动展示
        "published_at": payload.get("published_at") or "",
        "asset": asset,
        "assets": assets,
        "can_auto_update": config.PACKAGED,
        "update_source": source,                  # v1.29.0：proxy / github，便于排障（前端可忽略）
    }
    if platform_compat.IS_MAC and result["has_update"] and not assets:
        # Windows 与 Mac 分平台发版，先发的 Release 可能还没有 Mac 包：
        # 明确提示原因，而不是让用户下载到 Windows 包后安装失败。
        result["message"] = (
            f"v{latest} 暂无 macOS 安装包（可能仍在构建），请稍后重试或手动下载"
        )
    _cache.update(ts=now, data=result)
    return dict(result)


def status() -> dict:
    """当前下载/部署状态快照（bat_path 仅内部使用，不下发）。"""
    return {k: v for k, v in _state.items() if k != "bat_path"}


def _log(msg: str) -> None:
    """追加一条阶段日志并同步到 message（前端进度对话框同时展示进度条与日志）。"""
    with _lock:
        _state["logs"].append({"t": time.strftime("%H:%M:%S"), "msg": msg})
        if len(_state["logs"]) > 300:
            del _state["logs"][:-300]
        _state["message"] = msg


_SOURCE_NAMES = {"github": "GitHub", "baidu": "百度网盘", "quark": "夸克网盘"}


def sources() -> dict:
    """三渠道更新源状态（v1.49.0）：供前端「GitHub / 百度网盘 / 夸克网盘」卡片展示。

    网盘渠道只读本地凭据库判断「有没有 Cookie」，不发网络请求；真实有效性在用户
    点击确定后由 start_download → update_netdisk.fetch 校验，避免打开对话框就发请求。
    """
    clouds = update_netdisk.source_status()
    items = [{
        "source": "github",
        "name": "GitHub",
        "ready": bool(config.PACKAGED),
        "has_cookie": True,
        "alias": "",
        "reason": "" if config.PACKAGED else "开发目录运行不支持自动更新",
        "detail": "从 GitHub Release 直接下载，无需网盘账号",
    }]
    for cloud in ("baidu", "quark"):
        st = clouds.get(cloud) or {}
        items.append({
            "source": cloud,
            "name": st.get("cloud_name") or config.CLOUD_NAMES.get(cloud, cloud),
            "ready": bool(st.get("ready")),
            "has_cookie": bool(st.get("has_cookie")),
            "alias": st.get("alias") or "",
            "reason": st.get("reason") or "",
            "detail": "转存官方分享到你的网盘根目录后下载升级包",
        })
    return {"sources": items, "can_auto_update": bool(config.PACKAGED)}


def _require_packaged() -> None:
    """自动更新仅限发布目录（存在 .packaged 标记）。"""
    if not config.PACKAGED:
        raise UpdateError("开发目录运行不支持自动更新，请通过 Git 拉取源码更新")


def start_download(source: str = "github") -> dict:
    """开始更新（后台线程），source = github / baidu / quark；返回初始状态快照。

    GitHub：重新查询 latest 并取 ZIP（或分卷）附件，避免前端伪造下载地址；
    网盘：只借 GitHub 的版本号作为目标版本，实际升级包从官方分享转存后下载；
          版本查询不可用（offline）时退回「以分享内最高版本为准」。
    """
    source = (source or "github").strip().lower()
    if source not in _SOURCE_NAMES:
        raise UpdateError(f"未知的更新来源：{source}")
    _require_packaged()
    info = check_latest()
    latest = str(info.get("latest_version") or "")
    current = str(info.get("current_version") or "")
    assets: list = []
    if source == "github":
        if info.get("offline"):
            raise UpdateError(info.get("message") or "无法连接更新服务器，请检查网络")
        if not info.get("has_update"):
            raise UpdateError(f"当前已是最新版本 v{current}，无需更新")
        assets = info.get("assets") or []
        if not assets:
            raise UpdateError("最新 Release 未提供升级包附件（完整 ZIP 或分卷），请使用手动更新")
    else:
        name = config.CLOUD_NAMES.get(source, source)
        st = update_netdisk.source_status().get(source) or {}
        if not st.get("has_cookie"):
            raise UpdateError(
                f"尚未配置{name} Cookie：请先在「管理 Cookie」中添加并选用一条有效凭据，再回来更新"
            )
        if latest and not _newer(latest, current):
            raise UpdateError(f"当前已是最新版本 v{current}，无需更新")
    with _lock:
        if _state["state"] in ("downloading", "extracting", "ready", "deploying"):
            raise UpdateError("更新已在进行中，请勿重复操作")
        _state.update({
            "state": "downloading",
            "percent": 0,
            "downloaded": 0,
            "total": 0,
            "message": f"正在准备从{_SOURCE_NAMES[source]}更新…",
            "error": "",
            "latest_version": latest,
            "speed": 0,
            "eta": 0,
            "connections": 0,
            "source": source,
            "logs": [],
            "bat_path": "",
        })
        threading.Thread(
            target=_worker,
            args=(source, assets, latest),
            daemon=True,
        ).start()
    _log(f"更新来源：{_SOURCE_NAMES[source]}")
    return status()


# ---------------------------------------------------------------- 下载引擎
def _make_session(pool: int) -> requests.Session:
    """传输专用会话：连接池上限与并发数匹配，避免每段重复建连争抢。"""
    s = requests.Session()
    s.headers.update(_DL_HEADERS)
    adapter = HTTPAdapter(pool_connections=pool, pool_maxsize=pool + 2, max_retries=0)
    s.mount("https://", adapter)
    s.mount("http://", adapter)
    return s


def _resolve_direct(asset: dict, session: requests.Session) -> str:
    """解析一次 302 签名直链（有效期约 1 小时），供所有分段复用。

    v1.29.0 例外：代理端点本身即为可复用直链，直接返回（Range 由代理透传）。
    """
    browser = asset["download_url"]
    if MIRROR:
        return f"{MIRROR}/{browser}"
    # v1.29.0：代理端点自身即为可复用直链（代理内部解析 302 签名直链并透传 Range），
    # 无需再对代理地址做一次无意义的 302 解析请求，直接交给分段下载引擎使用。
    if _is_proxy_download_url(browser):
        return browser
    try:
        r = session.get(
            browser, headers=_DL_HEADERS, allow_redirects=False,
            stream=True, timeout=(CONNECT_TIMEOUT, 30),
        )
        loc = r.headers.get("Location")
        if loc:
            loc = requests.compat.urljoin(browser, loc)
        r.close()
        if loc:
            return loc
    except requests.RequestException:
        pass
    return browser  # 回退：每段各自跟随 302


def _refresh_direct(asset: dict, session: requests.Session) -> str:
    """签名直链过期（403/401）时重新解析并全局替换。"""
    u = _resolve_direct(asset, session)
    if u:
        with _lock:
            _dl["direct"] = u
    return u or _get_direct()


def _get_direct() -> str:
    with _lock:
        return _dl["direct"]


def _probe(url: str, expected: int, session: requests.Session) -> tuple[bool, int]:
    """Range 探测：返回 (是否支持 206 分段, 可信总字节)。"""
    try:
        r = session.get(
            url, headers={**_DL_HEADERS, "Range": "bytes=0-0"},
            stream=True, timeout=(CONNECT_TIMEOUT, 30),
        )
        with r:
            if r.status_code == 206:
                m = re.search(r"/(\d+)\s*$", r.headers.get("Content-Range", ""))
                if m:
                    return True, int(m.group(1))
            cl = int(r.headers.get("Content-Length") or 0)
            return False, cl or expected
    except requests.RequestException:
        return False, expected


def _prepare_workdir(latest_version: str) -> None:
    """同版本保留断点账本；换版本清空工作目录（含旧部署脚本）。"""
    WORK_DIR.mkdir(parents=True, exist_ok=True)
    marker = WORK_DIR / f".version_{latest_version}"
    if marker.exists():
        return
    for p in WORK_DIR.iterdir():
        try:
            if p.is_dir():
                shutil.rmtree(p, ignore_errors=True)
            else:
                p.unlink()
        except OSError:
            pass
    marker.write_text(latest_version, encoding="utf-8")


def _prepare_part(part: Path, total: int) -> None:
    """稀疏文件预分配；已存在的 .part 保留内容以便断点续传。"""
    if part.exists():
        with open(part, "r+b") as f:
            f.truncate(total)
    else:
        with open(part, "wb") as f:
            f.truncate(total)


def _load_ledger(path: Path, seg_count: int, total: int) -> list[int]:
    try:
        d = json.loads(path.read_text(encoding="utf-8"))
        segs = d.get("segs") or []
        if d.get("size") == total and d.get("seg") == SEG_SIZE and len(segs) == seg_count:
            return [max(0, int(x)) for x in segs]
    except Exception:
        pass
    return [0] * seg_count


def _save_ledger(path: Path, total: int, offsets: list[int]) -> None:
    with _lock:
        tmp = path.with_suffix(".tmp")
        tmp.write_text(
            json.dumps({"size": total, "seg": SEG_SIZE, "segs": offsets}), encoding="utf-8"
        )
        tmp.replace(path)


def _progress_init(total: int, conn: int, version_label: str, direct: str,
                   counter: dict) -> None:
    """初始化本次下载进度：counter 携带分卷场景下的全局基数与总量。"""
    grand = int(counter.get("grand") or 0) or total
    base = int(counter.get("base") or 0)
    with _lock:
        _dl.update(direct=direct, samples=deque(), last_msg=0.0, speed=0.0,
                   version=version_label, conn=conn)
        _state.update(
            state="downloading", total=grand, downloaded=min(base, grand),
            percent=min(99, round(base * 100 / grand)) if grand else 0,
            speed=0, eta=0, connections=conn,
            message=f"正在下载 v{version_label} 更新包… {conn} 连接并行",
        )
    if counter.get("label"):
        _log(f"正在下载 {counter['label']}")


def _add_progress(n: int, counter: dict) -> None:
    """累计字节 + 滑动窗口测速 + 每 0.5 秒刷新一次文案。

    v1.49.0：进度按「全局已下载字节 / 总字节」计算——分卷下载时第 2 卷从第 1 卷
    的字节数继续累加，进度条不会回退。
    """
    counter["done"] = counter.get("done", 0) + n
    now = time.time()
    with _lock:
        base = int(counter.get("base") or 0)
        _state["downloaded"] = base + counter["done"]
        t = int(counter.get("grand") or 0) or _state["total"]
        if t:
            _state["total"] = t
            _state["percent"] = min(99, round(_state["downloaded"] * 100 / t))
        d = _state["downloaded"]
        samples = _dl["samples"]
        samples.append((now, d))
        while len(samples) > 2 and now - samples[0][0] > 3.0:
            samples.popleft()
        if len(samples) >= 2 and now > samples[0][0]:
            spd = (d - samples[0][1]) / (now - samples[0][0])
            _dl["speed"] = spd
            _state["speed"] = round(spd)
            _state["eta"] = int((t - d) / spd) if spd > 0 and t > d else 0
        if now - _dl["last_msg"] >= 0.5:
            _dl["last_msg"] = now
            spd_mb = _dl["speed"] / 1024 / 1024
            eta = _state["eta"]
            eta_txt = f"剩余约 {eta} 秒" if eta > 0 else "即将完成"
            _state["message"] = (
                f"正在下载 v{_dl['version']} 更新包… {spd_mb:.1f} MB/s · "
                f"{eta_txt} · {_dl['conn']} 连接并行"
            )


def _download_ranged(
    asset: dict, session: requests.Session, part: Path, ledger: Path,
    total: int, offsets: list[int], counter: dict,
) -> bool:
    """8 连接工作池按段动态领段：每条连接只跑一段（4MB），避开长连接衰减。"""
    seg_count = len(offsets)

    def run_seg(i: int) -> bool:
        a = i * SEG_SIZE
        b = min(total - 1, a + SEG_SIZE - 1)
        pos = a + offsets[i]
        if pos > b:
            return True
        tries = 0
        while pos <= b:
            if tries >= SEG_RETRIES * 2:
                return False
            url = _get_direct()
            try:
                r = session.get(
                    url, headers={**_DL_HEADERS, "Range": f"bytes={pos}-{b}"},
                    stream=True, timeout=(CONNECT_TIMEOUT, READ_TIMEOUT),
                )
            except requests.RequestException:
                tries += 1
                time.sleep(0.2 * min(tries, 4))
                continue
            with r:
                if r.status_code in (401, 403):
                    _refresh_direct(asset, session)  # 签名过期：换链后重试
                    tries += 1
                    continue
                if r.status_code != 206:
                    tries += 1
                    time.sleep(0.2 * min(tries, 4))
                    continue
                # 防静默写坏：确认服务端确实从请求的偏移开始返回
                cr = re.match(r"bytes\s+(\d+)-", r.headers.get("Content-Range", ""))
                if cr and int(cr.group(1)) != pos:
                    tries += 1
                    continue
                wrote = 0
                try:
                    with open(part, "r+b") as f:
                        f.seek(pos)
                        for piece in r.iter_content(256 * 1024):
                            if not piece:
                                continue
                            remain = b - pos + 1
                            if remain <= 0:
                                break
                            if len(piece) > remain:
                                piece = piece[:remain]
                            f.write(piece)
                            n = len(piece)
                            wrote += n
                            pos += n
                            _add_progress(n, counter)
                except (requests.RequestException, OSError):
                    pass  # 连接被掐断：保留已写字节，从断点续取
            if wrote == 0:
                tries += 1
                time.sleep(0.2 * min(tries, 4))
            else:
                tries = 0
                offsets[i] = pos - a
                _save_ledger(ledger, total, offsets)
        return True

    with ThreadPoolExecutor(max_workers=min(MAX_CONN, seg_count)) as pool:
        return all(pool.map(run_seg, range(seg_count)))


def _download_plain(
    asset: dict, session: requests.Session, part: Path, total: int, direct: str,
    counter: dict,
) -> bool:
    """Range 不支持（镜像 / 中间代理）时回退单连接流式，带段内续取与换链。"""
    pos, tries = 0, 0
    while pos < total:
        if tries >= SEG_RETRIES * 2:
            return False
        headers = dict(_DL_HEADERS)
        if pos:
            headers["Range"] = f"bytes={pos}-{total - 1}"
        try:
            r = session.get(
                _get_direct() or direct, headers=headers, stream=True,
                timeout=(CONNECT_TIMEOUT, READ_TIMEOUT),
            )
        except requests.RequestException:
            tries += 1
            time.sleep(0.2 * min(tries, 4))
            continue
        with r:
            if r.status_code in (401, 403):
                _refresh_direct(asset, session)
                tries += 1
                continue
            if r.status_code == 200 and pos:
                pos = 0  # 服务端忽略 Range：从头重写，进度同步归零避免虚高
                with _lock:
                    _state["downloaded"] = 0
                    _dl["samples"] = deque()
            elif r.status_code not in (200, 206):
                tries += 1
                time.sleep(0.2 * min(tries, 4))
                continue
            wrote = 0
            try:
                with open(part, "r+b") as f:
                    f.seek(pos)
                    for piece in r.iter_content(512 * 1024):
                        if not piece:
                            continue
                        remain = total - pos
                        if remain <= 0:
                            break
                        if len(piece) > remain:
                            piece = piece[:remain]
                        f.write(piece)
                        n = len(piece)
                        wrote += n
                        pos += n
                        _add_progress(n, counter)
            except (requests.RequestException, OSError):
                pass
        if wrote == 0:
            tries += 1
            time.sleep(0.2 * min(tries, 4))
        else:
            tries = 0
    return pos >= total


def _verify(part: Path, total: int, digest: str, complete: bool, done_local: int = 0) -> bool:
    """完整性校验：段全部完成 + 文件大小 + Release API 的 sha256 digest。

    注意：稀疏文件预分配后 stat().st_size 恒为 total，必须依赖 complete 与 digest，
    否则「文件全是 0 但大小正确」的坏包会被部署。
    done_local 为本次下载（单卷）实际写入字节，分卷下载时不能拿全局进度判断。
    """
    if not complete or not part.is_file() or part.stat().st_size != total:
        return False
    if done_local < total:
        return False  # 稀疏文件大小恒为 total，必须核对实际累计写入字节
    if not digest:
        return True
    h = hashlib.sha256()
    with open(part, "rb") as f:
        for c in iter(lambda: f.read(1024 * 1024), b""):
            h.update(c)
    return h.hexdigest().lower() == digest.lower()


def _download(
    asset: dict,
    part: Path,
    ledger: Path,
    version_label: str,
    prog_base: int = 0,
    prog_total: int = 0,
    label: str = "",
) -> None:
    """下载主流程：探测 → 分段并发/单连接回退 → 校验（失败自动重下一轮）。

    prog_base / prog_total：分卷下载时的全局进度基线与总量（单文件传 0 即可）。
    """
    size = int(asset.get("size") or 0)
    raw = str(asset.get("digest") or "")
    digest = raw.split(":", 1)[1].strip().lower() if raw.lower().startswith("sha256:") else ""
    session = _make_session(MAX_CONN)
    direct = _resolve_direct(asset, session)
    ranged, total = _probe(direct, size, session)
    if total <= 0:
        total = size
    if total <= 0:
        raise UpdateError("无法获取更新包大小，请改用手动更新")

    seg_count = max(1, (total + SEG_SIZE - 1) // SEG_SIZE)
    conn = min(MAX_CONN, seg_count) if ranged else 1
    offsets = _load_ledger(ledger, seg_count, total)
    if not part.exists() or part.stat().st_size != total:
        offsets = [0] * seg_count
    else:
        # 账本偏移按各段真实长度收敛，避免最后一段越界导致进度虚高
        offsets = [
            min(offsets[i], max(0, min(SEG_SIZE, total - i * SEG_SIZE)))
            for i in range(seg_count)
        ]
    _prepare_part(part, total)
    if not ranged:
        offsets = [0] * seg_count  # 单连接回退不做跨次续传，从头写

    counter = {"done": 0, "base": prog_base, "grand": prog_total, "label": label}
    for attempt in range(2):
        if attempt:
            # 校验失败重下一轮：换一条新鲜签名直链（原链可能在长时间下载后过期）
            direct = _refresh_direct(asset, session)
        counter["done"] = 0
        _progress_init(total, conn, version_label, direct, counter)
        if ranged:
            complete = _download_ranged(asset, session, part, ledger, total, offsets, counter)
        else:
            complete = _download_plain(asset, session, part, total, direct, counter)
        if complete and _verify(part, total, digest, complete, counter["done"]):
            ledger.unlink(missing_ok=True)
            return
        # 校验失败（或段未全部完成）：清空重来一轮
        part.unlink(missing_ok=True)
        ledger.unlink(missing_ok=True)
        offsets = [0] * seg_count
        _prepare_part(part, total)
    raise UpdateError("更新包校验失败，请重试或改用手动更新")


def _download_package(assets: list, version_label: str) -> Path:
    """下载升级包（单个完整 ZIP 或一组 .zip.NNN 分卷），返回合并后的 ZIP 路径。

    分卷：逐卷下载（每卷独立断点账本，单卷失败只重试该卷），再按序号拼接。
    475 MiB 单文件一旦中断必须整包重下，分卷可把失败代价压到单卷（约 95 MiB）。
    """
    zip_path = WORK_DIR / f"GameSaveCloudDisk_v{version_label}.zip"
    if len(assets) == 1 and str(assets[0].get("name") or "").lower().endswith(".zip"):
        part_path = zip_path.with_name(zip_path.name + ".part")
        ledger = WORK_DIR / f".resume_{version_label}.json"
        _download(assets[0], part_path, ledger, version_label)
        part_path.replace(zip_path)
        return zip_path

    total_all = sum(int(a.get("size") or 0) for a in assets)
    merged = zip_path.with_name(zip_path.name + ".merging")
    done_base = 0
    with open(merged, "wb") as out:
        for idx, asset in enumerate(assets, 1):
            seg_path = WORK_DIR / f".seg_{version_label}_{idx:03d}"
            ledger = WORK_DIR / f".resume_{version_label}_{idx:03d}.json"
            _download(
                asset, seg_path, ledger, version_label,
                prog_base=done_base, prog_total=total_all,
                label=f"分卷 {idx}/{len(assets)}（{asset.get('name')}）",
            )
            with open(seg_path, "rb") as f:
                shutil.copyfileobj(f, out, 1024 * 1024)
            seg_path.unlink(missing_ok=True)
            done_base += int(asset.get("size") or 0)
            _log(f"分卷 {idx}/{len(assets)} 下载完成")
    merged.replace(zip_path)
    return zip_path


def _tool_top_dir(names) -> str:
    """从 ZIP 条目探测**当前平台**的工具包顶层目录名。

    Windows 工具包顶层恒为 ``GameSaveCloudDisk``；Mac 工具包顶层为
    ``DLVPlayer_macOS_v<版本>_<架构>``。Mac 只接受与本机架构匹配的目录，
    避免用户误选 Windows 包或另一架构的 Mac 包后进入部署流程。
    """
    tops = {n.split("/")[0] for n in names if n}
    if platform_compat.IS_MAC:
        arch = platform_compat.machine_arch()
        for top in tops:
            match = _MAC_TOOL_TOP_RE.match(top)
            if match and match.group(1).lower() in ("universal", arch):
                return top
        return ""
    return "GameSaveCloudDisk" if "GameSaveCloudDisk" in tops else ""


def _restore_zip_permissions(zf: zipfile.ZipFile, extract_dir: Path) -> None:
    """恢复 macOS ZIP 内的 Unix 权限位。

    Python 的 ``zipfile.extractall`` 只写文件内容，不恢复 ``external_attr``，
    会把包内可执行的 ``python/bin/python3`` / ``一键启动_mac.command`` 变成
    0644。Mac 更新部署会逐项覆盖安装目录，一旦权限丢失，升级后服务无法重启。
    Windows 分支保持原行为不变。
    """
    if not platform_compat.IS_MAC:
        return
    for info in zf.infolist():
        mode = (info.external_attr >> 16) & 0o777
        if not mode:
            continue
        path = extract_dir / info.filename
        try:
            if info.is_dir():
                path.mkdir(parents=True, exist_ok=True)
            elif path.is_file() and not path.is_symlink():
                path.chmod(mode)
        except OSError:
            # 单个条目权限恢复失败不掩盖真正的解压结果；后续启动守卫会给出诊断。
            pass


def _install_package(zip_path: Path, version_label: str) -> None:
    """解压校验升级包并生成部署脚本（GitHub / 网盘两条链路共用，Windows / Mac 双平台）。"""
    extract_dir = WORK_DIR / f"v{version_label}"
    if extract_dir.exists():
        shutil.rmtree(extract_dir, ignore_errors=True)
    _state.update(state="extracting", percent=100, message="下载完成，正在解压校验更新包…")
    _log("正在解压更新包并校验目录结构…")
    with zipfile.ZipFile(zip_path) as zf:
        names = zf.namelist()
        top = _tool_top_dir(names)
        if not top:
            expect = ("DLVPlayer_macOS_v<版本>_<架构>" if platform_compat.IS_MAC
                      else "GameSaveCloudDisk")
            raise UpdateError(f"更新包结构异常（缺少 {expect} 顶层目录），请改用手动更新")
        zf.extractall(extract_dir)
        _restore_zip_permissions(zf, extract_dir)
    script = _write_updater_script(extract_dir, os.getpid(), top)
    _state.update(state="ready", message="更新包已就绪，正在自动安装…", bat_path=str(script))
    _log("解压校验完成，正在安装并重启服务…")


def _stage(percent: int, message: str) -> None:
    """网盘链路阶段进度（验证凭证 / 解析分享 / 转存 / 定位）：同步进度条与日志。"""
    with _lock:
        _state["state"] = "downloading"
        _state["percent"] = max(0, min(99, int(percent)))
        _state["message"] = message
    _log(message)


def _netdisk_progress(done: int, total: int) -> None:
    """网盘下载字节进度：映射到 30%-99%（前 30% 留给凭证校验与转存阶段）。"""
    now = time.time()
    with _lock:
        _state["downloaded"] = max(0, int(done))
        if total:
            _state["total"] = int(total)
            _state["percent"] = min(99, 30 + int(done * 69 / total))
        samples = _dl["samples"]
        samples.append((now, done))
        while len(samples) > 2 and now - samples[0][0] > 3.0:
            samples.popleft()
        if len(samples) >= 2 and now > samples[0][0]:
            spd = (done - samples[0][1]) / (now - samples[0][0])
            _state["speed"] = round(max(0.0, spd))
            if total and spd > 0 and total > done:
                _state["eta"] = int((total - done) / spd)
        if now - _dl["last_msg"] >= 0.6:
            _dl["last_msg"] = now
            spd_mb = _state["speed"] / 1024 / 1024
            eta = _state["eta"]
            eta_txt = f" · 剩余约 {eta} 秒" if eta > 0 else ""
            _state["message"] = (
                f"正在从{_SOURCE_NAMES.get(_state.get('source'), '网盘')}下载更新包… "
                f"{spd_mb:.1f} MB/s{eta_txt}"
            )


def _worker(source: str, assets: list, latest_version: str) -> None:
    """更新线程：获取升级包（GitHub 下载 / 网盘转存下载）→ 解压校验 → 生成部署脚本。"""
    try:
        version_label = latest_version or "latest"
        _prepare_workdir(version_label)
        if source == "github":
            _log(f"开始从 GitHub 下载（{len(assets)} 个包体）")
            zip_path = _download_package(assets, version_label)
        else:
            zip_path, real_ver = update_netdisk.fetch(
                source, latest_version, WORK_DIR,
                stage=_stage, on_progress=_netdisk_progress,
            )
            version_label = real_ver
            with _lock:
                _state["latest_version"] = real_ver
        _install_package(zip_path, version_label)
    except (UpdateError, update_netdisk.SourceError) as e:
        _log(f"更新失败：{e}")
        _state.update(state="error", error=str(e), message="更新失败")
    except Exception as e:
        _log(f"更新失败：{e.__class__.__name__}: {e}")
        _state.update(state="error", error=f"{e.__class__.__name__}: {e}", message="更新失败")


# ---------------------------------------------------------------- 部署
def _write_updater_script(new_pkg_dir: Path, wait_pid: int, top: str = "GameSaveCloudDisk") -> Path:
    """平台分发：Windows 仍生成 .bat；macOS 生成 POSIX shell 脚本。

    ``top`` 为工具包解压后的顶层目录名，由 _tool_top_dir 从 ZIP 探测得到：
    Windows 恒为 GameSaveCloudDisk（行为不变），Mac 为 DLVPlayer_macOS_v<版本>_<架构>。
    """
    if platform_compat.IS_MAC:
        return _write_updater_sh(new_pkg_dir, wait_pid, top)
    return _write_updater_bat(new_pkg_dir, wait_pid, top)


def _write_updater_sh(new_pkg_dir: Path, wait_pid: int, top: str = "GameSaveCloudDisk") -> Path:
    """macOS 部署脚本（UTF-8 / LF）：等待退出 → 逐项覆盖 → 重启 → 清理。

    绝不镜像删除目标目录：save_proj/ 用户数据必须原样保留。
    实验阶段 Mac 源码运行 PACKAGED=False 不会触发本脚本；此实现是为后续
    .app 分发预留的安全分支，避免直接沿用 Windows 的 cmd/robocopy 而崩溃。
    """
    pkg_root = new_pkg_dir / top
    install_root = config.ROOT_DIR
    if not pkg_root.is_dir():
        raise UpdateError(f"更新包解压后缺少 {top} 目录")
    entries = sorted(pkg_root.iterdir(), key=lambda p: (not p.is_dir(), p.name))
    lines = [
        "#!/bin/sh",
        "# GameSaveCloudDisk 自动更新部署脚本（自动生成，完成后自删）",
        "set -u",
        f"NEW={shlex_quote(str(new_pkg_dir))}",
        f"INST={shlex_quote(str(install_root))}",
        f"WAIT_PID={int(wait_pid)}",
        "i=0",
        'while kill -0 "$WAIT_PID" 2>/dev/null; do',
        '  i=$((i+1)); [ "$i" -gt 60 ] && break',
        "  sleep 1",
        "done",
    ]
    for entry in entries:
        rel = entry.name
        src = shlex_quote(str(pkg_root / rel))
        dst = shlex_quote(str(install_root / rel))
        if entry.is_dir():
            lines.append(f"mkdir -p {dst} 2>/dev/null || true")
            lines.append(f"(cd {src} && tar cf - .) | (cd {dst} && tar xf -)")
        else:
            lines.append(f"cp -f {src} {dst} 2>/dev/null || true")
    lines += [
        # 运行时守卫：Mac 下若 site-packages 结构不同，只探测不回滚
        f'"$INST/python/bin/python3" "$INST/passion/runtime_guard.py" >/dev/null 2>&1 || true',
        f'cd "$INST" && nohup sh "$INST/一键启动_mac.command" >/dev/null 2>&1 &',
        f"rm -rf {shlex_quote(str(new_pkg_dir))}",
        'rm -f "$0"',
        "exit 0",
    ]
    sh_path = WORK_DIR / "updater_mac.sh"
    sh_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    sh_path.chmod(0o755)
    return sh_path


def shlex_quote(value: str) -> str:
    """POSIX shell 单引号转义（路径含空格 / 中文 / 单引号时仍安全）。"""
    return "'" + str(value).replace("'", "'\\''") + "'"


def _write_updater_bat(new_pkg_dir: Path, wait_pid: int, top: str = "GameSaveCloudDisk") -> Path:
    """生成部署脚本（GBK 编码：cmd 默认代码页 CP936 可正确解析中文路径）。

    脚本职责：等待服务进程退出 → 逐项覆盖安装目录 → 直接以新控制台拉起一键启动.bat →
    清理 TEMP 下载缓存与解压目录 → 自删。
    覆盖范围为更新包内存在的顶层项（目录用 robocopy /E，文件用 copy /Y），
    绝不整目录镜像（/MIR），避免误删安装目录内的 save_proj 用户数据。
    ``top`` 恒为 GameSaveCloudDisk（v1.68.0 改名只动 ZIP 文件名，包内结构不变），
    保留参数只为与 Mac 部署脚本统一签名，生成的脚本内容与改造前逐字一致。
    """
    pkg_root = new_pkg_dir / top
    install_root = config.ROOT_DIR
    if not pkg_root.is_dir():
        raise UpdateError(f"更新包解压后缺少 {top} 目录")

    # 目录项在前（robocopy 耗时，趁早执行）；exe 排在文件最后（确保旧启动器进程已退出解锁）
    dirs = [p for p in pkg_root.iterdir() if p.is_dir()]
    files = [p for p in pkg_root.iterdir() if not p.is_dir()]
    # False 在前，新旧名称的启动器 exe 都排到最后，避免覆盖仍被占用的旧进程文件
    files.sort(key=lambda p: p.name in (_LAUNCHER_EXE,) + _LEGACY_LAUNCHER_EXES)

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
    # v1.32.1：覆盖完成后立即做一次运行时自愈。此时旧服务进程已退出、文件已解锁，
    # guard 会把用户环境里被 pip 升级 / 旧版残留造成的多版本混装恢复为随包干净快照，
    # 避免「升级完仍然报错」。guard 为纯标准库、零第三方依赖，失败也不阻断后续启动
    # （一键启动.bat 在启动服务前还会再跑一次，双保险）。
    lines.append(
        f'"{install_root}\\python\\python.exe" '
        f'"{install_root}\\passion\\runtime_guard.py"'
    )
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
        # v1.42.1：取任务快照再遍历，避免与新建任务并发修改字典触发迭代异常
        running = [j for j in engine.jobs_snapshot() if j.get("status") == "running"]
        if running:
            raise UpdateError(f"有 {len(running)} 个备份/还原任务正在进行，请等待完成后再安装更新")
        _state["state"] = "deploying"
        _state["message"] = "正在部署更新，服务即将自动重启…"
    # v1.37.0：自动更新完成后（服务重启）需还原每家网盘的「首次有效 Cookie」
    # 标记，并对当前有效的 Cookie 重新自动转存使用密语。标记写在 save_proj/data，
    # 部署脚本只覆盖更新包内的顶层项，不会动用户数据，重启后仍可读取。
    try:
        from . import secret_transfer

        secret_transfer.write_pending(
            version.current()["version"], str(_state.get("latest_version") or "")
        )
    except Exception as exc:  # noqa: BLE001 - 标记失败绝不阻断更新
        print(f"[更新] 写入密语转存待处理标记失败（不阻断更新）：{exc}")
    # 脱离父进程启动部署脚本：本进程退出后脚本继续等待→覆盖→重启服务
    if platform_compat.IS_MAC:
        subprocess.Popen(
            ["/bin/sh", str(bat_path)],
            cwd=str(WORK_DIR),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    else:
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

# ---------------------------------------------------------------- 手动更新：本地工具包 ZIP（v1.55.0）
# 用户自行从官网下载完整工具包 ZIP 后拖入；上传阶段只做结构校验并展示，
# 确定更新后复用 _install_package() 生成部署脚本，再走既有 ready → apply → 重启链路。
MANUAL_UPLOAD_DIR = platform_compat.temp_root(config.ROOT_DIR) / "gscd_manual_update"
# v1.68.0：工具包改名，手动更新也要能从新名解析版本；兼容旧名与 Mac 名。
# 覆盖：GameSaveCloudDisk_v1.68.0 / DLVPlayer_Windows_v1.68.0 / DLVPlayer_macOS_v1.68.0_arm64
_UPDATE_VER_RE = re.compile(
    r"(?:DLVPlayer[_-](?:Windows|macOS)|GameSaveCloudDisk)[_-]?v?(\d+(?:\.\d+){1,3})", re.I
)
_manual_uploads: dict = {}
_manual_upload_lock = threading.Lock()


def manual_new_token():
    "分配随机 token 与工具包临时落盘路径，并清理两小时前的残留。"
    MANUAL_UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    now = time.time()
    for p in MANUAL_UPLOAD_DIR.glob("*.zip"):
        try:
            if now - p.stat().st_mtime > 7200:
                p.unlink(missing_ok=True)
                with _manual_upload_lock:
                    _manual_uploads.pop(p.stem, None)
        except OSError:
            pass
    token = uuid.uuid4().hex
    return token, MANUAL_UPLOAD_DIR / (token + ".zip")


def manual_analyze_saved(token: str, path: Path, filename: str, size: int) -> dict:
    """校验已落盘 ZIP 是否为本程序完整工具包；不合法时删除并返回 ok=False。

    v1.55.0：错误只记录 message，等 ``with ZipFile`` 关闭后再 unlink，
    避免 Windows 上删除打开中的文件抛 PermissionError 覆盖真实错误提示。
    """
    rec = {"token": token, "name": filename, "size": int(size)}
    error = ""

    if size <= 0:
        error = "文件为空，请确认压缩包完整"
    elif not zipfile.is_zipfile(path):
        error = "不是有效的 ZIP 压缩包"
    else:
        try:
            with zipfile.ZipFile(path) as zf:
                names = zf.namelist()
                # v1.68.0：平台化顶层目录探测——Windows 恒为 GameSaveCloudDisk（行为不变），
                # Mac 为 DLVPlayer_macOS_v<版本>_<架构>，两者都能手动更新。
                top = _tool_top_dir(names)
                if not top:
                    expect = ("DLVPlayer_macOS_v<版本>_<架构>" if platform_compat.IS_MAC
                              else "GameSaveCloudDisk")
                    error = f"不是本程序的更新包（缺少 {expect} 顶层目录）"
                else:
                    if platform_compat.IS_MAC and top.lower().startswith("dlvplayer_macos_v"):
                        # Mac 自包含包：python/bin/python3 + passion + 一键启动_mac.command
                        core_marks = (f"{top}/passion/", f"{top}/python/",
                                      f"{top}/一键启动_mac.command")
                    else:
                        # Windows 分支：core_marks 逐字保持改造前内容（含 3 个启动器 exe 兼容）
                        core_marks = ("GameSaveCloudDisk/passion/", "GameSaveCloudDisk/python/",
                                      "GameSaveCloudDisk/" + _LAUNCHER_EXE) + tuple(
                            "GameSaveCloudDisk/" + name for name in _LEGACY_LAUNCHER_EXES)
                    if not any(n.startswith(core_marks) for n in names):
                        expect_name = ("DLVPlayer_macOS_vX.Y.Z_<架构>.zip" if platform_compat.IS_MAC
                                       else "DLVPlayer_Windows_vX.Y.Z.zip")
                        error = f"这不是完整工具包（更像插件包）：未找到 passion / python / 启动器，请到官网下载 {expect_name}"
                    else:
                        for n in names:
                            if n.startswith("/") or "\\" in n or ".." in n.split("/"):
                                error = "压缩包包含非法路径"
                                break
        except (zipfile.BadZipFile, OSError) as e:
            error = "压缩包损坏：" + e.__class__.__name__

    if error:
        path.unlink(missing_ok=True)
        return dict(rec, ok=False, error=error)
    m = _UPDATE_VER_RE.search(filename or "")
    ver = m.group(1) if m else ""
    with _manual_upload_lock:
        _manual_uploads[token] = dict(rec, version=ver)
    return dict(rec, ok=True, version=ver, error="")


def start_manual(token: str) -> dict:
    "确定更新升级：载入已上传的工具包 ZIP，后台解压校验并生成部署脚本。"
    with _manual_upload_lock:
        rec = _manual_uploads.get(str(token))
    if not rec:
        raise UpdateError("更新包已失效，请重新选择 ZIP 文件")
    src = MANUAL_UPLOAD_DIR / (str(token) + ".zip")
    if not src.is_file():
        raise UpdateError("更新包临时文件丢失，请重新选择 ZIP 文件")
    version_label = rec.get("version") or "manual"
    size = int(rec.get("size") or 0)
    with _lock:
        if _state["state"] in ("downloading", "extracting", "ready", "deploying"):
            raise UpdateError("更新已在进行中，请勿重复操作")
        _state.update({
            "state": "downloading", "percent": 0, "downloaded": 0, "total": size,
            "message": "正在载入手动选择的更新包…", "error": "",
            "latest_version": version_label, "speed": 0, "eta": 0, "connections": 0,
            "source": "manual", "logs": [], "bat_path": "",
        })
        threading.Thread(target=_manual_worker,
                         args=(str(token), src, version_label, size), daemon=True).start()
    _log("手动更新：已选择本地更新包 " + str(rec.get("name") or ""))
    return status()


def _manual_worker(token: str, src: Path, version_label: str, size: int) -> None:
    "把上传的 ZIP 复制进工作目录（带进度），再复用 _install_package 解压并生成部署脚本。"
    try:
        _prepare_workdir(version_label)
        dest = WORK_DIR / ("GameSaveCloudDisk_v" + version_label + ".zip")
        done = 0
        with _lock:
            _state.update(state="downloading", percent=0, downloaded=0, total=size,
                          message="正在载入手动选择的更新包…")
        with open(src, "rb") as f, open(dest, "wb") as out:
            while True:
                chunk = f.read(1024 * 1024)
                if not chunk:
                    break
                out.write(chunk)
                done += len(chunk)
                with _lock:
                    _state["downloaded"] = done
                    if size:
                        _state["percent"] = min(99, round(done * 100 / size))
        _log("更新包载入完成（" + ("%.1f" % (done / 1024 / 1024)) + " MB），正在解压校验…")
        _install_package(dest, version_label)
    except UpdateError as e:
        _log("更新失败：" + str(e))
        _state.update(state="error", error=str(e), message="更新失败")
    except OSError as e:
        msg = "更新包读取失败（%s），请重新选择 ZIP 文件" % e.__class__.__name__
        _log("更新失败：" + msg)
        _state.update(state="error", error=msg, message="更新失败")
    except Exception as e:
        msg = e.__class__.__name__ + ": " + str(e)
        _log("更新失败：" + msg)
        _state.update(state="error", error=msg, message="更新失败")
    finally:
        src.unlink(missing_ok=True)
        with _manual_upload_lock:
            _manual_uploads.pop(token, None)

