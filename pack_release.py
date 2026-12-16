"""一键发布打包：工具包 + 每个插件独立包 + 插件清单。

v1.51.0 起的发布模型（**与 AGENTS.md 第 8 章规范绑定，改动需同步文档**）：

    out_exe/DLVPlayer_Windows_v<工具包版本>.zip
        纯工具本体：Python 运行时 + 业务代码 + 文档，**不含 plugins/ 与 ffmpeg/**。
        v1.68.0 起工具包改名，与 Mac 的 DLVPlayer_macOS_v<版本>_<架构>.zip 命名对齐；
        ZIP 内顶层目录仍为 GameSaveCloudDisk/（升级安装校验与部署脚本均依赖，保持不变）。
        LZMA-9 后约 45–50 MiB，可直接整包上传 GitHub Release（不需要分卷）。

    out_exe/plugins/GameSaveCloudDisk_Plugin_<插件id>_v<插件版本>.zip
        每个插件一个独立包（包内路径 GameSaveCloudDisk/plugins/<id>/…）。
        **未改动的插件不重打、不升版本、旧包保留**：脚本用内容指纹判断改动，
        指纹没变且已有同名包时直接复用（`--force-repack` 可强制重打）。

    out_exe/plugins/plugins_manifest.json
        清单副本，随工具包打进 passion/app/plugins_manifest.json。
        客户端据此判断每个插件是「未安装 / 可升级 / 已最新」。

    out_exe/plugins/.fingerprints.json
        上次打包的插件指纹与版本，用于判定「内容变了但版本没递增」并拒绝打包。

版本规则（详见 AGENTS.md 第 8 章）：
    - 插件版本独立；**改动某插件必须同步把 plugins/<id>/plugin.json 的 version
      改成当前工具包版本**，这样「插件版本 = 那次发版的工具包版本」，配对清晰。
    - 未改动的插件保持旧版本号，其旧包继续被清单引用，绝不能被删掉。

用法：
    python pack_release.py                       # 默认 LZMA-9
    python pack_release.py --only tool            # 只打工具包（调试）
    python pack_release.py --only plugins         # 只打插件包
    python pack_release.py --force-repack         # 强制重打全部插件包
    python pack_release.py --allow-unchanged-version  # 内容改了但暂不升版本（不推荐）
    python pack_release.py --dry-run              # 只打印计划
    python pack_release.py --skip-verify          # 跳过完整解压校验（不推荐）
"""
import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
OUT_DIR = ROOT / "out_exe"
PLUGIN_OUT = OUT_DIR / "plugins"
FINGERPRINT_PATH = PLUGIN_OUT / ".fingerprints.json"
MANIFEST_NAME = "plugins_manifest.json"
EXE_NAME = "DLVPlayer启动器.exe"

PLUGIN_ROOT = "plugins"
# v1.68.0：工具包改名，与 Mac 的 DLVPlayer_macOS_v{v}_{arch}.zip 平台命名对齐。
# 仅改 ZIP 文件名；ZIP 内顶层目录仍是 build/GameSaveCloudDisk，安装校验与部署脚本不变。
APP_ZIP_TPL = "DLVPlayer_Windows_v{v}.zip"
# v1.70.1：兼容老版本客户端——老客户端只认旧命名 GameSaveCloudDisk_v<版本>.zip。
# 每轮打包在新名包产出后再复制一份字节完全一致的旧名包，两个都推 GitHub Release，
# 这样新客户端选新名包、老客户端选旧名包，都能正常自动升级。
LEGACY_APP_ZIP_TPL = "GameSaveCloudDisk_v{v}.zip"
PLUGIN_ZIP_TPL = "GameSaveCloudDisk_Plugin_{id}_v{ver}.zip"

# 工具包顶层包含项：**不含 plugins 与 ffmpeg**（两者都由插件包分发）
TOOL_COPY_TOP = [
    "一键启动.bat",
    "python",
    "passion",
    "help",
    ".versions",
    "AGENTS.md",
    "docs",
]

# 递归排除模式（目录名或文件名，任意层级命中即跳过）
EXCLUDE_PATTERNS = [
    "__pycache__",
    "*.pyc",
    "save_proj",
    ".GameSaveCloudDisk",  # 一致性时间戳目录（同步目录运行时产物，属用户数据，绝不进发布包）
    ".git",
    ".gitignore",
    ".gitattributes",
    ".screenshots",
    "out_exe",
    "pack_release.py",
    "一键打包.bat",
    "*.log",
    ".trae",
]

# 发布运行时不需要的开发/维护组件。仅从发布副本排除，不修改工程内 python/。
EXCLUDE_RELATIVE_PREFIXES = [
    "python/Lib/test",
    "python/Lib/idlelib",
    "python/Scripts",
    "python/Lib/site-packages/pip",
]

# 插件目录内不参与打包/指纹的运行产物（会被插件运行时重建）
PLUGIN_IGNORE_DIRS = {"__pycache__", "state", "logs"}
# .log 是插件运行时生成的日志（dlss5 会在 engine/ 下写 nvngx*.log），
# 与工具包 EXCLUDE_PATTERNS 的 *.log 保持一致：不参与打包/指纹，
# 否则日志被清理或新增就会误判插件内容变化、拒绝发版。
PLUGIN_IGNORE_SUFFIX = {".pyc", ".log"}

# v1.51.0：工具包移出 plugins 与 ffmpeg 后预期约 45–50 MiB；插件包最大约 410 MiB。
MAX_ZIP_MB = 300
MAX_PLUGIN_ZIP_MB = 620

_COMPRESSION = {
    "deflate": (zipfile.ZIP_DEFLATED, "Deflate"),
    "lzma": (zipfile.ZIP_LZMA, "LZMA"),
}


# ---------------------------------------------------------------- 通用工具
def _excluded(name: str) -> bool:
    import fnmatch

    return any(fnmatch.fnmatch(name, pat) for pat in EXCLUDE_PATTERNS)


def _excluded_path(path: Path) -> bool:
    rel = path.relative_to(ROOT).as_posix()
    if any(rel == prefix or rel.startswith(prefix + "/") for prefix in EXCLUDE_RELATIVE_PREFIXES):
        return True
    return rel.startswith("python/Lib/site-packages/pip-") and rel.endswith(".dist-info")


def _copy_tree(src: Path, dst: Path, dry: bool, stats: list) -> None:
    for item in src.iterdir():
        if _excluded(item.name) or _excluded_path(item):
            continue
        target = dst / item.name
        if item.is_dir():
            stats.append(f"[目录] {item.relative_to(ROOT)}")
            if dry:
                continue
            target.mkdir(parents=True, exist_ok=True)
            _copy_tree(item, target, dry, stats)
        else:
            if dry:
                stats.append(f"[文件] {item.relative_to(ROOT)} ({item.stat().st_size / (1024 * 1024):.1f} MB)")
            else:
                shutil.copy2(item, target)
            stats.append(item.relative_to(ROOT).as_posix())


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _tool_zip_names(vnum: str) -> list[str]:
    """本轮工具包的两个产物文件名：新名 + 旧名（v1.70.1，内容字节完全一致）。"""
    return [APP_ZIP_TPL.format(v=vnum), LEGACY_APP_ZIP_TPL.format(v=vnum)]


def _clean_out_dir(keep: list) -> None:
    """清理 out_exe **根目录**里的上一轮工具包，保留 plugins/ 目录（v1.51.0）。

    插件包按版本永久保留（未改动的插件不重打，旧包必须还在），因此这里只处理
    根目录下的文件：旧工具包 ZIP、`.zip.NNN` 分卷、pack_report.txt。
    """
    if not OUT_DIR.exists():
        return
    keep_resolved = {p.resolve() for p in keep}
    removed = []
    for p in OUT_DIR.iterdir():
        if p.is_dir():
            continue  # plugins/ 目录整体保留
        try:
            if p.resolve() in keep_resolved:
                continue
            p.unlink()
            removed.append(p.name)
        except OSError as e:
            print(f"警告：无法删除旧产物 {p.name}（{e}）")
    if removed:
        preview = "、".join(removed[:8]) + ("…" if len(removed) > 8 else "")
        print(f"已清理 out_exe 根目录旧产物 {len(removed)} 项：{preview}")


def _write_runtime_baseline(pkg: Path) -> int:
    """把当前「干净」的便携运行时打包成自愈基线，随工具包分发（v1.32.1）。"""
    src = ROOT / "python" / "Lib" / "site-packages"
    out = pkg / "passion" / "runtime_baseline.zip"
    out.parent.mkdir(parents=True, exist_ok=True)
    n = 0
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        for f in sorted(src.rglob("*")):
            if not f.is_file():
                continue
            rel = f.relative_to(src)
            top = rel.parts[0] if rel.parts else ""
            if top == "pip" or (top.startswith("pip-") and top.endswith(".dist-info")):
                continue
            if "__pycache__" in f.parts or f.suffix == ".pyc":
                continue
            zf.write(f, rel.as_posix())
            n += 1
    return n


# 发布运行时必须自带的依赖（随包 site-packages / baseline 缺一不可）。
# v1.64.0：curl_cffi 曾因开发机 user site 掩盖而漏打，导致干净 Win10 用户启动
# 自检失败；这里在打包前用隔离解释器强制校验，缺任一依赖即拒绝出包。
REQUIRED_RUNTIME_MODULES = (
    "requests", "charset_normalizer", "urllib3", "certifi", "idna",
    "fastapi", "uvicorn", "pydantic", "cryptography", "curl_cffi", "yt_dlp",
)


def _verify_runtime_deps() -> bool:
    """用便携 Python 在完全隔离环境（-S -E）探测随包运行时依赖完整性。

    -S 不加载任何 site-packages（含工程自身与 user site），-E 忽略 PYTHON* 环境变量；
    随后仅把随包 site-packages 注入 sys.path，确保探测的是「发布包真实内容」而非
    开发机 AppData\\Roaming 里恰好装过的同名包。缺依赖则打印精确清单并返回 False。
    """
    site_dir = ROOT / "python" / "Lib" / "site-packages"
    py = ROOT / "python" / "python.exe"
    if not site_dir.is_dir() or not py.is_file():
        print("错误：便携运行时不完整（缺少 python/python.exe 或 site-packages）")
        return False
    mods = ", ".join(REQUIRED_RUNTIME_MODULES)
    code = (
        "import sys; "
        f"sys.path.insert(0, {str(site_dir)!r}); "
        f"import {mods}; "
        "from requests.compat import chardet; "
        "print('RUNTIME_DEPS_OK')"
    )
    try:
        r = subprocess.run(
            [str(py), "-S", "-E", "-c", code],
            cwd=str(ROOT), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            timeout=120,
        )
    except Exception as e:
        print(f"错误：运行时依赖探测失败：{e}")
        return False
    if r.returncode == 0 and b"RUNTIME_DEPS_OK" in r.stdout:
        print(f"运行时依赖校验通过（{len(REQUIRED_RUNTIME_MODULES)} 个模块，隔离探测）")
        return True
    # 逐个定位缺失模块，给出可执行的修复指引
    missing = []
    for mod in REQUIRED_RUNTIME_MODULES:
        one = (
            "import sys; "
            f"sys.path.insert(0, {str(site_dir)!r}); "
            f"import {mod}"
        )
        try:
            rr = subprocess.run([str(py), "-S", "-E", "-c", one],
                                cwd=str(ROOT), stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, timeout=60)
            if rr.returncode != 0:
                missing.append(mod)
        except Exception:
            missing.append(mod)
    print("错误：随包运行时缺少必需依赖：" + ("、".join(missing) if missing else "未知"))
    print("      请把缺失的依赖安装到 python/Lib/site-packages 后重新打包，")
    print("      不要依赖开发机 AppData\\Roaming\\Python 的 user site（发布包不含它）。")
    return False


def _zip_package(build: Path, zip_path: Path, compression: int, level: int, name: str) -> tuple:
    if zip_path.exists():
        zip_path.unlink()
    zip_path.parent.mkdir(parents=True, exist_ok=True)
    files = [f for f in sorted(build.rglob("*")) if f.is_file()]
    raw_size = sum(f.stat().st_size for f in files)
    print(f"正在压缩 {len(files)} 个文件（原始 {raw_size / (1024 * 1024):.1f} MiB，{name}-{level}）…")
    started = time.monotonic()
    with zipfile.ZipFile(
        zip_path, "w", compression=compression, compresslevel=level, allowZip64=True,
    ) as zf:
        for index, f in enumerate(files, 1):
            zf.write(f, f.relative_to(build))
            if index % 500 == 0 or index == len(files):
                print(f"  已处理 {index}/{len(files)} 个文件")
    return files, raw_size, time.monotonic() - started


def _verify_zip(zip_path: Path, skip: bool, allow_prefix: tuple, forbid_prefix: str = "") -> bool:
    """ZIP 完整性 + 结构校验：工具包/插件包的内容边界必须泾渭分明。"""
    with zipfile.ZipFile(zip_path) as zf:
        names = zf.namelist()
        if not skip:
            bad = zf.testzip()
            if bad is not None:
                print(f"错误：ZIP 校验失败：{bad}")
                return False
        if forbid_prefix and any(n.startswith(forbid_prefix) for n in names):
            print(f"错误：{zip_path.name} 中出现了不应存在的 {forbid_prefix} 内容")
            return False
        stray = [n for n in names if not any(n.startswith(p) for p in allow_prefix)]
        if stray:
            print(f"错误：{zip_path.name} 存在越界条目 {len(stray)} 个，例如 {stray[:3]}")
            return False
    if not skip:
        print("ZIP 完整校验通过")
    return True


def _report_block(title: str, zip_path: Path, files: list, raw_size: int,
                  elapsed: float, compression_name: str, level: int, skip: bool) -> str:
    size = zip_path.stat().st_size
    size_mb = size / (1024 * 1024)
    ratio = size / raw_size if raw_size else 0
    with zipfile.ZipFile(zip_path) as zf:
        largest = sorted(
            ((i.compress_size, i.file_size, i.filename) for i in zf.infolist() if not i.is_dir()),
            reverse=True,
        )[:10]
    block = (
        f"====== {title} ======\n"
        f"产物: {zip_path}\n"
        f"压缩方式: {compression_name}-{level}\n"
        f"原始体积: {raw_size / (1024 * 1024):.1f} MiB\n"
        f"压缩体积: {size_mb:.1f} MiB\n"
        f"压缩率: {ratio * 100:.1f}%\n"
        f"文件数: {len(files)}\n"
        f"耗时: {elapsed:.1f} 秒\n"
        f"完整校验: {'跳过' if skip else '通过'}\n"
        f"SHA256: {_sha256(zip_path)}\n"
        "\n最大条目（压缩后 MiB / 原始 MiB / 路径）:\n"
    )
    block += "".join(
        f"  {c / (1024 * 1024):8.2f} / {r / (1024 * 1024):8.2f}  {n}\n"
        for c, r, n in largest
    )
    return block


# ---------------------------------------------------------------- 插件扫描与指纹
def _scan_plugins() -> list:
    """扫描 plugins/*/plugin.json，返回插件元数据（id / 名称 / 版本 / 目录 / 说明）。"""
    root = ROOT / PLUGIN_ROOT
    out = []
    if not root.is_dir():
        return out
    for d in sorted(root.iterdir()):
        if not d.is_dir() or d.name.startswith((".", "_")):
            continue
        manifest = d / "plugin.json"
        if not manifest.is_file():
            print(f"跳过：plugins/{d.name} 没有 plugin.json（不是插件目录）")
            continue
        try:
            meta = json.loads(manifest.read_text(encoding="utf-8"))
        except (OSError, ValueError) as e:
            print(f"错误：plugins/{d.name}/plugin.json 读取失败：{e}")
            raise SystemExit(1)
        pid = str(meta.get("id") or d.name).strip()
        ver = str(meta.get("version") or "").strip()
        if not pid or not ver:
            print(f"错误：plugins/{d.name}/plugin.json 缺少 id 或 version")
            raise SystemExit(1)
        if pid != d.name:
            print(f"警告：plugins/{d.name} 的 id 为 {pid}，与目录名不一致（清单以 id 为准）")
        out.append({
            "id": pid,
            "dir_name": d.name,
            "path": d,
            "name": str(meta.get("name") or pid),
            "version": ver,
            "description": str(meta.get("description") or "").strip(),
            "resource_only": bool(meta.get("resource_only")),
        })
    return out


def _plugin_files(path: Path) -> list:
    """插件目录内参与打包/指纹的文件（排除字节码、运行态目录）。"""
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


def _fingerprint(path: Path) -> dict:
    """插件内容指纹：逐文件 SHA256 汇总（不依赖 mtime，避免 checkout 误判改动）。"""
    h = hashlib.sha256()
    files = _plugin_files(path)
    total = 0
    for f in files:
        rel = f.relative_to(path).as_posix()
        h.update(rel.encode("utf-8"))
        h.update(b"\0")
        h.update(_sha256(f).encode("ascii"))
        total += f.stat().st_size
    return {"sha": h.hexdigest(), "files": len(files), "bytes": total}


def _load_prev() -> dict:
    """读取上次打包的插件指纹记录；缺失或损坏按首次打包处理。"""
    try:
        data = json.loads(FINGERPRINT_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data.get("plugins") if isinstance(data, dict) else {}


def _save_prev(records: dict) -> None:
    PLUGIN_OUT.mkdir(parents=True, exist_ok=True)
    FINGERPRINT_PATH.write_text(
        json.dumps({"saved": time.strftime("%Y-%m-%d %H:%M:%S"), "plugins": records},
                   ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


# ---------------------------------------------------------------- 插件包构建
def _build_plugin_pkg(meta: dict, args, compression: int, cname: str, prev: dict, dry: bool) -> dict:
    """构建（或复用）单个插件包，返回清单条目。

    复用条件：同名包已存在 + 内容指纹与上次一致 + 版本号未变且未要求强制重打。
    """
    pid, ver = meta["id"], meta["version"]
    zip_name = PLUGIN_ZIP_TPL.format(id=pid, ver=ver)
    zip_path = PLUGIN_OUT / zip_name
    fp = _fingerprint(meta["path"])
    old = prev.get(pid) or {}
    changed = fp["sha"] != old.get("sha")
    same_ver = ver == old.get("version")

    if old and changed and same_ver and not args.allow_unchanged_version:
        print(
            f"\n错误：插件 {pid} 的内容已改变，但 plugins/{meta['dir_name']}/plugin.json 的 version "
            f"仍是 {ver}。\n"
            f"      请把 version 改成当前工具包版本（见 .versions 最新记录）后重新打包；\n"
            f"      若确实不想升版本，可加 --allow-unchanged-version 强制继续（不推荐）。"
        )
        raise SystemExit(1)

    reuse = (
        not args.force_repack
        and zip_path.is_file()
        and bool(old)
        and not changed
        and same_ver
    )
    entry = {
        "id": pid,
        "name": meta["name"],
        "version": ver,
        "package": zip_name,
        "size": 0,
        "sha256": "",
        "files": fp["files"],
        "bytes": fp["bytes"],
        "description": meta["description"][:160],
        "resource_only": meta["resource_only"],
        "reused": reuse,
        "_fp": fp["sha"],
    }
    if dry:
        entry["size"] = zip_path.stat().st_size if zip_path.is_file() else 0
        entry["sha256"] = "(dry-run)"
        print(f"  · {zip_name} v{ver} 指纹 {fp['sha'][:12]} 改动={changed} 复用={reuse}")
        return entry

    if reuse:
        print(f"  = {zip_name} 未改动，复用已有包（{zip_path.stat().st_size / 1024 / 1024:.1f} MiB）")
        entry["size"] = zip_path.stat().st_size
        entry["sha256"] = _sha256(zip_path)
        return entry

    build = Path(os.environ.get("TEMP", str(ROOT))) / f"gscd_plugin_{pid}_{ver.replace('.', '_')}"
    if build.exists():
        shutil.rmtree(build)
    pkg = build / "GameSaveCloudDisk" / PLUGIN_ROOT / pid
    pkg.mkdir(parents=True)
    for f in _plugin_files(meta["path"]):
        target = pkg / f.relative_to(meta["path"])
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(f, target)
    try:
        files, raw_size, elapsed = _zip_package(build, zip_path, compression, args.level, cname)
        size_mb = zip_path.stat().st_size / (1024 * 1024)
        if size_mb > MAX_PLUGIN_ZIP_MB:
            print(f"错误：插件包 {zip_name} {size_mb:.1f} MiB 超过 {MAX_PLUGIN_ZIP_MB} MiB 守卫，已中止。")
            raise SystemExit(1)
        if not _verify_zip(zip_path, args.skip_verify,
                           allow_prefix=(f"GameSaveCloudDisk/{PLUGIN_ROOT}/{pid}/",)):
            raise SystemExit(1)
        entry["size"] = zip_path.stat().st_size
        entry["sha256"] = _sha256(zip_path)
        print(f"  ✓ {zip_name}（{size_mb:.1f} MiB，{elapsed:.0f} 秒）")
        return entry
    finally:
        shutil.rmtree(build, ignore_errors=True)


def _manifest_payload(entries: list, app_ver: str) -> dict:
    """生成随工具包分发的插件清单（客户端据此判断安装 / 升级状态）。"""
    return {
        "schema": 1,
        "app_version": app_ver,
        "generated": time.strftime("%Y-%m-%d %H:%M:%S"),
        "note": "插件版本独立；未改动插件保持旧版本号，其包继续由本清单引用。",
        "plugins": [
            {
                "id": e["id"],
                "name": e["name"],
                "version": e["version"],
                "package": e["package"],
                "size": e["size"],
                "sha256": e["sha256"],
                "description": e["description"],
                "resource_only": e["resource_only"],
            }
            for e in entries
        ],
    }


# ---------------------------------------------------------------- 工具包构建
def _usage_text(vnum: str) -> str:
    return (
        "【DLVPlayer（大力画质播放器）· 使用说明】\r\n"
        f"版本：v{vnum}\r\n\r\n"
        "1. 本压缩包必须先完整解压到电脑上任意文件夹（不要在压缩软件里直接双击运行）。\r\n"
        "   默认发布包使用 LZMA 高压缩算法，请使用 7-Zip 或 WinRAR 解压；\r\n"
        "   若系统自带解压提示不支持，请安装 7-Zip 后右键选择「7-Zip → 提取到这里」。\r\n"
        "2. 双击「DLVPlayer启动器.exe」，会弹出一个黑色终端窗口，几秒后浏览器自动打开管理页面。\r\n"
        "3. 首次打开会先弹出《免责声明》，请阅读后点「同意并使用」；不同意将停止本地服务且无法使用。\r\n"
        "4. 然后点击左上角「新建项目」创建项目 → 选择本地游戏存档目录 → 到对应网盘页签粘贴 Cookie 登录 → 选择备份目标目录 → 点击「立即备份」。\r\n"
        "5. 关闭黑色终端窗口 = 停止服务与定时备份。\r\n"
        "6. 你的所有数据（项目、Cookie）都保存在本程序目录下的 save_proj 文件夹内，整包拷贝即可迁移备份。\r\n"
        "7. 自动更新由程序内置 Python 直接下载并解压 LZMA ZIP，不需要安装 7-Zip，也不受手动解压软件影响。\r\n\r\n"
        "关于插件与 FFmpeg：\r\n"
        "  本工具包**不含任何插件，也不含 FFmpeg**。点击界面左栏「插件安装」，\r\n"
        "  可选百度网盘或夸克网盘，勾选需要的插件后自动下载安装\r\n"
        "  （DLSS 5 神经渲染增强、站点解析、FFmpeg 转码组件等）。\r\n"
        "  不安装任何插件时，存档备份、网盘管理、通用直链下载等核心功能完全可用。\r\n\r\n"
        "若双击 exe 提示找不到启动脚本，说明压缩包未解压或不完整，请重新完整解压。\r\n"
    )


def _build_tool(ver: dict, args, compression: int, cname: str, manifest: dict) -> tuple:
    vnum = ver["version"]
    dry = args.dry_run
    if dry:
        print("干跑：工具包将包含", "、".join(TOOL_COPY_TOP + [EXE_NAME]))
        print("干跑：工具包产物（内容相同）→ " + "、".join(_tool_zip_names(vnum)))
        return None, ""

    build = Path(os.environ.get("TEMP", str(ROOT))) / f"gscd_pack_v{vnum}"
    if build.exists():
        shutil.rmtree(build)
    pkg = build / "GameSaveCloudDisk"
    pkg.mkdir(parents=True)
    stats: list = []
    for name in TOOL_COPY_TOP + [EXE_NAME]:
        src = ROOT / name
        if not src.exists():
            print(f"警告：包含项不存在，跳过：{name}")
            continue
        if src.is_dir():
            dst = pkg / name
            dst.mkdir(parents=True, exist_ok=True)
            _copy_tree(src, dst, dry, stats)
        else:
            shutil.copy2(src, pkg / name)
    try:
        (pkg / "使用说明.txt").write_text(_usage_text(vnum), encoding="utf-8-sig")
        (pkg / ".packaged").write_text("packaged\n", encoding="utf-8")
        n_base = _write_runtime_baseline(pkg)
        print(f"运行时自愈基线: passion/runtime_baseline.zip（{n_base} 文件）")
        # 插件清单随工具包分发：客户端据此判断哪些插件可升级
        manifest_path = pkg / "passion" / "app" / MANIFEST_NAME
        manifest_path.parent.mkdir(parents=True, exist_ok=True)
        manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"插件清单: passion/app/{MANIFEST_NAME}（{len(manifest['plugins'])} 个插件）")

        OUT_DIR.mkdir(exist_ok=True)
        zip_path = OUT_DIR / APP_ZIP_TPL.format(v=vnum)
        files, raw_size, elapsed = _zip_package(build, zip_path, compression, args.level, cname)
        size_mb = zip_path.stat().st_size / (1024 * 1024)
        if size_mb > MAX_ZIP_MB:
            print(f"错误：工具包 {size_mb:.1f} MiB 超过 {MAX_ZIP_MB} MiB 守卫，疑似误带入大文件，已中止。")
            for s, f in sorted(((f.stat().st_size, f) for f in files), reverse=True)[:20]:
                print(f"  {s / (1024 * 1024):8.1f} MB  {f.relative_to(pkg)}")
            return None, ""
        if not _verify_zip(
            zip_path, args.skip_verify,
            allow_prefix=("GameSaveCloudDisk/",),
            forbid_prefix=f"GameSaveCloudDisk/{PLUGIN_ROOT}/",
        ):
            return None, ""
        block = _report_block("工具包（不含插件与 FFmpeg）", zip_path, files, raw_size,
                              elapsed, cname, args.level, args.skip_verify)
        print(block)
        print(f"工具包完成 → {zip_path}")
        # v1.70.1：旧名包供老版本客户端升级；字节级复制，SHA256 与新名包完全一致。
        legacy_path = OUT_DIR / LEGACY_APP_ZIP_TPL.format(v=vnum)
        shutil.copy2(zip_path, legacy_path)
        print(f"兼容旧名包（内容字节完全一致）→ {legacy_path}")
        return zip_path, block
    finally:
        shutil.rmtree(build, ignore_errors=True)


# ---------------------------------------------------------------- 入口
def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="打包 GameSaveCloudDisk（工具包 + 独立插件包）")
    parser.add_argument("--compression", choices=sorted(_COMPRESSION), default="lzma",
                        help="压缩算法：lzma（默认，最小） / deflate（兼容 Windows 自带解压）")
    parser.add_argument("--level", type=int, default=9, choices=range(0, 10), metavar="0-9",
                        help="压缩级别，默认 9")
    parser.add_argument("--dry-run", action="store_true", help="只打印计划，不写文件")
    parser.add_argument("--skip-verify", action="store_true", help="跳过打包后的完整解压校验")
    parser.add_argument("--only", choices=("all", "tool", "plugins"), default="all",
                        help="只打某个部分：all（默认）/ tool / plugins")
    parser.add_argument("--force-repack", action="store_true", help="强制重打全部插件包（忽略指纹复用）")
    parser.add_argument("--allow-unchanged-version", action="store_true",
                        help="内容变了但保持版本号继续打包（不推荐，会破坏版本配对）")
    return parser.parse_args()


def main() -> int:
    args = _parse_args()
    sys.path.insert(0, str(ROOT / "passion"))
    from app.core import version

    ver = version.current()
    vnum = ver["version"]
    compression, cname = _COMPRESSION[args.compression]
    print(f"当前版本: v{vnum}（{ver.get('title', '')}）")
    print(f"压缩方式: {cname}-{args.level}")

    # v1.64.0：出包前强制校验随包运行时依赖完整性，避免漏打 curl_cffi 等
    # 被开发机 user site 掩盖的依赖流到干净用户机器。
    if not _verify_runtime_deps():
        return 1

    exe_src = ROOT / EXE_NAME
    if not args.dry_run and not exe_src.exists():
        print(f"错误：包根目录缺少 {EXE_NAME}。请先按 docs/05-发布打包方案.md 构建启动器 EXE。")
        return 1

    plugins = _scan_plugins()
    print("插件目录: %d 个（%s）" % (
        len(plugins), "、".join(p["id"] + " v" + p["version"] for p in plugins)))
    prev = _load_prev()

    if not args.dry_run:
        OUT_DIR.mkdir(exist_ok=True)
        PLUGIN_OUT.mkdir(parents=True, exist_ok=True)
        _clean_out_dir([OUT_DIR / name for name in _tool_zip_names(vnum)])

    entries: list = []
    if args.only in ("all", "plugins"):
        print("\n—— 插件包 ——")
        for meta in plugins:
            entries.append(_build_plugin_pkg(meta, args, compression, cname, prev, args.dry_run))
    else:
        # 只打工具包时，清单从已有插件包与当前插件目录重建
        for meta in plugins:
            zip_name = PLUGIN_ZIP_TPL.format(id=meta["id"], ver=meta["version"])
            zip_path = PLUGIN_OUT / zip_name
            fp = _fingerprint(meta["path"])
            entries.append({
                "id": meta["id"], "name": meta["name"], "version": meta["version"],
                "package": zip_name,
                "size": zip_path.stat().st_size if zip_path.is_file() else 0,
                "sha256": _sha256(zip_path) if zip_path.is_file() else "",
                "files": fp["files"], "bytes": fp["bytes"],
                "description": meta["description"][:160],
                "resource_only": meta["resource_only"], "reused": True,
                "_fp": fp["sha"],
            })

    manifest = _manifest_payload(entries, vnum)
    if args.dry_run:
        print("\n计划清单：")
        for e in entries:
            print(f"  {e['id']:<10} v{e['version']:<10} {e['package']}")
        return 0

    (PLUGIN_OUT / MANIFEST_NAME).write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n清单已写入 out_exe/plugins/{MANIFEST_NAME}")
    # 同步一份到源码目录，供开发期本地运行与工具包内的路径保持一致
    # （该文件为构建产物，已被 .gitignore 忽略，不进版本库）
    try:
        dev_manifest = ROOT / "passion" / "app" / MANIFEST_NAME
        dev_manifest.parent.mkdir(parents=True, exist_ok=True)
        dev_manifest.write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"清单副本: passion/app/{MANIFEST_NAME}（仅本机开发用，不入库）")
    except OSError as exc:
        print(f"[warn] 开发用清单副本写入失败：{exc}")
    _save_prev({e["id"]: {"version": e["version"], "sha": e["_fp"]} for e in entries})

    blocks = []
    if args.only in ("all", "tool"):
        print("\n—— 工具包 ——")
        path, block = _build_tool(ver, args, compression, cname, manifest)
        if path is None:
            return 1
        blocks.append(block)

    tool_zip = OUT_DIR / APP_ZIP_TPL.format(v=vnum)
    tool_mb = tool_zip.stat().st_size / 1024 / 1024 if tool_zip.is_file() else 0
    plugin_mb = sum(e["size"] for e in entries) / 1024 / 1024
    report = (
        f"版本: v{vnum}\n"
        f"标题: {ver.get('title', '')}\n"
        "发布策略: 工具包上传 GitHub Release；插件包走百度 / 夸克网盘分享（不进 GitHub）\n"
        f"工具包: {tool_mb:.1f} MiB（新名 + 旧名两份，内容字节完全一致）\n"
        "  - " + "\n  - ".join(_tool_zip_names(vnum)) + "\n"
        f"插件包合计: {plugin_mb:.1f} MiB（{len(entries)} 个）\n\n"
        "插件清单（包名 → 体积 / 状态）:\n"
    )
    for e in entries:
        state = "复用" if e.get("reused") else "重打"
        report += (f"  {e['id']:<10} v{e['version']:<10} {e['size'] / 1024 / 1024:7.1f} MiB"
                   f"  [{state}]  {e['package']}\n")
    report += "\n" + "\n".join(blocks)
    (OUT_DIR / "pack_report.txt").write_text(report, encoding="utf-8")
    print("已写入 out_exe/pack_report.txt")
    print(f"\n本次工具包 {tool_mb:.1f} MiB，插件包合计 {plugin_mb:.1f} MiB")
    return 0


if __name__ == "__main__":
    sys.exit(main())
