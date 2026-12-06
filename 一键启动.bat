@echo off
chcp 65001 >nul
title 游戏存档云备份管理器 - 一键启动
cd /d "%~dp0"

set "PY=%~dp0python\python.exe"
set "APP=%~dp0passion\run.py"

if not exist "%PY%" (
    echo [错误] 未找到便携版 Python：%PY%
    echo 请确认工程目录结构完整。
    pause
    exit /b 1
)
if not exist "%APP%" (
    echo [错误] 未找到服务入口：%APP%
    pause
    exit /b 1
)

rem 运行时自愈（v1.32.1）：必须在启动服务「之前」执行。
rem 旧版在此处 pip install -r requirements.txt，会把整套依赖升级成多版本混装，
rem 导致 import requests 失败、服务起不来、连 Web 页面里的「升级」都点不了。
rem 现在改为纯标准库自检 + 从随包干净快照恢复，不联网、不依赖 pip、不碰 save_proj。
"%PY%" "%~dp0passion\runtime_guard.py"
if errorlevel 1 (
    echo.
    echo [错误] 运行环境自检失败，自动修复未成功。
    echo [解决] 请重新下载完整版压缩包，解压到一个全新的空文件夹后再运行
    echo         ^(不要直接覆盖到旧目录^)；原有 save_proj 文件夹可整体拷贝过去，数据不会丢失。
    echo.
    pause
    exit /b 1
)

rem 依赖自检（只读提示）：发布包已内置全部依赖，缺失说明运行时异常，由上面的自愈处理。
rem 这里绝不再执行 pip install，避免再次联网升级核心依赖造成版本混装。
"%PY%" -c "import yt_dlp" >nul 2>nul
if errorlevel 1 (
    echo [提示] 视频下载器依赖缺失，该功能暂不可用；备份与播放器功能不受影响。
)

rem 服务状态精确探测：请求 /api/app/identify 校验应用唯一标识，
rem 绝不只测端口连通（端口可能被其他程序占用，误判会导致服务不启动、页面认错）
"%PY%" "%~dp0passion\open_page.py" --probe
set "PROBE=%errorlevel%"
if "%PROBE%"=="0" (
    echo [提示] 服务已在运行中：http://127.0.0.1:8765/
    echo 正在聚焦已有页面，没有则新开...
    "%PY%" "%~dp0passion\open_page.py"
    exit /b 0
)
if "%PROBE%"=="2" (
    echo [错误] 端口 8765 已被其他程序占用，无法启动本应用。
    echo 请关闭占用该端口的程序后重试。
    pause
    exit /b 1
)

echo ==============================================
echo   游戏存档云备份管理器
echo   地址：http://127.0.0.1:8765/
echo   关闭本窗口即停止服务与定时备份
echo ==============================================
echo 正在启动服务...

rem 浏览器由服务入口 run.py 启动后自动打开（统一单一入口，避免重复开两个标签页）

"%PY%" "%APP%"

echo.
echo [提示] 服务已退出。
pause
