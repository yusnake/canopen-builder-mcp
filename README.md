<p align="center">
  <img src="assets/logo.svg" width="96" height="96" alt="Delta CANopen Builder MCP Logo" />
</p>

<h1 align="center">Delta CANopen Builder 6.10 MCP &amp; Dual-Platform Plugin (<code>v1.5.1</code>)</h1>

<p align="center">
  <b>零第三方强依赖、全视图绝对零闪动实机热同步、ST + LD 双语言红绿 Diff 双向镜像与 548 官方库符号(含枚举)自动补引脚的台达 CANopen Builder 6.10 全栈 AI 编程插件（同一仓库原生兼容 Antigravity + WorkBuddy 双平台插件）</b>
</p>

<p align="center">
  <img alt="Python 3" src="https://img.shields.io/badge/MCP%20Server-Python%203%20Stdlib%20Only-3776AB?logo=python&logoColor=white">
  <img alt="Live Probe" src="https://img.shields.io/badge/Live%20Sync-C%2B%2B%20x86%20In--Place%20Probe-009688">
  <img alt="Tools" src="https://img.shields.io/badge/Aggregated%20Tools-9%20Tools%20%2F%2056%20Actions-0F4C81">
  <img alt="Symbols" src="https://img.shields.io/badge/Official%20Libs-548%20Symbols%20%2B%20960%2B%20CHM%20Pages-FF6F00">
  <img alt="License" src="https://img.shields.io/badge/License-MIT-green">
</p>

---

## 为什么做这个项目？

用 AI 开发台达 **CANopen Builder 6.10**（`.elcx` 运动控制工程）时，传统方案有四大核心痛点：

1. **二进制 `.elcx` 黑盒，ST 与梯形图（LD）均无法做代码 Diff**：私有 `CArchive` 二进制容器无法在编辑器中逐行审查改动，梯形图更因内部堆指针 ID 与并联头插序列化顺序极易写坏崩溃；
2. **外部改盘重载必然闪窗、丢焦点、丢未保存手改**：若离线改 `.elcx` 再通知 IDE 重新打开整份工程，不仅窗口剧烈闪烁、折叠已展开的工程树，还会冲掉工程师尚未按 `Ctrl+S` 的手改内容；
3. **官方运动控制库引脚繁多且存在历史拼写陷阱**：如 `MC_MoveAbsolute` 官方库引脚拼写为 `ContinousUpdate`（少一个 `u`），AI 凭记忆手写极易漏填 `EN("???")` / `ENO("")` 或拼错引脚名；
4. **真机安全与多开串台风险**：现场调试时绝不能允许 AI 在联机监控态篡改内存或误触发下载，多开窗口或离线改盘时也必须防止双写冲突。

本插件以 **纯 Python 标准库 MCP 服务端 + C++ x86 进程内 GUI 主线程零重载探针（`cb_probe_x86.dll`）** 一次性解决全部问题：
- **全界面零闪动原地热同步**：ST、LD、全局/局部变量表、DUT 数据结构、任务树在打开态均原地重绘，**不重载工程、不关标签、不抢焦点、零标题栏闪烁**；
- **ST + LD 双语言 `src_mirror` 红绿 Diff 双向同步**：ST 映射为 `.st`，梯形图映射为极简可读 `.ld` DSL（Token 体积仅为 JSON 的约 1/6，复杂手画交叉支路自动以 `@RAW` 100% 无损保底），内置三方哈希冲突拦截；
- **536 官方系统库引脚自动补全与强校验**：编写 LD 指令盒只需写用到的引脚，后台自动按官方 `.lib` 补齐全部未连引脚并在接触 IDE 前拦截拼写错误；
- **9 个高内聚合一工具承载 56 个动作 + 跨 Agent 防盲猜硬校验**：节省约 70% 工具 Schema 上下文，MCP 握手自动注入 `instructions` 并暴露只读资源 `canopen://workflow-guide`（任意客户端零提示词开箱即用）；全工具强制 `additionalProperties: false` 严格拒绝未知参数并附带智能纠偏提示（如误传 `body`/`language` 立刻拦截并指明改用 `code`/`ld_text`），配合 ST/LD 防空壳守卫彻底杜绝“静默建出 0 字符空程序还编译通过”的隐患。

---

## 支持控制器与工程对象矩阵

| 类别 | 覆盖范围 | 说明 |
| :--- | :--- | :--- |
| **支持控制器机型** | `DVP15MC11T` · `DVP50MC11T` / `11TS` · `AS516E` / `AS524C` / `AS532E` · `AH10EMC` / `AH20EMC` 等 | 完整覆盖 CANopen Builder 6.10 内置全部 **13 套官方控制器模板**（CANopen & EtherCAT 运动控制器） |
| **实机零闪动直读/热写** | ST 程序 (`Scintilla`) · LD 梯形图 (`CViewLD` + `CLD::LayoutAllNetworks`) · 全局/局部变量 (`CViewVar`) · DUT 结构体/枚举 (`CDttView`) · 任务配置 (`CTaskGro`) · 静默原生编译 | 全部优先直读 IDE 实时内存（保留未保存手改），打开态免关标签原地重绘 |
| **离线 100% 字节无损引擎** | 上述全部对象 + 电子凸轮 (`CCAM` 关键点) + CNC G 代码 (`CCNC`) + 监视表 + 硬件/网络总线 (`CHwCfg` / `CNetGro`) + 权限保护块 (`CAuthorityManager`) | 未改动区块比特级原样保留，原生 `Ctrl+S` 与离线编码器 **100% 字节一致** |
| **内置官方知识库** | `Standard.lib` · `MC.lib` · `Standard_Ext.lib` · `MC_Ext.lib` · `Communication.lib`（共 **548 个 FB/FC/STRUCT/ENUM 符号**）+ `CANopen Builder-SC.chm`（**205MB 全书 960+ 章节目录**） | 自动探测本机安装目录，支持多符号与枚举值一次批量查询，覆盖指令、错误码、BufferMode、ST 语法与凸轮概念页 |

---

## 系统架构与数据流

```mermaid
flowchart TD
    A["MCP Agent 客户端 (Antigravity / Claude Code / Cursor / Codex)"] --> B["MCP Server (9个聚合工具 / 56个动作 / Python标准库零强依赖)"]
    B --> C["双向镜像引擎 src_mirror (POU/*.st + LD/*.ld + 三方哈希冲突拦截)"]
    B --> D["离线无损引擎 elcx_codec (.elcx 100%字节往返 + 双写锁拦截 + 自动备份)"]
    B --> E["官方知识库 cb_manual (536个.lib符号自动补引脚 + 205MB简体中文CHM)"]
    C --> F["Named Pipe 进程内探针 cb_probe_x86.dll (GUI主线程串行 + SEH异常护盾)"]
    F --> G["CANopen Builder 6.10 实时内存 (Scintilla / CViewLD / CViewVar / CDttView / 静默编译)"]
    G --> H["工程师人工审查效果并按 Ctrl+S 落盘 / 手动联机调试"]
```

---

## 快速安装与配置

### 环境要求
- **操作系统**：Windows 10 / 11（64 位）
- **PLC 软件**：台达 **CANopen Builder 6.10**（自动探测 `C:` / `D:` / `E:` 盘安装目录，也可通过环境变量 `CANOPEN_BUILDER_ROOT` 指定）
- **Python**：**Python 3.10+**（核心服务 100% 仅用标准库，无需建虚拟环境；可选 `pip install Pillow` 用于离线渲染梯形图 PNG 预览）

### 第一步：一键设置 CANopen Builder 普通权限启动（只需执行一次）

CANopen Builder 官方安装包默认带有管理员 UAC 清单，而主流 AI IDE 默认以普通用户权限运行。为避免 Windows UIPI 跨权限隔离拦截进程通信，**首次使用请运行一次**：

```bat
scripts\永久设置_CANopenBuilder_普通权限.bat
```

- 该脚本仅在当前用户注册表 `HKCU\Software\Microsoft\Windows NT\CurrentVersion\AppCompatFlags\Layers` 写入 `~ HIGHDPIAWARE RUNASINVOKER`，**不修改安装目录中的任何原生文件**；
- 设置后双击桌面图标或 `.elcx` 工程均默认以普通权限启动（无 UAC 弹窗），即可零闪动实时同步；
- 如需恢复默认管理员启动，运行 `scripts\恢复_CANopenBuilder_默认权限.bat` 即可。

### 第二步（方式一）：安装为 Antigravity 插件（支持一键启停）

直接克隆到 Antigravity 插件目录，或克隆到任意位置后运行 **`install.bat`**：

```bat
git clone https://github.com/yusnake/canopen-builder-mcp.git
cd canopen-builder-mcp
install.bat
```

安装完成后，在 Antigravity **Customizations（自定义）** 面板启用 **Delta CANopen Builder**，将自动加载 9 个 MCP 工具、安全规则 `rules/AGENTS.md` 与极速工作流技能 `canopen-builder-workflow`。

### 第二步（方式二）：安装为 WorkBuddy 原生插件（连接器 + 技能二合一）

本仓库已原生内置符合 Agent Plugins 1.0.0 标准的 `.codebuddy-plugin/plugin.json`、`mcp.json` 与 `ai.workbuddy/assets/icon.svg`。在仓库根目录运行：

```bat
install_workbuddy.bat
```

脚本会自动将 **MCP 连接器 + `canopen-builder-workflow` 技能** 打包复制到 `%USERPROFILE%\.workbuddy\plugins\marketplaces\workbuddy-plugins-local\canopen-builder`，并调用 WorkBuddy 内置的官方 `register_plugin.py` 完成严格校验与本地市场注册。随后在 WorkBuddy 的插件市场启用 **「台达 CANopen Builder 6.10」** 即可一步到位，无需再分别手工配置 `mcp.json` 与 `skills/`。

### 第二步（方式三）：作为通用本地 MCP Server 接入（Claude Code / Cursor / Codex / Windsurf 等）

在客户端的 `.mcp.json` 或 `mcp_config.json` 中加入（将路径替换为实际克隆路径）：

```json
{
  "mcpServers": {
    "canopen-builder-mcp": {
      "command": "python",
      "args": [
        "-u",
        "C:/path/to/canopen-builder-mcp/server/server.py"
      ],
      "env": {
        "PYTHONIOENCODING": "utf-8",
        "PYTHONUTF8": "1"
      }
    }
  }
}
```

> 接入后无需复制任何本地规则或提示词：任意 MCP 客户端在 `initialize` 握手时均会自动获得核心工作流、参数契约与安全红线 `instructions`，也可随时读取 MCP 只读资源 `canopen://workflow-guide`；若调用方猜错参数名（如把 `code` 误传为 `body`）或漏传正文，服务端会前置硬拦截并给出纠偏提示，杜绝静默生成空壳程序。

---

## 极速开发工作流（全流程压缩至 1~2 步）

| 典型开发场景 | 步数 | 标准调用方式 |
| :--- | :---: | :--- |
| **开局接管当前打开工程** | **1 步** | `cb_project(action="sync_pull")`（自动锁唯一 `pid`、直读实机内存拉取全部 `.st` 与 `.ld`、返回表与任务清单；后续所有工具调用均可省略 `path`） |
| **红绿 Diff 修改现有 ST / LD（含顺带补变量 + 编译）** | **2 步** | ① 编辑 `src_mirror/POU/*.st` 或 `src_mirror/LD/*.ld` 呈现逐行红绿 Diff → ② `cb_project(action="sync_push", pou=..., pid=..., local_vars=[...], global_vars=[...], compile_after=true)` |
| **4 合 1 原子新建 ST / LD 程序** | **1 步** | `cb_st(action="create", ...)` 或 `cb_ld(action="create", ld_text=..., global_vars=[...], local_vars=[...], task="NewTask1", live_sync=true, compile_after=true)` |
| **单梯级精修 / ST 局部替换** | **1 步** | `cb_ld(action="update_rung", index=k, ld_text=..., compile_after=true)` 或 `cb_st(action="replace", ...)`（自动联动更新 `src_mirror` 基线哈希） |
| **建 DUT 结构体并声明全局实例** | **1 步** | `cb_vars(action="upsert_dut", table=..., name="ST_Cfg", members=[...], global_table="内部变量", global_vars=[...], live_sync=true, compile_after=true)` |

### 极简可读 `.ld` 梯形图双向同步 DSL 示例

`src_mirror/LD/<程序名>.ld` 与 `cb_ld` 的 `ld_text` 参数共用同一套紧凑可读语法：

```text
// Rung 1: 启停自锁控制（并联用 ( A | B )，串联用 --）
( [ ] bStart | [ ] bRunning ) -- [/] bStop -- [/] bFault -- ( ) bRunning

// Rung 2 [LBL_LOOP]: 2秒节拍定时（536个官方库指令只写用到的引脚，自动补全 EN/ENO/ET 并强校验拼写）
[ ] bRunning -- [/] bDone -- [TON tonCycle | IN:=bRunning, PT:=T#2S => Q:bDone]

// Rung 3: 结构体使能 + 上升沿触点 -> 并联双线圈置位/复位
[ ] gCfg.bEnable -- [P] bDone -- ( (S) bStepDone | (R) bResetCnt )

// Rung 4: 批次计数（满 10 件触发满批信号）
[ ] bRunning -- [CTU ctuBatch | CU:=bDone, Reset:=bResetCnt, PV:=10 => Q:bBatchFull, CV:udiCnt]
```

- **触点 / 线圈 / 跳转**：`[ ]` 常开、`[/]` 常闭、`[P]` 上升沿、`[N]` 下降沿；`( )` 普通线圈、`(S)` 置位、`(R)` 复位、`(/)` 取反；`>> LBL` 跳转；
- **特殊网络 100% 无损**：空梯级映射为 `@EMPTY`，内嵌 ST 块映射为 `[ST] ... [/ST]`，工程师手工绘制的非阶段跨级交叉支路自动以单行 `@RAW {...}` 比特级无损保留。

---

## 9 大聚合 MCP 工具与 56 个动作一览

| 工具名 | 动作（`action`） | 核心职责 |
| :--- | :--- | :--- |
| **`cb_project`** | `sync_pull` · `sync_diff` · `sync_push` · `info` · `check` · `templates` · `create` · `watch_read` · `watch_write` | 1 步开局 ST+LD 双向镜像同步、三方冲突检测、合一补变量原地推回与静默编译、工程静态体检、13 套官方模板建工程、监视表读写 |
| **`cb_vars`** | `list_tables` · `read_global` · `upsert_global` · `delete_global` · `read_local` · `upsert_local` · `read_dut` · `upsert_dut` | 全局变量表、POU 局部变量表、DUT 结构体/枚举实机直读与免关标签原地刷新（`upsert_dut` 支持新建表增量刷树并顺带声明全局实例） |
| **`cb_st`** | `list` · `read` · `write` · `replace` · `create` · `delete` | ST 源码实机内存直读、Scintilla 原地零闪烁刷写（保留滚屏与 `Ctrl+Z`）、精确片段替换、4 合 1 原子新建（自动联动 `src_mirror/POU/*.st`） |
| **`cb_ld`** | `list` · `read` · `write_rungs` · `append_rung` · `update_rung` · `create` · `preview_png` | 梯形图实机直读、`.ld` DSL / `stages` 声明式构建、536 官方库引脚自动补全、单梯级精修、`CViewLD` 原生全梯级重排刷新与 PNG 渲染 |
| **`cb_tasks`** | `list` · `update` · `set_pous` | 任务周期、优先级、看门狗配置与挂载 POU 列表增删（实机仅局部刷新任务分支 `task_incremental`） |
| **`cb_motion`** | `list` · `read_cam` · `update_cam_points` · `read_cnc` · `write_cnc` | 电子凸轮曲线（CAM 关键点）与 CNC G 代码程序读写 |
| **`cb_xref`** | `xref` · `rename` | 全工程跨对象符号交叉引用搜索与安全重命名（默认 `dry_run=true` 先输出预览清单） |
| **`cb_manual`** | `search_symbols` · `symbol_detail` · `batch_symbols` · `search_topics` · `read_topic` | 548 个官方 `.lib` 符号（FB/FC/STRUCT/ENUM）批量查询 + 205MB 官方简体中文 CHM 全书 960+ 章节检索与正文提取 |
| **`cb_live`** | `instances` · `launch` · `status` · `attach` · `eject` · `open_pou` · `read_st` · `write_st` · `compile` · `save` · `screenshot` | 多实例防串台枚举、普通权限启动、探针热插拔、静默原生编译、原生 `Ctrl+S` 保存与后台 `PrintWindow` 零抢焦截图 |

---

## 工业安全与零闪退工程红线

1. **严禁真机在线干预**：物理隔离一切下载、上传、联机、运行/停止、在线修改、变量强置、清除程序或固件升级入口；真机联调与下载权限完全归属现场工程师人工控制。
2. **联机 / 监控态 4 信号双层硬拦截**：探针实时联合检测宿主 `Com::IsComing()`、`Com::GetTask != 0`、`!Com::IsTask(0)` 与 `Com::IsOnlineEdit()`；只要处于联机、监控或在线修改态，**内存写入、编译、保存及离线写盘全部硬拦截**（即使传入 `force_disk=true` 也不放行）。
3. **离线双写锁保护**：只要检测到任何 CANopen Builder 实例正打开着目标 `.elcx`（含未挂探针或管理员实例），所有离线写盘动作自动拦截，防止磁盘覆盖与 IDE 内存冲突；实机模式默认 `save_disk=false`，最终落盘由工程师按 `Ctrl+S` 控制，离线写盘自动在 `.canopen_mcp_backups/` 生成时间戳快照备份。
4. **防闪退五重加固**：
   - **PE 指纹强校验**：挂载时校验 `CANopen Builder.exe` 时间戳指纹（`0x6895687E`），版本不匹配立即安全拒绝偏移调用；
   - **GUI 主线程同步串行**：所有文档/视图读写与编译均通过 `SendMessageW` 投递到宿主主线程串行执行，彻底杜绝多线程并发竞态；
   - **SEH 异常护盾与栈溢出恢复**：每条探针指令外包独立无析构帧 `__try/__except`，捕获异常时自动对 `EXCEPTION_STACK_OVERFLOW` 执行 `_resetstkoflw()` 恢复栈保护页并优雅返回错误码；
   - **RAII 全局状态回滚 + 正确逆序序列化**：`ScopedDwordRestore` 保证宿主序列化版本号异常自动复原，LD 并联汇合节点严格按宿主 `LoadNodeRecursive` 头插契约逆序序列化 `CJoint.ins`；
   - **安全热卸载**：通过 `WM_CB_PROBE_UNSUBCLASS` 在 GUI 主线程同步解绑子类化并等待在途请求引用计数归零，支持高频 `attach <-> eject` 热插拔零闪退。

---

## 仓库目录结构与开发自检

```text
CANopenBuilder_MCP/
├── plugin.json                 # Antigravity 插件清单 (v1.5.1)
├── mcp_config.json             # Antigravity MCP 服务配置
├── install.bat                 # 一键安装/同步到 Antigravity 插件目录
├── .codebuddy-plugin/plugin.json # WorkBuddy / Agent Plugins 1.0.0 插件清单
├── mcp.json                    # WorkBuddy 原生连接器配置 (${PLUGIN_ROOT})
├── ai.workbuddy/assets/icon.svg  # WorkBuddy 纯矢量插件图标
├── install_workbuddy.bat       # 一键校验并注册为 WorkBuddy 本地市场原生插件
├── requirements.txt            # 可选依赖说明 (Pillow)
├── LICENSE                     # MIT 开源许可证
├── assets/logo.svg             # Antigravity 插件图标
├── rules/AGENTS.md             # 自动生效的安全红线与极速步序规则
├── skills/canopen-builder-workflow/ # 双平台共享技能目录
│   ├── SKILL.md                # 内联高频模板与 6 条防冗余铁律
│   └── references/params_cheatsheet.md
├── server/                     # Python 标准库 MCP 服务端 + C++ x86 探针
│   ├── server.py               # MCP JSON-RPC 服务、严格参数校验、防空壳守卫与跨 Agent instructions
│   ├── elcx_codec.py           # .elcx 100% 比特无损离线编解码器
│   ├── ld_text_codec.py        # .ld 极简可读 DSL 编解码 + 548 官方库引脚自动补全校验
│   ├── cb_sync.py              # ST + LD 双向镜像同步与三方冲突检测
│   ├── cb_live.py              # 实机多实例管理、双写锁与 Named Pipe 客户端
│   ├── cb_manual.py            # 5 套官方 .lib (含ENUM) 解析器与 205MB 中文 CHM 全书目录提取器
│   ├── cb_analysis.py          # 工程静态体检、交叉引用与符号重命名
│   ├── ld_preview.py           # 离线梯形图 PNG 渲染器 (按需延迟加载 Pillow)
│   └── probe/                  # C++ x86 零重载进程内探针源码、构建脚本与预编译二进制
├── scripts/                    # 普通权限配置 / 单次启动 / 恢复默认权限批处理
└── tests/                      # 隔离环境全栈回归与 15 场景高强度防闪退压测套件
```

- **重新编译 x86 探针**（通过 `vswhere` 自动定位本机 Visual Studio `vcvars32.bat`）：
  ```bat
  server\probe\build_probe.bat
  ```
- **运行实机隔离回归与防闪退压测**（自动备份并恢复用户注册表 MRU 最近打开列表，测试产物隔离在已加入 `.gitignore` 的 `test_run/` 目录；通过 `CB_TEST_ELCX` 指定任意未加密测试 `.elcx` 样本）：
  ```bat
  python tests\test_v14_ld_sync.py
  python tests\test_v121_guards.py
  python tests\test_smoke_stress.py
  ```
