@echo off
rem One-click release packaging (see pack_release.py / docs for details)
cd /d "%~dp0"
python\python.exe pack_release.py %*
echo.
pause
