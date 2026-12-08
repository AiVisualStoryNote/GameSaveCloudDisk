@echo off
title 下载内置 Chromium（游戏存档云盘 · 独立播放器窗口）
cd /d "%~dp0"
set "PY=%~dp0python\python.exe"
set "SCRIPT=%~dp0passion\app\core\embedded_browser.py"

if not exist "%PY%" goto NO_PY
echo ==============================================
echo   下载内置 Chromium（Chrome for Testing 稳定版）
echo   仅首次需要，约 206 MB；v1.53.0 起经 winvpet.top 国内代理下载
echo   下载到工程 browser\ 目录；代理不可用时自动回退官方直连
echo   之后启动服务会自动用独立应用窗口打开页面
echo ==============================================
"%PY%" "%SCRIPT%" --download
if errorlevel 1 goto FAIL
echo.
echo 完成。现在可以双击「一键启动.bat」。
pause
exit /b 0

:NO_PY
echo [错误] 未找到便携版 Python：%PY%
pause
exit /b 1

:FAIL
echo.
echo [错误] 下载失败。请检查网络后重试；也可以直接把已有的 chrome.exe
echo        放到 browser\chrome.exe（或 browser\chrome-win64\chrome.exe）。
pause
exit /b 1
