"""一键发布打包：把工程构建为可直接分发的 ZIP（内含 启动游戏存档云备份.exe）。

用法：
    python pack_release.py                       # 默认 LZMA-9，体积最小
    python pack_release.py --compression deflate # 兼容 Windows 自带解压的 Deflate ZIP
    python pack_release.py --dry-run             # 只打印复制/排除清单，不写文件
    python pack_release.py --skip-verify         # 跳过完整解压校验（不推荐）

输出：
    out_exe/GameSaveCloudDisk_v<版本号>.zip
    out_exe/pack_report.txt（压缩方式 / 体积 / 文件数 / SHA256 / 最大条目）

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

# 发布包顶层包含项（与 .gitignore 无关，发布专用清单）
COPY_TOP = [
    "一键启动.bat",
    "python",
    "passion",
    "plugins",       # v1.36.0：站点插件（爱奇艺 / 看片狂人），随发布包分发
    "help",
    "ffmpeg",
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

# v1.48.0：LZMA-9 后预期约 475 MiB。上限用于拦截误带入整个 Conda / 缓存目录
# 之类的异常，同时保留 DLSS 5 引擎与 FFmpeg 后续增长空间。
MAX_ZIP_MB = 700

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


def _clean_out_dir(keep: Path) -> None:
    """清空 out_exe 中上一轮的产物，只保留本轮即将写入的 ZIP（v1.49.1）。

    旧版把历史 ZIP、分卷、pack_report、调试目录全留在 out_exe，时间一长根本
    分不清哪些是当前版本的发布包。现在每次打包前清空，目录里只会出现本次
    打包的文件（ZIP、pack_report.txt，以及 release_publish 生成的分卷）。
    """
    if not OUT_DIR.exists():
        return
    keep_resolved = keep.resolve()
    removed = []
    for p in OUT_DIR.iterdir():
        try:
            if p.resolve() == keep_resolved:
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


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="打包 GameSaveCloudDisk 发布 ZIP")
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
    return parser.parse_args()


def main() -> int:
    args = _parse_args()
    dry = args.dry_run
    sys.path.insert(0, str(ROOT / "passion"))
    from app.core import version

    ver = version.current()
    vnum = ver["version"]
    compression, compression_name = _COMPRESSION[args.compression]
    level = args.level
    print(f"当前版本: v{vnum}（{ver.get('title', '')}）")
    print(f"压缩方式: {compression_name}-{level}")

    exe_src = ROOT / EXE_NAME
    if not exe_src.exists():
        print(f"错误：包根目录缺少 {EXE_NAME}。请先按 docs/05-发布打包方案.md 构建启动器 EXE。")
        return 1

    build = Path(os.environ.get("TEMP", str(ROOT))) / f"gscd_pack_v{vnum}"
    if not dry:
        if build.exists():
            shutil.rmtree(build)
        pkg = build / "GameSaveCloudDisk"
        pkg.mkdir(parents=True)

    stats: list = []
    # 顶层包含项
    for name in COPY_TOP + [EXE_NAME]:
        src = ROOT / name
        if not src.exists():
            print(f"警告：包含项不存在，跳过：{name}")
            continue
        if src.is_dir():
            dst = (pkg if not dry else build / "GameSaveCloudDisk") / name
            if not dry:
                dst.mkdir(parents=True, exist_ok=True)
            _copy_tree(src, dst, dry, stats)
        else:
            if dry:
                stats.append(f"[文件] {name}")
            else:
                shutil.copy2(src, pkg / name)
            stats.append(name)

    if dry:
        print(f"干跑：共 {len([s for s in stats if s])} 条复制项")
        for line in stats[:60]:
            print(" ", line)
        return 0

    try:
        # 使用说明
        usage = pkg / "使用说明.txt"
        usage.write_text(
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
            "若双击 exe 提示找不到启动脚本，说明压缩包未解压或不完整，请重新完整解压。\r\n",
            encoding="utf-8-sig",
        )

        # 发布模式标记：服务运行日志静默（仅保留 error），开发目录运行时不带此文件 → 正常输出日志
        (pkg / ".packaged").write_text("packaged\n", encoding="utf-8")

        # v1.32.1：随包携带干净运行时快照，供启动自愈恢复被混装的 site-packages
        n_base = _write_runtime_baseline(pkg)
        print(f"运行时自愈基线: passion/runtime_baseline.zip（{n_base} 文件）")

        # 压缩
        OUT_DIR.mkdir(exist_ok=True)
        zip_path = OUT_DIR / f"GameSaveCloudDisk_v{vnum}.zip"
        _clean_out_dir(zip_path)  # v1.49.1：只保留本轮产物，旧包/旧分卷/旧报告全部清除
        if zip_path.exists():
            zip_path.unlink()
        files = [f for f in sorted(pkg.rglob("*")) if f.is_file()]
        raw_size = sum(f.stat().st_size for f in files)
        print(f"正在压缩 {len(files)} 个文件（原始 {raw_size / (1024 * 1024):.1f} MiB，{compression_name}-{level}）…")
        started = time.monotonic()
        with zipfile.ZipFile(
            zip_path, "w", compression=compression, compresslevel=level,
            allowZip64=True,
        ) as zf:
            for index, f in enumerate(files, 1):
                zf.write(f, f.relative_to(build))
                if index % 500 == 0 or index == len(files):
                    print(f"  已处理 {index}/{len(files)} 个文件")

        size = zip_path.stat().st_size
        size_mb = size / (1024 * 1024)
        if size_mb > MAX_ZIP_MB:
            print(f"错误：zip 体积 {size_mb:.1f} MB 超过 {MAX_ZIP_MB} MB 守卫，疑似误带入大文件，已中止。")
            top = sorted(((f.stat().st_size, f) for f in files), reverse=True)[:20]
            for s, f in top:
                print(f"  {s / (1024 * 1024):8.1f} MB  {f.relative_to(pkg)}")
            return 1

        if not args.skip_verify:
            print("正在完整解压校验（CRC / 可读性）…")
            with zipfile.ZipFile(zip_path) as zf:
                bad = zf.testzip()
                if bad is not None:
                    print(f"错误：ZIP 校验失败：{bad}")
                    return 1
            print("ZIP 完整校验通过")

        elapsed = time.monotonic() - started
        with zipfile.ZipFile(zip_path) as zf:
            largest = sorted(
                ((i.compress_size, i.file_size, i.filename) for i in zf.infolist() if not i.is_dir()),
                reverse=True,
            )[:10]
        ratio = size / raw_size if raw_size else 0
        report = (
            f"版本: v{vnum}\n"
            f"产物: {zip_path}\n"
            f"压缩方式: {compression_name}-{level}\n"
            f"原始体积: {raw_size / (1024 * 1024):.1f} MiB\n"
            f"压缩体积: {size_mb:.1f} MiB\n"
            f"压缩率: {ratio * 100:.1f}%\n"
            f"节省: {(raw_size - size) / (1024 * 1024):.1f} MiB\n"
            f"文件数: {len(files)}\n"
            f"耗时: {elapsed:.1f} 秒\n"
            f"完整校验: {'跳过' if args.skip_verify else '通过'}\n"
            f"SHA256: {_sha256(zip_path)}\n"
            "\n最大条目（压缩后 MiB / 原始 MiB / 路径）:\n"
        )
        report += "".join(
            f"  {c / (1024 * 1024):8.2f} / {r / (1024 * 1024):8.2f}  {n}\n"
            for c, r, n in largest
        )
        (OUT_DIR / "pack_report.txt").write_text(report, encoding="utf-8")
        print(report)
        print(f"打包完成 → {zip_path}")
        return 0
    finally:
        if build.exists():
            shutil.rmtree(build, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
