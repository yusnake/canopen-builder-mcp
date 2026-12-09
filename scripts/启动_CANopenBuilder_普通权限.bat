@echo off
chcp 65001 >nul
setlocal

:: 以标准普通用户权限 (RunAsInvoker) 单次启动台达 CANopen Builder 6.10
set "__COMPAT_LAYER=RunAsInvoker"
set "CB_DIR="
for %%R in ("%CANOPEN_BUILDER_ROOT%" "%ProgramFiles(x86)%" "%ProgramFiles%" "C:\Program Files (x86)" "C:\Program Files" "D:\Program Files (x86)" "D:\Program Files" "E:\Program Files (x86)" "E:\Program Files") do (
    if not defined CB_DIR if not "%%~R"=="" (
        if exist "%%~R\CANopen Builder.exe" set "CB_DIR=%%~R"
        if exist "%%~R\Delta Industrial Automation\Communication\CANopen Builder 6.10\CANopen Builder.exe" set "CB_DIR=%%~R\Delta Industrial Automation\Communication\CANopen Builder 6.10"
    )
)

if not defined CB_DIR (
    echo [错误] 未找到 CANopen Builder 6.10 安装目录，请设置环境变量 CANOPEN_BUILDER_ROOT。
    pause
    exit /b 1
)

set "CB_EXE=%CB_DIR%\CANopen Builder.exe"
if "%~1"=="" (
    start "" /D "%CB_DIR%" "%CB_EXE%"
) else (
    start "" /D "%CB_DIR%" "%CB_EXE%" "%~1"
)
exit /b 0
