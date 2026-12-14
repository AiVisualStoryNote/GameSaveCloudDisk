"""插件安装 / 升级（百度网盘 / 夸克网盘）。

发布模型
--------
v1.51.0 起每个插件独立打包、独立版本：工具包内随附 ``passion/app/plugins_manifest.json``
（由 pack_release.py 生成），列出每个插件的目标版本与包文件名；插件包本身走
百度 / 夸克网盘分享分发，**不进 GitHub**。

因此「有没有更新」是一个纯本地的判断：拿清单里的目标版本与 ``plugins/<id>/plugin.json``
的已装版本比较即可，不需要联网，也不会因为网络不通而误报。

完整链路
--------
1. 读清单得到待装 / 待升级插件列表（前端已勾选的子集）；
2. 校验网盘 Cookie 有效性（一次），解析官方分享（一次）；
3. 逐个插件：在分享里定位 ``GameSaveCloudDisk_Plugin_<id>_v<ver>.zip`` →
   清理用户网盘根目录里**该插件**的旧版本包（其它插件的包绝不动）→
   转存到根目录（同版本已存在则跳过）→ 轮询定位 → 下载 →
   解压校验 ``GameSaveCloudDisk/plugins/<id>/`` → 覆盖安装到 plugins/<id>；
4. 全部完成后热重载插件中枢；装了 FFmpeg 组件时重置 ffmpeg 路径缓存，立即生效；
5. 记录每个插件的已装版本到 ``save_proj/data/plugins_installed.json``。

安装过程不可中断：后端不提供取消入口，前端进度对话框也没有关闭 / 后台按钮。
"""
import json
import os
import re
import shutil
import subprocess
import threading
import time
import uuid
import zipfile
from pathlib import Path

from .. import config
from ..providers.base import ProviderError, ShareItem
from . import platform_compat
from . import version as version_core
from .credential_store import credential_store
from .registry import get_provider

PLUGIN_CLOUDS = ("baidu", "quark")
ROOT_HANDLE = {"baidu": "/", "quark": "0"}
SHARES_PATH = config.PASSION_DIR / "app" / "update_shares.json"
MANIFEST_PATH = config.PASSION_DIR / "app" / "plugins_manifest.json"

# 插件包命名：GameSaveCloudDisk_Plugin_<id>_v<版本>.zip（id 里允许 - 和 _）
_PLUGIN_RE = re.compile(
    r"^GameSaveCloudDisk_Plugin_(?P<id>.+?)_v(?P<ver>[0-9][0-9A-Za-z.\-]*)\.zip$", re.I
)
_NAME_TPL = "GameSaveCloudDisk_Plugin_{id}_v{ver}.zip"

WORK_DIR = platform_compat.temp_root(config.ROOT_DIR) / "gscd_plugin"
INSTALLED_PATH = config.DATA_DIR / "plugins_installed.json"
PLUGINS_DIR = config.ROOT_DIR / "plugins"

_CLOUD_NAME = {"baidu": "百度网盘", "quark": "夸克网盘"}


def _platform_name() -> str:
    "面向用户的平台名（macOS / Windows），用于「当前系统不支持该插件」提示。"
    if platform_compat.IS_MAC:
        return "macOS"
    if platform_compat.IS_WINDOWS:
        return "Windows"
    return platform_compat.PLATFORM_KEY


class PluginInstallError(Exception):
    """插件安装业务错误：message 直接面向用户展示。"""


_state = {
    "state": "idle",        # idle / running / done / error
    "percent": 0,
    "downloaded": 0,
    "total": 0,
    "message": "",
    "error": "",
    "source": "",
    "current": "",          # 正在处理的插件 id
    "index": 0,             # 第几个（从 1 开始）
    "count": 0,             # 本次共几个
    "done": [],             # 成功安装的插件 id
    "failed": [],           # 失败项 [{id, error}]
    "deleted": [],
    "logs": [],
}
_lock = threading.Lock()
_recent = {"ts": 0.0}


# ---------------------------------------------------------------- 状态与日志
def _log(msg: str) -> None:
    with _lock:
        _state["logs"].append({"t": time.strftime("%H:%M:%S"), "msg": msg})
        if len(_state["logs"]) > 400:
            del _state["logs"][:-400]
        _state["message"] = msg


def status() -> dict:
    with _lock:
        snap = dict(_state)
        snap["logs"] = list(_state["logs"])
        snap["done"] = list(_state["done"])
        snap["failed"] = list(_state["failed"])
        snap["deleted"] = list(_state["deleted"])
        return snap


def _stage(percent: int, message: str) -> None:
    with _lock:
        _state["state"] = "running"
        _state["percent"] = max(0, min(99, int(percent)))
        _state["message"] = message
    _log(message)


def _progress(lo: int, hi: int, done: int, total: int) -> None:
    """把单个插件的下载字节进度映射到 [lo, hi] 区间。"""
    now = time.time()
    with _lock:
        _state["downloaded"] = max(0, int(done))
        if total:
            _state["total"] = int(total)
            pct = lo + int(max(0, min(done, total)) * (hi - lo) / total)
            _state["percent"] = max(0, min(99, pct))
        if now - _recent["ts"] >= 0.6:
            _recent["ts"] = now
            _state["message"] = f"正在下载 {_state['current']}… 已完成 {done / 1024 / 1024:.1f} MB"


# ---------------------------------------------------------------- 清单与本地状态
def expected_manifest() -> dict:
    """读取随工具包分发的插件清单；缺失或损坏返回空字典（视为无更新信息）。"""
    try:
        data = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def local_plugins() -> dict:
    """扫描 plugins/*/plugin.json，返回 {id: {version,name,size_mb,resource_only}}。"""
    out = {}
    if not PLUGINS_DIR.is_dir():
        return out
    for d in sorted(PLUGINS_DIR.iterdir()):
        meta_path = d / "plugin.json"
        if not d.is_dir() or not meta_path.is_file():
            continue
        # Mac 端跳过 Windows 专属插件（dlss5），避免展示无意义的安装 / 更新项
        if not platform_compat.plugin_supported(d.name):
            continue
        # Mac 的 FFmpeg 由 macos_ffmpeg.py 内置的原生二进制提供（开箱即用），
        # 与 Windows 的 ffmpeg.exe 独立插件包是两条隔离链路；
        # 不在插件管理器里展示它，避免用户误以为还需要手动安装组件。
        if platform_compat.IS_MAC and d.name == "ffmpeg":
            continue
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            meta = {}
        try:
            size_mb = sum(f.stat().st_size for f in d.rglob("*") if f.is_file()) / 1024 / 1024
        except OSError:
            size_mb = 0.0
        pid = str(meta.get("id") or d.name)
        out[pid] = {
            "id": pid,
            "name": str(meta.get("name") or d.name),
            "version": str(meta.get("version") or ""),
            "description": str(meta.get("description") or ""),
            "size_mb": round(size_mb, 1),
            "resource_only": bool(meta.get("resource_only")),
        }
    return out


def installed_info() -> dict:
    try:
        data = json.loads(INSTALLED_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _save_installed(plugins: dict) -> None:
    INSTALLED_PATH.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "updated": time.strftime("%Y-%m-%d %H:%M:%S"),
        "plugins": plugins,
    }
    INSTALLED_PATH.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def _load_links() -> dict:
    try:
        data = json.loads(SHARES_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    links = data.get("links") if isinstance(data, dict) else None
    return links if isinstance(links, dict) else {}


def _load_owner_dirs() -> dict:
    """开发者本人在网盘中实际存放发布文件的目录（同账号时直接读取，不再转存）。"""
    try:
        data = json.loads(SHARES_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    dirs = data.get("owner_dirs") if isinstance(data, dict) else None
    return dirs if isinstance(dirs, dict) else {}


def _as_share_items(nodes: list) -> list:
    """把 list_dir 的节点字典包装成 ShareItem，复用 _find_package 的匹配逻辑。"""
    return [ShareItem(id=str(n.get("id") or ""), name=str(n.get("name") or ""),
                      is_dir=bool(n.get("is_dir"))) for n in nodes]


def _cmp(a: str, b: str) -> int:
    ka, kb = version_core._semver_key(a), version_core._semver_key(b)
    return (ka > kb) - (ka < kb)


def items() -> list:
    """每个插件的安装状态（清单为准，本地版本为已装版本）。

    action 语义：
        install —— 本地没装
        upgrade —— 清单目标版本比已装版本新
        none    —— 已是最新（仍允许勾选，效果为卸载重装）
    """
    manifest = expected_manifest()
    local = local_plugins()
    out = []
    for p in manifest.get("plugins") or []:
        pid = str(p.get("id") or "")
        if not pid:
            continue
        # 平台专属插件一律不展示（当前仅 dlss5：Magpie / D3D12 / nvngx_dlssnr.dll /
        # gscd_filter.exe，纯 Windows 专属）。Windows 侧 plugin_supported() 恒为 True，
        # 本分支不生效，行为与改造前逐字一致。
        if not platform_compat.plugin_supported(pid):
            continue
        # 清单里的 ffmpeg 条目描述的是 Windows 的 ffmpeg.exe 插件包；
        # Mac 已内置原生 FFmpeg，不能引导用户去网盘转存 Windows 插件包。
        if platform_compat.IS_MAC and pid == "ffmpeg":
            continue
        target = str(p.get("version") or "")
        cur = local.get(pid)
        cur_ver = (cur or {}).get("version", "")
        if not cur:
            action = "install"
        elif target and _cmp(target, cur_ver) > 0:
            action = "upgrade"
        else:
            action = "none"
        out.append({
            "id": pid,
            "name": str(p.get("name") or pid),
            "description": str(p.get("description") or ""),
            "target": target,
            "installed": cur_ver,
            "action": action,
            "package": str(p.get("package") or ""),
            "size": int(p.get("size") or 0),
            "resource_only": bool(p.get("resource_only")),
            "installed_size_mb": (cur or {}).get("size_mb", 0),
        })
    # 本地自装、清单里没有的插件也列出来（状态 unknown，不给勾选）
    known = {i["id"] for i in out}
    for pid, cur in local.items():
        if pid in known:
            continue
        out.append({
            "id": pid, "name": cur["name"], "description": cur["description"],
            "target": "", "installed": cur["version"], "action": "external",
            "package": "", "size": 0, "resource_only": cur["resource_only"],
            "installed_size_mb": cur["size_mb"],
        })
    return out


def sources() -> dict:
    """插件安装渠道状态 + 插件列表 + 按钮态（只读本地，不发网络请求）。

    button_state：
        install —— 一个插件都没装（按钮显示「插件安装」）
        update  —— 有插件可升级（按钮显示「更新插件」并高亮闪烁）
        idle    —— 已装且全部最新（按钮灰显但仍可点，进去可重装）
    """
    links = _load_links()
    src = []
    for cloud in PLUGIN_CLOUDS:
        link = links.get(cloud) or {}
        rec = credential_store.get_effective(cloud)
        configured = bool(str(link.get("url") or "").strip())
        has_cookie = bool(rec)
        if not configured:
            reason = "未配置官方分享地址"
        elif not has_cookie:
            reason = "缺少凭证，请先配置"
        else:
            reason = ""
        src.append({
            "source": cloud,
            "name": _CLOUD_NAME[cloud],
            "configured": configured,
            "has_cookie": has_cookie,
            "alias": (rec or {}).get("alias", ""),
            "ready": configured and has_cookie,
            "reason": reason,
        })
    rows = items()
    installable = [r for r in rows if r["action"] in ("install", "upgrade", "none")]
    installed = [r for r in installable if r["installed"]]
    upgradable = [r["id"] for r in installable if r["action"] in ("install", "upgrade")]
    if not installed:
        button = "install"
    elif upgradable:
        button = "update"
    else:
        button = "idle"
    manifest = expected_manifest()
    return {
        "sources": src,
        "items": rows,
        "button_state": button,
        "installed_count": len(installed),
        "upgradable": upgradable,
        "current_version": version_core.current().get("version", ""),
        "manifest_version": manifest.get("app_version", ""),
        "manifest_generated": manifest.get("generated", ""),
        "manifest_available": bool(manifest.get("plugins")),
        "installed_record": installed_info(),
        "running": _state["state"] == "running",
        # v1.66.1：前端按本机平台切换插件说明文案（macOS 不展示 DLSS 5）。
        # 以服务端 platform_compat 为准，不用浏览器 UA——手机连 Windows 主机时
        # UA 是 iPhone，按 UA 判断会把 Windows 主机误判成 macOS。
        "platform": platform_compat.PLATFORM_KEY,
    }


# ---------------------------------------------------------------- 分享内定位
def _parse_name(name: str):
    m = _PLUGIN_RE.match(name or "")
    return (m.group("id"), m.group("ver")) if m else (None, None)


def _find_package(children, entry: dict, expand=None):
    """在分享内容里找指定插件的目标版本包，返回 ShareItem 或 None。

    优先精确匹配清单里的包名；找不到再按 id 匹配（取最高版本），
    便于分享先行上传、清单版本稍旧的场景。

    v1.68.0 双平台目录隔离：
    - 插件 id 自带平台标记（Windows 专属 dlss5 / Mac 专属 ffmpeg_macos_<arch>），
      按 id 精确匹配天然隔离两平台包，不会互相取用；
    - ``expand`` 由一层改为**递归多层**子目录搜索（限深 4 层），这样 Mac 插件包
      放在「MacOS安装包相关/plugins」等更深层目录时也能被正确定位；Windows 包
      仍在发布目录根部，取用顺序不受影响。
    """
    pid = entry["id"]
    want_name = entry.get("package") or _NAME_TPL.format(id=pid, ver=entry["target"])
    cands = []

    def _scan(items, depth: int):
        for it in items:
            if it.is_dir:
                if expand is not None and depth < 4:
                    try:
                        _scan(expand(it), depth + 1)
                    except Exception:  # noqa: BLE001 - 子目录不可读不影响其它候选
                        pass
                continue
            ipid, ver = _parse_name(it.name)
            # id 精确匹配即平台隔离：Mac 专属 id 不会被 Windows 条目命中，反之亦然。
            if ipid == pid:
                cands.append((it, ver))

    _scan(children, 0)
    if not cands:
        return None
    for it, _ver in cands:
        if it.name == want_name:
            return it
    cands.sort(key=lambda x: version_core._semver_key(x[1]), reverse=True)
    return cands[0][0]


def _purge_old(provider, root: str, pid: str, keep_name: str) -> list:
    """清理网盘根目录里**该插件**的旧版本包，其它插件的包一概不动。"""
    try:
        nodes = provider.list_dir(root)
    except ProviderError:
        return []
    olds = [
        n["name"] for n in nodes
        if not n["is_dir"] and n["name"] != keep_name and _parse_name(n["name"])[0] == pid
    ]
    if not olds:
        return []
    try:
        return provider.delete_same_names(root, olds) or []
    except Exception:  # noqa: BLE001 - 清理失败不阻断安装，只是根目录会多留旧包
        return []


def _locate(provider, root: str, name: str):
    """在根目录轮询定位转存后的包（网盘索引有延迟；newcopy 会生成 xxx(1).zip）。"""
    stem = re.sub(r"\(\d+\)(?=\.zip$)", "", name, flags=re.I)[:-4]
    for _ in range(12):
        nodes = provider.list_dir(root)
        hits = [
            n for n in nodes
            if not n["is_dir"] and (n["name"] == name or n["name"].startswith(stem))
        ]
        if hits:
            hits.sort(key=lambda n: n.get("mtime") or 0, reverse=True)
            return hits[0]
        time.sleep(1.0)
    raise PluginInstallError("转存成功但未能在网盘根目录定位到插件包，请稍后重试")


# ---------------------------------------------------------------- 安装落盘
def _install_plugin_dir(pid: str, src: Path) -> tuple:
    """把解压出的 plugins/<id> 覆盖安装到程序目录，返回 (文件数, 失败说明)。

    先完整复制到 ``.<id>.new``，再删除旧目录并改名，避免「删了旧的、新的没拷进去」。
    文件被占用（例如 DLSS 5 引擎正在运行）时抛出可读错误。
    """
    PLUGINS_DIR.mkdir(parents=True, exist_ok=True)
    staging = PLUGINS_DIR / f".{pid}.new"
    shutil.rmtree(staging, ignore_errors=True)
    try:
        shutil.copytree(src, staging, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    except (OSError, shutil.Error) as e:
        shutil.rmtree(staging, ignore_errors=True)
        raise PluginInstallError(f"复制插件文件失败：{e.__class__.__name__}: {e}") from e
    files = sum(1 for f in staging.rglob("*") if f.is_file())
    dest = PLUGINS_DIR / pid
    if dest.exists():
        try:
            shutil.rmtree(dest)
        except OSError as e:
            shutil.rmtree(staging, ignore_errors=True)
            raise PluginInstallError(
                f"无法移除旧版插件目录 plugins/{pid}（{e.__class__.__name__}）。"
                "请先关闭正在使用该插件的窗口（例如全屏视频的 DLSS 5 引擎）后重试"
            ) from e
    try:
        staging.rename(dest)
    except OSError as e:
        raise PluginInstallError(f"启用新插件目录失败（{e.__class__.__name__}），请重试") from e
    for pyc in list(dest.rglob("__pycache__")):
        shutil.rmtree(pyc, ignore_errors=True)
    return files, ""


def _hot_reload() -> dict:
    try:
        from .plugins import install as hub_install

        return hub_install() or {}
    except Exception as e:  # noqa: BLE001 - 热重载异常不应让安装判定为失败
        return {"error": f"{e.__class__.__name__}: {e}"}


def _post_apply(pid: str) -> None:
    """安装后的副作用：FFmpeg 组件需要重置路径缓存才能立即被识别。

    Windows 分支（``pid == "ffmpeg"``）行为逐字不变。Mac 专用 FFmpeg 插件
    （id 形如 ``ffmpeg_macos_arm64``）额外补 Unix 可执行位与清隔离属性：
    ``zipfile.extractall`` 不会恢复 ZIP 的 Unix 权限，不补会导致二进制不可执行。
    """
    mac_ffmpeg_plugin = platform_compat.IS_MAC and str(pid).startswith("ffmpeg_macos_")
    if pid != "ffmpeg" and not mac_ffmpeg_plugin:
        return
    if mac_ffmpeg_plugin:
        d = PLUGINS_DIR / pid
        if d.is_dir():
            for f in d.rglob("ffmpeg*"):
                if not f.is_file() or f.name.endswith(".json"):
                    continue
                try:
                    f.chmod(0o755)
                    subprocess.run(["xattr", "-d", "com.apple.quarantine", str(f)],
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                   timeout=8, check=False)
                except (OSError, subprocess.SubprocessError):
                    pass
    try:
        from .downloader.engine import reset_ffmpeg_cache

        reset_ffmpeg_cache()
    except Exception:  # noqa: BLE001 - 缓存重置失败不影响安装结果
        pass


# ---------------------------------------------------------------- 安装编排
def start(source: str, only=None) -> dict:
    """开始安装 / 升级插件（后台线程）。

    only：勾选的插件 id 列表；为空时自动取「未安装 + 可升级」的全部插件。
    """
    source = (source or "").strip().lower()
    if source not in PLUGIN_CLOUDS:
        raise PluginInstallError(f"未知的插件来源：{source}")
    # 平台专属插件在 items() 里已被排除；这里再兜一层，防止手工构造请求
    # （POST /api/plugins/install {"plugins": ["dlss5"]}）绕过界面。
    # 放在凭据校验之前：这类请求永远不可能成功，不该先要求用户去配 Cookie。
    if only:
        blocked = [str(i) for i in only if not platform_compat.plugin_supported(i)]
        if blocked:
            raise PluginInstallError(
                f"当前系统（{_platform_name()}）不支持插件 {'、'.join(blocked)}："
                "该插件为 Windows 专属（依赖 Magpie / D3D12 / .exe），macOS 版不提供"
            )
    if not credential_store.get_effective(source):
        raise PluginInstallError(
            f"缺少{_CLOUD_NAME[source]}凭证：请先在「管理 Cookie」中粘贴并选用一条有效凭据，再回来安装插件"
        )
    rows = {r["id"]: r for r in items()}
    if only:
        targets = [rows[i] for i in only if i in rows and rows[i]["action"] != "external"]
    else:
        targets = [r for r in rows.values() if r["action"] in ("install", "upgrade")]
    if not targets:
        raise PluginInstallError("没有需要安装或升级的插件")
    with _lock:
        if _state["state"] == "running":
            raise PluginInstallError("插件安装已在进行中，请勿重复操作")
        _state.update({
            "state": "running",
            "percent": 0,
            "downloaded": 0,
            "total": 0,
            "message": f"正在准备从{_CLOUD_NAME[source]}安装插件…",
            "error": "",
            "source": source,
            "current": "",
            "index": 0,
            "count": len(targets),
            "done": [],
            "failed": [],
            "deleted": [],
            "logs": [],
        })
        threading.Thread(target=_worker, args=(source, targets), daemon=True).start()
    _log(f"插件来源：{_CLOUD_NAME[source]}，本次共 {len(targets)} 个插件")
    return status()


def _worker(source: str, targets: list) -> None:
    name = _CLOUD_NAME[source]
    root = ROOT_HANDLE[source]
    total = len(targets)
    done_ids = []
    failed = []
    installed = {}
    try:
        link = _load_links().get(source) or {}
        if not str(link.get("url") or "").strip():
            raise PluginInstallError(f"未配置{name}插件分享地址（passion/app/update_shares.json）")

        _stage(2, f"正在验证{name} Cookie 有效性…")
        try:
            provider = get_provider(source, (credential_store.get_effective(source) or {}).get("alias"))
            provider.account_info()
            provider.list_dir(root)
        except ProviderError as e:
            raise PluginInstallError(f"{name} Cookie 无效或已过期：{e.message}") from e
        _log(f"{name} 凭据有效")

        _stage(6, f"正在解析{name}官方分享…")
        try:
            snap = provider.share_items(link["url"], link.get("pwd", ""))
        except ProviderError as e:
            raise PluginInstallError(f"解析{name}分享失败：{e.message}") from e

        # v1.54.0 同账号直取：当前 Cookie 账号就是分享者本人（发布者自己）时，
        # 网盘不允许把自己创建的分享转存到自己网盘，改为从开发者网盘实际存放目录
        # 的 plugins 子目录直接列包下载；普通用户仍走原「解析分享 → 清理根目录旧包
        # → 转存 → 下载」链路，行为完全不变。
        owner_mode = False
        owner_nodes = []
        owner_label = ""
        try:
            same = bool(provider.share_owner_is_self(snap))
        except Exception:  # noqa: BLE001 - 判断失败一律按普通用户处理
            same = False
        if same:
            owner_dir = str(_load_owner_dirs().get(source) or "").strip()
            if owner_dir:
                plugins_dir = owner_dir.rstrip("/") + "/plugins"
                try:
                    handle = provider.resolve_dir_path(plugins_dir)
                    root_nodes = provider.list_dir(handle)
                    owner_nodes = [n for n in root_nodes if not n["is_dir"]]
                    # v1.68.0：递归一层子目录，兼容 Mac 插件包放在子目录（如
                    # 「MacOS安装包相关/plugins」）的布局；Windows 无子目录时结果与原来一致。
                    for sub in [n for n in root_nodes if n["is_dir"]]:
                        try:
                            sub_handle = sub.get("id") or sub.get("path") or str(sub.get("name"))
                            owner_nodes.extend(
                                [n for n in provider.list_dir(str(sub_handle)) if not n["is_dir"]]
                            )
                        except ProviderError:
                            continue
                    owner_mode = True
                    owner_label = plugins_dir
                    _log(f"检测到当前账号即分享者本人，直接从开发者网盘目录读取：{plugins_dir}")
                except ProviderError as e:
                    _log(f"同账号直取目录不可用（{e.message}），回退到分享转存链路")
            else:
                _log("检测到当前账号即分享者本人，但未配置开发者目录，回退到分享转存链路")
        if not owner_mode:
            try:
                children = provider.share_children(snap, snap.folder)
            except ProviderError as e:
                raise PluginInstallError(f"解析{name}分享失败：{e.message}") from e

        span = 92.0 / total
        for idx, entry in enumerate(targets, 1):
            pid = entry["id"]
            # 兜底：网盘分享目录里 Windows / Mac 插件包是混放的，任何路径都不允许
            # 把平台专属插件（dlss5）落到 macOS 的 plugins/ 下。Windows 恒为 True。
            if not platform_compat.plugin_supported(pid):
                _log(f"[{idx}/{total}] 跳过 {pid}：{_platform_name()} 不支持该 Windows 专属插件")
                continue
            with _lock:
                _state["current"] = pid
                _state["index"] = idx
            base = 6 + (idx - 1) * span
            _log(f"[{idx}/{total}] {entry['name']} → v{entry['target'] or entry['installed']}")
            try:
                if owner_mode:
                    _stage(int(base + 1), f"正在开发者网盘目录 {owner_label} 中定位 {pid} 插件包…")
                    hit = _find_package(_as_share_items(owner_nodes), entry)
                    if hit is None:
                        raise PluginInstallError(
                            f"开发者网盘目录 {owner_label} 中没有 {entry['package'] or pid}，"
                            "请先把该插件包上传到该目录"
                        )
                    pkg_name = hit.name
                    node = next((n for n in owner_nodes if n["name"] == pkg_name), None)
                    if node is None:
                        raise PluginInstallError(f"无法定位 {pkg_name}，请稍后重试")
                    _log(f"同账号直取：跳过转存，直接下载 {pkg_name}")
                else:
                    _stage(int(base + 1), f"正在{name}分享中定位 {pid} 插件包…")
                    target = _find_package(children, entry,
                                           expand=lambda it: provider.share_children(snap, it))
                    if target is None:
                        raise PluginInstallError(
                            f"{name}分享中没有 {entry['package'] or pid}，"
                            "请先把该插件包上传到分享目录"
                        )
                    pkg_name = target.name

                    deleted = _purge_old(provider, root, pid, pkg_name)
                    if deleted:
                        with _lock:
                            _state["deleted"].extend(deleted)
                        _log(f"已清理旧版 {pid} 包：{'、'.join(deleted[:4])}")

                    # 转存到网盘根目录
                    existing = None
                    try:
                        for n in provider.list_dir(root):
                            if not n["is_dir"] and n["name"] == pkg_name:
                                existing = n
                                break
                    except ProviderError:
                        existing = None
                    if existing:
                        _log(f"根目录已存在 {pkg_name}，跳过转存")
                        node = existing
                    else:
                        _stage(int(base + 3), f"正在转存 {pkg_name} 到{name}根目录…")
                        try:
                            provider.transfer_items([target], root, snap)
                        except Exception as e:  # noqa: BLE001
                            raise PluginInstallError(
                                f"{name}转存 {pid} 失败：{getattr(e, 'message', e)}。"
                                "提示：网盘不允许转存自己创建的分享，若当前账号就是分享者本人，请改用其它网盘"
                            ) from e
                        node = _locate(provider, root, pkg_name)

                size = int(node.get("size") or 0)
                human = (f"{size / 1024 / 1024:.0f} MB" if size >= 1024 * 1024
                         else (f"{size / 1024:.0f} KB" if size else "未知大小"))
                work = WORK_DIR / pid
                shutil.rmtree(work, ignore_errors=True)
                work.mkdir(parents=True, exist_ok=True)
                dest_zip = work / pkg_name
                _stage(int(base + 5), f"正在下载 {pid}（{human}）…")
                lo, hi = int(base + 5), int(base + span - 4)
                try:
                    provider.download_file(node["id"], dest_zip,
                                           progress=lambda d, t, lo=lo, hi=hi: _progress(lo, hi, d, t))
                except ProviderError as e:
                    raise PluginInstallError(f"下载 {pid} 失败：{e.message}") from e
                if not dest_zip.is_file() or dest_zip.stat().st_size <= 0:
                    raise PluginInstallError(f"下载的 {pid} 插件包为空，请重试")
                if size and dest_zip.stat().st_size != size:
                    raise PluginInstallError(f"{pid} 插件包大小不一致，请重试")

                _stage(int(base + span - 3), f"正在解压校验 {pid}…")
                extract = work / "extract"
                shutil.rmtree(extract, ignore_errors=True)
                with zipfile.ZipFile(dest_zip) as zf:
                    inner = f"GameSaveCloudDisk/plugins/{pid}/"
                    if not any(n.startswith(inner) for n in zf.namelist()):
                        raise PluginInstallError(f"插件包结构异常（缺少 {inner}）")
                    bad = zf.testzip()
                    if bad is not None:
                        raise PluginInstallError(f"插件包校验失败：{bad}")
                    zf.extractall(extract)
                src_dir = extract / "GameSaveCloudDisk" / "plugins" / pid
                files, _ = _install_plugin_dir(pid, src_dir)
                _post_apply(pid)
                ver = _parse_name(pkg_name)[1] or entry["target"]
                installed[pid] = {
                    "version": ver,
                    "time": time.strftime("%Y-%m-%d %H:%M:%S"),
                    "source": source,
                    "files": files,
                }
                done_ids.append(pid)
                _log(f"[{idx}/{total}] {pid} v{ver} 安装完成（{files} 个文件）")
                shutil.rmtree(work, ignore_errors=True)
            except PluginInstallError as e:
                failed.append({"id": pid, "error": str(e)})
                _log(f"[{idx}/{total}] {pid} 失败：{e}")
            except Exception as e:  # noqa: BLE001 - 单个插件失败不阻断后续
                failed.append({"id": pid, "error": f"{e.__class__.__name__}: {e}"})
                _log(f"[{idx}/{total}] {pid} 失败：{e.__class__.__name__}: {e}")

        # 热重载 + 记录（部分成功也要记录，避免重复下载已装好的）
        if done_ids:
            summary = _hot_reload()
            if summary.get("error"):
                _log(f"热重载提示：{summary['error']}")
            else:
                _log("插件已热重载，界面刷新后即可使用")
            prev = (installed_info().get("plugins") or {})
            prev.update(installed)
            _save_installed(prev)

        with _lock:
            _state["done"] = done_ids
            _state["failed"] = failed
        if failed and not done_ids:
            raise PluginInstallError("；".join(f"{f['id']}：{f['error']}" for f in failed[:2]))
        if failed:
            with _lock:
                _state.update(
                    state="error",
                    percent=100,
                    error="部分插件安装失败：" + "；".join(f"{f['id']}：{f['error']}" for f in failed[:2]),
                    message="部分插件安装失败",
                )
            _log("部分插件安装失败，可稍后重试失败的插件")
            return
        with _lock:
            _state.update(state="done", percent=100,
                          message=f"已完成 {len(done_ids)} 个插件的安装")
        _log(f"全部完成：{len(done_ids)} 个插件")
    except PluginInstallError as e:
        _log(f"插件安装失败：{e}")
        with _lock:
            _state.update(state="error", error=str(e), message="插件安装失败")
    except Exception as e:  # noqa: BLE001
        msg = f"{e.__class__.__name__}: {e}"
        _log(f"插件安装失败：{msg}")
        with _lock:
            _state.update(state="error", error=msg, message="插件安装失败")

# ---------------------------------------------------------------- 手动更新：本地 ZIP（v1.55.0）
# 用户在「手动更新」里拖入自行下载的插件包；ZIP 经 raw body 流式上传落盘，
# 先解析结构给出预览，确定后再由本模块安装。临时文件只用随机 token 命名，
# 绝不采用用户提供的文件名拼路径，避免路径穿越。
MANUAL_DIR = platform_compat.temp_root(config.ROOT_DIR) / "gscd_manual_zips"
_MANUAL_ID_RE = re.compile(r"^[A-Za-z0-9_-]+$")
_manual_files: dict = {}
_manual_lock = threading.Lock()


def manual_cleanup(max_age: float = 7200.0) -> None:
    "清理两小时前残留的上传包，避免 TEMP 无限堆积。"
    try:
        MANUAL_DIR.mkdir(parents=True, exist_ok=True)
        now = time.time()
        for p in MANUAL_DIR.glob("*.zip"):
            try:
                if now - p.stat().st_mtime > max_age:
                    p.unlink(missing_ok=True)
                    with _manual_lock:
                        _manual_files.pop(p.stem, None)
            except OSError:
                pass
    except OSError:
        pass


def manual_new_token():
    "分配随机 token 与落盘路径（供 API 层流式写盘）。"
    manual_cleanup()
    token = uuid.uuid4().hex
    MANUAL_DIR.mkdir(parents=True, exist_ok=True)
    return token, MANUAL_DIR / (token + ".zip")


def manual_analyze_saved(token: str, path: Path, filename: str, size: int) -> dict:
    """校验已落盘 ZIP 是否为本程序插件包；不合法时删除临时文件并返回 ok=False。

    v1.55.0：校验错误只记录 message，绝不在此处 unlink——临时文件在
    ``with ZipFile`` 块内仍处于打开状态，Windows 上删除会抛 PermissionError，
    反而把「不是本程序插件包」等有用提示覆盖成「压缩包损坏」。
    统一在 ZipFile 完全关闭后再删一次。
    """
    rec = {"token": token, "name": filename, "size": int(size)}
    error, info = "", {}

    if size <= 0:
        error = "文件为空，请确认压缩包完整"
    elif not zipfile.is_zipfile(path):
        error = "不是有效的 ZIP 压缩包"
    else:
        try:
            with zipfile.ZipFile(path) as zf:
                names = zf.namelist()
                if not names:
                    error = "压缩包内没有文件"
                else:
                    ids = set()
                    for n in names:
                        if n.startswith("/") or "\\" in n or ".." in n.split("/"):
                            error = "压缩包包含非法路径"
                            break
                        m = re.match(r"^GameSaveCloudDisk/plugins/([^/]+)/", n)
                        if not m:
                            error = "不是本程序的插件包（缺少 GameSaveCloudDisk/plugins/<id>/ 结构），请确认选的是 GameSaveCloudDisk_Plugin_*.zip"
                            break
                        ids.add(m.group(1))
                    if not error:
                        if len(ids) != 1:
                            error = "压缩包内混入了多个插件目录，无法识别"
                        else:
                            pid = next(iter(ids))
                            if not _MANUAL_ID_RE.match(pid):
                                error = "插件 id 非法"
                            elif not platform_compat.plugin_supported(pid):
                                # 手动更新允许用户任选本地 ZIP：Windows 用户可能把
                                # dlss5 包发给 Mac 用户，或旧 Windows 机器导出包带回 dlss5。
                                error = (
                                    f"该插件包（{pid}）为 Windows 专属，"
                                    f"{_platform_name()} 版不支持安装，请改用 macOS 可用的插件包"
                                )
                            else:
                                meta_name = "GameSaveCloudDisk/plugins/" + pid + "/plugin.json"
                                if meta_name not in names:
                                    error = "插件包缺少 plugin.json"
                                else:
                                    try:
                                        meta = json.loads(zf.read(meta_name).decode("utf-8"))
                                    except Exception:
                                        error = "plugin.json 无法解析"
                                    else:
                                        if not isinstance(meta, dict):
                                            error = "plugin.json 格式不正确"
                                        elif str(meta.get("id") or pid) != pid:
                                            error = "plugin.json 的 id 与包内目录不一致"
                                        else:
                                            info = {
                                                "plugin_id": pid,
                                                "plugin_name": str(meta.get("name") or pid),
                                                "version": str(meta.get("version") or ""),
                                            }
        except (zipfile.BadZipFile, OSError) as e:
            error = "压缩包损坏：" + e.__class__.__name__

    if error:
        # 此时 ZipFile 已关闭，删除不会触发 Windows 文件占用错误
        path.unlink(missing_ok=True)
        return dict(rec, ok=False, error=error)
    with _manual_lock:
        _manual_files[token] = dict(rec, **info)
    return dict(rec, ok=True, **info)


def manual_start(tokens: list) -> dict:
    "启动本地 ZIP 插件安装（后台线程），复用 _state / status 与前端轮询。"
    with _manual_lock:
        entries, seen = [], set()
        for t in tokens:
            rec = _manual_files.get(str(t))
            if rec and rec["token"] not in seen:
                seen.add(rec["token"])
                entries.append(dict(rec))
    if not entries:
        raise PluginInstallError("没有可安装的插件包，请重新选择 ZIP 文件")
    with _lock:
        if _state["state"] == "running":
            raise PluginInstallError("插件安装已在进行中，请勿重复操作")
        _state.update({
            "state": "running", "percent": 0, "downloaded": 0, "total": 0,
            "message": "正在准备安装本地插件包…", "error": "", "source": "manual",
            "current": "", "index": 0, "count": len(entries), "done": [], "failed": [],
            "deleted": [], "logs": [],
        })
        threading.Thread(target=_manual_worker, args=(entries,), daemon=True).start()
    _log("手动更新：共 " + str(len(entries)) + " 个本地插件包")
    return status()


def _manual_worker(entries: list) -> None:
    "逐个校验 / 解压 / 覆盖安装本地插件包，进度与日志写入 _state。"
    total = len(entries)
    done_ids, failed, installed = [], [], {}
    span = 92.0 / total
    try:
        for idx, rec in enumerate(entries, 1):
            pid = rec["plugin_id"]
            path = MANUAL_DIR / (rec["token"] + ".zip")
            with _lock:
                _state["current"] = pid
                _state["index"] = idx
            base = 6 + (idx - 1) * span
            _log("[" + str(idx) + "/" + str(total) + "] 手动安装 " + rec["plugin_name"]
                 + " → v" + (rec["version"] or "未知"))
            try:
                if not path.is_file():
                    raise PluginInstallError("临时插件包已失效，请重新选择文件")
                _stage(int(base + 1), "正在校验 " + pid + " 插件包…")
                with zipfile.ZipFile(path) as zf:
                    inner = "GameSaveCloudDisk/plugins/" + pid + "/"
                    if not any(n.startswith(inner) for n in zf.namelist()):
                        raise PluginInstallError("插件包结构异常（缺少 " + inner + "）")
                    bad_file = zf.testzip()
                    if bad_file is not None:
                        raise PluginInstallError("插件包校验失败：" + bad_file)
                    work = WORK_DIR / ("manual_" + rec["token"][:8])
                    shutil.rmtree(work, ignore_errors=True)
                    extract = work / "extract"
                    zf.extractall(extract)
                _stage(int(base + span - 3), "正在安装 " + pid + "…")
                src_dir = extract / "GameSaveCloudDisk" / "plugins" / pid
                files, _ = _install_plugin_dir(pid, src_dir)
                _post_apply(pid)
                ver = rec["version"] or (_parse_name(rec["name"])[1] or "")
                installed[pid] = {
                    "version": ver, "time": time.strftime("%Y-%m-%d %H:%M:%S"),
                    "source": "manual", "files": files,
                }
                done_ids.append(pid)
                _log("[" + str(idx) + "/" + str(total) + "] " + pid + " v" + ver
                     + " 安装完成（" + str(files) + " 个文件）")
                shutil.rmtree(work, ignore_errors=True)
            except PluginInstallError as e:
                failed.append({"id": pid, "error": str(e)})
                _log("[" + str(idx) + "/" + str(total) + "] " + pid + " 失败：" + str(e))
            except Exception as e:
                failed.append({"id": pid, "error": e.__class__.__name__ + ": " + str(e)})
                _log("[" + str(idx) + "/" + str(total) + "] " + pid + " 失败："
                     + e.__class__.__name__ + ": " + str(e))
        if done_ids:
            summary = _hot_reload()
            if summary.get("error"):
                _log("热重载提示：" + summary["error"])
            else:
                _log("插件已热重载，界面刷新后即可使用")
            prev = (installed_info().get("plugins") or {})
            prev.update(installed)
            _save_installed(prev)
        with _lock:
            _state["done"] = done_ids
            _state["failed"] = failed
        if failed and not done_ids:
            raise PluginInstallError("；".join(f["id"] + "：" + f["error"] for f in failed[:2]))
        if failed:
            with _lock:
                _state.update(state="error", percent=100,
                              error="部分插件安装失败：" + "；".join(f["id"] + "：" + f["error"] for f in failed[:2]),
                              message="部分插件安装失败")
            _log("部分插件安装失败，可稍后重试失败的插件")
            return
        with _lock:
            _state.update(state="done", percent=100,
                          message="已完成 " + str(len(done_ids)) + " 个插件的安装")
        _log("全部完成：" + str(len(done_ids)) + " 个插件")
    except PluginInstallError as e:
        _log("插件安装失败：" + str(e))
        with _lock:
            _state.update(state="error", error=str(e), message="插件安装失败")
    except Exception as e:
        msg = e.__class__.__name__ + ": " + str(e)
        _log("插件安装失败：" + msg)
        with _lock:
            _state.update(state="error", error=msg, message="插件安装失败")
    finally:
        for rec in entries:
            (MANUAL_DIR / (rec["token"] + ".zip")).unlink(missing_ok=True)
            with _manual_lock:
                _manual_files.pop(rec["token"], None)

