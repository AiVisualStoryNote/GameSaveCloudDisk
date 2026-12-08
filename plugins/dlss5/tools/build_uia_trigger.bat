@echo off
rem Rebuild plugins/dlss5/bin/uia_trigger.exe
rem Do NOT call vcvars64.bat: it runs reg.exe, which some policies block.
setlocal
set "MSVC=C:\Program Files\Microsoft Visual Studio\18\Insiders\VC\Tools\MSVC\14.51.36231"
set "SDK=C:\Program Files (x86)\Windows Kits\10"
set "VER=10.0.26100.0"
set "INCLUDE=%MSVC%\include;%SDK%\Include\%VER%\ucrt;%SDK%\Include\%VER%\um;%SDK%\Include\%VER%\shared;%SDK%\Include\%VER%\winrt;%SDK%\Include\%VER%\cppwinrt"
set "LIB=%MSVC%\lib\x64;%SDK%\Lib\%VER%\ucrt\x64;%SDK%\Lib\%VER%\um\x64"
set "OUT=%~dp0..\bin\uia_trigger.exe"
set "OBJ=%TEMP%\gscd_uia_trigger.obj"
"%MSVC%\bin\Hostx64\x64\cl.exe" /nologo /EHsc /std:c++17 /utf-8 /O2 /Fo:"%OBJ%" "%~dp0uia_trigger.cpp" /link /LIBPATH:"%LIB%" UIAutomationCore.lib ole32.lib oleaut32.lib user32.lib /OUT:"%OUT%"
if exist "%OBJ%" del /q "%OBJ%"
endlocal
