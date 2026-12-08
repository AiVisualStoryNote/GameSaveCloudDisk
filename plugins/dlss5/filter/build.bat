@echo off
setlocal EnableDelayedExpansion
title Build GSCD DLSS5 Windows Filter (gscd_filter.exe)

rem ============================================================================
rem  Compile plugins/dlss5/filter/gscd_filter.cpp
rem  Requires: Visual Studio 2022/2026 (MSVC + Windows SDK 10.0.26100 or newer)
rem  Runtime:  system d3d11.dll / dxgi.dll / d3dcompiler_47.dll only
rem  Output:   gscd_filter.exe (~205 KB, no third-party binaries bundled)
rem  NOTE:     Keep this file pure ASCII. cmd.exe parses .bat with the OEM code
rem            page, so non-ASCII comments can break command parsing.
rem ============================================================================

cd /d "%~dp0"

echo [1/2] Loading MSVC x64 environment ...
rem Prefer VS 18 Insiders (the toolchain used for this project), then any VS
rem installation that actually has the VC++ x64 toolset. -latest alone can
rem return non-VS products (e.g. SSMS), so -requires is mandatory.
set "VSPATH=%ProgramFiles%\Microsoft Visual Studio\18\Insiders"
if not exist "%VSPATH%\VC\Auxiliary\Build\vcvars64.bat" set "VSPATH="
if not defined VSPATH (
  set "VSWHERE=%ProgramFiles(x86)%\Microsoft Visual Studio\Installer\vswhere.exe"
  if exist "%VSWHERE%" (
    for /f "usebackq tokens=*" %%i in (`"%VSWHERE%" -latest -products * -requires Microsoft.VisualStudio.Component.VC.Tools.x86.x64 -property installationPath`) do set "VSPATH=%%i"
  )
)
if not exist "%VSPATH%\VC\Auxiliary\Build\vcvars64.bat" (
  echo Cannot find vcvars64.bat. Set VSPATH manually. Current: %VSPATH%
  goto :fail
)
call "%VSPATH%\VC\Auxiliary\Build\vcvars64.bat" >nul || goto :fail

echo [2/2] Compiling ...
cl.exe -nologo -std:c++17 -EHsc -O2 -W3 -utf-8 ^
  -DWIN32 -D_WIN64 -D_WINDOWS -D_WIN32_WINNT=0x0A00 -DNTDDI_VERSION=0x0A00000C ^
  gscd_filter.cpp ^
  -link -subsystem:windows -entry:wmainCRTStartup -machine:x64 -out:gscd_filter.exe ^
  d3d11.lib dxgi.lib d3dcompiler.lib dwmapi.lib user32.lib gdi32.lib ole32.lib ^
  windowscodecs.lib runtimeobject.lib windowsapp.lib || goto :fail
if exist gscd_filter.obj del /q gscd_filter.obj

echo.
echo Build OK: %~dp0gscd_filter.exe
echo Toggle the DLSS 5 switch in the player panel to launch this process.
goto :eof

:fail
echo Build FAILED.
exit /b 1
