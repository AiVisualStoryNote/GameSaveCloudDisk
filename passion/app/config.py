"""全局配置与目录约定。"""
import shutil
from pathlib import Path

# 目录层级：app/config.py -> parents[1]=passion -> parents[2]=工程根目录
ROOT_DIR = Path(__file__).resolve().parents[2]
PASSION_DIR = ROOT_DIR / "passion"
# 用户数据统一根目录：项目记录 / Cookie 凭据 / 密钥 / 日志全部收纳于此，
# 随 save_proj/ 整体被 .gitignore 忽略，发布/Git 上传不会带出用户数据
SAVE_PROJ_DIR = ROOT_DIR / "save_proj"
DATA_DIR = SAVE_PROJ_DIR / "data"
LOGS_DIR = DATA_DIR / "logs"
WEB_DIR = PASSION_DIR / "web"

SECRET_KEY_PATH = DATA_DIR / "secret.key"
CREDENTIALS_PATH = DATA_DIR / "credentials.bin"

# 工程版本管理目录：每个版本一个 JSON（文件名=版本号），随 Git 提交记录每次更新内容
VERSIONS_DIR = ROOT_DIR / ".versions"

HOST = "127.0.0.1"
PORT = 8765

# 应用唯一标识：服务识别必须精确到"是不是本应用"，绝不能只测端口连通
# （端口 8765 可能被其他程序占用，模糊判断会把别的服务当成自己而拒绝启动）。
# APP_ID 固定标识应用本身；INSTANCE_ID 由安装路径哈希生成——同一份安装恒定不变，
# 写入页面标题后用于精确匹配"本实例"的浏览器页签（不同副本/旧实例可区分）。
APP_ID = "GameSaveCloudDisk"

def instance_id() -> str:
    import hashlib

    return hashlib.sha1(str(ROOT_DIR).encode("utf-8")).hexdigest()[:8]

# 打包标记：pack_release.py 打包时在产物根写入 .packaged 文件。
# 打包（发布）模式 → 服务运行日志静默（仅保留 error 级别）；开发模式 → 正常输出 info 日志。
PACKAGED = (ROOT_DIR / ".packaged").exists()

CLOUD_IDS = ("baidu", "quark", "xunlei")
CLOUD_NAMES = {"baidu": "百度网盘", "quark": "夸克网盘", "xunlei": "迅雷云盘"}


def ensure_dirs() -> None:
    """启动初始化：save_proj 与 data 目录不存在则创建；并迁移旧版数据。"""
    for d in (SAVE_PROJ_DIR, DATA_DIR, LOGS_DIR):
        d.mkdir(parents=True, exist_ok=True)
    _migrate_legacy_data()
    _prepare_versions_dir()


def _prepare_versions_dir() -> None:
    """确保 .versions 版本管理目录存在并设置本地隐藏属性（不影响 Git 跟踪）。"""
    VERSIONS_DIR.mkdir(parents=True, exist_ok=True)
    try:
        import subprocess

        subprocess.run(
            ["attrib", "+h", str(VERSIONS_DIR)],
            capture_output=True, timeout=5, check=False,
        )
    except Exception:
        pass


def _migrate_legacy_data() -> None:
    """旧布局 passion/data（密钥/Cookie/日志）整体迁入 save_proj/data（幂等）。"""
    legacy = PASSION_DIR / "data"
    if not legacy.exists():
        return
    moved = False
    for item in list(legacy.iterdir()):
        target = DATA_DIR / item.name
        if target.exists():
            continue  # 新位置已有同名内容：跳过，绝不覆盖
        shutil.move(str(item), str(target))
        moved = True
    if moved:
        try:
            legacy.rmdir()  # 全部迁走后移除旧目录
        except OSError:
            pass  # 非空（有同名冲突）则保留，由用户手动处理
