@echo off
setlocal
set "VCVARS="

:: 1. 优先通过 vswhere 自动定位任意 VS2017/2019/2022/2026 的 vcvars32.bat
set "VSWHERE=%ProgramFiles(x86)%\Microsoft Visual Studio\Installer\vswhere.exe"
if exist "%VSWHERE%" (
    for /f "usebackq delims=" %%I in (`"%VSWHERE%" -latest -products * -requires Microsoft.VisualStudio.Component.VC.Tools.x86.x64 -property installationPath`) do (
        if exist "%%I\VC\Auxiliary\Build\vcvars32.bat" set "VCVARS=%%I\VC\Auxiliary\Build\vcvars32.bat"
    )
)

:: 2. 回退常见路径
if not defined VCVARS (
    for %%P in (
        "C:\Program Files\Microsoft Visual Studio\18\Insiders\VC\Auxiliary\Build\vcvars32.bat"
        "C:\Program Files\Microsoft Visual Studio\2022\Community\VC\Auxiliary\Build\vcvars32.bat"
        "C:\Program Files\Microsoft Visual Studio\2022\Professional\VC\Auxiliary\Build\vcvars32.bat"
        "C:\Program Files\Microsoft Visual Studio\2022\Enterprise\VC\Auxiliary\Build\vcvars32.bat"
        "C:\Program Files\Microsoft Visual Studio\2022\BuildTools\VC\Auxiliary\Build\vcvars32.bat"
    ) do (
        if not defined VCVARS if exist %%P set "VCVARS=%%~P"
    )
)

if not defined VCVARS (
    echo [ERROR] vcvars32.bat not found. Please install Visual Studio C++ x86 build tools.
    exit /b 1
)

call "%VCVARS%" >nul
if errorlevel 1 (
    echo [ERROR] Failed to initialize vcvars32 environment.
    exit /b 1
)

cd /d "%~dp0"
echo [1/2] Compiling cb_probe_x86.dll ...
cl /nologo /LD /O2 /MT /EHa /utf-8 /W3 /DUNICODE /D_UNICODE cb_probe_x86.cpp user32.lib comctl32.lib /Fe:cb_probe_x86.dll
if errorlevel 1 exit /b 1

echo [2/2] Compiling cb_inject_x86.exe ...
cl /nologo /O2 /MT /utf-8 /W3 /DUNICODE /D_UNICODE cb_inject_x86.cpp /Fe:cb_inject_x86.exe
if errorlevel 1 exit /b 1

del /q *.obj *.exp *.lib 2>nul
echo [OK] Build succeeded: cb_probe_x86.dll + cb_inject_x86.exe
