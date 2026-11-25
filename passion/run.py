"""入口：启动 uvicorn 并自动打开浏览器。"""
import sys
import threading
import time
import webbrowser
from pathlib import Path

# 确保 passion 目录在 sys.path（app 包可导入）
PASSION_DIR = Path(__file__).resolve().parent
if str(PASSION_DIR) not in sys.path:
    sys.path.insert(0, str(PASSION_DIR))

from app import config  # noqa: E402


def _open_browser():
    time.sleep(1.5)
    try:
        webbrowser.open(f"http://{config.HOST}:{config.PORT}/")
    except Exception:
        pass


if __name__ == "__main__":
    config.ensure_dirs()
    threading.Thread(target=_open_browser, daemon=True).start()
    import uvicorn

    print(f"GameSaveCloudDisk 服务已启动：http://{config.HOST}:{config.PORT}/  （关闭本窗口即停止服务与定时备份）")
    uvicorn.run("app.main:app", host=config.HOST, port=config.PORT, log_level="info")
