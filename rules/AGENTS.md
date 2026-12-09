# Delta CANopen Builder 插件安全与工程规则

以下规则在 `canopen-builder` 插件启用期间自动生效，适用于所有台达 CANopen Builder 6.10（`.elcx`，含 `DVP15MC` / `DVP50MC` / `AS5xx` / `AHxxEMC`）开发任务：

1. **严格离线、监控硬拦截与双写锁红线**：
   - 严禁触发任何真机下载、上传、联机、运行、停止、在线修改、变量强置、清除程序、恢复出厂或固件升级操作；真机联调与下载权限完全归属工程师人工控制。
   - **监控/联机态双层硬拦截**：探针联合检测 `Com::IsComing()`、`Com::GetTask != 0`、`!Com::IsTask(0)` 与 `Com::IsOnlineEdit()`，只要处于联机、监控、调试、下载/上传或在线修改态，**实机内存写入、F7 编译、Ctrl+S 保存及离线写盘全部硬拦截**（即使 `force_disk=true` 也不放行）。
   - **离线双写锁保护**：只要检测到任何 CANopen Builder 实例正打开着目标 `.elcx`（即使未挂探针或管理员实例），所有离线写盘操作自动拦截，防止与 IDE 内存冲突；此时应改用实机零重载模式（`live_sync=true, save_disk=false`）或先在 IDE 关闭工程。
   - 严禁破解或篡改 `CAuthorityManager` 权限保护块，严禁修改安装目录中的任何原生文件。
2. **1 步开局锁死与禁空转查询铁律**：
   - 新对话首轮直接调 `cb_project(action="sync_pull")`（可与读 `SKILL.md` 并行）自动锁唯一普通权限实例并拉取全部 ST（`src_mirror/POU/*.st`）、全部 LD（`src_mirror/LD/*.ld`）及表/任务清单；多开实例时必须显式传 `pid` 防串台；**锁定 `pid` 后整对话复用且全部 `cb_*` 省略 `path`，严禁重复调 `instances`/`status`/`list`/`sync_pull`**。
   - 若目标实例 `accessible=false (err=5)`，提示工程师以普通权限（`~ RUNASINVOKER`）重开，绝不提权绕过。
3. **极致压缩闭环、单次尾编译与不抢焦点铁律**：
   - **改现有 ST 或 LD（2 步，能合一绝不拆步）**：`edit_file` 编辑 `src_mirror/POU/<目标>.st` 或 `src_mirror/LD/<目标>.ld` 出红绿 Diff → **直接单次 `cb_project(action="sync_push", pou="<目标>", pid=..., local_vars=[...], global_vars=[...], compile_after=true)`**（严禁在中间多插 `sync_diff` 或拆调 `cb_vars`；仅报 `blocked_by_conflict` 时才单文件 `sync_pull(pou=...)`）。
   - **单点快改/建 DUT/建 POU（均 1 步）**：`cb_st(create/write/replace)`、`cb_ld(create/write_rungs/append_rung/update_rung)`、`cb_vars(upsert_dut)` 均支持顺带 `global_table`/`global_vars`、`local_vars`、`live_sync=true, pid=...`；LD 指令盒直接用极简 `ld_text` DSL 或 `inputs`/`outputs` 字典（自动按 536 官方库补全并强校验引脚，无需先查常用指令引脚）。
   - **单次尾编译与依赖串行**：一次任务含多个有依赖的写入（如先建 DUT 再改 ST/LD 引用它）时，**严禁并行乱序调用**，且前序步骤一律 `compile_after=false`，仅最后 1 步传 `compile_after=true` 避免重复编译；默认 `open_tab=false`、`save_disk=false` 不抢用户前台标签。
   - 每次修改必须汇报明确 Error/Warning 计数，最终由工程师 `Ctrl+S` 或确认后 `cb_live(action="save")` 落盘。
4. **按需查手册、重构先预览**：
   - 仅不确定选型、参数语义或 ST 运动控制/通讯用法时调 `cb_manual(action="batch_symbols", names=[...])` / `read_topic`（常规 LD 官方指令盒引脚已由后台自动补全与校验）；
   - 全工程符号重命名（`cb_xref(action="rename")`）必须先 `dry_run=true` 确认后再落盘。
5. **内联优先、零翻源码与禁止终端旁路铁律**：
   - 日常 90% 高频操作直接按 `SKILL.md` 内联模板执行，仅涉及 CAM/CNC/交叉引用/模板建工程时按需读 1 次 `references/params_cheatsheet.md`；
   - **严禁定位、搜索、阅读插件底层 `server/*.py` 源码，也严禁在终端通过 `python -c` 导入 `server/*.py` 或直连读写 `.elcx`**；所有工程操作一律通过 9 个标准 `cb_*` MCP 工具完成。
