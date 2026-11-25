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

rem 已有服务实例在运行时直接打开页面，避免端口冲突
netstat -ano | findstr ":8765" | findstr "LISTENING" >nul 2>&1
if not errorlevel 1 (
    echo [提示] 服务已在运行中：http://127.0.0.1:8765/
    echo 正在打开管理页面...
    start "" http://127.0.0.1:8765/
    ping -n 3 127.0.0.1 >nul
    exit /b 0
)

echo ==============================================
echo   游戏存档云备份管理器
echo   地址：http://127.0.0.1:8765/
echo   关闭本窗口即停止服务与定时备份
echo ==============================================
echo 正在启动服务...

rem 延迟 3 秒后自动打开浏览器
start "" /min cmd /c "ping -n 4 127.0.0.1 >nul & start http://127.0.0.1:8765/"

"%PY%" "%APP%"

echo.
echo [提示] 服务已退出。
pause
