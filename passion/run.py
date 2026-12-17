"""入口：启动 uvicorn 并自动打开/聚焦管理页面。"""
import logging
import sys
import threading
from pathlib import Path

# 确保 passion 目录在 sys.path（app 包与 open_page 可导入）
PASSION_DIR = Path(__file__).resolve().parent
if str(PASSION_DIR) not in sys.path:
    sys.path.insert(0, str(PASSION_DIR))

from app import config  # noqa: E402
from netinfo import print_access_info  # noqa: E402
from open_page import open_page as open_page_url  # noqa: E402


class _QuietAccessFilter(logging.Filter):
    """静音终端里无信息量的 access 日志。

    屏蔽对象：页面与静态资源（304/200 都是浏览器缓存协商的正常表现）、
    前端任务轮询心跳 /api/backup/tasks（页面打开期间持续探测，非定时任务）。
    保留：/api/* 业务请求、POST 上传、错误状态码，便于排查问题。
    """

    QUIET_MARKS = (
        '"GET / HTTP/',          # 页面本体
        '"GET /assets/',         # vendored 静态资源
        '"GET /style.css',
        '"GET /app.js',
        '"GET /favicon.ico',
        '"GET /api/backup/tasks',  # 前端轮询心跳
    )

    def filter(self, record: logging.LogRecord) -> bool:
        msg = record.getMessage()
        return not any(mark in msg for mark in self.QUIET_MARKS)


def _print_access_banner() -> None:
    """终端展示本机与局域网访问地址，方便手机 / 平板直接打开。"""
    print("=" * 52)
    print("  DLVPlayer")
    include_lan = config.BIND_HOST not in ("127.0.0.1", "localhost", "::1")
    print_access_info(config.PORT, include_lan=include_lan)
    print("  关闭本窗口即停止服务与定时备份")
    print("=" * 52)


def _open_browser():
    # 统一入口：浏览器已有本应用页面窗口 → 聚焦，否则等服务就绪后新开页签
    try:
        open_page_url(f"http://{config.HOST}:{config.PORT}/", config.PORT)
    except Exception:
        pass


if __name__ == "__main__":
    config.ensure_dirs()
    # 启动前端口预检（精确识别，绝不只测端口连通）：
    # ours    → 本应用已在运行：聚焦已有页面后退出，不重复启动
    # foreign → 端口被其他程序占用：明确报错退出（绝不打开别人的页面）
    # down    → 端口空闲：正常启动
    from open_page import probe_port, stop_stale_instance, open_page as _open_page_url

    _pre = probe_port(config.PORT, config.APP_ID, config.instance_id())
    if _pre == "foreign":
        print(f"[错误] 端口 {config.PORT} 已被其他程序占用，无法启动本应用。")
        print("[解决] 请关闭占用该端口的程序后重试。")
        sys.exit(1)
    if _pre == "stale":
        # v1.70.1：旧安装残留服务仍占着端口且页面已失效 → 结束它后正常启动当前版本
        print(f"[提示] 检测到本应用的旧版本残留服务占用端口 {config.PORT}，正在清理。")
        if stop_stale_instance(config.PORT, config.APP_ID, config.instance_id()):
            _pre = "down"
        else:
            print("[错误] 无法结束旧服务，请手动关闭占用端口的进程后重试。")
            sys.exit(1)
    if _pre == "ours":
        print("[提示] 服务已在运行中，正在聚焦已有页面。")
        _print_access_banner()
        _open_page_url(f"http://{config.HOST}:{config.PORT}/", config.PORT)
        sys.exit(0)
    # uvicorn.run 的 dictConfig 只重设 handlers/level，不清已有 filters
    logging.getLogger("uvicorn.access").addFilter(_QuietAccessFilter())
    threading.Thread(target=_open_browser, daemon=True).start()
    import uvicorn

    # 发布（打包）模式：运行日志静默，仅保留 error；开发模式：正常 info 便于排查
    _print_access_banner()
    # Windows：服务运行期间在任务栏显示品牌托盘图标（双击/右键菜单可再次打开或退出）。
    # macOS 与非 Windows 平台由 win_tray.start() 直接返回 False，行为完全不变。
    try:
        from app.core import win_tray
        if win_tray.start(f"http://{config.HOST}:{config.PORT}/", config.PORT):
            print("任务栏托盘已启用：双击图标打开页面，右键可退出。")
    except Exception:
        pass
    print(f"正在启动服务（监听 {config.BIND_HOST}:{config.PORT}）...")
    uvicorn.run(
        "app.main:app",
        host=config.BIND_HOST,
        port=config.PORT,
        log_level="error" if config.PACKAGED else "info",
    )
