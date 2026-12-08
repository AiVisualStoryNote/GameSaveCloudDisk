"""一键发布打包：把工程构建为可直接分发的 ZIP（内含 启动游戏存档云备份.exe）。

用法：
    python pack_release.py            # 打包当前版本
    python pack_release.py --dry-run  # 只打印复制/排除清单，不写文件

输出：
    out_exe/GameSaveCloudDisk_v<版本号>.zip
    out_exe/pack_report.txt（文件数 / 体积 / SHA256）
"""
import hashlib
import os
import shutil
import sys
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

# v1.47.0：插件内嵌真 NGX 引擎（plugins/dlss5/engine，707MB，NV 官方 DLL 已压缩，
# 单个最大 207MB）必须随包分发，ZIP 会显著变大。守卫上调到 1200MB，仍能拦住
# 误带入整个 Conda / 缓存目录之类的异常，但不会误杀已验收的引擎。
MAX_ZIP_MB = 1200  # 体积守卫：超过则判定误带入大文件（yt-dlp +40MB、ffmpeg.exe +45MB）


def _excluded(name: str) -> bool:
    import fnmatch

    return any(fnmatch.fnmatch(name, pat) for pat in EXCLUDE_PATTERNS)


def _copy_tree(src: Path, dst: Path, dry: bool, stats: list) -> None:
    for item in src.iterdir():
        if _excluded(item.name):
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
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for f in sorted(src.rglob("*")):
            if not f.is_file():
                continue
            if "__pycache__" in f.parts or f.suffix == ".pyc":
                continue
            zf.write(f, f.relative_to(src).as_posix())
            n += 1
    return n


def main() -> int:
    dry = "--dry-run" in sys.argv
    sys.path.insert(0, str(ROOT / "passion"))
    from app.core import version

    ver = version.current()
    vnum = ver["version"]
    print(f"当前版本: v{vnum}（{ver.get('title', '')}）")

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
                shutil.copy2(src, (pkg / name))
            stats.append(name)

    if dry:
        print(f"干跑：共 {len([s for s in stats if s])} 条复制项")
        for line in stats[:60]:
            print(" ", line)
        return 0

    # 使用说明
    usage = pkg / "使用说明.txt"
    usage.write_text(
        "【游戏存档云备份管理器 · 使用说明】\r\n"
        f"版本：v{vnum}\r\n\r\n"
        "1. 本压缩包必须先完整解压到电脑上任意文件夹（不要在压缩软件里直接双击运行）。\r\n"
        "2. 双击「启动游戏存档云备份.exe」，会弹出一个黑色终端窗口，几秒后浏览器自动打开管理页面。\r\n"
        "3. 首次打开会先弹出《免责声明》，请阅读后点「同意并使用」；不同意将停止本地服务且无法使用。\r\n"
        "4. 然后点击左上角「新建项目」创建项目 → 选择本地游戏存档目录 → 到对应网盘页签粘贴 Cookie 登录 → 选择备份目标目录 → 点击「立即备份」。\r\n"
        "5. 关闭黑色终端窗口 = 停止服务与定时备份。\r\n"
        "6. 你的所有数据（项目、Cookie）都保存在本程序目录下的 save_proj 文件夹内，整包拷贝即可迁移备份。\r\n"
        "7. 若之前启动时报「charset_normalizer.md has no attribute 'CharInfo'」之类错误，\r\n"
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
    if zip_path.exists():
        zip_path.unlink()
    print("正在压缩（约 112MB 运行时，需稍候）…")
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for f in sorted(pkg.rglob("*")):
            if f.is_file():
                zf.write(f, f.relative_to(build))

    size_mb = zip_path.stat().st_size / (1024 * 1024)
    if size_mb > MAX_ZIP_MB:
        print(f"错误：zip 体积 {size_mb:.1f} MB 超过 {MAX_ZIP_MB} MB 守卫，疑似误带入大文件，已中止。")
        top = sorted(((f.stat().st_size, f) for f in pkg.rglob("*") if f.is_file()), reverse=True)[:20]
        for s, f in top:
            print(f"  {s / (1024 * 1024):8.1f} MB  {f.relative_to(pkg)}")
        return 1

    files = sum(1 for f in pkg.rglob("*") if f.is_file())
    report = (
        f"版本: v{vnum}\n"
        f"产物: {zip_path}\n"
        f"体积: {size_mb:.1f} MB\n"
        f"文件数: {files}\n"
        f"SHA256: {_sha256(zip_path)}\n"
    )
    (OUT_DIR / "pack_report.txt").write_text(report, encoding="utf-8")
    print(report)
    shutil.rmtree(build)
    print(f"打包完成 → {zip_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
