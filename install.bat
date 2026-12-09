@echo off
chcp 65001 >nul
setlocal
set "SRC=%~dp0"
set "DST=%USERPROFILE%\.gemini\config\plugins\canopen-builder"

echo ===================================================================
echo   安装 / 更新 Delta CANopen Builder Antigravity 插件 (v1.4.0)
echo ===================================================================
echo 源目录：%SRC%
echo 目标目录：%DST%
echo.

if not exist "%DST%" mkdir "%DST%"
for %%F in (plugin.json mcp_config.json README.md LICENSE) do (
    if exist "%SRC%%%F" copy /Y "%SRC%%%F" "%DST%\%%F" >nul
)
for %%D in (assets rules skills server scripts) do (
    if exist "%SRC%%%D" (
        xcopy "%SRC%%%D" "%DST%\%%D\" /E /I /Y /Q /C >nul 2>nul
    )
)

:: 清理目标目录中的字节码缓存，确保新代码即刻生效
for /d /r "%DST%" %%P in (__pycache__) do (
    if exist "%%P" rd /s /q "%%P" 2>nul
)

echo.
echo [完成] 插件已安装至：%DST%
echo 提示：
echo   1. 首次使用建议运行一次 scripts\永久设置_CANopenBuilder_普通权限.bat，
echo      让 CANopen Builder 默认以普通权限启动，实现与 Antigravity 零闪动实时内存同步。
echo   2. 在 Antigravity【Customizations（自定义）】页面启用或刷新 Delta CANopen Builder 即可使用。
echo.
if "%~1"=="--no-pause" exit /b 0
pause
