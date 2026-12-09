"""发布包启动器：双击后在自身所在目录调用 一键启动.bat 启动服务。

构建（在临时 venv 中执行，避免污染便携运行时）：
    python -m PyInstaller --onefile --noconsole --name DLVPlayer启动器 ^
        --icon=docs/品牌资料/dlvp_icon.ico launcher.py
产物复制到包根目录，文件名为 DLVPlayer启动器.exe（v1.57.2 品牌图标版）。
"""
import os
import subprocess
import sys


def _alert(text: str) -> None:
    """无控制台环境下的弹窗提示（尽力而为）。"""
    try:
        import ctypes

        ctypes.windll.user32.MessageBoxW(0, text, "GameSaveCloudDisk", 0x10)
    except Exception:
        pass


def main() -> int:
    # PyInstaller onefile 模式下 exe 自身路径 = 用户双击的文件路径
    base = os.path.dirname(os.path.abspath(sys.executable if getattr(sys, "frozen", False) else __file__))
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
