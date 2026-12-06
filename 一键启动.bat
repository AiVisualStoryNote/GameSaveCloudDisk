@echo off
title GameSaveCloudDisk - 一键启动
cd /d "%~dp0"

set "PY=%~dp0python\python.exe"
set "APP=%~dp0passion\run.py"

if not exist "%PY%" goto NO_PY
if not exist "%APP%" goto NO_APP

rem 运行时自愈 v1.32.1：启动服务前探测并恢复被混装的依赖，纯标准库、离线、不碰用户数据
"%PY%" "%~dp0passion\runtime_guard.py"
if errorlevel 1 goto GUARD_FAIL

rem 只读依赖提示：发布包已内置全部依赖，绝不再联网安装，避免升级造成版本混装
"%PY%" -c "import yt_dlp" >nul 2>nul
if errorlevel 1 echo [提示] 视频下载器依赖缺失，该功能暂不可用；备份与播放器功能不受影响。

rem 精确探测服务状态：校验应用唯一标识，绝不只测端口连通
"%PY%" "%~dp0passion\open_page.py" --probe
set "PROBE=%errorlevel%"
if "%PROBE%"=="0" goto ALREADY
if "%PROBE%"=="2" goto PORT_BUSY

echo ==============================================
echo   GameSaveCloudDisk
echo   地址：http://127.0.0.1:8765/
echo   关闭本窗口即停止服务与定时备份
echo ==============================================
echo 正在启动服务...
"%PY%" "%APP%"
echo.
echo [提示] 服务已退出。
pause
exit /b 0

:ALREADY
echo [提示] 服务已在运行中：http://127.0.0.1:8765/
echo 正在聚焦已有页面，没有则新开...
"%PY%" "%~dp0passion\open_page.py"
exit /b 0

:PORT_BUSY
echo [错误] 端口 8765 已被其他程序占用，无法启动本应用。
echo 请关闭占用该端口的程序后重试。
pause
exit /b 1

:NO_PY
echo [错误] 未找到便携版 Python：%PY%
echo 请确认工程目录结构完整。
pause
exit /b 1

:NO_APP
echo [错误] 未找到服务入口：%APP%
pause
exit /b 1

:GUARD_FAIL
echo.
echo [错误] 运行环境自检失败，自动修复未成功。
echo [解决] 请重新下载完整版压缩包，解压到一个全新的空文件夹后再运行；
echo         原有 save_proj 文件夹可整体拷贝过去，数据不会丢失。
echo.
pause
exit /b 1
