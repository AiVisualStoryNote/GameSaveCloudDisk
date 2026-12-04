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

rem 依赖自检：yt-dlp 缺失时自动补装（下载器功能依赖；失败仅提示不阻断备份功能启动）
"%PY%" -c "import yt_dlp" >nul 2>nul
if errorlevel 1 (
    echo [提示] 首次使用检测到缺少 yt-dlp 依赖，正在自动安装（视频下载器功能）...
    "%PY%" -m pip install -r "%~dp0passion\requirements.txt" --quiet --no-warn-script-location
    if errorlevel 1 (
        echo [警告] yt-dlp 安装失败，视频下载器功能暂不可用（备份功能不受影响）。请检查网络后重试。
    )
)

rem 已有服务实例在运行时聚焦已有页面（无则新开），避免重复开新页签
netstat -ano | findstr ":8765" | findstr "LISTENING" >nul 2>&1
if not errorlevel 1 (
    echo [提示] 服务已在运行中：http://127.0.0.1:8765/
    echo 正在聚焦已有页面，没有则新开...
    "%PY%" "%~dp0passion\open_page.py"
    exit /b 0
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
