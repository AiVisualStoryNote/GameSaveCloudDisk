# -*- coding: utf-8 -*-
"""macOS 平台插件过滤回归测试（无网络、无网盘依赖）。

校验四件事：
1. 插件管理列表 `items()`：macOS 不出现 Windows 专属的 dlss5；Windows 列表与改造前一致；
2. `start()`：手工构造 `{"plugins": ["dlss5"]}` 在 macOS 上被拒（不进后台线程）；
3. `manual_analyze_saved()`：macOS 拒绝安装 dlss5 的本地 ZIP，Windows 正常通过；
4. `sources()["platform"]`：把服务端平台标记透给前端做文案分流。

在仓库根或解压后的包根均可运行：
    python3 mac_release/test_plugin_platform_filter.py
"""
import json
import shutil
import sys
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "passion"))

from app.core import plugin_install as pi  # noqa: E402
from app.core import platform_compat as pc  # noqa: E402

FAILED = []


def check(name, cond, detail=""):
    print(("  PASS " if cond else "  FAIL ") + name + ("" if cond else "  → " + str(detail)))
    if not cond:
        FAILED.append(name)


def set_platform(mac: bool):
    pc.IS_MAC = mac
    pc.IS_WINDOWS = not mac
    pc.PLATFORM_KEY = "macos" if mac else "windows"


def build_env(tmp: Path):
    plugins = tmp / "plugins"
    for pid in ("cast_tv", "dlss5", "ffmpeg"):
        d = plugins / pid
        d.mkdir(parents=True)
        (d / "plugin.json").write_text(json.dumps({
            "id": pid, "name": pid, "version": "1.66.0", "description": pid,
        }), encoding="utf-8")
    manifest = {
        "schema": 1, "app_version": "1.66.0", "generated": "2026-12-14 12:00:00",
        "plugins": [
            {"id": "cast_tv", "name": "投屏 TV", "version": "1.66.0",
             "package": "GameSaveCloudDisk_Plugin_cast_tv_v1.66.0.zip", "size": 1},
            {"id": "dlss5", "name": "DLSS 5 神经渲染增强", "version": "1.66.0",
             "package": "GameSaveCloudDisk_Plugin_dlss5_v1.66.0.zip", "size": 1},
            {"id": "ffmpeg", "name": "FFmpeg 转码组件", "version": "1.66.0",
             "package": "GameSaveCloudDisk_Plugin_ffmpeg_v1.66.0.zip", "size": 1},
        ],
    }
    mf = tmp / "plugins_manifest.json"
    mf.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    pi.PLUGINS_DIR = plugins
    pi.MANIFEST_PATH = mf
    pi.INSTALLED_PATH = tmp / "plugins_installed.json"
    return plugins


def make_zip(path: Path, pid: str):
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("GameSaveCloudDisk/plugins/%s/plugin.json" % pid,
                    json.dumps({"id": pid, "name": pid, "version": "1.66.0"}))
        zf.writestr("GameSaveCloudDisk/plugins/%s/plugin.py" % pid, "# x\n")


def main():
    tmp = Path(tempfile.mkdtemp(prefix="gscd_plugin_platform_"))
    try:
        build_env(tmp)

        print("=== 1) 插件列表 items()（清单里同时含 dlss5 / ffmpeg / cast_tv）===")
        set_platform(True)
        mac_ids = [r["id"] for r in pi.items()]
        check("macOS 不出现 dlss5", "dlss5" not in mac_ids, mac_ids)
        check("macOS 不出现 Windows ffmpeg 插件", "ffmpeg" not in mac_ids, mac_ids)
        check("macOS 保留 cast_tv", mac_ids == ["cast_tv"], mac_ids)
        check("macOS 无任何待安装项来自 dlss5",
              all(r["action"] != "install" or r["id"] != "dlss5" for r in pi.items()), pi.items())

        set_platform(False)
        win_ids = [r["id"] for r in pi.items()]
        check("Windows 列表与改造前完全一致", win_ids == ["cast_tv", "dlss5", "ffmpeg"], win_ids)
        check("Windows dlss5 仍可见且可勾选",
              any(r["id"] == "dlss5" and r["action"] in ("install", "upgrade", "none")
                  for r in pi.items()), pi.items())

        print("\n=== 2) start()：手工构造请求也不能装 dlss5（macOS）===")
        set_platform(True)
        orig_cred = pi.credential_store.get_effective
        pi.credential_store.get_effective = lambda cloud: {"alias": "test"}
        try:
            pi.start("baidu", ["dlss5"])
            check("macOS start(dlss5) 被拒", False, "未抛异常")
        except pi.PluginInstallError as e:
            check("macOS start(dlss5) 被拒", "不支持" in str(e) and "dlss5" in str(e), str(e))
        finally:
            pi.credential_store.get_effective = orig_cred

        set_platform(False)
        pi.credential_store.get_effective = lambda cloud: {"alias": "test"}
        try:
            # Windows 不拦截 dlss5（此处只校验没抛「不支持」，后续网络错误无妨）
            try:
                pi.start("baidu", ["dlss5"])
                blocked = False
            except pi.PluginInstallError as e:
                blocked = "不支持" in str(e)
            check("Windows start(dlss5) 不被平台拦截", not blocked)
        finally:
            pi.credential_store.get_effective = orig_cred
            with pi._lock:
                pi._state["state"] = "idle"

        print("\n=== 3) manual_analyze_saved()：本地 ZIP 手动安装 ===")
        set_platform(True)
        z = tmp / "dlss5.zip"
        make_zip(z, "dlss5")
        r = pi.manual_analyze_saved("tok_mac", z, z.name, z.stat().st_size)
        check("macOS 拒绝 dlss5 插件包", r.get("ok") is False, r)
        check("拒绝原因可读", "Windows 专属" in str(r.get("error")), r.get("error"))
        check("被拒后临时文件已清理", not z.exists(), z)

        set_platform(False)
        z2 = tmp / "dlss5_win.zip"
        make_zip(z2, "dlss5")
        r2 = pi.manual_analyze_saved("tok_win", z2, z2.name, z2.stat().st_size)
        check("Windows 正常接受 dlss5 插件包", r2.get("ok") is True, r2)
        z3 = tmp / "cast_tv.zip"
        make_zip(z3, "cast_tv")
        set_platform(True)
        r3 = pi.manual_analyze_saved("tok_mac2", z3, z3.name, z3.stat().st_size)
        check("macOS 正常接受 cast_tv 插件包", bool(r3) and r3.get("ok") is True, r3)

        print("\n=== 4) sources() 平台标记与按钮态 ===")
        set_platform(True)
        s = pi.sources()
        check("macOS sources.platform == 'macos'", s.get("platform") == "macos", s.get("platform"))
        check("macOS 清单里没有 dlss5",
              all(i["id"] != "dlss5" for i in s["items"]), [i["id"] for i in s["items"]])
        set_platform(False)
        s2 = pi.sources()
        check("Windows sources.platform == 'windows'", s2.get("platform") == "windows", s2.get("platform"))
        check("Windows 清单含 dlss5",
              any(i["id"] == "dlss5" for i in s2["items"]), [i["id"] for i in s2["items"]])
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    print()
    if FAILED:
        print("失败 %d 项：%s" % (len(FAILED), "、".join(FAILED)))
        return 1
    print("全部断言通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
