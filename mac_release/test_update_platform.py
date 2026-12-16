# -*- coding: utf-8 -*-
"""macOS 升级链路回归测试（无真实网盘凭据、无外网依赖）。

覆盖：
1. GitHub Release 资产按平台 / 架构严格选包；
2. 百度 / 夸克共用的网盘工具包定位逻辑；
3. 百度 / 夸克插件分享深层目录定位与完整安装 Worker；
4. Mac 工具包顶层目录识别、手动更新跨平台拒绝；
5. ZIP 解压恢复 Unix 可执行权限，并在隔离目录真实执行 Mac 部署脚本。

运行：
    python3 mac_release/test_update_platform.py
"""
from __future__ import annotations

import json
import os
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "passion"))

_IMPORT_TMP = tempfile.TemporaryDirectory(prefix="gscd_update_test_import_")
os.environ["GSCD_SAVE_PROJ_DIR"] = _IMPORT_TMP.name

from app.core import platform_compat as pc  # noqa: E402
from app.core import plugin_install as pi  # noqa: E402
from app.core import update  # noqa: E402
from app.core import update_netdisk as un  # noqa: E402
from app.providers.base import ShareItem, ShareSnapshot  # noqa: E402

FAILED: list[str] = []
ORIGINAL = {
    "is_mac": pc.IS_MAC,
    "is_windows": pc.IS_WINDOWS,
    "platform_key": pc.PLATFORM_KEY,
    "machine_arch": pc.machine_arch,
}
HOST_ARCH = ORIGINAL["machine_arch"]()


def check(name: str, cond: bool, detail="") -> None:
    print(("  PASS " if cond else "  FAIL ") + name + ("" if cond else "  -> " + str(detail)))
    if not cond:
        FAILED.append(name)


def set_platform(mac: bool, arch: str = "arm64") -> None:
    pc.IS_MAC = mac
    pc.IS_WINDOWS = not mac
    pc.PLATFORM_KEY = "macos" if mac else "windows"
    pc.machine_arch = lambda: arch


def restore_platform() -> None:
    pc.IS_MAC = ORIGINAL["is_mac"]
    pc.IS_WINDOWS = ORIGINAL["is_windows"]
    pc.PLATFORM_KEY = ORIGINAL["platform_key"]
    pc.machine_arch = ORIGINAL["machine_arch"]


def asset(name: str, size: int = 1) -> dict:
    return {
        "name": name,
        "size": size,
        "browser_download_url": "https://github.com/example/" + name,
        "digest": "",
    }


def write_zip(path: Path, entries: dict[str, bytes], modes: dict[str, int] | None = None) -> None:
    modes = modes or {}
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, data in entries.items():
            info = zipfile.ZipInfo(name)
            info.create_system = 3
            info.external_attr = (modes.get(name, 0o644) | stat.S_IFREG) << 16
            info.compress_type = zipfile.ZIP_DEFLATED
            zf.writestr(info, data)


def test_github_assets() -> None:
    print("=== 1) GitHub Release 资产平台 / 架构分流 ===")
    payload = {"assets": [
        asset("DLVPlayer_Windows_v1.69.0.zip"),
        asset("GameSaveCloudDisk_v1.69.0.zip"),
        asset("DLVPlayer_macOS_v1.69.0_arm64.zip"),
        asset("DLVPlayer_macOS_v1.69.0_x86_64.zip"),
        asset("SHA256SUMS_v1.69.0.txt"),
    ]}
    set_platform(True, "arm64")
    picked = update._collect_assets(payload, "1.69.0", "github")
    check("Mac arm64 只选 arm64 包", [a["name"] for a in picked] == ["DLVPlayer_macOS_v1.69.0_arm64.zip"], picked)
    set_platform(True, "x86_64")
    picked = update._collect_assets(payload, "1.69.0", "github")
    check("Mac x86_64 只选 x86_64 包", [a["name"] for a in picked] == ["DLVPlayer_macOS_v1.69.0_x86_64.zip"], picked)
    set_platform(False)
    picked = update._collect_assets(payload, "1.69.0", "github")
    check("Windows 优先选新命名包", [a["name"] for a in picked] == ["DLVPlayer_Windows_v1.69.0.zip"], picked)

    only_windows = {"assets": [asset("DLVPlayer_Windows_v1.69.0.zip"), asset("GameSaveCloudDisk_v1.69.0.zip")]}
    set_platform(True, "arm64")
    check("Mac 不跨平台回退到 Windows 包", update._collect_assets(only_windows, "1.69.0", "github") == [])

    legacy = {"assets": [asset("GameSaveCloudDisk_v1.67.0.zip"), asset("DLVPlayer_macOS_v1.67.0_arm64.zip")]}
    picked = update._collect_assets(legacy, "1.67.0", "github")
    check("Mac 兼容历史双平台 Release", [a["name"] for a in picked] == ["DLVPlayer_macOS_v1.67.0_arm64.zip"], picked)

    # v1.70.1：新旧双名 + 资产顺序颠倒时仍须选新名（不能依赖 GitHub 返回顺序）
    set_platform(False)
    reversed_order = {"assets": [
        asset("GameSaveCloudDisk_v1.70.1.zip"),
        asset("DLVPlayer_Windows_v1.70.1.zip"),
    ]}
    picked = update._collect_assets(reversed_order, "1.70.1", "github")
    check("GitHub 顺序颠倒仍选新命名包", [a["name"] for a in picked] == ["DLVPlayer_Windows_v1.70.1.zip"], picked)
    only_old = {"assets": [asset("GameSaveCloudDisk_v1.70.1.zip")]}
    picked = update._collect_assets(only_old, "1.70.1", "github")
    check("GitHub 仅旧名包时回退", [a["name"] for a in picked] == ["GameSaveCloudDisk_v1.70.1.zip"], picked)


def test_netdisk_picker() -> None:
    print("=== 2) 百度 / 夸克共用网盘工具包定位 ===")
    children = [
        ShareItem(id="win_new", name="DLVPlayer_Windows_v1.69.0.zip"),
        ShareItem(id="win_old", name="GameSaveCloudDisk_v1.69.0.zip"),
        ShareItem(id="mac_dir", name="MacOS安装包相关", is_dir=True),
    ]
    nested = [
        ShareItem(id="mac_arm", name="DLVPlayer_macOS_v1.69.0_arm64.zip"),
        ShareItem(id="mac_x86", name="DLVPlayer_macOS_v1.69.0_x86_64.zip"),
    ]
    mapping = {"mac_dir": nested}

    def expand(item: ShareItem):
        return mapping.get(item.id, [])

    set_platform(True, "arm64")
    picked = un._pick_zip(children, "1.69.0", expand)
    check("Mac 从 MacOS 子目录选 arm64", picked and picked[0].name == "DLVPlayer_macOS_v1.69.0_arm64.zip", picked)
    set_platform(True, "x86_64")
    picked = un._pick_zip(children, "1.69.0", expand)
    check("Mac 从 MacOS 子目录选 x86_64", picked and picked[0].name == "DLVPlayer_macOS_v1.69.0_x86_64.zip", picked)
    set_platform(False)
    picked = un._pick_zip(children, "1.69.0", expand)
    check("Windows 只选 Windows 新包", picked and picked[0].name == "DLVPlayer_Windows_v1.69.0.zip", picked)
    check("旧 Windows 包名仍可解析", un._zip_info("GameSaveCloudDisk_v1.67.0.zip") == ("1.67.0", "windows", ""))
    check("Mac 包名版本 / 架构解析正确", un._zip_info("DLVPlayer_macOS_v1.69.0_arm64.zip") == ("1.69.0", "macos", "arm64"))

    # v1.70.1：网盘列表把旧名排在前面时仍须选新名（不能依赖 children 顺序）
    reversed_children = [
        ShareItem(id="win_old", name="GameSaveCloudDisk_v1.70.1.zip"),
        ShareItem(id="win_new", name="DLVPlayer_Windows_v1.70.1.zip"),
    ]
    set_platform(False)
    picked = un._pick_zip(reversed_children, "1.70.1", expand)
    check("网盘顺序颠倒仍选新命名包", picked and picked[0].name == "DLVPlayer_Windows_v1.70.1.zip", picked)
    only_old_children = [ShareItem(id="win_old", name="GameSaveCloudDisk_v1.70.1.zip")]
    picked = un._pick_zip(only_old_children, "1.70.1", expand)
    check("网盘仅旧名包时回退", picked and picked[0].name == "GameSaveCloudDisk_v1.70.1.zip", picked)


class FakeProvider:
    """模拟百度 / 夸克的分享、转存、下载行为；文件内容使用真实插件包。"""

    def __init__(self, source: str, package_paths: dict[str, Path]):
        self.source = source
        self.package_paths = package_paths
        self.root = un.ROOT_HANDLE[source]
        self.transferred: list[dict] = []
        self.share_root = ShareItem(id="share_root", name="发布目录", is_dir=True)
        self.mac_dir = ShareItem(id="mac_dir", name="MacOS安装包相关", is_dir=True)
        self.plugins_dir = ShareItem(id="plugins_dir", name="plugins", is_dir=True)
        self.share_files = [
            ShareItem(id=Path(p).stem, name=Path(p).name) for p in package_paths.values()
        ]

    def account_info(self):
        return {}

    def list_dir(self, handle: str):
        if str(handle) == str(self.root):
            return list(self.transferred)
        return []

    def share_items(self, share_url: str, pwd: str):
        return ShareSnapshot(folder_name="发布目录", folder=self.share_root, context={})

    def share_owner_is_self(self, snapshot):
        return False

    def share_children(self, snapshot, item: ShareItem):
        if item.id == "share_root":
            return [self.mac_dir]
        if item.id == "mac_dir":
            return [self.plugins_dir]
        if item.id == "plugins_dir":
            return list(self.share_files)
        return []

    def delete_same_names(self, target_handle: str, names: list[str]):
        return []

    def transfer_items(self, items, target_handle: str, snapshot) -> None:
        self.transferred = []
        for item in items:
            path = self.package_paths[item.name]
            self.transferred.append({
                "id": item.id,
                "name": item.name,
                "is_dir": False,
                "size": path.stat().st_size,
                "mtime": int(time.time()),
            })

    def download_file(self, remote_handle: str, local_path: Path, progress=None) -> None:
        hit = next((n for n in self.transferred if str(n["id"]) == str(remote_handle)), None)
        if not hit:
            raise AssertionError("下载节点不存在：" + str(remote_handle))
        shutil.copy2(self.package_paths[hit["name"]], local_path)
        if progress:
            progress(local_path.stat().st_size, local_path.stat().st_size)


def test_plugin_workers(tmp: Path) -> None:
    print("=== 3) 百度 / 夸克插件深层目录定位与安装 Worker ===")
    plugin_dir = ROOT / "mac_release" / "out" / "plugins"
    names = [
        "GameSaveCloudDisk_Plugin_cast_tv_v1.66.0.zip",
        "GameSaveCloudDisk_Plugin_series_parser_v1.70.0.zip",
        "GameSaveCloudDisk_Plugin_specific_parser_v1.70.0.zip",
        "GameSaveCloudDisk_Plugin_universal_hls_v1.70.0.zip",
    ]
    if HOST_ARCH == "arm64":
        names.append("GameSaveCloudDisk_Plugin_ffmpeg_macos_arm64_v1.67.0.zip")
    elif HOST_ARCH == "x86_64":
        names.append("GameSaveCloudDisk_Plugin_ffmpeg_macos_x86_64_v1.67.0.zip")
    package_paths = {name: plugin_dir / name for name in names if (plugin_dir / name).is_file()}
    if len(package_paths) < 3:
        print("  SKIP 本地缺少真实插件包，跳过 Worker 实测")
        return

    orig = {
        "cred": pi.credential_store.get_effective,
        "provider": pi.get_provider,
        "work": pi.WORK_DIR,
        "plugins": pi.PLUGINS_DIR,
        "installed": pi.INSTALLED_PATH,
        "links": pi._load_links,
        "hot": pi._hot_reload,
    }
    try:
        for cloud in ("baidu", "quark"):
            set_platform(True, HOST_ARCH)
            case = tmp / ("plugin_" + cloud)
            pi.WORK_DIR = case / "work"
            pi.PLUGINS_DIR = case / "plugins"
            pi.INSTALLED_PATH = case / "data" / "plugins_installed.json"
            pi.credential_store.get_effective = lambda _cloud: {"alias": "test"}
            pi._load_links = lambda: {cloud: {"url": "https://example.invalid/s/test", "pwd": ""}}
            pi._hot_reload = lambda: {}
            provider = FakeProvider(cloud, package_paths)
            pi.get_provider = lambda _cloud, _alias=None: provider
            targets = []
            for name in package_paths:
                pid = name[len("GameSaveCloudDisk_Plugin_"):].rsplit("_v", 1)[0]
                ver = name.rsplit("_v", 1)[1][:-4]
                targets.append({"id": pid, "name": pid, "target": ver, "package": name, "action": "upgrade"})
            pi._worker(cloud, targets)
            state = pi.status()
            check(cloud + " 插件 Worker 全部成功", state["state"] == "done" and not state["failed"], state)
            for pid in [t["id"] for t in targets]:
                meta = pi.PLUGINS_DIR / pid / "plugin.json"
                check(cloud + " 已安装 " + pid, meta.is_file(), meta)
    finally:
        pi.credential_store.get_effective = orig["cred"]
        pi.get_provider = orig["provider"]
        pi.WORK_DIR = orig["work"]
        pi.PLUGINS_DIR = orig["plugins"]
        pi.INSTALLED_PATH = orig["installed"]
        pi._load_links = orig["links"]
        pi._hot_reload = orig["hot"]
        restore_platform()


def test_manual_and_real_package(tmp: Path) -> None:
    print("=== 4) 手动更新平台校验 + 真实 Mac 包解压权限 ===")
    set_platform(True, "arm64")
    top = "DLVPlayer_macOS_v9.9.9_arm64"
    names = [
        top + "/一键启动_mac.command",
        top + "/python/bin/python3",
        top + "/passion/run.py",
    ]
    check("Mac 顶层目录识别", update._tool_top_dir(names) == top, update._tool_top_dir(names))
    check("Mac 手动更新版本号解析", bool(update._UPDATE_VER_RE.search("DLVPlayer_macOS_v1.69.0_arm64.zip")))

    win_zip = tmp / "DLVPlayer_Windows_v9.9.9.zip"
    write_zip(win_zip, {
        "GameSaveCloudDisk/passion/run.py": b"# win\n",
        "GameSaveCloudDisk/python/python.exe": b"win",
        "GameSaveCloudDisk/DLVPlayer启动器.exe": b"win",
    })
    result = update.manual_analyze_saved("wrong_platform", win_zip, win_zip.name, win_zip.stat().st_size)
    check("Mac 手动更新拒绝 Windows 工具包", result.get("ok") is False, result)
    check("被拒的 Windows 临时包已删除", not win_zip.exists())

    real_zip = ROOT / "mac_release" / "out" / "DLVPlayer_macOS_v1.67.0_arm64.zip"
    if not real_zip.is_file():
        print("  SKIP 未找到真实 v1.67.0 Mac 包，跳过权限实测")
        return
    extracted = tmp / "real_package_probe"
    with zipfile.ZipFile(real_zip) as zf:
        top = "DLVPlayer_macOS_v1.67.0_arm64"
        selected = [top + "/python/bin/python3", top + "/一键启动_mac.command"]
        for rel in selected:
            zf.extract(rel, extracted)
        update._restore_zip_permissions(zf, extracted)
        for rel in selected:
            path = extracted / rel
            mode = stat.S_IMODE(path.stat().st_mode)
            check("真实包解压保留可执行位 " + rel, mode & 0o111 != 0, oct(mode))


def test_updater_execution(tmp: Path) -> None:
    print("=== 5) 隔离目录真实执行 Mac 部署脚本 ===")
    if not pc.IS_MAC:
        print("  SKIP 非 macOS 环境")
        return
    set_platform(True, "arm64")
    top = "DLVPlayer_macOS_v9.9.9_arm64"
    package = tmp / "DLVPlayer_macOS_v9.9.9_arm64.zip"
    install = tmp / "install root 中文"
    marker = tmp / "restart marker.txt"
    (install / "save_proj").mkdir(parents=True)
    (install / "save_proj" / "keep.txt").write_text("keep", encoding="utf-8")
    (install / "一键启动_mac.command").write_text("#!/bin/sh\n", encoding="utf-8")
    (install / "一键启动_mac.command").chmod(0o755)
    command = "#!/bin/sh\nprintf updated > %s\n" % shlex.quote(str(marker))
    entries = {
        top + "/.packaged": b"test",
        top + "/python/bin/python3": b"#!/bin/sh\nexit 0\n",
        top + "/passion/runtime_guard.py": b"# guard\n",
        top + "/一键启动_mac.command": command.encode("utf-8"),
    }
    modes = {
        top + "/python/bin/python3": 0o755,
        top + "/一键启动_mac.command": 0o755,
    }
    write_zip(package, entries, modes)
    orig_work = update.WORK_DIR
    orig_root = update.config.ROOT_DIR
    try:
        update.WORK_DIR = tmp / "update_work"
        update.config.ROOT_DIR = install
        update._install_package(package, "9.9.9")
        script = Path(update._state["bat_path"])
        # 真实部署由 trigger_restart 先退出服务进程；测试在当前进程内同步执行，
        # 因此把等待 PID 改为不存在的值，避免脚本等待测试进程退出。
        script.write_text(
            script.read_text(encoding="utf-8").replace(
                "WAIT_PID=%d" % os.getpid(), "WAIT_PID=999999"
            ),
            encoding="utf-8",
        )
        proc = subprocess.run(["/bin/sh", str(script)], capture_output=True, text=True, timeout=30)
        for _ in range(50):
            if marker.exists():
                break
            time.sleep(0.1)
        check("部署脚本退出码为 0", proc.returncode == 0, proc.stderr)
        check("部署后用户数据保留", (install / "save_proj" / "keep.txt").read_text(encoding="utf-8") == "keep")
        check("部署后 Python 仍可执行", os.access(install / "python/bin/python3", os.X_OK))
        check("部署后成功拉起启动脚本", marker.is_file() and marker.read_text(encoding="utf-8") == "updated")
        check("部署脚本完成后自删", not script.exists())
    finally:
        update.WORK_DIR = orig_work
        update.config.ROOT_DIR = orig_root


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="gscd_update_platform_"))
    try:
        test_github_assets()
        test_netdisk_picker()
        test_plugin_workers(tmp)
        test_manual_and_real_package(tmp)
        test_updater_execution(tmp)
    finally:
        restore_platform()
        shutil.rmtree(tmp, ignore_errors=True)
        _IMPORT_TMP.cleanup()
    print()
    if FAILED:
        print("失败 %d 项：%s" % (len(FAILED), "、".join(FAILED)))
        return 1
    print("全部断言通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
