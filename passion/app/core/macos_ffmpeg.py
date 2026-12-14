# -*- coding: utf-8 -*-
"""macOS 专用 FFmpeg 供给链路（Windows 完全不走本模块，零影响）。

背景与完整方案见 docs/10-macOS跨平台支持技术方案.md 第 3.5 / 9 章。

Windows 现状（保持原样，一个字节都不改）：
    ffmpeg.exe 作为「独立插件包」由发布者放到网盘分享目录，用户按需在界面
    「插件安装 / 更新插件」转存安装；工具包本身不含 ffmpeg/ 与 plugins/；
    engine._find_ffmpeg() 按 plugins/ffmpeg/ffmpeg.exe → ffmpeg/ffmpeg.exe →
    ffmpeg.exe → python/ffmpeg.exe 顺序查找。

macOS 现状与问题：
    工程中 plugins/ffmpeg/ 只有 plugin.json，没有任何二进制；Windows 的
    ffmpeg.exe 是 PE 文件，在 Mac 上无法执行；若沿用 Windows 的「插件按需
    安装」思路，用户就得自己 brew install，违背「拿到手就能直接用」的要求。

本模块的做法（只在 sys.platform == "darwin" 时被调用；第 12 章修订后）：
    1) **插件化分发（与 Windows 同构）**：Mac 的 FFmpeg 也是一个独立插件包
       ``GameSaveCloudDisk_Plugin_ffmpeg_macos_<arch>_v<版本>.zip``，包内结构
       ``GameSaveCloudDisk/plugins/ffmpeg_macos_<arch>/``，含 Mac 专用
       ``plugin.json``（platform=macos / arch=<arch> / resource_only=true）与
       架构匹配的原生 Mach-O ``ffmpeg``。id 带平台后缀，与 Windows 的
       ``ffmpeg``（ffmpeg.exe 资源组件）彻底隔离，网盘分享目录不会撞名。
       本体包**不含**任何 ffmpeg 二进制或 wheel，只带插件清单。
    2) **开箱即用（不要求用户安装）**：首次启动 prepare() 主动在分发目录里
       找这个插件包，校验 plugin.json 的平台/架构、二进制 Mach-O cputype 与
       官方 exe_sha256，实跑 ``ffmpeg -version`` 通过后才原子落盘到应用支持目录，
       并顺手把插件目录装到本体目录（界面显示「已安装」）。用户无需手动安装。
    3) **首次环境自检 + 自愈**：macos_ffmpeg_check.py 调用 prepare() 做
       「架构 + 可执行性」实测；不适配/缺失时明确告知并自动下载匹配架构的
       wheel，SHA256 校验后落盘；失败给逐来源原因、影响范围与处置建议。
       兜底来源依次为：随运行环境预置的 imageio_ffmpeg wheel（源码态）、
       随工程预置的离线 wheel、PyPI 镜像自动下载。
    4) 运行期：platform_compat.ffmpeg_candidates() 把托管二进制放在 Mac 分支
       首位，并加上 Mac 插件目录候选；engine._find_ffmpeg() 无需改动即可命中。

二进制来源与许可证（已核验，勿随意换源）：
    imageio-ffmpeg 0.8.2 的 macOS wheel，内二进制来源见上游
    tools/ffmpeg-sources.json：
      - arm64  : osxexperts.net ffmpeg9arm.zip，FFmpeg 9.0，--enable-gpl
      - x86_64 : evermeet.cx ffmpeg-9.0.2.zip，FFmpeg 9.0.2，GPG 签名已核验
    两者 configure 均含 --enable-gpl、不含 --enable-nonfree，属于可再分发的
    GPL 构建；imageio-ffmpeg 包装代码本身为 BSD-2-Clause。
    GPL 义务（源码获取方式、版权声明）见 macos_assets/ffmpeg/THIRD_PARTY_NOTICES.md。
    通过独立子进程调用 ffmpeg（非链接、非派生作品），与主程序隔离。

本模块只依赖标准库（imageio_ffmpeg 为可选导入），可在服务启动前安全导入。
"""
from __future__ import annotations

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
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

from . import platform_compat

IS_MAC = sys.platform == "darwin"

# passion/app/core/macos_ffmpeg.py -> parents[3] = 工程根目录
ROOT = Path(__file__).resolve().parents[3]

WHEEL_VERSION = "0.8.2"
BINARY_PREFIX = "imageio_ffmpeg/binaries/ffmpeg-macos-"

# 官方 PyPI JSON（https://pypi.org/pypi/imageio-ffmpeg/0.8.2/json）给出的
# SHA256 与直链；任何来源下载后都必须与此校验值一致才允许落盘。
# exe_sha256 来自 imageio/imageio-ffmpeg 的 tools/ffmpeg-sources.json。
WHEELS: dict[str, dict] = {
    "arm64": {
        "file": "imageio_ffmpeg-0.8.2-py3-none-macosx_12_0_arm64.whl",
        "sha256": "113f7c0b6ea4bbc67005ddb0d8b63ed27a35b01c13c79ea9c459442f627aa4f3",
        "entry": BINARY_PREFIX + "aarch64-v9.0",
        "exe_sha256": "591260c945d0eef150e3bf82b0ef988bd36a9cecc18ff05d6679617159f0a95e",
        "ffmpeg_version": "9.0",
        "size": 22625837,
    },
    "x86_64": {
        "file": "imageio_ffmpeg-0.8.2-py3-none-macosx_10_13_x86_64.whl",
        "sha256": "f9cbd6416cf0238f0e94167d91b3326b22d4588eeae1fd788c2e7cac9fc0c7c5",
        "entry": BINARY_PREFIX + "x86_64-v9.0.2",
        "exe_sha256": "a45b462cf91ed89148ae218c4577e30896485d7a6792c3673bcf5f823fa01b63",
        "ffmpeg_version": "9.0.2",
        "size": 26974745,
    },
}

# 同一文件在多个镜像上的路径完全一致，只换主机名；顺序即回退顺序。
# 本地预置 wheel（离线开箱即用）由 _download_sources() 动态插到最前面。
_MIRRORS = (
    ("清华 PyPI 镜像", "https://pypi.tuna.tsinghua.edu.cn"),
    ("阿里云 PyPI 镜像", "https://mirrors.aliyun.com/pypi"),
    ("中科大 PyPI 镜像", "https://pypi.mirrors.ustc.edu.cn"),
    ("PyPI 官方源", "https://files.pythonhosted.org"),
)
_PATHS = {
    "arm64": "/packages/dc/4d/6dd3d55215c69761ffcdd5042ac761cc8b70f2777f363e0e7850336523d0/",
    "x86_64": "/packages/9a/ba/3fec33193ac1ac28eb1a096d753955fa1db6cb09affc9eb935f3f6abbb2f/",
}

# Mach-O CPU 类型：0x0100000c = ARM64，0x01000007 = x86_64
_CPU_MAP = {0x0100000C: "arm64", 0x01000007: "x86_64", 7: "i386"}


# ---------------------------------------------------------------------------
# 路径
# ---------------------------------------------------------------------------
def managed_dir() -> Path:
    """托管二进制目录（不写工程目录、不写 save_proj、不写发布包内部）。"""
    return platform_compat.mac_ffmpeg_binary().parent


def managed_binary() -> Path:
    return platform_compat.mac_ffmpeg_binary()


def local_wheel_dir() -> Path:
    """发布者可预置离线 wheel 的目录（顶层目录，不在 pack_release 工具包清单内）。"""
    return ROOT / "macos_assets" / "ffmpeg"


def local_wheel(arch: str) -> Path | None:
    spec = WHEELS.get(arch)
    if not spec:
        return None
    p = local_wheel_dir() / spec["file"]
    return p if p.is_file() else None


# ---------------------------------------------------------------------------
# Mac 专用 FFmpeg 插件包（第 12 章：插件化分发 + 开箱即用的衔接点）
# ---------------------------------------------------------------------------
PLUGIN_INNER_ROOT = "GameSaveCloudDisk/plugins"


def plugin_id(arch: str) -> str:
    """Mac FFmpeg 插件 id，带平台/架构后缀，与 Windows 的 ``ffmpeg`` 隔离。"""
    return "ffmpeg_macos_%s" % arch


def plugin_package_dirs() -> list[Path]:
    """可能存放 Mac FFmpeg 插件包的目录（按优先级，去重保序）。

    分发约定：本体包解压后与 ``plugins/`` 同级，或插件包就在本体目录内。
    ``GSCD_MAC_PLUGIN_DIR`` 可显式覆盖（打包校验与特殊安装位置用）。
    """
    out: list[Path] = []
    env = (os.environ.get("GSCD_MAC_PLUGIN_DIR") or "").strip()
    if env:
        out.append(Path(env).expanduser())
    out += [
        ROOT / "plugins",
        ROOT.parent / "plugins",
        ROOT.parent.parent / "plugins",
        ROOT / "macos_assets" / "plugins",
    ]
    seen, res = set(), []
    for p in out:
        key = str(p)
        if key not in seen:
            seen.add(key)
            res.append(p)
    return res


def local_plugin_package(arch: str) -> Path | None:
    """找与本机架构匹配的 Mac FFmpeg 插件包；没有返回 None。"""
    pattern = "GameSaveCloudDisk_Plugin_%s_v*.zip" % plugin_id(arch)
    for d in plugin_package_dirs():
        if not d.is_dir():
            continue
        hits = sorted(d.glob(pattern), key=lambda p: p.name, reverse=True)
        if hits:
            return hits[0]
    return None


def bundled_from_venv() -> Path | None:
    """requirements.txt 安装的 imageio-ffmpeg wheel 内二进制（若已安装）。"""
    try:
        import imageio_ffmpeg
        p = Path(imageio_ffmpeg.get_ffmpeg_exe())
        return p if p.is_file() else None
    except Exception:
        return None


# ---------------------------------------------------------------------------
# 架构与可执行性实测
# ---------------------------------------------------------------------------
def mach_arches(path: Path | str) -> set[str]:
    """读 Mach-O 头返回架构集合；非 Mach-O 返回空集合。

    不依赖 ``file`` 命令（用户机器未必装 Xcode CLT）。thin 与 fat/universal
    二进制都能识别；空集合表示「无法判定」，由实跑 -version 兜底。
    """
    try:
        with open(path, "rb") as f:
            head = f.read(8192)
    except OSError:
        return set()
    if len(head) < 8:
        return set()
    out: set[str] = set()
    magic = head[:4]
    if magic in (b"\xcf\xfa\xed\xfe", b"\xce\xfa\xed\xfe"):  # 32/64 位小端 thin
        out.add(_CPU_MAP.get(struct.unpack("<I", head[4:8])[0], ""))
    elif magic in (b"\xca\xfe\xba\xbe", b"\xca\xfe\xba\xbf"):  # fat / fat64
        n = struct.unpack(">I", head[4:8])[0]
        stride = 20 if magic == b"\xca\xfe\xba\xbe" else 32
        for i in range(min(n, 16)):
            off = 8 + i * stride
            if off + 4 > len(head):
                break
            out.add(_CPU_MAP.get(struct.unpack(">I", head[off:off + 4])[0], ""))
    out.discard("")
    return out


def clear_quarantine(path: Path | str) -> None:
    """去掉 com.apple.quarantine，避免 Gatekeeper 拦截「下载来的」命令行程序。

    wheel 由本脚本下载/解压生成时通常不带该属性；这里做兜底，失败不影响后续
    实跑校验（真正的判定以 verify() 为准）。
    """
    try:
        subprocess.run(["xattr", "-d", "com.apple.quarantine", str(path)],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       timeout=8, check=False)
    except (OSError, subprocess.SubprocessError):
        pass


def verify(path: Path | str, host_arch: str | None = None, timeout: int = 20) -> tuple[bool, str]:
    """实测「这份 FFmpeg 能否在当前 Mac 上直接跑」：(是否可用, 版本/原因)。"""
    host_arch = host_arch or platform_compat.machine_arch()
    p = Path(path)
    if not p.is_file():
        return False, "文件不存在"
    arches = mach_arches(p)
    if arches and host_arch not in arches:
        return False, "二进制架构不匹配（文件：%s；本机：%s）" % (
            "/".join(sorted(arches)), host_arch)
    if not os.access(p, os.X_OK):
        try:
            p.chmod(0o755)
        except OSError as e:
            return False, "无法设置可执行权限：%s" % e
    try:
        r = subprocess.run([str(p), "-hide_banner", "-version"],
                           capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return False, "执行超时（可能被系统安全策略拦截）"
    except OSError as e:
        return False, "无法执行：%s" % e
    text = (r.stdout or "") + (r.stderr or "")
    if r.returncode != 0 or "ffmpeg version" not in text:
        first = (text.strip().splitlines() or ["无输出"])[0]
        return False, "执行返回异常：%s" % first[:160]
    version = ""
    for line in text.splitlines():
        if line.startswith("ffmpeg version"):
            version = line.strip()
            break
    return True, version or "ffmpeg version (unknown)"


# ---------------------------------------------------------------------------
# 落盘
# ---------------------------------------------------------------------------
def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _write_state(arch: str, origin: str, version: str, sha: str) -> None:
    try:
        managed_dir().mkdir(parents=True, exist_ok=True)
        (managed_dir() / "state.json").write_text(json.dumps({
            "arch": arch,
            "wheel_version": WHEEL_VERSION,
            "wheel_file": WHEELS[arch]["file"],
            "ffmpeg_version": WHEELS[arch]["ffmpeg_version"],
            "version_line": version,
            "binary_sha256": sha,
            "source": origin,
            "updated": time.strftime("%Y-%m-%d %H:%M:%S"),
        }, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError:
        pass  # 状态文件只用于诊断，失败不影响二进制可用


def _commit(tmp_binary: Path, arch: str, emit, origin: str, version: str) -> tuple[bool, str]:
    """校验通过后把二进制原子替换到托管路径（同目录，避免跨卷 os.replace 失败）。"""
    target = managed_binary()
    try:
        managed_dir().mkdir(parents=True, exist_ok=True)
        os.replace(str(tmp_binary), str(target))
        target.chmod(0o755)
        clear_quarantine(target)
    except OSError as e:
        return False, "写入托管目录失败：%s" % e
    ok, info = verify(target, arch)
    if not ok:
        return False, "落盘后复检失败：%s" % info
    sha = _sha256(target)
    expected = WHEELS[arch].get("exe_sha256")
    if expected and sha != expected:
        # 不是致命错误（上游换构建时校验值会变），但必须如实提示，便于排查
        emit("  [注意] 二进制 SHA256 与上游记录不同（%s…），来源：%s" % (sha[:12], origin))
    _write_state(arch, origin, version, sha)
    return True, info


def _install_from_wheel(wheel: Path, arch: str, emit, origin: str) -> tuple[bool, str]:
    """校验 wheel SHA256 → 抽出 Mach-O 二进制 → 实跑校验 → 落盘。"""
    spec = WHEELS[arch]
    try:
        sha = _sha256(wheel)
    except OSError as e:
        return False, "无法读取 wheel：%s" % e
    if sha != spec["sha256"]:
        return False, "wheel SHA256 不匹配（%s…），已拒绝使用；期望 %s…" % (
            sha[:12], spec["sha256"][:12])
    tmp = managed_dir() / ".ffmpeg.incoming"
    try:
        managed_dir().mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(wheel) as zf:
            names = [n for n in zf.namelist()
                     if n.startswith(BINARY_PREFIX)
                     and not n.endswith((".py", ".md", "/"))]
            name = spec["entry"] if spec["entry"] in names else (names[0] if names else "")
            if not name:
                return False, "wheel 内没有找到 FFmpeg 二进制"
            with zf.open(name) as src, open(tmp, "wb") as dst:
                shutil.copyfileobj(src, dst, 1024 * 1024)
        tmp.chmod(0o755)
        clear_quarantine(tmp)
        ok, info = verify(tmp, arch)
        if not ok:
            return False, info
        return _commit(tmp, arch, emit, origin, info)
    except (OSError, zipfile.BadZipFile, KeyError, ValueError) as e:
        return False, "解析 wheel 失败：%s" % e
    finally:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass


def _install_binary_file(src: Path, arch: str, emit, origin: str) -> tuple[bool, str]:
    """把已解压的二进制（venv wheel 内 / 预置目录）复制到托管目录。"""
    ok, info = verify(src, arch)
    if not ok:
        return False, info
    tmp = managed_dir() / ".ffmpeg.incoming"
    try:
        managed_dir().mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, tmp)
        tmp.chmod(0o755)
        clear_quarantine(tmp)
        emit("  [提示] 正在把预置二进制收纳到本工具专用目录（仅首次）...")
        return _commit(tmp, arch, emit, origin, info)
    except OSError as e:
        return False, "复制预置二进制失败：%s" % e
    finally:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass


# ---------------------------------------------------------------------------
# 从 Mac 专用插件包装配（开箱即用的核心：用户不用手动安装）
# ---------------------------------------------------------------------------
def _install_plugin_dir_best_effort(pkg: Path, pid: str, arch: str, emit) -> None:
    """把插件包装进 ``<ROOT>/plugins/<pid>/``，让界面「插件安装」显示已安装。

    zipfile.extractall 不恢复 Unix 可执行位，因此这里显式给二进制 chmod 0755
    并清隔离属性。失败只提示，不影响托管二进制这条功能主线。
    """
    dest = ROOT / "plugins" / pid
    staging = ROOT / "plugins" / ("." + pid + ".new")
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.rmtree(staging, ignore_errors=True)
        staging.mkdir(parents=True)
        inner = "%s/%s/" % (PLUGIN_INNER_ROOT, pid)
        with zipfile.ZipFile(pkg) as zf:
            for n in zf.namelist():
                if not n.startswith(inner) or n.endswith("/"):
                    continue
                rel = n[len(inner):]
                if "/" in rel or "\\" in rel or rel.startswith("."):
                    continue
                t = staging / rel
                t.write_bytes(zf.read(n))
                if rel in ("ffmpeg", "ffmpeg-" + arch):
                    t.chmod(0o755)
                    clear_quarantine(t)
        shutil.rmtree(dest, ignore_errors=True)
        staging.rename(dest)
        emit("  [提示] 已自动安装 FFmpeg 插件到 plugins/%s（界面显示已安装）" % pid)
    except Exception as e:  # 只读分发目录等场景，托管二进制仍可用
        shutil.rmtree(staging, ignore_errors=True)
        emit("  [提示] 插件目录自动安装跳过（%s）；FFmpeg 功能仍由托管二进制提供" % e)


def _install_from_plugin_zip(pkg: Path, arch: str, emit, origin: str) -> tuple[bool, str]:
    """校验 Mac 插件包 → 抽出 Mach-O → SHA/架构/可执行性实测 → 落盘 + 装插件目录。"""
    pid = plugin_id(arch)
    inner = "%s/%s/" % (PLUGIN_INNER_ROOT, pid)
    tmp = managed_dir() / ".ffmpeg.incoming"
    try:
        # 托管目录可能还不存在（首次启动）：必须先创建，否则写入 .ffmpeg.incoming
        # 会抛 FileNotFoundError，被误判为「插件包不适配」而回退到联网下载。
        managed_dir().mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(pkg) as zf:
            names = zf.namelist()
            meta_name = inner + "plugin.json"
            if meta_name in names:
                try:
                    meta = json.loads(zf.read(meta_name).decode("utf-8"))
                except Exception as e:
                    return False, "插件包 plugin.json 无法解析：%s" % e
                p_plat = str(meta.get("platform") or "")
                p_arch = str(meta.get("arch") or "")
                if p_plat and p_plat != "macos":
                    return False, "这不是 macOS 版插件包（platform=%s）" % p_plat
                if p_arch and p_arch != arch:
                    return False, "插件包架构不匹配（包：%s；本机：%s）" % (p_arch, arch)
            exe_names = [n for n in names
                         if n.startswith(inner) and not n.endswith("/")
                         and n.rsplit("/", 1)[-1] in ("ffmpeg", "ffmpeg-" + arch)]
            if not exe_names:
                return False, "插件包内没有找到 FFmpeg 二进制"
            with zf.open(exe_names[0]) as src, open(tmp, "wb") as dst:
                shutil.copyfileobj(src, dst, 1024 * 1024)
        tmp.chmod(0o755)
        clear_quarantine(tmp)
        sha = _sha256(tmp)
        expected = WHEELS[arch].get("exe_sha256")
        if expected and sha != expected:
            return False, "插件包内二进制 SHA256 与官方构建不一致（%s…），已拒绝使用" % sha[:12]
        ok, info = verify(tmp, arch)
        if not ok:
            return False, info
        ok2, info2 = _commit(tmp, arch, emit, origin, info)
        if not ok2:
            return False, info2
        _install_plugin_dir_best_effort(pkg, pid, arch, emit)
        return True, info2
    except (OSError, zipfile.BadZipFile, KeyError, ValueError) as e:
        return False, "解析 FFmpeg 插件包失败：%s" % e
    finally:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass


# ---------------------------------------------------------------------------
# 自动下载
# ---------------------------------------------------------------------------
def _download_sources(arch: str) -> list[tuple[str, str | Path]]:
    """[(来源名称, URL 或本地 Path)]，本地预置优先，之后按镜像顺序回退。"""
    spec = WHEELS[arch]
    out: list[tuple[str, str | Path]] = []
    lw = local_wheel(arch)
    if lw:
        out.append(("随工程预置的离线 wheel", lw))
    for label, host in _MIRRORS:
        out.append((label, host + _PATHS[arch] + spec["file"]))
    return out


def _http_download(url: str, dest: Path, emit, timeout: int = 30) -> int:
    req = urllib.request.Request(url, headers={"User-Agent": "GameSaveCloudDisk-macOS/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp, open(dest, "wb") as f:
        total = int(resp.headers.get("Content-Length") or 0)
        done = 0
        next_report = 5 * 1024 * 1024
        while True:
            chunk = resp.read(256 * 1024)
            if not chunk:
                break
            f.write(chunk)
            done += len(chunk)
            if total and (done >= next_report or done == total):
                emit("    已下载 %.1f / %.1f MB" % (done / 1048576, total / 1048576))
                next_report = done + 5 * 1048576
    return done


def _failure(arch: str, reason: str, emit) -> dict:
    spec = WHEELS[arch]
    hints = [
        "确认发布目录里的 plugins/ 与本工具在同一层，且含 %s；"
        % ("GameSaveCloudDisk_Plugin_%s_v*.zip" % plugin_id(arch)),
        "也可手动下载 %s 放到 %s/ 目录后重新启动（脚本会自动校验 SHA256）；"
        % (spec["file"], local_wheel_dir()),
        "检查网络或代理设置后，关闭本终端窗口，重新双击「一键启动_mac.command」重试；",
        "若持续失败，请把上方错误信息发给维护者；备份、网盘管理与播放器功能不受影响。",
    ]
    return {"ok": False, "path": "", "origin": "", "arch": arch,
            "version": "", "error": reason, "hints": hints}


def _auto_download(arch: str, emit) -> dict:
    """逐个来源尝试：下载 → SHA256 → 解压 → 架构/可执行性实测 → 落盘。"""
    errors: list[str] = []
    tmp = Path(tempfile.gettempdir()) / ("gscd_ffmpeg_%s_%d.whl" % (arch, os.getpid()))
    for label, src in _download_sources(arch):
        emit("  尝试来源：%s" % label)
        try:
            if isinstance(src, Path):
                shutil.copyfile(src, tmp)
            else:
                n = _http_download(src, tmp, emit)
                if n <= 0:
                    raise RuntimeError("下载内容为空")
            ok, info = _install_from_wheel(tmp, arch, emit, label)
            if ok:
                return {"ok": True, "path": str(managed_binary()), "origin": label,
                        "arch": arch, "version": info, "error": "", "hints": []}
            raise RuntimeError(info)
        except KeyboardInterrupt:
            return _failure(arch, "下载被中断（终端被关闭或按下了 Ctrl+C）", emit)
        except urllib.error.URLError as e:
            msg = "网络不可达或超时（%s）；可检查代理 / 换网络后重试" % (getattr(e, "reason", e),)
            errors.append("%s：%s" % (label, msg))
            emit("  [失败] %s" % msg)
        except Exception as e:  # 单个来源失败继续回退，绝不中断整体流程
            msg = str(e) or e.__class__.__name__
            errors.append("%s：%s" % (label, msg))
            emit("  [失败] %s" % msg[:200])
        finally:
            try:
                if tmp.exists():
                    tmp.unlink()
            except OSError:
                pass
    return _failure(arch, "所有来源均失败：" + "；".join(errors), emit)


# ---------------------------------------------------------------------------
# 对外入口
# ---------------------------------------------------------------------------
def prepare(emit=print) -> dict:
    """首次启动检查并准备好与本机架构匹配的 FFmpeg。

    返回 dict：ok / path / origin / arch / version / error / hints。
    只做「预置探测」与「必要时自动下载」，不修改任何 Windows 相关文件。
    """
    if not IS_MAC:
        return {"ok": True, "path": "", "origin": "", "arch": platform.machine(),
                "version": "", "error": "", "hints": [], "skipped": True}
    arch = platform_compat.machine_arch()
    emit("[FFmpeg] 本机架构：%s（%s）" % (arch, platform.platform()))
    if arch not in WHEELS:
        return _failure(arch, "未识别的 Mac 架构：%s，暂无对应的预置 FFmpeg 构建" % arch, emit)

    # 1) 上次已落盘的托管二进制：快速复检
    mb = managed_binary()
    if mb.is_file():
        ok, info = verify(mb, arch)
        if ok:
            emit("[FFmpeg] 预置组件适配当前环境，已就绪：%s" % info)
            emit("[FFmpeg] 位置：%s" % mb)
            return {"ok": True, "path": str(mb), "origin": "已安装的预置组件",
                    "arch": arch, "version": info, "error": "", "hints": []}
        emit("[FFmpeg] 检测到预先配置的 FFmpeg 与当前环境不适配：%s" % info)

    # 2) Mac 专用 FFmpeg 插件包（首选离线来源：插件化分发 + 开箱即用）
    pkg = local_plugin_package(arch)
    if pkg:
        emit("[FFmpeg] 检查随分发提供的 Mac 专用插件包：%s" % pkg.name)
        ok, info = _install_from_plugin_zip(pkg, arch, emit, "随分发提供的 Mac 插件包")
        if ok:
            emit("[FFmpeg] 插件组件适配当前环境，已就绪：%s" % info)
            return {"ok": True, "path": str(managed_binary()),
                    "origin": "随分发提供的 Mac 插件包", "arch": arch,
                    "version": info, "error": "", "hints": []}
        emit("[FFmpeg] 预先配置的 FFmpeg 插件包与当前环境不适配：%s" % info)

    # 3) 随 .venv 安装的 imageio-ffmpeg wheel 内二进制（源码态 / 旧版包兜底）
    bp = bundled_from_venv()
    if bp:
        emit("[FFmpeg] 检查随运行环境预置的 FFmpeg：%s" % bp)
        ok, info = verify(bp, arch)
        if ok:
            emit("[FFmpeg] 预置组件适配当前环境：%s" % info)
            ok2, info2 = _install_binary_file(bp, arch, emit, "随运行环境预置的 wheel")
            if ok2:
                emit("[FFmpeg] 已就绪：%s" % info2)
                return {"ok": True, "path": str(managed_binary()),
                        "origin": "随运行环境预置的 wheel", "arch": arch,
                        "version": info2, "error": "", "hints": []}
            emit("[FFmpeg] 收纳预置组件失败（%s），改为自动获取。" % info2)
        else:
            emit("[FFmpeg] 预先配置的 FFmpeg 不适配当前环境：%s" % info)

    # 4) 随工程预置的离线 wheel
    lw = local_wheel(arch)
    if lw:
        emit("[FFmpeg] 检查随工程预置的离线 wheel：%s" % lw.name)
        ok, info = _install_from_wheel(lw, arch, emit, "随工程预置的离线 wheel")
        if ok:
            emit("[FFmpeg] 已就绪：%s" % info)
            return {"ok": True, "path": str(managed_binary()),
                    "origin": "随工程预置的离线 wheel", "arch": arch,
                    "version": info, "error": "", "hints": []}
        emit("[FFmpeg] 离线 wheel 不可用：%s" % info)

    # 5) 以上都不行：明确告知 + 自动下载匹配架构的版本
    emit("[FFmpeg] 当前没有与本机环境匹配的可用 FFmpeg，正在自动下载（%s，约 %.1f MB）..."
         % (arch, WHEELS[arch]["size"] / 1048576))
    emit("[FFmpeg] 下载会校验官方 SHA256，完成后立即实跑验证；期间请保持网络畅通。")
    result = _auto_download(arch, emit)
    if result["ok"]:
        emit("[FFmpeg] 下载并验证完成：%s" % result["version"])
        emit("[FFmpeg] 位置：%s" % result["path"])
    return result


def diagnostics() -> dict:
    """给诊断/日志用的只读快照（不触发下载）。"""
    arch = platform_compat.machine_arch()
    mb = managed_binary()
    return {
        "is_mac": IS_MAC,
        "arch": arch,
        "managed_path": str(mb),
        "managed_exists": mb.is_file(),
        "managed_arches": sorted(mach_arches(mb)) if mb.is_file() else [],
        "local_wheel_dir": str(local_wheel_dir()),
        "local_wheel": str(local_wheel(arch) or ""),
        "plugin_package": str(local_plugin_package(arch) or ""),
        "plugin_package_dirs": [str(p) for p in plugin_package_dirs()],
        "venv_bundled": str(bundled_from_venv() or ""),
        "wheel_version": WHEEL_VERSION,
    }
