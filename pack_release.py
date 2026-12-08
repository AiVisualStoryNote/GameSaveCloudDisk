"""一键发布打包：把工程构建为可直接分发的 ZIP（内含 启动游戏存档云备份.exe）。

v1.50.0 起**一次打包产出两个 ZIP**：

    1. 工具包   out_exe/GameSaveCloudDisk_v<版本号>.zip
       排除 plugins/ 的纯工具本体（Python 运行时 + 业务代码 + FFmpeg + 文档），
       体积约 70–90 MiB，可直接整包上传 GitHub Release（不再需要 001/002 分卷）。
    2. 插件包   out_exe/GameSaveCloudDisk_Plugins_v<版本号>.zip
       只含 plugins/（DLSS 5 引擎、爱奇艺 / 看片狂人站点解析），体积约 400 MiB。
       该包**不上传 GitHub**，由发布者上传到百度 / 夸克网盘的官方分享目录，
       用户通过界面「插件安装」从网盘转存下载安装。

    两个包的版本号严格同一版本（取自 .versions 最新记录），文件名可用于配对校验；
    插件包内另写 ``GameSaveCloudDisk/plugins_version.txt``，解压后还能二次核对。

用法：
    python pack_release.py                       # 默认 LZMA-9，体积最小
    python pack_release.py --compression deflate # 兼容 Windows 自带解压的 Deflate ZIP
    python pack_release.py --dry-run             # 只打印复制/排除清单，不写文件
    python pack_release.py --skip-verify         # 跳过完整解压校验（不推荐）
    python pack_release.py --only tool|plugins   # 只打其中一个包（调试用）

输出：
    out_exe/GameSaveCloudDisk_v<版本号>.zip
    out_exe/GameSaveCloudDisk_Plugins_v<版本号>.zip
    out_exe/pack_report.txt（两个包的压缩方式 / 体积 / 文件数 / SHA256 / 最大条目）

注意：每次打包前会**清空 out_exe 目录中的上一轮产物**（历史 ZIP、分卷、报告、
调试目录），确保该目录里只有本次打包的结果，便于直接分发或发布。

自动更新兼容性：
    产物仍为标准 ZIP，自动更新使用便携 Python 的 zipfile 解压；Python 3.13
    自带 lzma / _lzma.pyd，已验证 ZIP_LZMA（method 14）可正常读取、校验与解压。
    Windows 文件资源管理器通常只支持 Deflate ZIP，手动更新请使用 7-Zip 或 WinRAR。
"""
import argparse
import hashlib
import os
import shutil
import sys
import time
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
OUT_DIR = ROOT / "out_exe"
EXE_NAME = "启动游戏存档云备份.exe"

# 工具包顶层包含项：**不含 plugins**（插件由独立的插件包分发）
TOOL_COPY_TOP = [
    "一键启动.bat",
    "python",
    "passion",
    "help",
    "ffmpeg",
    ".versions",
    "AGENTS.md",
    "docs",
]

# 插件包顶层包含项：只有 plugins（包内路径保持 GameSaveCloudDisk/plugins/… 与工具包同构，
# 安装时可直接覆盖到程序目录，不需要任何路径换算）
PLUGIN_COPY_TOP = ["plugins"]

TOOL_ZIP_TPL = "GameSaveCloudDisk_v{v}.zip"
PLUGIN_ZIP_TPL = "GameSaveCloudDisk_Plugins_v{v}.zip"
# 插件包内的版本标记文件（与 plugins/ 同级），解压后可二次核对版本是否配对
PLUGIN_VERSION_FILE = "plugins_version.txt"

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
# - Lib/test：Python 标准库测试套件，应用与依赖运行均不导入
# - Lib/idlelib：Python 自带 IDLE，应用不使用
# - Scripts：pip/已卸载 AI 库遗留的 CLI 包装器；应用通过 python -m 调用模块
# - site-packages/pip：发布启动链路已锁定依赖且明确不执行 pip install
EXCLUDE_RELATIVE_PREFIXES = [
    "python/Lib/test",
    "python/Lib/idlelib",
    "python/Scripts",
    "python/Lib/site-packages/pip",
]

# v1.50.0：工具包已排除 plugins，LZMA-9 后预期 70–90 MiB；上限用于拦截误带入
# 整个 Conda / 缓存目录之类的异常，同时保留后续增长空间。
MAX_ZIP_MB = 400
# 插件包只有 DLSS 5 引擎（约 400 MiB）+ 两个站点插件；上限留足增长余量。
MAX_PLUGIN_ZIP_MB = 620

_COMPRESSION = {
    "deflate": (zipfile.ZIP_DEFLATED, "Deflate"),
    "lzma": (zipfile.ZIP_LZMA, "LZMA"),
}


def _excluded(name: str) -> bool:
    import fnmatch

    return any(fnmatch.fnmatch(name, pat) for pat in EXCLUDE_PATTERNS)


def _excluded_path(path: Path) -> bool:
    """按工程相对路径排除发布运行时不需要的开发组件。"""
    rel = path.relative_to(ROOT).as_posix()
    if any(rel == prefix or rel.startswith(prefix + "/") for prefix in EXCLUDE_RELATIVE_PREFIXES):
        return True
    # pip 的 dist-info 也属于 pip 本体，需要一并排除。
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


def _clean_out_dir(keep: list) -> None:
    """清空 out_exe 中上一轮的产物，只保留本轮即将写入的两个 ZIP（v1.49.1 起）。

    旧版把历史 ZIP、分卷、pack_report、调试目录全留在 out_exe，时间一长根本
    分不清哪些是当前版本的发布包。现在每次打包前清空，目录里只会出现本次
    打包的文件（工具包、插件包、pack_report.txt）。
    """
    if not OUT_DIR.exists():
        return
    keep_resolved = {p.resolve() for p in keep}
    removed = []
    for p in OUT_DIR.iterdir():
        try:
            if p.resolve() in keep_resolved:
                continue
            if p.is_dir():
                shutil.rmtree(p, ignore_errors=True)
            else:
                p.unlink()
            removed.append(p.name)
        except OSError as e:
            print(f"警告：无法删除旧产物 {p.name}（{e}）")
    if removed:
        preview = "、".join(removed[:8]) + ("…" if len(removed) > 8 else "")
        print(f"已清理 out_exe 旧产物 {len(removed)} 项：{preview}")


def _write_runtime_baseline(pkg: Path) -> int:
    """把当前「干净」的便携运行时打包成自愈基线，随发布包分发（v1.32.1）。

    用户环境一旦被 pip 升级 / 覆盖解压造成同包多版本混装，
    passion/runtime_guard.py 会用这份快照把 python/Lib/site-packages 整目录恢复，
    全程离线、不依赖 pip。只排除 __pycache__ / *.pyc（运行时会自动重建）。
    """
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


def _prepare_build(tag: str, dry: bool) -> tuple:
    """建立临时构建目录，返回 (build 根, 包内 GameSaveCloudDisk 目录)。"""
    if dry:
        return ROOT / "out_exe" / "_dry", ROOT / "out_exe" / "_dry" / "GameSaveCloudDisk"
    build = Path(os.environ.get("TEMP", str(ROOT))) / f"gscd_pack_v{tag}"
    if build.exists():
        shutil.rmtree(build)
    pkg = build / "GameSaveCloudDisk"
    pkg.mkdir(parents=True)
    return build, pkg


def _copy_top_items(pkg: Path, names: list, dry: bool, stats: list) -> None:
    """按顶层清单把工程内容复制进构建目录（缺失项告警跳过）。"""
    for name in names:
        src = ROOT / name
        if not src.exists():
            print(f"警告：包含项不存在，跳过：{name}")
            continue
        if src.is_dir():
            dst = pkg / name
            if not dry:
                dst.mkdir(parents=True, exist_ok=True)
            _copy_tree(src, dst, dry, stats)
        else:
            if dry:
                stats.append(f"[文件] {name}")
            else:
                shutil.copy2(src, pkg / name)
            stats.append(name)


def _zip_package(build: Path, zip_path: Path, compression: int, level: int, name: str) -> tuple:
    """把构建目录压成 ZIP（条目路径以 GameSaveCloudDisk/ 开头），返回统计信息。"""
    if zip_path.exists():
        zip_path.unlink()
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
    """ZIP 完整性 + 结构校验。

    allow_prefix：允许出现的条目前缀白名单（工具包 / 插件包结构完全不同）；
    forbid_prefix：绝不允许出现的条目前缀（工具包内不得含 plugins/）。
    """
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
    """单包报告段落（体积 / 比例 / SC / 耗时 / 最大条目）。"""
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
        f"节省: {(raw_size - size) / (1024 * 1024):.1f} MiB\n"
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


def _usage_text(vnum: str) -> str:
    """工具包内的使用说明（含插件包说明）。"""
    return (
        "【游戏存档云备份管理器 · 使用说明】\r\n"
        f"版本：v{vnum}\r\n\r\n"
        "1. 本压缩包必须先完整解压到电脑上任意文件夹（不要在压缩软件里直接双击运行）。\r\n"
        "   默认发布包使用 LZMA 高压缩算法，请使用 7-Zip 或 WinRAR 解压；\r\n"
        "   若系统自带解压提示不支持，请安装 7-Zip 后右键选择「7-Zip → 提取到这里」。\r\n"
        "2. 双击「启动游戏存档云备份.exe」，会弹出一个黑色终端窗口，几秒后浏览器自动打开管理页面。\r\n"
        "3. 首次打开会先弹出《免责声明》，请阅读后点「同意并使用」；不同意将停止本地服务且无法使用。\r\n"
        "4. 然后点击左上角「新建项目」创建项目 → 选择本地游戏存档目录 → 到对应网盘页签粘贴 Cookie 登录 → 选择备份目标目录 → 点击「立即备份」。\r\n"
        "5. 关闭黑色终端窗口 = 停止服务与定时备份。\r\n"
        "6. 你的所有数据（项目、Cookie）都保存在本程序目录下的 save_proj 文件夹内，整包拷贝即可迁移备份。\r\n"
        "7. 自动更新由程序内置 Python 直接下载并解压 LZMA ZIP，不需要安装 7-Zip，也不受手动解压软件影响。\r\n"
        "8. 若之前启动时报「charset_normalizer.md has no attribute 'CharInfo'」之类错误，\r\n"
        "   本版本会在双击启动时自动修复运行环境；请不要把新版直接覆盖解压到旧目录。\r\n\r\n"
        "关于插件：\r\n"
        f"  本工具包**不含插件**（plugins 目录）。插件包 GameSaveCloudDisk_Plugins_v{vnum}.zip\r\n"
        "  单独分发，请打开界面左栏「插件安装」，选择百度网盘或夸克网盘自动下载安装；\r\n"
        "  不安装插件时，存档备份、下载器、网盘管理等核心功能完全可用。\r\n\r\n"
        "若双击 exe 提示找不到启动脚本，说明压缩包未解压或不完整，请重新完整解压。\r\n"
    )


def _build_tool(ver: dict, args, compression: int, name: str) -> tuple:
    """构建工具包（不含 plugins），返回 (zip 路径, 报告段落) 或 (None, "")。"""
    vnum = ver["version"]
    dry = args.dry_run
    build, pkg = _prepare_build(vnum, dry)
    stats: list = []
    _copy_top_items(pkg, TOOL_COPY_TOP + [EXE_NAME], dry, stats)

    if dry:
        print(f"干跑：工具包共 {len([s for s in stats if s])} 条复制项")
        for line in stats[:40]:
            print(" ", line)
        return None, ""

    try:
        (pkg / "使用说明.txt").write_text(_usage_text(vnum), encoding="utf-8-sig")
        # 发布模式标记：服务运行日志静默（仅保留 error），开发目录运行时不带此文件 → 正常输出日志
        (pkg / ".packaged").write_text("packaged\n", encoding="utf-8")
        # v1.32.1：随包携带干净运行时快照，供启动自愈恢复被混装的 site-packages
        n_base = _write_runtime_baseline(pkg)
        print(f"运行时自愈基线: passion/runtime_baseline.zip（{n_base} 文件）")

        OUT_DIR.mkdir(exist_ok=True)
        zip_path = OUT_DIR / TOOL_ZIP_TPL.format(v=vnum)
        files, raw_size, elapsed = _zip_package(build, zip_path, compression, args.level, name)
        size_mb = zip_path.stat().st_size / (1024 * 1024)
        if size_mb > MAX_ZIP_MB:
            print(f"错误：工具包 {size_mb:.1f} MiB 超过 {MAX_ZIP_MB} MiB 守卫，疑似误带入大文件，已中止。")
            for s, f in sorted(((f.stat().st_size, f) for f in files), reverse=True)[:20]:
                print(f"  {s / (1024 * 1024):8.1f} MB  {f.relative_to(pkg)}")
            return None, ""
        if not _verify_zip(
            zip_path, args.skip_verify,
            allow_prefix=("GameSaveCloudDisk/",),
            forbid_prefix="GameSaveCloudDisk/plugins/",
        ):
            return None, ""
        block = _report_block("工具包（不含插件）", zip_path, files, raw_size,
                              elapsed, name, args.level, args.skip_verify)
        print(block)
        print(f"工具包完成 → {zip_path}")
        return zip_path, block
    finally:
        shutil.rmtree(build, ignore_errors=True)


def _build_plugins(ver: dict, args, compression: int, name: str) -> tuple:
    """构建插件包（只有 plugins），返回 (zip 路径, 报告段落) 或 (None, "")。"""
    vnum = ver["version"]
    dry = args.dry_run
    src = ROOT / "plugins"
    if not src.is_dir():
        print("警告：工程内没有 plugins 目录，跳过插件包")
        return None, ""
    build, pkg = _prepare_build(f"{vnum}_plugins", dry)
    stats: list = []
    _copy_top_items(pkg, PLUGIN_COPY_TOP, dry, stats)
    if dry:
        print(f"干跑：插件包共 {len([s for s in stats if s])} 条复制项")
        return None, ""

    try:
        # 版本标记：与工具包同版本；安装端解压后据此核对配对关系
        (pkg / PLUGIN_VERSION_FILE).write_text(vnum + "\n", encoding="utf-8")
        OUT_DIR.mkdir(exist_ok=True)
        zip_path = OUT_DIR / PLUGIN_ZIP_TPL.format(v=vnum)
        files, raw_size, elapsed = _zip_package(build, zip_path, compression, args.level, name)
        size_mb = zip_path.stat().st_size / (1024 * 1024)
        if size_mb > MAX_PLUGIN_ZIP_MB:
            print(f"错误：插件包 {size_mb:.1f} MiB 超过 {MAX_PLUGIN_ZIP_MB} MiB 守卫，已中止。")
            return None, ""
        if not _verify_zip(
            zip_path, args.skip_verify,
            allow_prefix=("GameSaveCloudDisk/plugins/", f"GameSaveCloudDisk/{PLUGIN_VERSION_FILE}"),
        ):
            return None, ""
        with zipfile.ZipFile(zip_path) as zf:
            n_files = sum(1 for i in zf.infolist() if not i.is_dir())
        if n_files < 10:
            print(f"错误：插件包条目过少（{n_files}），疑似打包异常，已中止。")
            return None, ""
        block = _report_block("插件包（仅 plugins，不上传 GitHub）", zip_path, files, raw_size,
                              elapsed, name, args.level, args.skip_verify)
        print(block)
        print(f"插件包完成 → {zip_path}")
        return zip_path, block
    finally:
        shutil.rmtree(build, ignore_errors=True)


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="打包 GameSaveCloudDisk 发布 ZIP（工具包 + 插件包）")
    parser.add_argument(
        "--compression",
        choices=sorted(_COMPRESSION),
        default="lzma",
        help="压缩算法：lzma 体积最小（默认）；deflate 兼容 Windows 自带解压",
    )
    parser.add_argument(
        "--level",
        type=int,
        default=9,
        choices=range(0, 10),
        metavar="0-9",
        help="压缩级别，默认 9；Deflate 0 表示不压缩",
    )
    parser.add_argument("--dry-run", action="store_true", help="只打印复制/排除清单，不写文件")
    parser.add_argument("--skip-verify", action="store_true", help="跳过打包后的完整解压校验")
    parser.add_argument(
        "--only",
        choices=("all", "tool", "plugins"),
        default="all",
        help="只打某个包：all（默认）/ tool / plugins",
    )
    return parser.parse_args()


def main() -> int:
    args = _parse_args()
    sys.path.insert(0, str(ROOT / "passion"))
    from app.core import version

    ver = version.current()
    vnum = ver["version"]
    compression, compression_name = _COMPRESSION[args.compression]
    print(f"当前版本: v{vnum}（{ver.get('title', '')}）")
    print(f"压缩方式: {compression_name}-{args.level}")

    exe_src = ROOT / EXE_NAME
    if not args.dry_run and not exe_src.exists():
        print(f"错误：包根目录缺少 {EXE_NAME}。请先按 docs/05-发布打包方案.md 构建启动器 EXE。")
        return 1

    # 先清空上一轮产物（保留即将写入的两个 ZIP 名称）
    if not args.dry_run:
        OUT_DIR.mkdir(exist_ok=True)
        _clean_out_dir([
            OUT_DIR / TOOL_ZIP_TPL.format(v=vnum),
            OUT_DIR / PLUGIN_ZIP_TPL.format(v=vnum),
        ])

    blocks: list = []
    if args.only in ("all", "tool"):
        path, block = _build_tool(ver, args, compression, compression_name)
        if path is None and not args.dry_run:
            return 1
        if block:
            blocks.append(block)
    if args.only in ("all", "plugins"):
        path, block = _build_plugins(ver, args, compression, compression_name)
        if path is None and not args.dry_run:
            return 1
        if block:
            blocks.append(block)

    if args.dry_run:
        return 0

    report = (
        f"版本: v{vnum}\n"
        f"标题: {ver.get('title', '')}\n"
        f"发布策略: 工具包上传 GitHub Release；插件包上传百度 / 夸克网盘分享\n"
        f"两包版本号配对: 必须同为 v{vnum}\n\n"
    ) + "\n".join(blocks)
    (OUT_DIR / "pack_report.txt").write_text(report, encoding="utf-8")
    print("已写入 out_exe/pack_report.txt")
    return 0


if __name__ == "__main__":
    sys.exit(main())
