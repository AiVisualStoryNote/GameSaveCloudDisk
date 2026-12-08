"""插件包安装（百度网盘 / 夸克网盘）。

背景
----
v1.50.0 起发布拆成两个包：工具包（不含 ``plugins/``）与插件包（只有 ``plugins/``）。
工具包体积降到 70–90 MiB，可以直接整包上传 GitHub Release；插件包约 400 MiB
（DLSS 5 引擎占绝大部分），**不上传 GitHub**，由发布者放到百度 / 夸克官方分享，
用户点界面上的「插件安装」从网盘转存下载安装。

完整链路
--------
1. 读取 ``update_shares.json`` 中该网盘的官方分享地址（与自动更新共用同一份配置）；
2. 用当前生效 Cookie 构造 provider，真实调用 account_info + list_dir 验证凭据；
3. 解析分享并列出内容（含一层子目录），只挑 ``GameSaveCloudDisk_Plugins_v*.zip``，
   优先与当前程序版本配对，没有配对版本时退回分享内最高版本；
4. **清理用户网盘根目录里的旧插件包**（只删同名模式、且不是本次目标的那几个），
   保证根目录只留最新一版，避免历史插件包越积越多；
5. 把目标包转存到用户网盘**根目录**（同版本已存在则跳过转存）；
6. 在根目录轮询定位该包并下载到本地临时目录（带字节进度）；
7. 解压 → 校验 ``GameSaveCloudDisk/plugins/`` 结构 → 覆盖写入程序 ``plugins/``
   （保留用户其它插件目录，只覆盖包内出现的条目）→ 清理旧字节码 →
   调用插件中枢热重载，界面刷新插件元数据即可生效，无需重启程序；
8. 记录已安装版本到 ``save_proj/data/plugins_installed.json``。

平台限制：网盘不允许转存自己创建的分享（夸克 code=41017 / 百度 errno=2），
若当前账号正是分享者本人，会给出明确提示而不是卡在转存。
"""
import json
import os
import re
import shutil
import threading
import time
import zipfile
from pathlib import Path

from .. import config
from ..providers.base import ProviderError
from . import version as version_core
from .credential_store import credential_store
from .registry import get_provider

# 支持网盘安装插件的网盘
PLUGIN_CLOUDS = ("baidu", "quark")
# 各网盘根目录 handle（与 core/update_netdisk.py 保持一致）
ROOT_HANDLE = {"baidu": "/", "quark": "0"}
SHARES_PATH = config.PASSION_DIR / "app" / "update_shares.json"

# 插件包命名：GameSaveCloudDisk_Plugins_v1.50.0.zip（与工具包同版本号，用于配对）
_PLUGIN_RE = re.compile(r"^GameSaveCloudDisk_Plugins_v?([0-9][0-9A-Za-z.\-]*)\.zip$", re.I)
_NAME_TPL = "GameSaveCloudDisk_Plugins_v{ver}.zip"
PLUGIN_VERSION_FILE = "plugins_version.txt"

WORK_DIR = Path(os.environ.get("TEMP", str(config.ROOT_DIR))) / "gscd_plugin"
INSTALLED_PATH = config.DATA_DIR / "plugins_installed.json"

_CLOUD_NAME = {"baidu": "百度网盘", "quark": "夸克网盘"}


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
    "version": "",
    "deleted": [],          # 本次清理掉的网盘旧插件包名
    "logs": [],
}
_lock = threading.Lock()
_recent = {"ts": 0.0, "msg": ""}


# ---------------------------------------------------------------- 基础信息
def _log(msg: str) -> None:
    """追加一条阶段日志并同步到 message（前端进度对话框同时展示进度条与日志）。"""
    with _lock:
        _state["logs"].append({"t": time.strftime("%H:%M:%S"), "msg": msg})
        if len(_state["logs"]) > 300:
            del _state["logs"][:-300]
        _state["message"] = msg


def status() -> dict:
    """当前安装任务状态快照（前端约 0.7 秒轮询一次）。"""
    with _lock:
        snap = dict(_state)
        snap["logs"] = list(_state["logs"])
        return snap


def _stage(percent: int, message: str) -> None:
    """阶段进度（验证 / 解析 / 清理 / 转存 / 定位）：同步进度条与日志。"""
    with _lock:
        _state["state"] = "running"
        _state["percent"] = max(0, min(99, int(percent)))
        _state["message"] = message
    _log(message)


def _progress(done: int, total: int) -> None:
    """下载字节进度：映射到 30%–92%（前 30% 留给凭证校验、清理与转存）。"""
    now = time.time()
    with _lock:
        _state["downloaded"] = max(0, int(done))
        if total:
            _state["total"] = int(total)
            _state["percent"] = min(92, 30 + int(done * 62 / total))
        if now - _recent["ts"] >= 0.6:
            _recent["ts"] = now
            mb = done / 1024 / 1024
            _state["message"] = f"正在下载插件包… 已完成 {mb:.1f} MB"
            _recent["msg"] = _state["message"]


def local_plugins() -> list:
    """扫描程序目录 plugins/*/plugin.json，返回当前已安装插件摘要（不加载代码）。"""
    root = config.ROOT_DIR / "plugins"
    out = []
    if not root.is_dir():
        return out
    for d in sorted(root.iterdir()):
        meta_path = d / "plugin.json"
        if not d.is_dir() or not meta_path.is_file():
            continue
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            meta = {}
        try:
            size_mb = sum(f.stat().st_size for f in d.rglob("*") if f.is_file()) / 1024 / 1024
        except OSError:
            size_mb = 0.0
        out.append({
            "id": d.name,
            "name": str(meta.get("name") or d.name),
            "version": str(meta.get("version") or ""),
            "description": str(meta.get("description") or ""),
            "size_mb": round(size_mb, 1),
        })
    return out


def installed_info() -> dict:
    """读取上次安装记录（版本 / 时间 / 来源）；缺失或损坏时返回空结构。"""
    try:
        data = json.loads(INSTALLED_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _save_installed(ver: str, source: str, plugins: list) -> None:
    INSTALLED_PATH.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "version": ver,
        "time": time.strftime("%Y-%m-%d %H:%M:%S"),
        "source": source,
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


def sources() -> dict:
    """插件安装渠道状态（只读本地凭据库，不发网络请求）。"""
    links = _load_links()
    items = []
    for cloud in PLUGIN_CLOUDS:
        link = links.get(cloud) or {}
        rec = credential_store.get_effective(cloud)
        configured = bool(str(link.get("url") or "").strip())
        has_cookie = bool(rec)
        if not configured:
            reason = "未配置官方分享地址"
        elif not has_cookie:
            reason = "缺少凭证，请先配置 Cookie"
        else:
            reason = ""
        items.append({
            "source": cloud,
            "name": _CLOUD_NAME[cloud],
            "configured": configured,
            "has_cookie": has_cookie,
            "alias": (rec or {}).get("alias", ""),
            "ready": configured and has_cookie,
            "reason": reason,
        })
    return {
        "sources": items,
        "current_version": version_core.current().get("version", ""),
        "installed": installed_info(),
        "local": local_plugins(),
    }


# ---------------------------------------------------------------- 分享内选包
def _version_of(name: str) -> str:
    m = _PLUGIN_RE.match(name or "")
    return (m.group(1) if m else "").strip("vV.")


def _pick_plugin(children, want_version: str, expand=None):
    """在分享内容里挑插件包，返回 (ShareItem, 版本号) 或 None。

    优先与当前程序版本配对（两包版本号一致的发布约定）；没有配对版本时退回
    分享内最高版本 —— 便于分享先行更新、程序稍后升级的场景。
    """
    cands = []
    for it in children:
        if it.is_dir:
            continue
        ver = _version_of(it.name)
        if ver:
            cands.append((it, ver))
    if expand is not None:
        for it in children:
            if not it.is_dir:
                continue
            try:
                sub_items = expand(it)
            except Exception:  # noqa: BLE001 - 单个子目录不可读不影响其它候选
                continue
            for sub in sub_items:
                if sub.is_dir:
                    continue
                ver = _version_of(sub.name)
                if ver:
                    cands.append((sub, ver))
    if not cands:
        return None
    if want_version:
        key = version_core._semver_key(want_version)
        for it, ver in cands:
            if version_core._semver_key(ver) == key:
                return it, ver
    cands.sort(key=lambda x: version_core._semver_key(x[1]), reverse=True)
    return cands[0]


def _purge_old(provider, root: str, keep_name: str) -> list:
    """删除用户网盘根目录里的旧插件包，只保留本次要安装的那一个。

    约束：仅根目录、仅匹配插件包命名（GameSaveCloudDisk_Plugins_v*.zip）、
    且绝不删除本次目标包 —— 因此不会碰到用户任何其它文件。
    """
    try:
        nodes = provider.list_dir(root)
    except ProviderError:
        return []
    olds = [
        n["name"] for n in nodes
        if not n["is_dir"] and n["name"] != keep_name and _PLUGIN_RE.match(n["name"])
    ]
    if not olds:
        return []
    try:
        deleted = provider.delete_same_names(root, olds)
    except Exception:  # noqa: BLE001 - 清理失败不阻断安装，只是根目录会多留旧包
        return []
    return deleted or []


def _locate(provider, root: str, name: str):
    """在根目录轮询定位转存后的插件包（网盘索引有延迟）。

    newcopy 语义下重名会生成 ``xxx(1).zip``，因此按去掉副本后缀的主干前缀匹配，
    并优先取修改时间最新的一份。
    """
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


# ---------------------------------------------------------------- 安装
def _install_tree(src_plugins: Path) -> tuple:
    """把解压出的 plugins/ 覆盖到程序目录，返回 (写入条目数, 被占用文件列表)。

    只覆盖包内出现的条目，不删除程序目录里其它插件（避免用户自装插件被清掉）。
    单个文件被占用（例如 DLSS 5 引擎正在运行）时记录后继续，最后统一提示。
    """
    dest = config.ROOT_DIR / "plugins"
    dest.mkdir(parents=True, exist_ok=True)
    written = 0
    failed = []
    for item in sorted(src_plugins.iterdir()):
        target = dest / item.name
        try:
            if item.is_dir():
                shutil.copytree(
                    item, target, dirs_exist_ok=True,
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
                )
                written += 1
            else:
                shutil.copy2(item, target)
                written += 1
        except (OSError, shutil.Error) as e:
            failed.append(f"{item.name}（{e.__class__.__name__}）")
    # 旧字节码可能与新代码不匹配，统一清掉让 Python 重新生成
    for pyc in list(dest.rglob("__pycache__")):
        shutil.rmtree(pyc, ignore_errors=True)
    return written, failed


def _hot_reload() -> dict:
    """调用插件中枢重新扫描并合并声明式能力，返回摘要（失败不影响安装结果）。"""
    try:
        from .plugins import install as hub_install

        return hub_install() or {}
    except Exception as e:  # noqa: BLE001 - 热重载异常不应让安装判定为失败
        return {"error": f"{e.__class__.__name__}: {e}"}


def start(source: str) -> dict:
    """开始安装插件（后台线程），source = baidu / quark；返回初始状态快照。"""
    source = (source or "").strip().lower()
    if source not in PLUGIN_CLOUDS:
        raise PluginInstallError(f"未知的插件安装来源：{source}")
    rec = credential_store.get_effective(source)
    if not rec:
        raise PluginInstallError(
            f"缺少{_CLOUD_NAME[source]}凭证：请先在「管理 Cookie」中粘贴并选用一条有效凭据，再回来安装插件"
        )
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
            "version": "",
            "deleted": [],
            "logs": [],
        })
        threading.Thread(target=_worker, args=(source,), daemon=True).start()
    _log(f"插件安装来源：{_CLOUD_NAME[source]}")
    return status()


def _worker(source: str) -> None:
    """安装线程：验证 → 解析 → 清理旧包 → 转存 → 下载 → 解压 → 覆盖 → 热重载。"""
    name = _CLOUD_NAME[source]
    root = ROOT_HANDLE[source]
    want = version_core.current().get("version", "")
    try:
        link = _load_links().get(source) or {}
        if not str(link.get("url") or "").strip():
            raise PluginInstallError(f"未配置{name}插件包分享地址（passion/app/update_shares.json）")

        _stage(3, f"正在验证{name} Cookie 有效性…")
        try:
            provider = get_provider(source, (credential_store.get_effective(source) or {}).get("alias"))
            provider.account_info()
            provider.list_dir(root)
        except ProviderError as e:
            raise PluginInstallError(f"{name} Cookie 无效或已过期：{e.message}") from e
        _log(f"{name} 凭据有效")

        _stage(8, f"正在解析{name}官方分享…")
        try:
            snap = provider.share_items(link["url"], link.get("pwd", ""))
            children = provider.share_children(snap, snap.folder)
        except ProviderError as e:
            raise PluginInstallError(f"解析{name}分享失败：{e.message}") from e

        picked = _pick_plugin(children, want, expand=lambda it: provider.share_children(snap, it))
        if not picked:
            raise PluginInstallError(
                f"{name}分享中没有插件包（GameSaveCloudDisk_Plugins_v*.zip），请确认分享内容是否完整"
            )
        target, ver = picked
        if want and version_core._semver_key(ver) != version_core._semver_key(want):
            _log(f"提示：分享内插件包为 v{ver}，当前程序 v{want}，版本未配对（继续使用 v{ver}）")
        with _lock:
            _state["version"] = ver
        _log(f"已选中插件包 {target.name}")

        _stage(14, f"正在清理{name}根目录的旧版插件包…")
        deleted = _purge_old(provider, root, target.name)
        if deleted:
            with _lock:
                _state["deleted"] = deleted
            _log(f"已删除旧插件包 {len(deleted)} 个：{'、'.join(deleted[:6])}")
        else:
            _log("根目录没有需要清理的旧插件包")

        _stage(20, f"正在把插件包转存到{name}根目录…")
        existing = None
        try:
            for n in provider.list_dir(root):
                if not n["is_dir"] and n["name"] == target.name:
                    existing = n
                    break
        except ProviderError:
            existing = None
        if existing:
            _log(f"根目录已存在 {target.name}，跳过转存")
            node = existing
        else:
            try:
                provider.transfer_items([target], root, snap)
            except Exception as e:  # noqa: BLE001 - 平台/网络原因统一转为用户可读提示
                raise PluginInstallError(
                    f"{name}转存插件包失败：{getattr(e, 'message', e)}。"
                    "提示：网盘不允许转存自己创建的分享，若当前账号就是分享者本人，请改用其它网盘安装"
                ) from e
            _stage(26, "转存完成，正在网盘中定位插件包…")
            node = _locate(provider, root, target.name)

        size = int(node.get("size") or 0)
        if size >= 1024 * 1024:
            human = f"{size / 1024 / 1024:.0f} MB"
        elif size:
            human = f"{size / 1024:.0f} KB"
        else:
            human = "未知大小"
        work = WORK_DIR / f"v{ver}"
        if work.exists():
            shutil.rmtree(work, ignore_errors=True)
        work.mkdir(parents=True, exist_ok=True)
        dest = work / target.name
        _stage(30, f"正在从{name}下载插件包（{human}）…")
        try:
            provider.download_file(node["id"], dest, progress=_progress)
        except ProviderError as e:
            raise PluginInstallError(f"从{name}下载插件包失败：{e.message}") from e
        if not dest.is_file() or dest.stat().st_size <= 0:
            raise PluginInstallError("下载的插件包为空，请重试")
        if size and dest.stat().st_size != size:
            raise PluginInstallError(
                f"插件包大小不一致（期望 {size} 字节，实际 {dest.stat().st_size} 字节），请重试"
            )

        _stage(94, "正在解压校验插件包…")
        extract_dir = work / "extract"
        if extract_dir.exists():
            shutil.rmtree(extract_dir, ignore_errors=True)
        with zipfile.ZipFile(dest) as zf:
            names = zf.namelist()
            if not any(n.startswith("GameSaveCloudDisk/plugins/") for n in names):
                raise PluginInstallError("插件包结构异常（缺少 GameSaveCloudDisk/plugins/ 目录）")
            bad = zf.testzip()
            if bad is not None:
                raise PluginInstallError(f"插件包校验失败：{bad}")
            zf.extractall(extract_dir)

        src_plugins = extract_dir / "GameSaveCloudDisk" / "plugins"
        marked = extract_dir / "GameSaveCloudDisk" / PLUGIN_VERSION_FILE
        if marked.is_file():
            try:
                marked_ver = marked.read_text(encoding="utf-8").strip()
                if marked_ver and version_core._semver_key(marked_ver) != version_core._semver_key(ver):
                    _log(f"提示：包内版本标记 v{marked_ver} 与文件名 v{ver} 不一致，以文件名 v{ver} 为准")
            except OSError:
                pass

        _stage(97, "正在写入插件文件…")
        written, failed = _install_tree(src_plugins)
        if failed:
            raise PluginInstallError(
                "部分插件文件被占用，安装未完成：" + "、".join(failed[:5])
                + "。请先关闭正在使用插件的窗口（例如全屏视频的 DLSS 5 引擎）或退出程序后重试"
            )
        _log(f"已写入 {written} 个插件目录/文件")

        summary = _hot_reload()
        if summary.get("error"):
            _log(f"热重载提示：{summary['error']}")
        else:
            _log("插件已热重载，界面刷新后即可使用")
        _save_installed(ver, source, [p["id"] for p in local_plugins()])

        shutil.rmtree(extract_dir, ignore_errors=True)
        dest.unlink(missing_ok=True)
        with _lock:
            _state.update(state="done", percent=100, message=f"插件 v{ver} 安装完成")
        _log(f"插件 v{ver} 安装完成，共 {len(local_plugins())} 个插件可用")
    except PluginInstallError as e:
        _log(f"插件安装失败：{e}")
        with _lock:
            _state.update(state="error", error=str(e), message="插件安装失败")
    except Exception as e:  # noqa: BLE001 - 未预期异常也要给前端可读结果
        msg = f"{e.__class__.__name__}: {e}"
        _log(f"插件安装失败：{msg}")
        with _lock:
            _state.update(state="error", error=msg, message="插件安装失败")
