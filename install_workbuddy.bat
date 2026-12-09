@echo off
chcp 65001 >nul
setlocal
set "SRC=%~dp0"
if defined WORKBUDDY_CONFIG_DIR (
    set "WB_ROOT=%WORKBUDDY_CONFIG_DIR%"
) else (
    set "WB_ROOT=%USERPROFILE%\.workbuddy"
)
set "MKT=%WB_ROOT%\plugins\marketplaces\workbuddy-plugins-local"
set "DST=%MKT%\canopen-builder"

echo ===================================================================
echo   安装 / 注册 Delta CANopen Builder WorkBuddy 原生插件 (v1.5.1)
echo   (二合一包含：MCP 连接器 + canopen-builder-workflow 技能)
echo ===================================================================
echo 源目录：%SRC%
echo 目标目录：%DST%
echo.

if not exist "%DST%" mkdir "%DST%"
for %%F in (mcp.json README.md LICENSE) do (
    if exist "%SRC%%%F" copy /Y "%SRC%%%F" "%DST%\%%F" >nul
)
for %%D in (.codebuddy-plugin ai.workbuddy skills server scripts) do (
    if exist "%SRC%%%D" (
        xcopy "%SRC%%%D" "%DST%\%%D\" /E /I /Y /Q /C >nul 2>nul
    )
)

:: 清理目标目录字节码缓存
for /d /r "%DST%" %%P in (__pycache__) do (
    if exist "%%P" rd /s /q "%%P" 2>nul
)

:: 优先调用 WorkBuddy 内置官方 register_plugin.py 进行校验并注册到本地市场
set "REG_PY="
for /f "delims=" %%R in ('dir /b /s "%WB_ROOT%\plugins\cache\workbuddy-builtin\skill-plugin-creator\register_plugin.py" 2^>nul') do (
    set "REG_PY=%%R"
)

if defined REG_PY (
    echo [校验并注册] 调用 WorkBuddy 官方 register_plugin.py ...
    python "%REG_PY%" "%DST%" --marketplace-dir "%MKT%"
    if errorlevel 1 (
        echo [错误] WorkBuddy 插件校验或注册失败，请检查上方输出！
        if not "%~1"=="--no-pause" pause
        exit /b 1
    )
) else (
    echo [注册] 未发现内置 register_plugin.py，直接写入 workbuddy-plugins-local 市场清单...
    python -c "import json, pathlib; mkt=pathlib.Path(r'%MKT%'); p=mkt/'.codebuddy-plugin'/'marketplace.json'; p.parent.mkdir(parents=True, exist_ok=True); data=json.loads(p.read_text('utf-8')) if p.is_file() else {'name':'workbuddy-plugins-local','description':'workbuddy-plugins-local marketplace (auto-generated)','plugins':[]}; man=json.loads((mkt/'canopen-builder'/'.codebuddy-plugin'/'plugin.json').read_text('utf-8')); entry={'name':man['name'],'source':'./canopen-builder','description':man.get('description',''),'version':man.get('version')}; ps=data.setdefault('plugins',[]); idx=next((i for i,x in enumerate(ps) if isinstance(x,dict) and x.get('name')==entry['name']),None); (ps.__setitem__(idx,{**ps[idx],**entry}) if idx is not None else ps.append(entry)); p.write_text(json.dumps(data,indent=2,ensure_ascii=False)+'\n',encoding='utf-8'); print('[OK] Registered in', p)"
    if errorlevel 1 (
        echo [错误] 写入市场清单失败！
        if not "%~1"=="--no-pause" pause
        exit /b 1
    )
)

echo.
echo [完成] 已将 MCP 连接器与工作流技能打包注册为 WorkBuddy 原生插件！
echo 下一步：
echo   1. 打开 WorkBuddy -^>【插件 / 本地市场（workbuddy-plugins-local）】，安装/启用「台达 CANopen Builder 6.10」即可一步获得全部 9 大 MCP 工具与技能。
echo   2. 若此前手工在 ~/.workbuddy/mcp.json 或 ~/.workbuddy/skills/ 散装过同名项，建议清理重复项，避免出现两套工具。
echo   3. 首次使用建议运行一次 scripts\永久设置_CANopenBuilder_普通权限.bat，实现零闪动实时同步。
echo.
if "%~1"=="--no-pause" exit /b 0
pause
