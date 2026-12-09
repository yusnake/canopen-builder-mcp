@echo off
chcp 65001 >nul
setlocal
set "EXE_PATH="
for %%R in ("%CANOPEN_BUILDER_ROOT%" "%ProgramFiles(x86)%" "%ProgramFiles%" "C:\Program Files (x86)" "C:\Program Files" "D:\Program Files (x86)" "D:\Program Files" "E:\Program Files (x86)" "E:\Program Files") do (
    if not defined EXE_PATH if not "%%~R"=="" (
        if exist "%%~R\CANopen Builder.exe" set "EXE_PATH=%%~R\CANopen Builder.exe"
        if exist "%%~R\Delta Industrial Automation\Communication\CANopen Builder 6.10\CANopen Builder.exe" set "EXE_PATH=%%~R\Delta Industrial Automation\Communication\CANopen Builder 6.10\CANopen Builder.exe"
    )
)

if not defined EXE_PATH (
    echo [错误] 未找到 CANopen Builder 6.10 安装目录，请设置环境变量 CANOPEN_BUILDER_ROOT。
    pause
    exit /b 1
)

reg add "HKCU\Software\Microsoft\Windows NT\CurrentVersion\AppCompatFlags\Layers" /v "%EXE_PATH%" /t REG_SZ /d "~ HIGHDPIAWARE" /f
if errorlevel 1 (
    echo [错误] 恢复失败，请检查权限。
) else (
    echo [完成] 已为 "%EXE_PATH%" 移除 RUNASINVOKER（保留原 HIGHDPIAWARE），恢复默认管理员启动。
)
pause
