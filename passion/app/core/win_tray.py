"""Windows 任务栏托盘图标（仅 Windows 使用，macOS / Linux 直接返回 False）。

功能：
- 服务启动后在通知区显示品牌图标；双击图标重新打开管理页面。
- 右键菜单：「打开」「退出」。退出弹确认框，确认后按用户首次选择的浏览器模式收尾：
  * 内置 Chromium：结束本次启动的 Chromium 进程树；
  * 系统默认浏览器：不关闭用户浏览器（不猜测哪个页签属于本应用）。
- 无论哪种模式，都结束「一键启动.bat」对应的 cmd 进程树——它正是服务终端窗口 /
  Windows Terminal 里那个页签的宿主进程，结束它只会关掉本应用那一个页签，
  不会误关同一终端窗口里的其他页签。进程链里找不到 cmd 时仅结束自身服务进程，
  绝不猜测或关闭其他终端窗口。

实现只用 ctypes + 系统 Shell32/User32，不引入 tray 第三方依赖。

线程模型（关键）：创建窗口、注册托盘图标、运行消息循环必须在同一个线程，
否则 GetMessageW 取的是调用线程自己的队列，收不到别的线程所建窗口的托盘回调，
双击/右键会完全失效。start() 只负责起线程并等待初始化完成。
"""
import ctypes
import ctypes.wintypes as wt
import json
import os
import signal
import subprocess
import threading
from ctypes import byref
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
ICON_PATH = ROOT / "docs" / "品牌资料" / "dlvp_icon.ico"
BROWSER_PID_FILE = ROOT / "save_proj" / "data" / "browser_pid.json"

if os.name != "nt":
    def start(url: str, port: int) -> bool:
        return False
else:
    WM_USER = 0x0400
    WM_TRAY = WM_USER + 100
    WM_DESTROY = 0x0002
    WM_NULL = 0x0000
    WM_LBUTTONDBLCLK = 0x0203
    WM_RBUTTONUP = 0x0205
    CS_DBLCLKS = 0x0008

    NIF_MESSAGE = 0x00000001
    NIF_ICON = 0x00000002
    NIF_TIP = 0x00000004
    NIM_ADD = 0
    NIM_DELETE = 2

    MF_STRING = 0x00000000
    TPM_RIGHTBUTTON = 0x0002
    # 关键：不加 TPM_RETURNCMD 时 TrackPopupMenuEx 返回 BOOL(成功=1)，菜单项 ID 走
    # WM_COMMAND；加了之后返回值才是菜单项 ID（1=打开 / 2=退出）。之前的 bug 正是
    # 点「退出」也返回 1 被当成「打开」。
    TPM_RETURNCMD = 0x0100

    MB_OKCANCEL = 0x00000001
    MB_ICONQUESTION = 0x00000020
    MB_DEFBUTTON2 = 0x00000100
    IDOK = 1

    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    IDI_APPLICATION = 32512

    # ctypes.wintypes 没有 LRESULT；在 Win64 上它是 64 位有符号整数（LONG_PTR）。
    LRESULT = ctypes.c_ssize_t

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    shell32 = ctypes.WinDLL("shell32", use_last_error=True)
    ntdll = ctypes.WinDLL("ntdll", use_last_error=True)

    WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)

    class _GUID(ctypes.Structure):
        _fields_ = [("Data1", wt.DWORD), ("Data2", wt.WORD), ("Data3", wt.WORD),
                    ("Data4", ctypes.c_ubyte * 8)]

    class _NotifyIconData(ctypes.Structure):
        _fields_ = [
            ("cbSize", wt.DWORD),
            ("hWnd", wt.HWND),
            ("uID", wt.UINT),
            ("uFlags", wt.UINT),
            ("uCallbackMessage", wt.UINT),
            ("hIcon", wt.HICON),
            ("szTip", wt.WCHAR * 128),
            ("dwState", wt.DWORD),
            ("dwStateMask", wt.DWORD),
            ("szInfo", wt.WCHAR * 256),
            ("uVersion", wt.UINT),
            ("szInfoTitle", wt.WCHAR * 64),
            ("dwInfoFlags", wt.DWORD),
            ("guidItem", _GUID),
            ("hBalloonIcon", wt.HICON),
        ]

    class _WndClass(ctypes.Structure):
        _fields_ = [
            ("style", wt.UINT),
            ("lpfnWndProc", WNDPROC),
            ("cbClsExtra", ctypes.c_int),
            ("cbWndExtra", ctypes.c_int),
            ("hInstance", wt.HINSTANCE),
            ("hIcon", wt.HICON),
            ("hCursor", wt.HANDLE),  # wintypes 无 HCURSOR，句柄同宽度
            ("hbrBackground", wt.HBRUSH),
            ("lpszMenuName", ctypes.c_wchar_p),
            ("lpszClassName", ctypes.c_wchar_p),
        ]

    class _Point(ctypes.Structure):
        _fields_ = [("x", wt.LONG), ("y", wt.LONG)]

    class _ProcessBasicInformation(ctypes.Structure):
        _fields_ = [
            ("Reserved1", ctypes.c_void_p),
            ("PebBaseAddress", ctypes.c_void_p),
            ("Reserved2", ctypes.c_void_p * 2),
            ("UniqueProcessId", ctypes.c_size_t),
            ("InheritedFromUniqueProcessId", ctypes.c_size_t),
        ]

    # 显式声明原型：避免默认 c_int 在 Win64 上截断 WPARAM/LPARAM 句柄值。
    user32.LoadIconW.argtypes = [wt.HINSTANCE, wt.UINT]
    user32.LoadIconW.restype = wt.HICON
    user32.DestroyIcon.argtypes = [wt.HICON]
    # LoadImageW 对带 PNG 压缩的 ico（本项目的 dlvp_icon.ico）会返回 NULL(1813)，
    # 必须用 shell32.ExtractIconExW 提取，否则会降级成系统默认图标。
    shell32.ExtractIconExW.argtypes = [ctypes.c_wchar_p, ctypes.c_int,
                                       ctypes.POINTER(wt.HICON), ctypes.POINTER(wt.HICON),
                                       wt.UINT]
    shell32.ExtractIconExW.restype = wt.UINT
    user32.CreatePopupMenu.restype = wt.HMENU
    user32.AppendMenuW.argtypes = [wt.HMENU, wt.UINT, ctypes.c_size_t, ctypes.c_wchar_p]
    user32.AppendMenuW.restype = wt.BOOL
    user32.TrackPopupMenuEx.argtypes = [wt.HMENU, wt.UINT, ctypes.c_int,
                                        ctypes.c_int, wt.HWND, ctypes.c_void_p]
    user32.TrackPopupMenuEx.restype = ctypes.c_int
    user32.DestroyMenu.argtypes = [wt.HMENU]
    user32.GetCursorPos.argtypes = [ctypes.POINTER(_Point)]
    user32.GetCursorPos.restype = wt.BOOL
    user32.SetForegroundWindow.argtypes = [wt.HWND]
    user32.SetForegroundWindow.restype = wt.BOOL
    user32.PostMessageW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
    user32.PostMessageW.restype = wt.BOOL
    user32.DefWindowProcW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
    user32.DefWindowProcW.restype = LRESULT
    user32.DispatchMessageW.argtypes = [ctypes.POINTER(wt.MSG)]
    user32.DispatchMessageW.restype = LRESULT
    user32.GetMessageW.argtypes = [ctypes.POINTER(wt.MSG), wt.HWND, wt.UINT, wt.UINT]
    user32.GetMessageW.restype = ctypes.c_int
    user32.TranslateMessage.argtypes = [ctypes.POINTER(wt.MSG)]
    user32.DestroyWindow.argtypes = [wt.HWND]
    user32.PostQuitMessage.argtypes = [ctypes.c_int]
    user32.MessageBoxW.argtypes = [wt.HWND, ctypes.c_wchar_p, ctypes.c_wchar_p, wt.UINT]
    user32.MessageBoxW.restype = ctypes.c_int
    shell32.Shell_NotifyIconW.argtypes = [wt.DWORD, ctypes.POINTER(_NotifyIconData)]
    shell32.Shell_NotifyIconW.restype = wt.BOOL
    kernel32.GetModuleHandleW.argtypes = [ctypes.c_wchar_p]
    kernel32.GetModuleHandleW.restype = wt.HINSTANCE
    kernel32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
    kernel32.OpenProcess.restype = wt.HANDLE
    kernel32.CloseHandle.argtypes = [wt.HANDLE]
    kernel32.CloseHandle.restype = wt.BOOL
    kernel32.QueryFullProcessImageNameW.argtypes = [wt.HANDLE, wt.DWORD,
                                                    ctypes.c_wchar_p, ctypes.POINTER(wt.DWORD)]
    kernel32.QueryFullProcessImageNameW.restype = wt.BOOL
    user32.RegisterClassW.argtypes = [ctypes.POINTER(_WndClass)]
    user32.RegisterClassW.restype = wt.ATOM
    user32.CreateWindowExW.argtypes = [wt.DWORD, ctypes.c_wchar_p, ctypes.c_wchar_p,
                                       wt.DWORD, ctypes.c_int, ctypes.c_int,
                                       ctypes.c_int, ctypes.c_int, wt.HWND, wt.HMENU,
                                       wt.HINSTANCE, ctypes.c_void_p]
    user32.CreateWindowExW.restype = wt.HWND
    ntdll.NtQueryInformationProcess.argtypes = [wt.HANDLE, ctypes.c_int, ctypes.c_void_p,
                                                wt.ULONG, ctypes.POINTER(wt.ULONG)]

    _STATE = {"hwnd": None, "url": "", "port": 8765, "hicon": None, "running": False}

    def _parent_pid(pid=None) -> int:
        """取指定进程（默认自身）的直接父进程 PID。"""
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False,
                                      int(pid or os.getpid()))
        if not handle:
            return 0
        try:
            info = _ProcessBasicInformation()
            size = wt.ULONG()
            status = ntdll.NtQueryInformationProcess(handle, 0, byref(info),
                                                     ctypes.sizeof(info), byref(size))
            if status != 0:
                return 0
            return int(info.InheritedFromUniqueProcessId or 0)
        finally:
            kernel32.CloseHandle(handle)

    def _process_name(pid: int) -> str:
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not handle:
            return ""
        try:
            buf = ctypes.create_unicode_buffer(512)
            length = wt.DWORD(512)
            ok = kernel32.QueryFullProcessImageNameW(handle, 0, buf, byref(length))
            return Path(buf.value).name.lower() if ok else ""
        finally:
            kernel32.CloseHandle(handle)

    def _console_cmd_pid() -> int:
        """沿父进程链找运行 一键启动.bat 的 cmd.exe（服务终端/终端页签宿主）。"""
        pid = _parent_pid()
        for _ in range(8):
            if not pid or pid <= 4:
                return 0
            name = _process_name(pid)
            if name == "cmd.exe":
                return pid
            pid = _parent_pid(pid)
        return 0

    def _read_browser_pid() -> int:
        try:
            raw = json.loads(BROWSER_PID_FILE.read_text(encoding="utf-8"))
            return int(raw.get("pid") or 0)
        except Exception:
            return 0

    def _clear_browser_pid() -> None:
        try:
            if BROWSER_PID_FILE.exists():
                BROWSER_PID_FILE.unlink()
        except OSError:
            pass

    def _terminate(pid: int) -> None:
        if not pid or pid <= 4:
            return
        try:
            from app.core import platform_compat
            platform_compat.terminate(pid)
        except Exception:
            try:
                subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                               stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL, timeout=10)
            except Exception:
                pass

    def _load_tray_icon():
        """从项目 ico 提取小图标（16x16，通知区标准尺寸）；失败降级系统图标。

        ExtractIconExW 的 third arg 是 large、fourth 是 small；托盘只取 small。
        """
        if ICON_PATH.is_file():
            try:
                large, small = wt.HICON(), wt.HICON()
                n = shell32.ExtractIconExW(str(ICON_PATH), 0, byref(large), byref(small), 1)
                if n and small.value:
                    return small.value
                if n and large.value:
                    return large.value
            except Exception:
                pass
        return user32.LoadIconW(None, IDI_APPLICATION)

    def _remove_tray() -> None:
        """先撤掉托盘图标再退出，避免通知区留下需要鼠标划过才消失的僵尸图标。"""
        try:
            if _STATE["hwnd"]:
                _notify(NIM_DELETE)
            if _STATE["hicon"]:
                user32.DestroyIcon(_STATE["hicon"])
                _STATE["hicon"] = None
        except Exception:
            pass

    def _open_app() -> None:
        def worker():
            try:
                from open_page import open_page
                open_page(_STATE["url"], int(_STATE["port"]))
            except Exception:
                pass
        threading.Thread(target=worker, daemon=True).start()

    def _exit_app() -> None:
        answer = user32.MessageBoxW(
            _STATE["hwnd"],
            "确定要关闭 DLVPlayer 吗？\n\n本地服务会停止；如果使用的是内置浏览器，"
            "其窗口也会一并关闭。",
            "退出 DLVPlayer",
            MB_OKCANCEL | MB_ICONQUESTION | MB_DEFBUTTON2,
        )
        if answer != IDOK:
            return  # 取消：仅关闭对话框，什么都不做
        _remove_tray()
        # browser_pid.json 只在内置 Chromium 的 launch() 成功时才写：系统默认浏览器
        # 走 webbrowser.open，从不写它。因此以它为准即可精确区分——用了 Chromium
        # 才关浏览器进程树，系统默认浏览器模式绝不会误关用户的浏览器页签。
        browser_pid = _read_browser_pid()
        if browser_pid:
            _terminate(browser_pid)
        _clear_browser_pid()
        # cmd.exe 是服务终端（或 Windows Terminal 对应页签）里的宿主进程；/T 会把
        # 其下的 python 服务进程树一并结束。只沿父链精确定位本应用那一个，绝不猜杀
        # 同一终端窗口里的其它页签或其它程序。
        console_pid = _console_cmd_pid()
        if console_pid:
            _terminate(console_pid)
        # taskkill 可能已经把本进程一起结束；兜底确保自身退出。
        try:
            os.kill(os.getpid(), signal.SIGTERM)
        except Exception:
            pass
        os._exit(0)

    def _notify(cmd: int, icon=None, tip: str = "") -> bool:
        data = _NotifyIconData()
        data.cbSize = ctypes.sizeof(data)
        data.hWnd = _STATE["hwnd"]
        data.uID = 1
        data.uFlags = NIF_MESSAGE | NIF_ICON | NIF_TIP
        data.uCallbackMessage = WM_TRAY
        data.hIcon = icon if icon is not None else _STATE["hicon"]
        data.szTip = tip
        return bool(shell32.Shell_NotifyIconW(cmd, byref(data)))

    @WNDPROC
    def _wnd_proc(hwnd, msg, wparam, lparam):
        if msg == WM_TRAY:
            event = lparam & 0xFFFF
            if event == WM_LBUTTONDBLCLK:
                _open_app()
            elif event == WM_RBUTTONUP:
                user32.SetForegroundWindow(hwnd)
                menu = user32.CreatePopupMenu()
                if menu:
                    user32.AppendMenuW(menu, MF_STRING, 1, "打开")
                    user32.AppendMenuW(menu, MF_STRING, 2, "退出")
                    pt = _Point()
                    user32.GetCursorPos(byref(pt))
                    # TPM_RETURNCMD：返回值直接是菜单项 ID；否则只返回 BOOL，
                    # 「退出」也会返回 1 被误判成「打开」。
                    cmd = user32.TrackPopupMenuEx(
                        menu, TPM_RIGHTBUTTON | TPM_RETURNCMD,
                        pt.x, pt.y, hwnd, None)
                    user32.DestroyMenu(menu)
                    user32.PostMessageW(hwnd, WM_NULL, 0, 0)
                    if cmd == 1:
                        _open_app()
                    elif cmd == 2:
                        _exit_app()
            return 0
        if msg == WM_DESTROY:
            _remove_tray()
            user32.PostQuitMessage(0)
            return 0
        return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    def start(url: str, port: int) -> bool:
        """在 Windows 服务进程里启动托盘图标；重复调用或失败都安全返回。"""
        if os.name != "nt" or _STATE["running"]:
            return False
        ready = threading.Event()
        result = {"ok": False}

        def loop():
            # 窗口与消息循环同线程：这是托盘回调能否送达的决定性条件。
            try:
                _STATE["hicon"] = _load_tray_icon() or None
                _STATE["url"] = url
                _STATE["port"] = int(port)

                wnd_class = _WndClass()
                wnd_class.style = CS_DBLCLKS
                wnd_class.lpfnWndProc = _wnd_proc
                wnd_class.hInstance = kernel32.GetModuleHandleW(None)
                wnd_class.lpszClassName = "DLVPlayerTrayWindow"
                atom = user32.RegisterClassW(byref(wnd_class))
                if not atom and ctypes.get_last_error() != 1410:  # ERROR_CLASS_ALREADY_EXISTS
                    return
                hwnd = user32.CreateWindowExW(0, "DLVPlayerTrayWindow", "DLVPlayer Tray",
                                              0, 0, 0, 0, 0, None, None,
                                              kernel32.GetModuleHandleW(None), None)
                if not hwnd:
                    return
                _STATE["hwnd"] = hwnd
                if not _notify(NIM_ADD, tip="DLVPlayer · 双击打开管理页面"):
                    user32.DestroyWindow(hwnd)
                    _STATE["hwnd"] = None
                    return
                _STATE["running"] = True
                result["ok"] = True
            except Exception:
                result["ok"] = False
            finally:
                ready.set()  # 无论成败都放行 start()，避免调用方一直等待
            if not result["ok"]:
                return

            msg = wt.MSG()
            while True:
                ret = user32.GetMessageW(byref(msg), None, 0, 0)
                if ret <= 0:  # -1 出错 / 0 WM_QUIT
                    break
                user32.TranslateMessage(byref(msg))
                user32.DispatchMessageW(byref(msg))
            _remove_tray()
            _STATE["running"] = False

        threading.Thread(target=loop, name="DLVPlayer-Tray", daemon=True).start()
        ready.wait(timeout=8)
        return result["ok"]
