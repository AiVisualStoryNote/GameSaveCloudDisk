"""自动更新 · 网盘源（百度网盘 / 夸克网盘）。

与 GitHub 源的最大差别在前半段：GitHub 的 Release 附件可以直接下载，而网盘分享
必须先**转存到用户自己的网盘**才能读取其中的升级包，因此必须有该网盘的 Cookie。

完整链路
--------
1. 读取 ``update_shares.json`` 中该网盘的官方分享地址（改地址只需改 JSON）；
2. 用「当前生效 Cookie」构造 provider，真实调用 account_info + list_dir 验证凭据；
   没有 Cookie / Cookie 失效都在这里给出明确提示；
3. 解析分享（share_items）后列出分享文件夹内容（share_children），定位目标版本 ZIP；
   兼容两种分享布局：
     - 文件夹内直接放 ``GameSaveCloudDisk_vX.Y.Z.zip``（当前官方分享即此形态）；
     - 按版本号建子目录、ZIP 放在子目录内（``vX.Y.Z/GameSaveCloudDisk_vX.Y.Z.zip``）；
4. 转存到用户网盘**根目录**：没有同名发布文件夹时先建目录，再只转存目标 ZIP；
   已有同名文件夹时仅补转存目标 ZIP —— 绝不重复转存整目录、绝不删除用户其它内容；
5. 转存完成后在用户网盘里轮询定位该 ZIP（网盘索引有延迟），下载到本地工作目录；
6. 后续解压 / 校验 / 部署与 GitHub 源完全一致，由 ``core/update.py`` 统一负责。

平台限制：三家网盘都不允许「转存自己创建的分享」。若当前账号正是分享者本人，
会给出明确提示并建议改用 GitHub 更新（这不是客户端缺陷）。
"""
import json
import re
import time
from pathlib import Path

from .. import config
from ..providers.base import ProviderError
from . import platform_compat
from . import version as version_core
from .credential_store import credential_store
from .registry import get_provider

# 支持网盘更新的网盘（迅雷暂无官方分享更新源）
UPDATE_CLOUDS = ("baidu", "quark")
# 各网盘根目录 handle（与 core/secret_transfer.py 保持一致）
ROOT_HANDLE = {"baidu": "/", "quark": "0"}
SHARES_PATH = config.PASSION_DIR / "app" / "update_shares.json"

# v1.68.0 双平台工具包命名（GitHub / 网盘共用同一套平台判别）：
#   Windows 新名：DLVPlayer_Windows_v1.68.0.zip
#   Windows 旧名：GameSaveCloudDisk_v1.68.0.zip / GameSaveCloudDisk_1.68.0.zip（历史分享兼容）
#   Mac 名：      DLVPlayer_macOS_v1.68.0_arm64.zip（与 mac_release/pack_macos.py 一致）
# 三个正则都认，但按「当前运行平台」过滤：Windows 客户端永不选 Mac 包，反之亦然。
_WIN_ZIP_RE = re.compile(r"^DLVPlayer_Windows_v([0-9][0-9A-Za-z.\-]*)\.zip$", re.I)
_LEGACY_WIN_ZIP_RE = re.compile(r"^GameSaveCloudDisk_v?([0-9][0-9A-Za-z.\-]*)\.zip$", re.I)
_MAC_ZIP_RE = re.compile(r"^DLVPlayer_macOS_v([0-9][0-9A-Za-z.\-]*)_(arm64|x86_64)\.zip$", re.I)
# 保留旧名字段供外部引用 / 测试兼容；平台化的判别走 _zip_info。
_ZIP_RE = _LEGACY_WIN_ZIP_RE
# 网盘里 Mac 工具包所在的子目录（用户确认名）。Mac 包与 Windows 包同在发布目录下，
# 只是多一层此子目录。匹配时优先进入该子目录；同时也做通用一层子目录扫描兜底。
_MAC_SUBDIR_HINT = "macos安装包相关"


class SourceError(Exception):
    """网盘更新业务错误：message 直接面向用户展示。"""


def load_links() -> dict:
    """读取网盘更新分享配置；文件缺失 / 损坏时返回空字典（该渠道显示为未配置）。"""
    try:
        data = json.loads(SHARES_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    links = data.get("links") if isinstance(data, dict) else None
    return links if isinstance(links, dict) else {}


def source_status() -> dict:
    """各网盘更新源可用性（只读本地凭据库，不发起网络请求）。

    前端三张渠道卡片据此展示 Cookie 状态：没有凭据时在卡片下方提示
    「请先在 Cookie 管理中准备并选用」，并禁用确定按钮。
    """
    links = load_links()
    out = {}
    for cloud in UPDATE_CLOUDS:
        link = links.get(cloud) or {}
        rec = credential_store.get_effective(cloud)
        configured = bool(str(link.get("url") or "").strip())
        has_cookie = bool(rec)
        if not configured:
            reason = "未配置官方分享地址"
        elif not has_cookie:
            reason = "尚未配置 Cookie 凭据"
        else:
            reason = ""
        out[cloud] = {
            "cloud": cloud,
            "cloud_name": config.CLOUD_NAMES.get(cloud, cloud),
            "configured": configured,
            "has_cookie": has_cookie,
            "alias": (rec or {}).get("alias", ""),
            "ready": configured and has_cookie,
            "reason": reason,
        }
    return out


def _zip_info(name: str) -> tuple:
    """解析升级包文件名，返回 (version, platform, arch)。

    platform ∈ {'windows','macos',''}；arch 仅 Mac 包有意义（arm64/x86_64）。
    非本程序工具包返回 ('', '', '')。三种命名（Windows 新/旧、Mac）统一在此判别，
    用包名而非网盘目录决定平台，确保 Windows 与 Mac 包不串。
    """
    n = str(name or "")
    m = _WIN_ZIP_RE.match(n)
    if m:
        return m.group(1).strip("vV."), "windows", ""
    m = _LEGACY_WIN_ZIP_RE.match(n)
    if m:
        return m.group(1).strip("vV."), "windows", ""
    m = _MAC_ZIP_RE.match(n)
    if m:
        return m.group(1).strip("vV."), "macos", m.group(2).lower()
    return "", "", ""


def _zip_version(name: str) -> str:
    """兼容旧调用：只取版本号（不区分平台）。"""
    return _zip_info(name)[0]


def _zip_name_rank(name: str) -> int:
    """同版本工具包的命名优先级（数字越小越优先），v1.70.1 起显式区分。

    Windows 新名 ``DLVPlayer_Windows_v*`` = 0（首选），旧名
    ``GameSaveCloudDisk_v*`` = 1（兼容老网盘分享兜底）；Mac 包只有一种命名，
    返回 0。与 ``core/update.py::_name_rank`` 规则保持一致，确保 GitHub / 网盘
    两条链路在「新旧包同时在」时都选新名，不依赖网盘返回顺序。
    """
    low = str(name or "").lower()
    if low.startswith("gamesaveclouddisk_v"):
        return 1
    return 0


def _platform_of_current() -> str:
    """当前运行平台：'macos' / 'windows'（unsupported 按 Windows 处理，行为与改造前一致）。"""
    return "macos" if platform_compat.IS_MAC else "windows"


def _match_arch(arch: str) -> bool:
    """Mac 包架构是否适配本机；Windows 包无架构标记恒为 True。"""
    if not arch:
        return True
    return platform_compat.machine_arch() == arch


def _pick_zip(children, want_version: str, expand=None):
    """在分享文件夹内容里挑出**本平台**的目标升级包，返回 (ShareItem, 版本号, platform, arch) 或 None。

    先看文件夹直接子文件，再展开一层子目录（兼容「版本号目录」布局，以及 Mac 包所在的
    ``MacOS安装包相关`` 子目录）。按当前运行平台过滤：Windows 客户端只认 Windows 包，
    Mac 客户端只认与本机架构匹配的 Mac 包，两者绝不互相取用。
    优先精确匹配 want_version；没有则退回分享内最高版本（由调用方提示用户）。
    """
    cur_plat = _platform_of_current()
    cands: list = []

    def _collect(items, from_subdir: bool = False):
        for it in items:
            if it.is_dir:
                continue
            ver, plat, arch = _zip_info(it.name)
            if not ver or plat != cur_plat or not _match_arch(arch):
                continue
            # Windows 包通常在发布目录根部；Mac 包在其子目录。都收进候选，
            # 平台过滤已保证不会串包，子目录来源不影响后续转存。
            cands.append((it, ver, plat, arch))

    _collect(children)
    if expand is not None:
        # 优先进入「MacOS安装包相关」这类已知子目录，再兜底扫描其它一层子目录。
        subdirs = [it for it in children if it.is_dir]
        subdirs.sort(key=lambda it: 0 if _MAC_SUBDIR_HINT in str(it.name or "").lower() else 1)
        for it in subdirs:
            try:
                sub_items = expand(it)
            except Exception:  # noqa: BLE001 - 某个子目录不可读不影响其它候选
                continue
            _collect(sub_items, from_subdir=True)
    if not cands:
        return None
    # v1.70.1：同版本若分享里有新旧两个命名包，新名优先、旧名兜底；
    # 关键：不能依赖 children（网盘列表）的返回顺序，必须显式按命名排序。
    cands.sort(key=lambda c: (_zip_name_rank(c[0].name), str(c[0].name)))
    if want_version:
        key = version_core._semver_key(want_version)
        for it, ver, plat, arch in cands:
            if version_core._semver_key(ver) == key:
                return it, ver, plat, arch
    cands.sort(key=lambda x: version_core._semver_key(x[1]), reverse=True)
    it, ver, plat, arch = cands[0]
    return it, ver, plat, arch


def _ensure_folder(provider, cloud: str, name: str, stage) -> tuple:
    """确保用户网盘根目录存在发布文件夹，返回 (handle, 是否本次新建)。

    不删除任何已有内容；只有根目录完全没有同名文件夹时才创建，转存失败时
    调用方可用「是否本次新建」判断能否安全清理这个空目录。
    """
    root = ROOT_HANDLE[cloud]
    nodes = provider.list_dir(root)
    hit = next((n for n in nodes if n["name"] == name and n["is_dir"]), None)
    if hit:
        return hit["id"], False
    stage(18, f"正在网盘根目录创建「{name}」文件夹…")
    handle = provider.mkdir(root, name)
    # 夸克「写-索引分离」：建目录后列表要等后台索引落盘才可见
    waiter = getattr(provider, "wait_dir_visible", None)
    if callable(waiter):
        handle = waiter(root, name, handle) or handle
    return handle, True


def _remove_if_empty(provider, handle: str) -> None:
    """转存失败时清理本次新建的空文件夹，绝不动用户已有的非空目录。"""
    try:
        if not provider.list_dir(handle):
            provider.delete_dir(handle)
    except Exception:  # noqa: BLE001 - 清理失败不影响主流程与错误提示
        pass


def _locate_zip(provider, folder_handle: str, name: str):
    """在用户网盘发布文件夹里定位转存后的 ZIP（轮询等待索引可见）。

    newcopy 语义下重名会生成 ``xxx(1).zip``，因此按去掉副本后缀的主干前缀匹配，
    并优先取修改时间最新的一份。
    """
    stem = re.sub(r"\(\d+\)(?=\.zip$)", "", name, flags=re.I)[:-4]
    for _ in range(12):
        nodes = provider.list_dir(folder_handle)
        hits = [
            n for n in nodes
            if not n["is_dir"] and (n["name"] == name or n["name"].startswith(stem))
        ]
        if hits:
            hits.sort(key=lambda n: n.get("mtime") or 0, reverse=True)
            return hits[0]
        time.sleep(1.0)
    raise SourceError("转存成功但未能在网盘目录中定位到更新包，请稍后重试")


def fetch(
    cloud: str,
    want_version: str,
    dest_dir: Path,
    stage=None,
    on_progress=None,
) -> tuple:
    """从网盘获取升级包，返回 (本地 ZIP 路径, 实际版本号)。

    stage(percent, message)  : 阶段进度（验证 / 转存 / 定位 / 下载），由调用方写状态机；
    on_progress(done, total) : 下载字节进度，直接透传给 provider.download_file。
    """
    stage = stage or (lambda p, m: None)
    name = config.CLOUD_NAMES.get(cloud, cloud)
    if cloud not in UPDATE_CLOUDS:
        raise SourceError(f"{name}暂不支持网盘自动更新")

    link = load_links().get(cloud) or {}
    if not str(link.get("url") or "").strip():
        raise SourceError(f"未配置{name}更新分享地址（passion/app/update_shares.json）")

    rec = credential_store.get_effective(cloud)
    if not rec:
        raise SourceError(
            f"尚未配置{name} Cookie：请先在「管理 Cookie」中粘贴并选用一条有效凭据，再回来更新"
        )

    stage(3, f"正在验证{name} Cookie 有效性…")
    try:
        provider = get_provider(cloud, rec.get("alias"))
        provider.account_info()
        provider.list_dir(ROOT_HANDLE[cloud])
    except ProviderError as e:
        raise SourceError(f"{name} Cookie 无效或已过期：{e.message}") from e

    stage(8, f"正在解析{name}官方分享…")
    try:
        snap = provider.share_items(link["url"], link.get("pwd", ""))
        children = provider.share_children(snap, snap.folder)
    except ProviderError as e:
        raise SourceError(f"解析{name}分享失败：{e.message}") from e

    picked = _pick_zip(children, want_version,
                       expand=lambda it: provider.share_children(snap, it))
    if not picked:
        # 提示按当前平台给出正确的包名形态，避免误导用户去找另一个平台的包
        expect_name = ("DLVPlayer_macOS_v<版本>_<架构>.zip" if _platform_of_current() == "macos"
                       else "DLVPlayer_Windows_v<版本>.zip（或历史 GameSaveCloudDisk_v<版本>.zip）")
        raise SourceError(
            f"{name}分享中未找到本平台的升级包（{expect_name}），请确认分享内容是否完整"
        )
    target, ver, plat, arch = picked
    if want_version and version_core._semver_key(ver) != version_core._semver_key(want_version):
        # 分享里还没有目标版本：只有「分享内更新」才继续，绝不能拿旧包当升级包安装
        if version_core._semver_key(ver) < version_core._semver_key(want_version):
            raise SourceError(
                f"{name}分享内最新只有 v{ver}，尚未提供 v{want_version}，请稍后再试或改用 GitHub 更新"
            )
        stage(10, f"{name}分享中暂无 v{want_version}，改用分享内最新 v{ver}")

    folder, created = _ensure_folder(provider, cloud, snap.folder_name, stage)
    stage(20, f"正在把 v{ver} 更新包转存到{name}根目录…")
    existing = None
    try:
        for n in provider.list_dir(folder):
            if not n["is_dir"] and n["name"] == target.name:
                existing = n
                break
    except ProviderError:
        existing = None
    if existing:
        stage(24, f"{name}中已存在 {target.name}，跳过转存")
        node = existing
    else:
        try:
            provider.transfer_items([target], folder, snap)
        except Exception as e:  # noqa: BLE001 - 平台/网络原因统一转为用户可读提示
            if created:
                _remove_if_empty(provider, folder)  # 清理本次新建的空目录，避免污染用户网盘
            raise SourceError(
                f"{name}转存失败：{getattr(e, 'message', e)}。"
                f"提示：网盘不允许转存自己创建的分享，若当前账号就是分享者本人，请改用 GitHub 更新"
            ) from e
        stage(25, "转存完成，正在网盘中定位更新包…")
        node = _locate_zip(provider, folder, target.name)

    size = int(node.get("size") or 0)
    dest = Path(dest_dir) / f"GameSaveCloudDisk_v{ver}.zip"
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        dest.unlink(missing_ok=True)
    human = f"{size / 1024 / 1024:.0f} MB" if size else "未知大小"
    stage(30, f"正在从{name}下载更新包（{human}）…")
    try:
        provider.download_file(node["id"], dest, progress=on_progress)
    except ProviderError as e:
        raise SourceError(f"从{name}下载更新包失败：{e.message}") from e
    if not dest.is_file() or dest.stat().st_size <= 0:
        raise SourceError(f"从{name}下载的更新包为空，请重试或改用 GitHub 更新")
    return dest, ver
