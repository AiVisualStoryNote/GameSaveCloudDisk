"""全局配置与目录约定。"""
import json
import os
import shutil
from pathlib import Path

# 目录层级：app/config.py -> parents[1]=passion -> parents[2]=工程根目录
ROOT_DIR = Path(__file__).resolve().parents[2]
PASSION_DIR = ROOT_DIR / "passion"
# 用户数据统一根目录：项目记录 / Cookie 凭据 / 密钥 / 日志全部收纳于此，
# 随 save_proj/ 整体被 .gitignore 忽略，发布/Git 上传不会带出用户数据。
# macOS .app 分发时数据必须放在 bundle 之外，可通过 GSCD_SAVE_PROJ_DIR 覆盖；
# 未设置时与 Windows 完全一致（工程根 save_proj/）。
_env_save_dir = os.environ.get("GSCD_SAVE_PROJ_DIR", "").strip()
SAVE_PROJ_DIR = Path(_env_save_dir).expanduser() if _env_save_dir else ROOT_DIR / "save_proj"
DATA_DIR = SAVE_PROJ_DIR / "data"
LOGS_DIR = DATA_DIR / "logs"
WEB_DIR = PASSION_DIR / "web"

SECRET_KEY_PATH = DATA_DIR / "secret.key"
CREDENTIALS_PATH = DATA_DIR / "credentials.bin"

# 工程版本管理目录：每个版本一个 JSON（文件名=版本号），随 Git 提交记录每次更新内容
VERSIONS_DIR = ROOT_DIR / ".versions"

# HOST 是本机浏览器 / 启动器使用的回环地址；BIND_HOST 才是 uvicorn 的监听地址。
# 默认监听 0.0.0.0，允许同一局域网内的手机 / 平板访问；
# 如需恢复仅本机可用，启动前设置环境变量 GSCD_BIND_HOST=127.0.0.1。
HOST = "127.0.0.1"
BIND_HOST = os.environ.get("GSCD_BIND_HOST", "0.0.0.0").strip() or "0.0.0.0"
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

# ---- 代理配置（v1.29.0 自动更新，v1.53.0 扩展 Chrome 下载代理）----
# 配置文件：passion/app/update_config.json（随 Git 提交、随发布包分发）
# 两类代理共用同一 base_url=https://www.winvpet.top：
#   1) 自动更新：版本查询与包下载经中转访问 GitHub Release；
#   2) Chrome 内置浏览器：版本查询与 ZIP 下载经中转访问 Chrome for Testing CDN。
# 更换域名 / 接口路径只需改这份 JSON，无需改动 core/update.py 与 core/embedded_browser.py。
UPDATE_CONFIG_PATH = PASSION_DIR / "app" / "update_config.json"
_UPDATE_DEFAULTS = {
    "enabled": True,
    "base_url": "https://www.winvpet.top",
    "latest_path": "/api/gscd-release/latest",
    "download_path": "/api/gscd-release/download",
    "timeout_seconds": 20,
    "fallback_to_github": True,
    # v1.53.0：Chrome for Testing 内置浏览器下载代理（与更新代理共用 base_url）
    "chrome_proxy_enabled": True,
    "chrome_latest_path": "/api/gscd-chrome/latest",
    "chrome_download_path": "/api/gscd-chrome/download",
    "chrome_timeout_seconds": 30,
    "chrome_fallback_direct": True,
}


def _load_update_config() -> dict:
    """读取更新代理配置；读取失败时回退内置默认值，保证服务始终可启动。

    环境变量优先级最高，便于本地开发 / 临时排障：
      GSCD_UPDATE_BASE_URL        覆盖 base_url（如指向本地 simple_saas）
      GSCD_UPDATE_DISABLE_PROXY=1 临时关闭代理，回退 GitHub 直连
    """
    data = dict(_UPDATE_DEFAULTS)
    try:
        raw = json.loads(UPDATE_CONFIG_PATH.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            for key in _UPDATE_DEFAULTS:
                if key in raw and raw[key] is not None:
                    data[key] = raw[key]
    except (OSError, ValueError):
        pass
    env_base = os.environ.get("GSCD_UPDATE_BASE_URL", "").strip()
    if env_base:
        data["base_url"] = env_base.rstrip("/")
    if os.environ.get("GSCD_UPDATE_DISABLE_PROXY") == "1":
        data["enabled"] = False
    return data


UPDATE_CONFIG = _load_update_config()
UPDATE_PROXY_ENABLED = bool(UPDATE_CONFIG["enabled"])
UPDATE_BASE_URL = str(UPDATE_CONFIG["base_url"]).rstrip("/")
UPDATE_LATEST_API = f"{UPDATE_BASE_URL}{UPDATE_CONFIG['latest_path']}"
UPDATE_DOWNLOAD_API = f"{UPDATE_BASE_URL}{UPDATE_CONFIG['download_path']}"
try:
    UPDATE_TIMEOUT = max(5, int(UPDATE_CONFIG["timeout_seconds"]))
except (TypeError, ValueError):
    UPDATE_TIMEOUT = 20
UPDATE_FALLBACK_TO_GITHUB = bool(UPDATE_CONFIG["fallback_to_github"])

# ---- v1.53.0：Chrome for Testing 内置浏览器下载代理派生常量 ----
# 注意：core/embedded_browser.py 被「下载内置浏览器.bat」以脚本方式独立运行，
# 不能依赖本模块的导入，因此它自包含读取同一份 update_config.json（同名环境变量
# 优先级也一致）；这里的常量供服务端运行时的诊断 / 展示使用。
CHROME_PROXY_ENABLED = bool(UPDATE_CONFIG["chrome_proxy_enabled"]) and UPDATE_PROXY_ENABLED
CHROME_LATEST_API = f"{UPDATE_BASE_URL}{UPDATE_CONFIG['chrome_latest_path']}"
CHROME_DOWNLOAD_API = f"{UPDATE_BASE_URL}{UPDATE_CONFIG['chrome_download_path']}"
try:
    CHROME_TIMEOUT = max(10, int(UPDATE_CONFIG["chrome_timeout_seconds"]))
except (TypeError, ValueError):
    CHROME_TIMEOUT = 30
CHROME_FALLBACK_DIRECT = bool(UPDATE_CONFIG["chrome_fallback_direct"])

# v1.36.0：改为 list —— 插件声明新网盘 provider 时由 plugins.install() 原地 append，
# 前端通过 GET /api/plugins/meta 动态扩展页签；内置三家行为保持不变。
CLOUD_IDS = ["baidu", "quark", "xunlei"]
CLOUD_NAMES = {"baidu": "百度网盘", "quark": "夸克网盘", "xunlei": "迅雷云盘"}


def ensure_dirs() -> None:
    """启动初始化：save_proj 与 data 目录不存在则创建；并迁移旧版数据。"""
    for d in (SAVE_PROJ_DIR, DATA_DIR, LOGS_DIR):
        d.mkdir(parents=True, exist_ok=True)
    _migrate_legacy_data()
    _prepare_versions_dir()


def _prepare_versions_dir() -> None:
    """确保 .versions 版本管理目录存在并设置本地隐藏属性（不影响 Git 跟踪）。

    macOS 下目录名以点号开头天然隐藏，跳过 attrib（该命令在 Mac 上不存在）。
    """
    VERSIONS_DIR.mkdir(parents=True, exist_ok=True)
    from .core import platform_compat

    platform_compat.hide_dir(VERSIONS_DIR)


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
