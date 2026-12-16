#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""macOS 专用打包脚本（自包含 / 开箱即用 / 临时实测包）。

与 Windows 的 ``pack_release.py`` **完全隔离**：不导入、不修改、不调用它，
也不产出 ``out_exe/`` 下的任何文件。本脚本只负责 macOS 产物。

产出（默认写在 ``mac_release/out/``，该目录被 .gitignore 忽略）：

    mac_release/out/DLVPlayer_macOS_v<版本>_<架构>.zip        ← 工具本体包
        解压后得到单一顶层目录 ``DLVPlayer_macOS_v<版本>_<架构>/``，内含：
          - 一键启动_mac.command   双击即用（ZIP 内保留 Unix 可执行位）
          - 安装到应用程序.command  可选：生成 /Applications/DLVPlayer.app 启动图标
          - python/               python-build-standalone 运行时 + 已装好的全部依赖
                                  **不含任何 FFmpeg 二进制 / 离线 wheel**
          - macos_assets/ffmpeg/  THIRD_PARTY_NOTICES.md（GPL 许可与源码义务说明）
          - passion/              业务代码（含 Mac 启动自检、FFmpeg 检查器、
                                 以及随包分发的 plugins_manifest.json 插件清单）
          - docs/ help/ .versions/ AGENTS.md LICENSE README.md
          - .packaged             打包标记（服务运行日志静默）
          - 使用说明_Mac.txt       解压后先看这个
        **不含 plugins/ 目录，也不含 FFmpeg 二进制**；与 Windows 工具包一样
        保持「本体 / 插件」隔离，本体体积因此可控。

    mac_release/out/plugins/GameSaveCloudDisk_Plugin_<id>_v<插件版本>.zip
        每个插件一个独立包（共 5 个），包内结构 ``GameSaveCloudDisk/plugins/<id>/…``，
        与 Windows ``pack_release.py`` 产出的插件包格式完全一致，因此可被程序里
        已有的「手动更新」通道（plugin_install.manual_analyze_saved）直接识别安装：
          - cast_tv / series_parser / specific_parser / universal_hls：纯 Python / JS / CSS
            跨平台插件，与 Windows 同包（v1.70.0：原 iqiyi 并入 specific_parser，
            原 kpkuang 改名为 series_parser，新增 universal_hls）；
          - ffmpeg_macos_<架构>：**Mac 专用 FFmpeg 资源插件**（第 5 个包），由本脚本
            从对应架构的 imageio-ffmpeg wheel 抽出 ad-hoc 签名的 Mach-O 二进制，
            配上 Mac 专用 plugin.json 合成；id 带平台后缀，与 Windows 的 ``ffmpeg``
            （ffmpeg.exe 资源组件）在分享目录里不会撞名。
        ``dlss5``（Magpie / D3D12 / UIA，纯 Windows 专属）是唯一被排除的插件。

    mac_release/out/plugins/plugins_manifest.json
        插件清单（同一份内容也打进本体包 ``passion/app/plugins_manifest.json``），
        客户端据此判断「插件安装 / 更新插件」状态。清单只列 5 个 Mac 适用插件。

    mac_release/out/pack_report.txt
    mac_release/out/SHA256SUMS      覆盖本体包与全部插件包

设计要点：
- **本体与插件分离**：与 Windows 一致，本体包控制体积、插件按需分发、插件版本独立；
  清单随本体走，插件包由发布者自行放到网盘分享目录（本脚本绝不调用网盘接口）。
  实测阶段可直接把 ``out/plugins/*.zip`` 拖进界面「手动更新」，无需网盘与 Cookie。
- **零联网**：包内自带 Python 解释器与 site-packages，启动脚本首选
  ``python/bin/python3`` 直接命中，不触发 ``bootstrap_macos.py`` 的联网安装；
  FFmpeg 由**随分发提供的第 4 个插件包**离线装配（首次启动做架构实测、
  SHA256 与实跑校验后落盘到应用支持目录），不下载、不要求用户手动安装；
  实在找不到插件包时才回退到镜像自动下载并给出完整错误提示。
- **分架构产物**：macOS 原生扩展（.so / Mach-O）不能跨 CPU 架构混用，因此
  Apple Silicon 打 ``--arch arm64``，Intel Mac 打 ``--arch x86_64``，各自需要
  对应架构的运行时与 site-packages。脚本会读 Mach-O cputype 校验，不匹配直接
  拒绝出包，避免产出「看着有、实际跑不起来」的坏包。
- **不污染工程**：staging 与解压校验都在系统临时目录；不写 ``save_proj/``、
  不改工程内任何源码；FFmpeg 自检产物用 ``GSCD_APP_SUPPORT_DIR`` 重定向到临时目录。
- **Windows 零影响**：产物中不含任何 .bat / .exe，也不含 plugins/ 与 save_proj/。

用法（在 macOS 上用任意 Python 3.9+ 运行本脚本即可，不依赖项目环境）：

    python3 mac_release/pack_macos.py                       # 自动探测本机运行时与依赖
    python3 mac_release/pack_macos.py --arch x86_64 \
        --python-runtime /path/to/cpython-3.13-x86_64 \
        --site-packages /path/to/venv/lib/python3.13/site-packages
    python3 mac_release/pack_macos.py --dry-run             # 只打印计划
    python3 mac_release/pack_macos.py --skip-verify         # 跳过解压校验（不推荐）

自动探测顺序（找不到时用 --python-runtime / --site-packages 显式指定）：
- 运行时：工程根 ``python/`` → ``~/.workbuddy/binaries/python/versions/*/``
- site-packages：工程根 ``.venv/`` → ``~/.workbuddy/binaries/python/envs/*/``
"""
from __future__ import annotations

import argparse
import fnmatch
import hashlib
import json
import os
import platform
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import zipfile
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
ROOT = SCRIPT_DIR.parent
OUT_DIR = SCRIPT_DIR / "out"
PLUGIN_OUT = OUT_DIR / "plugins"
TOP_TPL = "DLVPlayer_macOS_v{v}_{arch}"
ZIP_TPL = "DLVPlayer_macOS_v{v}_{arch}.zip"

# ---- 插件包（与 Windows pack_release.py 同构，但产物独立放在 mac_release/out/plugins/）----
PLUGIN_ZIP_TPL = "GameSaveCloudDisk_Plugin_{id}_v{ver}.zip"
FFMPEG_PLUGIN_ID_TPL = "ffmpeg_macos_{arch}"
FFMPEG_PLUGIN_ZIP_TPL = "GameSaveCloudDisk_Plugin_ffmpeg_macos_{arch}_v{ver}.zip"
MANIFEST_NAME = "plugins_manifest.json"
PLUGIN_INNER_ROOT = "GameSaveCloudDisk/plugins"
PLUGIN_IGNORE_DIRS = {"__pycache__", "state", "logs"}
PLUGIN_IGNORE_SUFFIX = {".pyc", ".log"}
# 源码 plugins/ 目录里跳过、不打进 Mac 插件包的目录：
#   dlss5  —— Magpie / D3D12 / UI Automation / .exe，纯 Windows 专属（唯一被排除的插件）；
#   ffmpeg —— 源码目录只有 Windows 的 ffmpeg.exe 资源组件声明，没有 Mac 二进制，
#            不能原样打包；Mac 的 FFmpeg 由本脚本「合成」第 4 个插件包
#            （id=ffmpeg_macos_<arch>），与 Windows 的 ffmpeg 插件彻底隔离。
MAC_UNSUPPORTED_PLUGINS = {"dlss5", "ffmpeg"}


def _extend_windows_only() -> set:
    """把客户端平台表里的 Windows 专属插件并入排除集合（单一事实来源）。

    ``passion/app/core/platform_compat.py`` 的 ``WINDOWS_ONLY_PLUGINS`` 是客户端
    过滤安装 / 更新项的依据；打包侧若不同步，将来新增 Windows 专属插件时会出现
    「客户端不显示、Mac 包里却带着」的漏洞。读取失败时退回静态集合，不让打包中断。
    """
    import importlib.util

    path = ROOT / "passion" / "app" / "core" / "platform_compat.py"
    try:
        spec = importlib.util.spec_from_file_location("_gscd_platform_compat", path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)  # type: ignore[union-attr]
        extra = {str(x).strip().lower() for x in getattr(mod, "WINDOWS_ONLY_PLUGINS", set())}
        return extra - set(MAC_UNSUPPORTED_PLUGINS)
    except Exception as e:  # noqa: BLE001 - 兜底：静态集合已覆盖当前已知插件
        print("  [警告] 读取 platform_compat.WINDOWS_ONLY_PLUGINS 失败：%s" % e)
        return set()


MAC_UNSUPPORTED_PLUGINS |= _extend_windows_only()

# 包内顶层复制清单（显式白名单，天然排除所有 .bat / .exe / plugins/ / launcher/）
COPY_TOP = [
    "一键启动_mac.command",
    "安装到应用程序.command",
    "passion",
    "macos_assets",
    "help",
    "docs",
    ".versions",
    "AGENTS.md",
    "LICENSE",
    "README.md",
]

# 任意层级命中即跳过
EXCLUDE_NAMES = {
    "__pycache__", ".DS_Store", ".git", ".gitignore", ".gitattributes",
    "save_proj", ".venv", "out_exe", "mac_release", ".workbuddy",
    ".screenshots", ".GameSaveCloudDisk", "state", "logs",
}
# *.whl：离线 FFmpeg wheel 只作为打包输入留在工程 macos_assets/ 中，
# 绝不进本体包（它已作为独立插件包的二进制来源被消费掉）。
EXCLUDE_GLOBS = ["*.pyc", "*.log", "*.exe", "*.bat", "*.part", "*.tmp", "*.whl"]

# 运行时内可裁掉的开发组件（相对 python/ 目录）
RUNTIME_SKIP_PREFIXES = [
    "lib/python3.13/test",
    "lib/python3.13/idlelib",
    "lib/python3.13/site-packages/pip",
]
RUNTIME_SKIP_NAMES = {"pip", "pip3", "pip3.13", "idle3", "idle3.13", "pydoc3", "pydoc3.13"}

# 出包前隔离探测：核心依赖缺任一即拒绝打包
CORE_MODULES = [
    "fastapi", "uvicorn", "requests", "cryptography", "pydantic", "pydantic_core",
    "charset_normalizer", "certifi", "urllib3", "idna", "starlette", "anyio",
    "click", "h11", "httptools", "yaml", "dotenv", "typing_extensions",
]
ENHANCE_MODULES = ["yt_dlp", "curl_cffi", "imageio_ffmpeg"]

# FFmpeg 离线 wheel 官方数据（与 passion/app/core/macos_ffmpeg.py 的 WHEELS 一致）。
# 这些 wheel 只作为「合成 Mac FFmpeg 插件包」的二进制来源留在工程里，
# **不会**被打进本体包；本体包只保留许可说明。
FFMPEG_SPECS = {
    "arm64": {
        "file": "imageio_ffmpeg-0.8.2-py3-none-macosx_12_0_arm64.whl",
        "sha256": "113f7c0b6ea4bbc67005ddb0d8b63ed27a35b01c13c79ea9c459442f627aa4f3",
        "entry": "imageio_ffmpeg/binaries/ffmpeg-macos-aarch64-v9.0",
        "exe_sha256": "591260c945d0eef150e3bf82b0ef988bd36a9cecc18ff05d6679617159f0a95e",
        "ffmpeg_version": "9.0",
    },
    "x86_64": {
        "file": "imageio_ffmpeg-0.8.2-py3-none-macosx_10_13_x86_64.whl",
        "sha256": "f9cbd6416cf0238f0e94167d91b3326b22d4588eeae1fd788c2e7cac9fc0c7c5",
        "entry": "imageio_ffmpeg/binaries/ffmpeg-macos-x86_64-v9.0.2",
        "exe_sha256": "a45b462cf91ed89148ae218c4577e30896485d7a6792c3673bcf5f823fa01b63",
        "ffmpeg_version": "9.0.2",
    },
}
FFMPEG_WHEELS = {s["file"]: s["sha256"] for s in FFMPEG_SPECS.values()}

_CPU_MAP = {0x0100000C: "arm64", 0x01000007: "x86_64", 7: "i386"}


# ---------------------------------------------------------------- 通用工具
def log(msg: str = "") -> None:
    print(msg, flush=True)


def _excluded(name: str) -> bool:
    return name in EXCLUDE_NAMES or any(fnmatch.fnmatch(name, p) for p in EXCLUDE_GLOBS)


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _semver_key(v: str) -> tuple:
    parts = []
    for p in str(v).strip().lstrip("vV").split("."):
        num = "".join(ch for ch in p if ch.isdigit())
        parts.append(int(num) if num else 0)
    while len(parts) < 3:
        parts.append(0)
    return tuple(parts[:3])


def latest_version() -> str:
    """与 passion/app/core/version.py 同规则：.versions/ 中版本号最大的 JSON。"""
    best, key = "0.0.0", (0, 0, 0)
    for f in (ROOT / ".versions").glob("*.json"):
        try:
            v = str(json.loads(f.read_text(encoding="utf-8")).get("version") or f.stem)
        except (OSError, ValueError):
            continue
        k = _semver_key(v)
        if k > key:
            best, key = v, k
    return best


def mach_arches(path: Path) -> set[str]:
    """读 Mach-O 头返回架构集合（不依赖 file 命令）。"""
    try:
        with open(path, "rb") as f:
            head = f.read(8192)
    except OSError:
        return set()
    if len(head) < 8:
        return set()
    out: set[str] = set()
    magic = head[:4]
    if magic in (b"\xcf\xfa\xed\xfe", b"\xce\xfa\xed\xfe"):
        out.add(_CPU_MAP.get(struct.unpack("<I", head[4:8])[0], ""))
    elif magic in (b"\xca\xfe\xba\xbe", b"\xca\xfe\xba\xbf"):
        n = struct.unpack(">I", head[4:8])[0]
        stride = 20 if magic == b"\xca\xfe\xba\xbe" else 32
        for i in range(min(n, 16)):
            off = 8 + i * stride
            if off + 4 > len(head):
                break
            out.add(_CPU_MAP.get(struct.unpack(">I", head[off:off + 4])[0], ""))
    out.discard("")
    return out


def host_arch() -> str:
    m = platform.machine().lower()
    return "arm64" if m in ("arm64", "aarch64") else ("x86_64" if m in ("x86_64", "amd64") else m)


# ---------------------------------------------------------------- 自动探测
def _runtime_candidates() -> list[Path]:
    out = [ROOT / "python"]
    base = Path.home() / ".workbuddy" / "binaries" / "python" / "versions"
    if base.is_dir():
        out += sorted([p for p in base.iterdir() if p.is_dir()], reverse=True)
    return out


def _find_python_exe(runtime: Path) -> Path | None:
    for name in ("bin/python3", "bin/python", "python.exe"):
        p = runtime / name
        if p.exists():
            return p
    return None


def _runtime_arch(runtime: Path) -> str:
    exe = _find_python_exe(runtime)
    if not exe:
        return ""
    target = exe.resolve() if exe.is_symlink() else exe
    arches = mach_arches(target)
    return sorted(arches)[0] if arches else ""


def _sitepackages_candidates() -> list[Path]:
    out: list[Path] = []
    for base in (ROOT / ".venv", Path.home() / ".workbuddy" / "binaries" / "python" / "envs"):
        if not base.is_dir():
            continue
        for lib in [base / "lib"] + sorted((base.glob("*/lib")), reverse=True):
            if not lib.is_dir():
                continue
            for sp in sorted(lib.glob("python3.*/site-packages"), reverse=True):
                if sp.is_dir() and (sp / "fastapi").exists():
                    out.append(sp)
    return out


def _sitepackages_arch(sp: Path) -> str:
    """用 wheel 内原生二进制或任一 .so 判定依赖架构。"""
    for p in [
        sp / "imageio_ffmpeg" / "binaries" / "ffmpeg-macos-aarch64-v9.0",
        sp / "imageio_ffmpeg" / "binaries" / "ffmpeg-macos-x86_64-v9.0.2",
    ]:
        if p.is_file():
            a = mach_arches(p)
            if a:
                return sorted(a)[0]
    for p in sorted(sp.glob("*.so"))[:8]:
        a = mach_arches(p)
        if a:
            return sorted(a)[0]
    return ""


# ---------------------------------------------------------------- staging
def _copy_tree(src: Path, dst: Path, stats: dict) -> None:
    dst.mkdir(parents=True, exist_ok=True)
    for item in sorted(src.iterdir(), key=lambda p: p.name):
        if _excluded(item.name):
            continue
        target = dst / item.name
        if item.is_dir():
            _copy_tree(item, target, stats)
        elif item.is_file():
            shutil.copy2(item, target)
            stats["files"] += 1
            stats["bytes"] += item.stat().st_size


def _copy_runtime(runtime: Path, sp: Path, dst: Path, stats: dict) -> Path:
    """把运行时 + 依赖 site-packages 组装到 dst/python/。"""
    py = dst / "python"
    py.mkdir(parents=True, exist_ok=True)
    for item in sorted(runtime.iterdir(), key=lambda p: p.name):
        if _excluded(item.name):
            continue
        rel = item.name
        if rel == "bin" and item.is_dir():
            (py / "bin").mkdir(parents=True, exist_ok=True)
            for b in sorted(item.iterdir(), key=lambda p: p.name):
                if _excluded(b.name) or b.name in RUNTIME_SKIP_NAMES:
                    continue
                if b.is_symlink():
                    # ZIP 解压（含 macOS 归档实用工具）不会重建符号链接，
                    # 所以这里把链接解析成真实文件复制一份，保证 bin/python3
                    # 解压后就是可直接执行的 Mach-O，而不是一个文本占位文件。
                    real = (item / os.readlink(b)).resolve()
                    if real.is_file():
                        shutil.copy2(real, py / "bin" / b.name)
                elif b.is_file():
                    shutil.copy2(b, py / "bin" / b.name)
            continue
        if item.is_dir():
            _copy_filtered(item, py / rel, rel, stats)
        elif item.is_file():
            shutil.copy2(item, py / rel)
    # 依赖覆盖进 site-packages（同名目录先清掉，避免随包自带旧版混装）
    lib = py / "lib"
    sp_target = None
    for d in sorted(lib.glob("python3.*")) if lib.is_dir() else []:
        cand = d / "site-packages"
        if cand.is_dir() or not sp_target:
            sp_target = cand
    if sp_target is None:
        raise RuntimeError("运行时内找不到 lib/python3.*/site-packages")
    sp_target.mkdir(parents=True, exist_ok=True)
    # pip / setuptools / wheel 是虚拟环境自带工具，自包含包不需要（启动不联网），
    # 且 pip._vendor.distlib 内含 t32.exe / w64-arm.exe 等 Windows 启动器，必须排除。
    _SP_SKIP = ("pip", "setuptools", "wheel", "_distutils_hack")
    for item in sorted(sp.iterdir(), key=lambda p: p.name):
        if _excluded(item.name) or any(
            item.name == s or item.name.startswith(s + "-") or item.name.startswith(s + ".")
            for s in _SP_SKIP
        ):
            continue
        target = sp_target / item.name
        if item.is_dir():
            if target.exists():
                shutil.rmtree(target)
            # imageio-ffmpeg 的 Python 包装代码保留（可导入、可诊断），
            # 但 wheel 内的 50 MiB Mach-O 二进制必须剔除：Mac 的 FFmpeg 已经
            # 作为第 4 个独立插件包分发，本体包不再内嵌任何 ffmpeg 可执行文件。
            ignore = (shutil.ignore_patterns("ffmpeg-macos-*")
                      if item.name == "imageio_ffmpeg" else None)
            shutil.copytree(item, target, ignore=ignore)  # 跟随符号链接，包内不出现链接条目
        else:
            shutil.copy2(item, target)
    return py / "bin" / "python3"


def _copy_filtered(src: Path, dst: Path, prefix: str, stats: dict) -> None:
    """复制运行时子目录，跳过 test/idlelib 等开发组件。"""
    dst.mkdir(parents=True, exist_ok=True)
    for item in sorted(src.iterdir(), key=lambda p: p.name):
        if _excluded(item.name):
            continue
        rel = prefix + "/" + item.name
        if any(rel == s or rel.startswith(s + "/") for s in RUNTIME_SKIP_PREFIXES):
            continue
        target = dst / item.name
        if item.is_dir():
            _copy_filtered(item, target, rel, stats)
        elif item.is_file():
            shutil.copy2(item, target)
            stats["files"] += 1
            stats["bytes"] += item.stat().st_size


def _probe_python(py: Path, mode: str = "all") -> tuple[bool, str]:
    """用组装好的解释器以 -s -E 隔离探测依赖，杜绝开发机 user site 蒙混过关。"""
    mods = CORE_MODULES + (ENHANCE_MODULES if mode == "all" else [])
    code = "import importlib,sys; bad=[]\n" + "".join(
        "try: importlib.import_module(%r)\nexcept Exception as e: bad.append(%r+':'+str(e))\n" % (m, m)
        for m in mods
    ) + "print('MISSING: '+', '.join(bad) if bad else 'DEPS OK'); sys.exit(1 if bad else 0)"
    try:
        r = subprocess.run([str(py), "-s", "-E", "-c", code],
                           capture_output=True, text=True, timeout=60)
        return r.returncode == 0, (r.stdout + r.stderr).strip()[:600]
    except (OSError, subprocess.SubprocessError) as e:
        return False, str(e)


# ---------------------------------------------------------------- 插件包
def _plugin_files(path: Path) -> list:
    """插件目录内参与打包的文件（与 pack_release.py 同规则，排除字节码与运行态目录）。"""
    out = []
    for f in sorted(path.rglob("*")):
        if not f.is_file():
            continue
        rel = f.relative_to(path)
        if any(part in PLUGIN_IGNORE_DIRS for part in rel.parts[:-1]):
            continue
        if f.suffix in PLUGIN_IGNORE_SUFFIX:
            continue
        out.append(f)
    return out


def _scan_mac_plugins() -> list:
    """扫描 plugins/*/plugin.json，只保留 Mac 适用的插件。

    过滤规则与客户端两侧保持一致：``MAC_UNSUPPORTED_PLUGINS`` 明确排除的两个
    Windows 专属插件，以及任何目录内含 .exe / .bat 的插件（兜底防线，防止将来
    新增 Windows 专属插件时被误打进 Mac 包）。
    """
    root = ROOT / "plugins"
    out = []
    if not root.is_dir():
        return out
    for d in sorted(root.iterdir()):
        if not d.is_dir() or d.name.startswith((".", "_")):
            continue
        meta_path = d / "plugin.json"
        if not meta_path.is_file():
            log("      [跳过] plugins/%s 没有 plugin.json" % d.name)
            continue
        if d.name in MAC_UNSUPPORTED_PLUGINS:
            log("      [跳过] plugins/%s：Windows 专属，Mac 侧隔离" % d.name)
            continue
        win_assets = [f for f in _plugin_files(d) if f.suffix.lower() in (".exe", ".bat")]
        if win_assets:
            log("      [跳过] plugins/%s：含 Windows 可执行资产 %d 个" % (d.name, len(win_assets)))
            continue
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as e:
            raise RuntimeError("plugins/%s/plugin.json 读取失败：%s" % (d.name, e))
        pid = str(meta.get("id") or d.name).strip()
        ver = str(meta.get("version") or "").strip()
        if not pid or not ver:
            raise RuntimeError("plugins/%s/plugin.json 缺少 id 或 version" % d.name)
        if pid != d.name:
            raise RuntimeError("plugins/%s 的 id 为 %s，与目录名不一致" % (d.name, pid))
        out.append({
            "id": pid,
            "path": d,
            "name": str(meta.get("name") or pid),
            "version": ver,
            "description": str(meta.get("description") or "").strip(),
            "resource_only": bool(meta.get("resource_only")),
        })
    return out


def _write_plugin_zip(meta: dict, zip_path: Path) -> tuple:
    """产出单个插件包，包内为 GameSaveCloudDisk/plugins/<id>/…（与 Windows 同构）。"""
    pid = meta["id"]
    inner = "%s/%s/" % (PLUGIN_INNER_ROOT, pid)
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED,
                         compresslevel=6, allowZip64=True) as zf:
        # 与 pack_release.py::_zip_package 一致：只写文件条目，不写目录条目。
        # 客户端 manual_analyze_saved 要求「每个条目」都匹配
        # ^GameSaveCloudDisk/plugins/<id>/，多余的目录条目会被判定为非法包。
        n = 0
        for f in _plugin_files(meta["path"]):
            arc = inner + f.relative_to(meta["path"]).as_posix()
            zi = zipfile.ZipInfo(arc, (2026, 1, 1, 0, 0, 0))
            # Mac 专用 FFmpeg 插件包内的 Mach-O 必须带可执行位；普通代码插件
            # 里没有可执行文件，行为与 Windows 侧（全部 0644）一致。
            mode = 0o100755 if (f.stat().st_mode & 0o111) else 0o100644
            zi.create_system, zi.external_attr = 3, mode << 16
            zi.compress_type = zipfile.ZIP_DEFLATED
            zf.writestr(zi, f.read_bytes())
            n += 1
    return n, zip_path.stat().st_size


def _verify_plugin_zip(zip_path: Path, pid: str) -> None:
    """插件包结构校验：只能有 GameSaveCloudDisk/plugins/<id>/ 下的条目。"""
    prefix = "%s/%s/" % (PLUGIN_INNER_ROOT, pid)
    with zipfile.ZipFile(zip_path) as zf:
        if zf.testzip():
            raise RuntimeError("插件包损坏：" + zip_path.name)
        names = zf.namelist()
        bad = [n for n in names if not n.startswith(prefix)]
        if bad:
            raise RuntimeError("插件包 %s 出现越界条目：%s" % (zip_path.name, bad[:5]))
        meta_name = prefix + "plugin.json"
        if meta_name not in names:
            raise RuntimeError("插件包缺少 plugin.json：" + zip_path.name)
        meta = json.loads(zf.read(meta_name).decode("utf-8"))
        if str(meta.get("id") or "") != pid:
            raise RuntimeError("插件包 plugin.json 的 id 与目录不一致：" + zip_path.name)
        if any(n.lower().endswith((".exe", ".bat")) for n in names):
            raise RuntimeError("插件包内混入 Windows 可执行资产：" + zip_path.name)


def _ffmpeg_plugin_meta(version: str, arch: str, pid: str) -> dict:
    """Mac 专用 FFmpeg 插件包的 plugin.json（不改动源码 plugins/ffmpeg/plugin.json）。"""
    return {
        "id": pid,
        "name": "FFmpeg 转码组件（macOS %s）" % arch,
        "version": version,
        "description": (
            "macOS 专用资源组件：提供 HLS / m3u8 分片合并、DASH 音视频合并与编码不兼容时的"
            "播放兜底转码。包内只含与本机架构匹配的原生 Mach-O ffmpeg 二进制（FFmpeg %s，"
            "GPL 构建，不含 --enable-nonfree），不含任何 Python 逻辑；首次启动由本工具自动"
            "校验并装配，无需用户自行安装。与 Windows 的 ffmpeg.exe 组件完全隔离。"
            % FFMPEG_SPECS[arch]["ffmpeg_version"]
        ),
        "enabled": True,
        "requires_cookie": False,
        "cookie_hint": "本组件不访问任何站点，无需录入 Cookie。",
        "resource_only": True,
        "platform": "macos",
        "arch": arch,
        "capabilities": {
            "scheme": False, "platform": False, "list": False, "series": False,
            "single": False, "media": False, "provider": False, "player_enhance": False,
        },
    }


def _build_ffmpeg_plugin(version: str, arch: str) -> dict:
    """合成第 4 个插件包：Mac 专用 FFmpeg 资源插件。

    二进制取自工程里预置的对应架构 imageio-ffmpeg wheel（wheel 本身不进本体包），
    逐项校验 wheel SHA256 → 二进制 SHA256 → Mach-O 架构，再写成与 Windows 同构的
    插件包。指纹未变且包已存在时复用，符合 AGENTS.md 第 8 章「内容没改动不重打」。
    """
    spec = FFMPEG_SPECS[arch]
    pid = FFMPEG_PLUGIN_ID_TPL.format(arch=arch)
    zip_name = FFMPEG_PLUGIN_ZIP_TPL.format(arch=arch, ver=version)
    zip_path = PLUGIN_OUT / zip_name
    wheel = ROOT / "macos_assets" / "ffmpeg" / spec["file"]
    if not wheel.is_file():
        raise RuntimeError("缺少用于合成 FFmpeg 插件包的离线 wheel：" + str(wheel))
    if _sha256(wheel) != spec["sha256"]:
        raise RuntimeError("离线 wheel SHA256 不匹配：" + wheel.name)

    meta = _ffmpeg_plugin_meta(version, arch, pid)
    meta_bytes = (json.dumps(meta, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    with zipfile.ZipFile(wheel) as zf:
        if spec["entry"] not in zf.namelist():
            raise RuntimeError("wheel 内找不到 FFmpeg 二进制：" + spec["entry"])
        binary = zf.read(spec["entry"])
    if hashlib.sha256(binary).hexdigest() != spec["exe_sha256"]:
        raise RuntimeError("wheel 内二进制 SHA256 与官方构建不一致：" + spec["entry"])

    fp = hashlib.sha256(meta_bytes + binary + version.encode() + arch.encode()).hexdigest()
    fp_file = PLUGIN_OUT / ".fingerprints.json"
    try:
        fp_map = json.loads(fp_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        fp_map = {}
    old = fp_map.get(pid) or {}
    reuse = (zip_path.is_file() and old.get("fp") == fp
             and old.get("package") == zip_name
             and old.get("zip_sha256") == _sha256(zip_path))

    if reuse:
        log("      = %s 未改动，复用已有包（%.1f MiB）" %
            (zip_name, zip_path.stat().st_size / 1048576))
        with zipfile.ZipFile(zip_path) as zf:
            n = len([x for x in zf.namelist() if not x.endswith("/")])
        sha, size = old["zip_sha256"], zip_path.stat().st_size
    else:
        staging = Path(tempfile.mkdtemp(prefix="gscd_mac_ffplugin_"))
        try:
            pkg = staging / "plugins" / pid
            pkg.mkdir(parents=True)
            (pkg / "plugin.json").write_bytes(meta_bytes)
            exe = pkg / "ffmpeg"
            exe.write_bytes(binary)
            exe.chmod(0o755)
            if arch not in mach_arches(exe):
                raise RuntimeError("wheel 内二进制架构与目标 %s 不一致：%s"
                                   % (arch, mach_arches(exe)))
            n, size = _write_plugin_zip({"id": pid, "path": pkg}, zip_path)
            _verify_plugin_zip(zip_path, pid)
            sha = _sha256(zip_path)
        finally:
            shutil.rmtree(staging, ignore_errors=True)
        fp_map[pid] = {"fp": fp, "package": zip_name, "zip_sha256": sha,
                       "version": version, "arch": arch,
                       "ffmpeg_version": spec["ffmpeg_version"]}
        fp_file.write_text(json.dumps(fp_map, ensure_ascii=False, indent=2) + "\n",
                           encoding="utf-8")
        log("      ✓ %s（%d 个文件，%.1f MiB，FFmpeg %s，%s）" %
            (zip_name, n, size / 1048576, spec["ffmpeg_version"], arch))

    return {
        "id": pid, "name": meta["name"], "version": version,
        "package": zip_name, "size": size, "sha256": sha,
        "description": meta["description"], "resource_only": True, "files": n,
    }


def _manifest_payload(entries: list, version: str, arch: str) -> dict:
    """插件清单（随本体包分发），字段与 Windows 清单兼容，额外标注平台 / 架构。"""
    return {
        "schema": 1,
        "app_version": version,
        "generated": time.strftime("%Y-%m-%d %H:%M:%S"),
        "platform": "macos",
        "arch": arch,
        "note": "macOS 专用清单：共 5 个插件；dlss5 为 Windows 专属唯一排除项，"
                "FFmpeg 以 Mac 专用插件包 ffmpeg_macos_<arch> 分发（本体包不含二进制，"
                "首次启动自动装配，无需用户手动安装）。",
        "plugins": [
            {
                "id": e["id"],
                "name": e["name"],
                "version": e["version"],
                "package": e["package"],
                "size": e["size"],
                "sha256": e["sha256"],
                "description": e["description"][:160],
                "resource_only": e["resource_only"],
            }
            for e in entries
        ],
    }


def _build_plugins(version: str, arch: str, dry: bool) -> tuple:
    """生成全部 Mac 插件包 + 清单；返回 (entries, manifest)。"""
    PLUGIN_OUT.mkdir(parents=True, exist_ok=True)
    metas = _scan_mac_plugins()
    log("      Mac 适用跨平台插件：%s" % (", ".join(m["id"] for m in metas) or "（无）"))
    log("      另有 Mac 专用 FFmpeg 插件：%s" % FFMPEG_PLUGIN_ID_TPL.format(arch=arch))
    if dry:
        return [], _manifest_payload([], version, arch)
    # 与 Windows 发版规则一致：历史插件包永久保留，绝不自动删除（回滚依据）。
    # 本次只覆盖同名包，清单只引用本次产出的包。
    entries = []
    for m in metas:
        zip_name = PLUGIN_ZIP_TPL.format(id=m["id"], ver=m["version"])
        zip_path = PLUGIN_OUT / zip_name
        n, size = _write_plugin_zip(m, zip_path)
        _verify_plugin_zip(zip_path, m["id"])
        entries.append({
            "id": m["id"], "name": m["name"], "version": m["version"],
            "package": zip_name, "size": size, "sha256": _sha256(zip_path),
            "description": m["description"], "resource_only": m["resource_only"],
            "files": n,
        })
        log("      ✓ %s（%d 个文件，%.1f KiB）" % (zip_name, n, size / 1024))
    # 第 5 个插件包：Mac 专用 FFmpeg 资源插件（从对应架构 wheel 合成）
    entries.append(_build_ffmpeg_plugin(version, arch))
    if len(entries) != 5:
        raise RuntimeError("Mac 插件包数量应为 5（4 个跨平台插件 + 1 个 FFmpeg 插件），实际 %d"
                           % len(entries))
    manifest = _manifest_payload(entries, version, arch)
    (PLUGIN_OUT / MANIFEST_NAME).write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return entries, manifest


# ---------------------------------------------------------------- ZIP
def _write_zip(staging: Path, zip_path: Path, top: str) -> dict:
    info = {"files": 0, "raw": 0}
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED,
                         compresslevel=6, allowZip64=True) as zf:
        # 顶层目录
        zi = zipfile.ZipInfo(top + "/", date_time=(2026, 1, 1, 0, 0, 0))
        zi.create_system = 3
        zi.external_attr = (0o40755 << 16) | 0x10
        zf.writestr(zi, b"")
        for path in sorted(staging.rglob("*")):
            rel = path.relative_to(staging).as_posix()
            arc = top + "/" + rel
            if path.is_dir():
                zi = zipfile.ZipInfo(arc + "/", date_time=(2026, 1, 1, 0, 0, 0))
                zi.create_system = 3
                zi.external_attr = (0o40755 << 16) | 0x10
                zf.writestr(zi, b"")
                continue
            if path.is_symlink():
                # 保留符号链接（python/bin/python3 等）
                zi = zipfile.ZipInfo(arc, date_time=(2026, 1, 1, 0, 0, 0))
                zi.create_system = 3
                zi.external_attr = 0o120777 << 16
                zf.writestr(zi, os.readlink(path).encode("utf-8"))
                info["files"] += 1
                continue
            mode = 0o100755 if (rel.endswith(".command") or _is_executable(path, rel)) else 0o100644
            zi = zipfile.ZipInfo(arc, date_time=(2026, 1, 1, 0, 0, 0))
            zi.create_system = 3
            zi.external_attr = mode << 16
            zi.compress_type = zipfile.ZIP_DEFLATED
            data = path.read_bytes()
            zf.writestr(zi, data)
            info["files"] += 1
            info["raw"] += len(data)
    return info


def _is_executable(path: Path, rel: str) -> bool:
    if rel.startswith("python/bin/") or rel.startswith("python/lib/python3.13/site-packages/imageio_ffmpeg/binaries/"):
        return True
    return bool(path.stat().st_mode & 0o111)


def _verify_zip(zip_path: Path, top: str, arch: str, version: str) -> dict:
    """结构校验 + 解压到临时目录做真实可用性验证（不启动服务、不占端口）。"""
    required = [
        top + "/一键启动_mac.command",
        top + "/安装到应用程序.command",
        top + "/.packaged",
        top + "/python/bin/python3",
        top + "/passion/run.py",
        top + "/passion/macos_ffmpeg_check.py",
        top + "/passion/app/" + MANIFEST_NAME,
        top + "/macos_assets/ffmpeg/THIRD_PARTY_NOTICES.md",
        top + "/.versions/" + version + ".json",
        top + "/使用说明_Mac.txt",
    ]
    with zipfile.ZipFile(zip_path) as zf:
        bad = zf.testzip()
        if bad:
            raise RuntimeError("ZIP 损坏：" + bad)
        names = zf.namelist()
        tops = {n.split("/")[0] for n in names if n}
        if tops != {top}:
            raise RuntimeError("顶层目录不唯一：%s" % tops)
        for r in required:
            if r not in names:
                raise RuntimeError("缺少必需文件：" + r)
        forbidden = [n for n in names
                     if n.lower().endswith((".exe", ".bat"))
                     or "/save_proj/" in n or n.startswith(top + "/plugins/")]
        if forbidden:
            raise RuntimeError("包内出现 Windows 专属 / 用户数据条目："
                               + ", ".join(forbidden[:8]))
        # 本体瘦身红线：任何 FFmpeg 二进制 / 离线 wheel 都必须作为独立插件包分发，
        # 绝不能混进本体包（这正是本轮修正的核心）。
        ffmpeg_in_body = [n for n in names
                          if n.lower().endswith(".whl")
                          or "/imageio_ffmpeg/binaries/ffmpeg-" in n
                          or "/macos_assets/ffmpeg/ffmpeg" in n]
        if ffmpeg_in_body:
            raise RuntimeError("本体包内混入了 FFmpeg 二进制 / wheel（应由插件包分发）："
                               + ", ".join(ffmpeg_in_body[:5]))
        cmd = zf.getinfo(top + "/一键启动_mac.command")
        mode = (cmd.external_attr >> 16) & 0o777
        if mode != 0o755:
            raise RuntimeError("一键启动_mac.command 可执行位异常：%o" % mode)
        # 本体包内清单必须与 out/plugins/ 里的清单逐字一致
        embedded = zf.read(top + "/passion/app/" + MANIFEST_NAME).decode("utf-8")
        on_disk = (PLUGIN_OUT / MANIFEST_NAME).read_text(encoding="utf-8")
        if embedded != on_disk:
            raise RuntimeError("本体包内插件清单与 out/plugins 清单不一致")
        mf = json.loads(embedded)
        if mf.get("app_version") != version or mf.get("platform") != "macos":
            raise RuntimeError("插件清单版本 / 平台标记异常")
        if any(p["id"] in MAC_UNSUPPORTED_PLUGINS for p in mf.get("plugins", [])):
            raise RuntimeError("插件清单混入 Windows 专属插件 id")
        manifest_ids = sorted(p["id"] for p in mf.get("plugins", []))
        expected_ids = sorted([FFMPEG_PLUGIN_ID_TPL.format(arch=arch),
                               "cast_tv", "series_parser", "specific_parser", "universal_hls"])
        if manifest_ids != expected_ids:
            raise RuntimeError("插件清单应为 5 个 Mac 插件，实际：%s，期望：%s"
                               % (manifest_ids, expected_ids))

    tmp = Path(tempfile.mkdtemp(prefix="gscd_mac_pack_verify_"))
    try:
        # 用 macOS 自带 unzip 解压（与用户双击「归档实用工具」行为一致，会恢复
        # ZIP 的 Unix 权限位）；Python zipfile.extractall 不恢复权限，会导致误报。
        unzip = "/usr/bin/unzip"
        used_python_fallback = False
        if Path(unzip).exists():
            r = subprocess.run([unzip, "-q", "-o", str(zip_path), "-d", str(tmp)],
                               capture_output=True, text=True, timeout=300)
            if r.returncode != 0:
                raise RuntimeError("解压失败：" + (r.stderr or "")[-400:])
        else:
            used_python_fallback = True
            with zipfile.ZipFile(zip_path) as zf:
                zf.extractall(tmp)
                for info in zf.infolist():
                    if info.is_dir():
                        continue
                    mode = (info.external_attr >> 16) & 0o777
                    p = tmp / info.filename
                    if mode and p.exists() and not p.is_symlink():
                        p.chmod(mode)
        root = tmp / top
        cmd = root / "一键启动_mac.command"
        if not os.access(cmd, os.X_OK):
            raise RuntimeError("解压后 .command 不可执行（Unix 权限丢失）")
        py = root / "python" / "bin" / "python3"
        if _runtime_arch(root / "python") != arch:
            raise RuntimeError("包内运行时架构与目标架构不一致")
        ok, msg = _probe_python(py)
        if not ok:
            raise RuntimeError("包内依赖隔离探测失败：" + msg)
        # Mac 分支自检（不回滚、不联网）
        env = dict(os.environ)
        env["GSCD_APP_SUPPORT_DIR"] = str(tmp / "appsupport")
        env["GSCD_SAVE_PROJ_DIR"] = str(tmp / "saveproj")
        # 让检查器从本次产出的插件包离线装配 FFmpeg（模拟「插件包与本体同级」的真实分发）
        env["GSCD_MAC_PLUGIN_DIR"] = str(PLUGIN_OUT)
        r = subprocess.run([str(py), str(root / "passion" / "runtime_guard.py")],
                           capture_output=True, text=True, timeout=90, env=env)
        if r.returncode != 0:
            raise RuntimeError("runtime_guard 未通过：" + (r.stdout + r.stderr)[-600:])
        r = subprocess.run([str(py), str(root / "passion" / "macos_ffmpeg_check.py")],
                           capture_output=True, text=True, timeout=180, env=env)
        out = r.stdout + r.stderr
        if r.returncode not in (0, 3):
            raise RuntimeError("FFmpeg 检查器异常退出 %d：%s" % (r.returncode, out[-800:]))
        # 必须真正从「随分发插件包」离线装配；任何回退到联网下载都视为打包失败，
        # 避免「包能用但用户首次启动仍要联网」这种降级被 ff.is_file() 掩盖。
        if "正在自动下载" in out or "插件组件适配当前环境，已就绪" not in out:
            raise RuntimeError("FFmpeg 未从随分发插件包离线装配（回退到了联网下载）：" + out[-800:])
        ff = tmp / "appsupport" / "GameSaveCloudDisk" / "ffmpeg" / "ffmpeg"
        if not ff.is_file():
            raise RuntimeError("FFmpeg 未离线落盘：" + out[-800:])
        if arch not in mach_arches(ff):
            raise RuntimeError("落盘 FFmpeg 架构不匹配：" + str(mach_arches(ff)))
        # 引擎能否命中托管二进制
        code = ("import sys; sys.path.insert(0, %r); "
                "from app.core.downloader import engine; print(engine.ffmpeg_path())" % str(root / "passion"))
        r2 = subprocess.run([str(py), "-c", code], capture_output=True, text=True,
                            timeout=60, env=env)
        engine_hit = (r2.stdout or "").strip().splitlines()
        return {
            "unzip": "系统 unzip（保留 Unix 权限）" if not used_python_fallback else "Python 解压 + 手动恢复权限",
            "runtime_guard": (r.stdout + r.stderr).strip().splitlines()[-1:],
            "ffmpeg_check": [l for l in out.splitlines() if "[FFmpeg]" in l][:6],
            "ffmpeg_managed": str(ff.relative_to(tmp)),
            "engine_path": engine_hit[-1] if engine_hit else (r2.stderr or "")[-200:],
            "deps": msg,
            "manifest_plugins": ", ".join(manifest_ids) or "（空）",
        }
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ---------------------------------------------------------------- 主流程
def main() -> int:
    ap = argparse.ArgumentParser(description="macOS 自包含安装包打包（与 Windows 打包完全隔离）")
    ap.add_argument("--arch", default="auto", choices=["auto", "arm64", "x86_64"])
    ap.add_argument("--python-runtime", default="", help="python-build-standalone 运行时目录")
    ap.add_argument("--site-packages", default="", help="已装好依赖的 site-packages 目录")
    ap.add_argument("--output", default="", help="输出 ZIP 路径（默认 mac_release/out/）")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--skip-verify", action="store_true")
    args = ap.parse_args()

    if sys.platform != "darwin":
        log("[错误] 本脚本只用于 macOS 打包（Windows 请用 pack_release.py）。")
        return 1
    arch = host_arch() if args.arch == "auto" else args.arch
    version = latest_version()
    log("=" * 62)
    log("  DLVPlayer macOS 自包含安装包打包")
    log("  版本：v%s   架构：%s   本机：%s" % (version, arch, platform.platform()))
    log("=" * 62)

    # 1) 解析运行时与依赖
    runtime = Path(args.python_runtime).expanduser() if args.python_runtime else None
    if runtime is None:
        for c in _runtime_candidates():
            if _find_python_exe(c) and _runtime_arch(c) == arch:
                runtime = c
                break
    if runtime is None or not _find_python_exe(runtime):
        log("[错误] 没找到 %s 架构的 Python 运行时，请用 --python-runtime 指定" % arch)
        log("        （可从 python-build-standalone 取对应架构的 CPython 3.13 解压目录）")
        return 1
    ra = _runtime_arch(runtime)
    if ra != arch:
        log("[错误] 运行时架构 %s 与目标 %s 不一致，拒绝出包" % (ra or "未知", arch))
        return 1

    sp = Path(args.site_packages).expanduser() if args.site_packages else None
    if sp is None:
        for c in _sitepackages_candidates():
            if (c / "fastapi").is_dir() and (not _sitepackages_arch(c) or _sitepackages_arch(c) == arch):
                sp = c
                break
    if sp is None or not sp.is_dir():
        log("[错误] 没找到已装依赖的 site-packages，请用 --site-packages 指定")
        return 1
    sa = _sitepackages_arch(sp)
    if sa and sa != arch:
        log("[错误] 依赖架构 %s 与目标 %s 不一致，拒绝出包" % (sa, arch))
        return 1

    # 2) 离线 FFmpeg wheel 前置校验
    fdir = ROOT / "macos_assets" / "ffmpeg"
    for wn, sha in FFMPEG_WHEELS.items():
        p = fdir / wn
        if not p.is_file():
            log("[错误] 缺少离线 FFmpeg wheel：" + p)
            return 1
        if _sha256(p) != sha:
            log("[错误] FFmpeg wheel SHA256 不匹配：" + wn)
            return 1

    top = TOP_TPL.format(v=version, arch=arch)
    zip_path = Path(args.output).expanduser() if args.output else OUT_DIR / ZIP_TPL.format(v=version, arch=arch)
    log("[1/7] 运行时：" + str(runtime) + "  (" + (ra or "?") + ")")
    log("[2/7] 依赖库：" + str(sp) + "  (" + (sa or "纯 Python") + ")")
    log("[3/7] 本体包：" + str(zip_path))
    log("[4/7] 插件包目录：" + str(PLUGIN_OUT))
    if args.dry_run:
        log("[dry-run] 本体复制清单：" + ", ".join(COPY_TOP))
        _build_plugins(version, arch, True)
        return 0

    # 3) 插件包 + 清单（先于 staging：清单要随本体包分发）
    entries, manifest = _build_plugins(version, arch, False)
    log("      插件包 %d 个，清单 %s" % (len(entries), PLUGIN_OUT / MANIFEST_NAME))

    # 4) staging
    staging_root = Path(tempfile.mkdtemp(prefix="gscd_mac_pack_stage_"))
    staging = staging_root / top
    staging.mkdir(parents=True)
    stats = {"files": 0, "bytes": 0}
    try:
        for name in COPY_TOP:
            src = ROOT / name
            if not src.exists():
                raise RuntimeError("工程内缺少待打包项：" + name)
            if src.is_dir():
                _copy_tree(src, staging / name, stats)
            else:
                shutil.copy2(src, staging / name)
                stats["files"] += 1
                stats["bytes"] += src.stat().st_size
        py = _copy_runtime(runtime, sp, staging, stats)
        # 随本体包分发插件清单（与 out/plugins/ 的清单逐字一致）。
        # 本体包本身仍不含 plugins/ 目录 —— 与 Windows 工具包同样的「本体/插件」隔离。
        shutil.copy2(PLUGIN_OUT / MANIFEST_NAME, staging / "passion" / "app" / MANIFEST_NAME)
        (staging / ".packaged").write_text("macOS self-contained build v%s %s\n" % (version, arch),
                                           encoding="utf-8")
        (staging / "使用说明_Mac.txt").write_text(
            "DLVPlayer / 游戏存档云盘管理器（macOS 版 v%s，%s）\n\n"
            "【怎么用】双击本文件夹里的「一键启动_mac.command」，等终端出现\n"
            "「地址：http://127.0.0.1:8765/」后会自动打开浏览器；关闭终端窗口即停止服务。\n\n"
            "【可选：放入应用程序】双击本文件夹里的「安装到应用程序.command」，\n"
            "即可在 /Applications 中生成 DLVPlayer 图标；以后从「应用程序」双击即可启动。\n"
            "启动器只指向本文件夹，不复制运行时；移动本文件夹后重新运行一次安装脚本即可。\n\n"
            "【首次双击没反应 / 提示来自身份不明的开发者】\n"
            "在本文件夹打开终端，执行一次：\n"
            "    xattr -r -d com.apple.quarantine .\n"
            "    chmod +x 一键启动_mac.command\n"
            "然后重新双击即可（macOS 对下载来的未签名脚本会加隔离属性，属正常现象）。\n\n"
            "本包自带 Python 运行时与全部依赖，无需联网、无需安装任何东西。\n\n"
            "【插件】本体包与插件是分开的（和 Windows 版一样）：插件包在发布目录的\n"
            "plugins/ 子目录里，共 4 个 GameSaveCloudDisk_Plugin_*.zip（比 Windows 少了\n"
            "纯 Windows 专属的 DLSS 5）。请把 plugins/ 目录保留在本文件夹旁边（同一层）。\n"
            "首次双击启动时，程序会自动检查并安装「FFmpeg 转码组件（macOS）」插件包，\n"
            "您不需要手动安装 FFmpeg、也不需要 Homebrew。\n"
            "其余 3 个插件在界面「插件安装 / 更新插件」里可见；实测时把插件包拖进\n"
            "界面「手动更新」即可安装，无需网盘与 Cookie。\n\n"
            "完整说明见 docs/11-macOS安装与使用说明.md。\n" % (version, arch),
            encoding="utf-8")
        # 兜底清理：运行时里若仍残留 Windows 可执行资产（如 distlib 启动器）一律剔除，
        # Mac 包内绝不允许出现 .exe / .bat，避免用户误以为要装插件或触发校验失败。
        purged = [p for p in (staging / "python").rglob("*")
                  if p.is_file() and p.suffix.lower() in (".exe", ".bat")]
        for p in purged:
            p.unlink()
        if purged:
            log("      [清理] 剔除运行时内 Windows 资产 %d 个" % len(purged))
        # 保证 .command 可执行
        (staging / "一键启动_mac.command").chmod(0o755)
        for b in (staging / "python" / "bin").iterdir():
            if b.is_file() and not b.is_symlink():
                b.chmod(0o755)
        log("[5/7] staging 完成：%d 个文件，解压后约 %.1f MiB" %
            (stats["files"], stats["bytes"] / 1048576))

        ok, msg = _probe_python(py)
        if not ok:
            raise RuntimeError("出包前隔离依赖探测失败：" + msg)
        log("      依赖隔离探测：" + msg)

        # 4) 写 ZIP
        zip_path.parent.mkdir(parents=True, exist_ok=True)
        if zip_path.exists():
            zip_path.unlink()
        zinfo = _write_zip(staging, zip_path, top)
        size = zip_path.stat().st_size
        log("[6/7] 本体包完成：%d 个条目，%.1f MiB（原始 %.1f MiB）" %
            (zinfo["files"], size / 1048576, zinfo["raw"] / 1048576))

        # 5) 校验
        verify = {}
        if not args.skip_verify:
            verify = _verify_zip(zip_path, top, arch, version)
            log("[7/7] 解压校验通过（依赖 / 运行时守卫 / FFmpeg 离线落盘 / 引擎命中 / 插件清单）")
            for k, v in verify.items():
                log("      %s: %s" % (k, v))
        else:
            log("[7/7] 已跳过解压校验（--skip-verify）")

        # 6) 报告
        sha = _sha256(zip_path)
        report = [
            "DLVPlayer macOS 自包含安装包 - 打包报告",
            "生成时间：" + time.strftime("%Y-%m-%d %H:%M:%S"),
            "版本号：v" + version,
            "目标架构：" + arch,
            "产物：" + zip_path.name,
            "大小：%.2f MiB (%d bytes)" % (size / 1048576, size),
            "SHA256：" + sha,
            "条目数：" + str(zinfo["files"]),
            "解压后体积：约 %.1f MiB" % (zinfo["raw"] / 1048576),
            "运行时来源：" + str(runtime),
            "依赖来源：" + str(sp),
            "FFmpeg 二进制来源 wheel（只作打包输入，不进本体包）：" + ", ".join(FFMPEG_WHEELS),
            "解压校验：" + ("通过" if verify else "跳过"),
            "",
            "插件包（%d 个，本体包不含 plugins/ 目录）：" % len(entries),
            "插件清单：out/plugins/" + MANIFEST_NAME
            + "（同一份已打进本体包 passion/app/" + MANIFEST_NAME + "）",
            "清单插件：" + (", ".join(e["id"] for e in entries) or "（无）"),
        ]
        for e in entries:
            report.append("  - %s  %d 文件  %.1f KiB  sha256=%s" %
                          (e["package"], e["files"], e["size"] / 1024, e["sha256"]))
        report += [
            "",
            "插件分发：由发布者自行上传到网盘分享目录；本脚本不调用任何网盘接口。",
            "实测方式：把 out/plugins/*.zip 拖进界面「手动更新」即可离线安装；"
            "FFmpeg 插件包由首次启动自动装配，无需用户操作。",
            "隔离边界：仅 dlss5 被排除；Windows 的 ffmpeg（ffmpeg.exe）源码目录不复用到 Mac，"
            "Mac 的 FFmpeg 由合成插件包 ffmpeg_macos_<arch> 提供；本体包不含任何 FFmpeg 二进制/wheel。",
        ]
        for k, v in verify.items():
            report.append("  %s: %s" % (k, v))
        (OUT_DIR / "pack_report.txt").write_text("\n".join(report) + "\n", encoding="utf-8")
        sums = ["%s  %s" % (sha, zip_path.name)]
        sums += ["%s  plugins/%s" % (e["sha256"], e["package"]) for e in entries]
        (OUT_DIR / "SHA256SUMS").write_text("\n".join(sums) + "\n", encoding="utf-8")
        log("")
        log("完成。本体包 1 个 + 插件包 %d 个（out/plugins/）。" % len(entries))
        log("请双击解压后的「一键启动_mac.command」实测；插件包可拖进界面「手动更新」。")
        log("说明文档：docs/11-macOS安装与使用说明.md")
        return 0
    except Exception as e:
        log("[错误] 打包失败：" + str(e))
        if zip_path.exists():
            zip_path.unlink()
        return 1
    finally:
        shutil.rmtree(staging_root, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
