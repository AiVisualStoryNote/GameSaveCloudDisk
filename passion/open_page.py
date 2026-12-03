"""打开/聚焦管理页面：浏览器已有本应用页面窗口时聚焦它，否则才新开页签。

服务启动链路（一键启动.bat 与 run.py）统一调用本模块，避免每次启动都重复开
一个完全相同的新页签。原理：Windows 无法按 URL 聚焦浏览器页签，但 Chromium 系
（Chrome/Edge）与 Firefox 主窗口标题 = 活动页签标题 + 浏览器名后缀，因此枚举
顶层窗口按标题匹配即可定位页面窗口。窗口类名过滤确保不会误聚焦资源管理器、
终端等其他窗口（它们标题也可能包含应用名，但类名不同）。

限制：浏览器里非活动页签的标题不出现在窗口标题上，检测不到时仍会新开页签
（此时用户界面上确实没有可见的页面窗口），属 Windows 机制边界，可接受。
"""
import ctypes
import ctypes.wintypes as wt
import socket
import time
import webbrowser

PAGE_TITLE = "游戏存档云备份管理器"
# Chromium 系主窗口类名（Chrome 与 Edge 主窗口同名，_2 是弹层不算）+ Firefox 主窗口类名
BROWSER_CLASSES = {"Chrome_WidgetWin_1", "MozillaWindowClass"}
SW_SHOW = 5
SW_RESTORE = 9
VK_MENU = 0xA4        # ALT 键（绕过前台锁定策略的惯用手段）
KEYEVENTF_KEYUP = 0x0002


def _user32():
    return ctypes.windll.user32


def _window_title(hwnd) -> str:
    buf = ctypes.create_unicode_buffer(512)
    _user32().GetWindowTextW(hwnd, buf, 512)
    return buf.value


def _window_class(hwnd) -> str:
    buf = ctypes.create_unicode_buffer(256)
    _user32().GetClassNameW(hwnd, buf, 256)
    return buf.value


def browser_page_windows() -> list:
    """枚举可见顶层窗口，返回标题含应用名的浏览器窗口句柄（Z 序从前到后）。"""
    user32 = _user32()
    hits = []

    @ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
    def _on_window(hwnd, _lparam):
        if user32.IsWindowVisible(hwnd) and _window_class(hwnd) in BROWSER_CLASSES \
                and PAGE_TITLE in _window_title(hwnd):
            hits.append(hwnd)
        return True

    user32.EnumWindows(_on_window, 0)
    return hits


def focus_page() -> bool:
    """把已打开的管理页面浏览器窗口带到前台（最小化则先还原）；命中返回 True。"""
    user32 = _user32()
    for hwnd in browser_page_windows():
        if user32.IsIconic(hwnd):
            user32.ShowWindow(hwnd, SW_RESTORE)   # 最小化：还原并激活
        else:
            user32.ShowWindow(hwnd, SW_SHOW)      # 被遮挡：提升显示
        if user32.SetForegroundWindow(hwnd):
            return True
        # 后台进程直接抢前台会被系统策略拒绝：按下并释放 ALT 后重试（前台限制豁免）
        user32.keybd_event(VK_MENU, 0, 0, 0)
        user32.SetForegroundWindow(hwnd)
        user32.keybd_event(VK_MENU, 0, KEYEVENTF_KEYUP, 0)
        return True
    return False


def wait_service(port: int, timeout: float = 10.0) -> bool:
    """等服务端口可连接（避免服务未就绪时打开页面得到拒绝连接/404）。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.5):
                return True
        except OSError:
            time.sleep(0.25)
    return False


def open_page(url: str, port: int) -> None:
    """统一入口：已有页面窗口 → 聚焦；否则等服务就绪后新开页签。"""
    if wait_service(port):
        try:
            if focus_page():
                return
        except Exception:
            pass
    try:
        webbrowser.open(url)
    except Exception:
        pass


if __name__ == "__main__":
    open_page("http://127.0.0.1:8765/", 8765)
