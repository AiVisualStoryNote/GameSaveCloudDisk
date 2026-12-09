"""发布包启动器：双击后在自身所在目录调用 一键启动.bat 启动服务。

v1.58.0 起：首次启动时在当前用户桌面创建同名快捷方式（DLVPlayer启动器.lnk），
图标直接复用本 EXE 内嵌的品牌 ICO；标记写入 save_proj/.desktop_shortcut_created，
后续启动与用户主动删除快捷方式都不会再重复创建。

构建（在临时 venv 中执行，避免污染便携运行时）：
    python -m PyInstaller --onefile --noconsole --name DLVPlayer启动器 ^
        --icon=<绝对路径>/docs/品牌资料/dlvp_icon.ico launcher.py
产物复制到包根目录，文件名为 DLVPlayer启动器.exe。
"""
import ctypes
import os
import subprocess
import sys
import time
from ctypes import POINTER, byref, c_int, c_long, c_ubyte, c_ulong, c_ushort, c_void_p
from pathlib import Path

HRESULT = c_long
CLSCTX_INPROC_SERVER = 1
SHORTCUT_MARK = ".desktop_shortcut_created"


class _GUID(ctypes.Structure):
    _fields_ = [("Data1", c_ulong), ("Data2", c_ushort), ("Data3", c_ushort),
                ("Data4", c_ubyte * 8)]


def _guid(text: str) -> _GUID:
    a, b, c, d, e = text.strip("{}").split("-")
    raw = bytes.fromhex(d + e)
    return _GUID(int(a, 16), int(b, 16), int(c, 16), (c_ubyte * 8)(*raw))


_CLSID_SHELL_LINK = _guid("00021401-0000-0000-C000-000000000046")
_IID_ISHELL_LINK_W = _guid("000214F9-0000-0000-C000-000000000046")
_IID_IPERSIST_FILE = _guid("0000010B-0000-0000-C000-000000000046")
_FOLDERID_DESKTOP = _guid("B4BFCC3A-DB2C-424C-B029-7FE99A87C641")


def _com_method(ptr, index, restype=HRESULT, argtypes=()):
    """按 vtable 序号取 COM 方法；IShellLinkW 的顺序见 comtypes.shelllink.IShellLinkW。"""
    vtbl = ctypes.cast(ptr, POINTER(POINTER(c_void_p))).contents
    proto = ctypes.WINFUNCTYPE(restype, c_void_p, *argtypes)
    return proto(vtbl[index])


def _check_hr(hr, what: str) -> None:
    if hr < 0:
        raise OSError(-1, "{} 失败：HRESULT=0x{:08X}".format(what, hr & 0xFFFFFFFF))


def _write_shortcut(lnk: Path, target: Path, workdir: Path, desc: str) -> None:
    """用 IShellLinkW + IPersistFile 创建 .lnk，不依赖 WScript / 第三方库。"""
    ole32 = ctypes.windll.ole32
    ole32.CoCreateInstance.argtypes = [POINTER(_GUID), c_void_p, c_ulong,
                                        POINTER(_GUID), POINTER(c_void_p)]
    ole32.CoCreateInstance.restype = HRESULT
    co_hr = ole32.CoInitialize(None)
    if co_hr < 0:  # 例如 RPC_E_CHANGED_MODE：当前线程 COM 状态异常，直接放弃
        return
    shell_link = c_void_p()
    persist = c_void_p()
    try:
        _check_hr(ole32.CoCreateInstance(byref(_CLSID_SHELL_LINK), None,
                                         CLSCTX_INPROC_SERVER, byref(_IID_ISHELL_LINK_W),
                                         byref(shell_link)), "CoCreateInstance")
        # vtable: 20=SetPath, 7=SetDescription, 9=SetWorkingDirectory, 17=SetIconLocation
        _check_hr(_com_method(shell_link, 20, HRESULT, [ctypes.c_wchar_p])(
            shell_link, str(target)), "IShellLinkW::SetPath")
        _check_hr(_com_method(shell_link, 7, HRESULT, [ctypes.c_wchar_p])(
            shell_link, desc), "IShellLinkW::SetDescription")
        _check_hr(_com_method(shell_link, 9, HRESULT, [ctypes.c_wchar_p])(
            shell_link, str(workdir)), "IShellLinkW::SetWorkingDirectory")
        # 索引 0 指向 EXE，直接复用启动时已嵌入的品牌 ICO
        _check_hr(_com_method(shell_link, 17, HRESULT, [ctypes.c_wchar_p, c_int])(
            shell_link, str(target), 0), "IShellLinkW::SetIconLocation")
        _check_hr(_com_method(shell_link, 0, HRESULT,
                              [POINTER(_GUID), POINTER(c_void_p)])(
            shell_link, byref(_IID_IPERSIST_FILE), byref(persist)), "QueryInterface(IPersistFile)")
        # vtable 6=IPersistFile::Save；fRemember=1 表示立即写入磁盘
        _check_hr(_com_method(persist, 6, HRESULT, [ctypes.c_wchar_p, c_int])(
            persist, str(lnk), 1), "IPersistFile::Save")
    finally:
        if persist.value:
            _com_method(persist, 2)(persist)
        if shell_link.value:
            _com_method(shell_link, 2)(shell_link)
        ole32.CoUninitialize()


def _desktop_dir() -> Path:
    """当前用户桌面：优先环境变量覆盖（便于重定向 / 测试），否则用 KnownFolder。"""
    override = os.environ.get("GSCD_DESKTOP_DIR", "").strip()
    if override:
        return Path(override).expanduser()
    shell32 = ctypes.windll.shell32
    ole32 = ctypes.windll.ole32
    shell32.SHGetKnownFolderPath.argtypes = [POINTER(_GUID), c_ulong, c_void_p,
                                             POINTER(c_void_p)]
    shell32.SHGetKnownFolderPath.restype = HRESULT
    ole32.CoTaskMemFree.argtypes = [c_void_p]
    ptr = c_void_p()
    hr = shell32.SHGetKnownFolderPath(byref(_FOLDERID_DESKTOP), 0, None, byref(ptr))
    if hr == 0 and ptr.value:
        try:
            return Path(ctypes.wstring_at(ptr.value))
        finally:
            ole32.CoTaskMemFree(ptr)
    return Path(os.environ.get("USERPROFILE", str(Path.home()))) / "Desktop"


def ensure_desktop_shortcut(base: str, exe_path: Path, desktop_dir=None) -> bool:
    """首次启动创建桌面快捷方式；返回是否真的新建了快捷方式。"""
    marker = Path(base) / "save_proj" / SHORTCUT_MARK
    if marker.exists():
        return False
    # 源码直接运行时跳过；只有 PyInstaller 冻结后的 EXE（或显式传测试目录）才创建
    if not getattr(sys, "frozen", False) and desktop_dir is None:
        return False
    desktop = Path(desktop_dir) if desktop_dir is not None else _desktop_dir()
    if not desktop.is_dir():
        return False
    lnk = desktop / (exe_path.stem + ".lnk")
    if lnk.exists():
        # 已存在同名快捷方式（含用户自己创建 / 上次异常残留）：只记标记，绝不覆盖
        _write_marker(marker)
        return False
    try:
        _write_shortcut(lnk, exe_path.resolve(), Path(base), "DLVPlayer 品牌启动器")
        _write_marker(marker)
        return True
    except Exception:
        # 快捷方式是增强项：失败绝不阻断服务启动，下次启动可重试
        return False


def _write_marker(marker: Path) -> None:
    try:
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(time.strftime("%Y-%m-%d %H:%M:%S"), encoding="utf-8")
    except OSError:
        pass


def _alert(text: str) -> None:
    """无控制台环境下的弹窗提示（尽力而为）。"""
    try:
        ctypes.windll.user32.MessageBoxW(0, text, "DLVPlayer", 0x10)
    except Exception:
        pass


def main() -> int:
    # PyInstaller onefile 模式下 exe 自身路径 = 用户双击的文件路径
    exe_path = Path(sys.executable if getattr(sys, "frozen", False) else __file__).resolve()
    base = os.path.dirname(str(exe_path))
    bat = os.path.join(base, "一键启动.bat")

    if not os.path.exists(bat):
        _alert(
            "未找到 一键启动.bat。\n\n"
            "请先把压缩包完整解压到电脑上任意文件夹（不要在压缩软件里直接双击运行），"
            "然后再双击本程序。"
        )
        return 1

    python_exe = os.path.join(base, "python", "python.exe")
    if not os.path.exists(python_exe):
        _alert("未找到 python 运行时（python\\python.exe）。\n\n压缩包可能不完整，请重新下载并解压。")
        return 1

    # 首次启动桌面快捷方式：失败静默忽略，绝不影响正常启动链路
    try:
        ensure_desktop_shortcut(base, exe_path)
    except Exception:
        pass

    # 新控制台运行启动脚本：服务横幅、日志与"关闭窗口即停止服务"的提示都在此窗口。
    # 显式使用 ComSpec 全路径并正确引号包裹 bat 路径：旧写法 Popen(["cmd", "/c", bat])
    # 依赖 PATH 解析命令解释器，且安装路径含空格/中文时可能被 cmd 拆词误解析。
    # /d 跳过 AutoRun，/s 配合外层双引号确保整个路径作为一条命令传入。
    comspec = os.environ.get("ComSpec") or os.path.join(
        os.environ.get("SystemRoot", r"C:\Windows"), "System32", "cmd.exe"
    )
    if not os.path.exists(comspec):
        comspec = "cmd.exe"
    subprocess_flags = getattr(subprocess, "CREATE_NEW_CONSOLE", 0)
    # 整串命令行 + 双层引号：cmd /c 后即使路径含空格/中文也会被当作一条命令，
    # 避免 list2cmdline 对引号二次转义导致 cmd 拆词失败。
    cmdline = '"{}" /d /c ""{}""'.format(comspec, bat)
    subprocess.Popen(cmdline, cwd=base, creationflags=subprocess_flags)
    return 0


if __name__ == "__main__":
    sys.exit(main())
