---
name: canopen-builder-workflow
description: 台达 CANopen Builder 6.10 (.elcx) 全栈零闪动 PLC 开发工作流 v1.5：1步开局双语拉取(ST+LD)、2步红绿Diff改码并顺带补变量与静默编译、1步4合1新建ST/LD(548官方库自动补引脚)、1步建DUT+全局实例、单次尾编译与防冗余步序铁律。当用户提到台达 CANopen Builder、.elcx 工程、DVP15MC/DVP50MC/AS5xx/AHxxEMC、ST/LD 编程、PLC 轴控/状态机或 cb_* 连接器工具时使用。
---

# Delta CANopen Builder 6.10 极速开发工作流 v1.5

> 本技能依赖 `canopen-builder-mcp` 连接器（9 大 `cb_*` 工具）。日常 90% 高频操作直接按下方内联模板执行，**无需额外先读 `params_cheatsheet.md`**；仅涉及 `cb_motion`(CAM/CNC)、`cb_xref`、`cb_tasks` 详细参数或模板建工程时，再读 1 次 [params_cheatsheet.md](references/params_cheatsheet.md)。严禁翻看 `server/*.py` 或用终端脚本旁路；严禁猜测参数名（如 `cb_st` 正文为 `code` 非 `body`）。

## 1. 极速步序模板（压至物理极限）

### ① 1 步开局（全对话仅第 1 轮，可与读本 Skill 并行）
```json
// cb_project — 禁先调 instances/status；自动锁唯一 pid + 拉全量 ST(POU/*.st) 与 LD(LD/*.ld) + 返 tasks/gvl_tables/dut_tables
{"action": "sync_pull"}
```
- 锁定 `pid` 后**整对话复用且全部 `cb_*` 省略 `path`**；后续轮次**禁重复 `sync_pull`**（全部写工具已自动联动 `src_mirror` 与基线哈希）。

### ② 2 步改现有 ST 或 LD（红绿 Diff + 合一补变量 + 静默编译）
1. `edit_file` 修改 `src_mirror/POU/<目标>.st` 或 `src_mirror/LD/<目标>.ld`；
2. 单次 `cb_project`（**禁在中间插 `sync_diff`**；需新变量直接合一传入，**禁拆调 `cb_vars`**）：
```json
{
  "action": "sync_push", "pou": "<目标>", "pid": 36552, "compile_after": true,
  "local_vars": [{"name": "ton1", "type": "TON"}],
  "global_table": "内部变量", "global_vars": [{"name": "bFlag", "type": "BOOL", "init": "FALSE"}]
}
```
- 仅报 `blocked_by_conflict` 时才单文件 `cb_project(action="sync_pull", pou="<目标>", pid=...)` 合并。
- 若仅需极小单点改动且不必看整文件 Diff，可直接 **1 步直达**：`cb_st(action="replace", ...)` 或 `cb_ld(action="update_rung", index=k, ld_text=..., local_vars=..., live_sync=true, compile_after=true)`。

### ③ 1 步 4 合 1 原子新建 ST / LD
```json
// cb_st(create) 传 code；cb_ld(create) 优先传极简 ld_text（自动按 536 官方库补全并校验全部引脚）
{
  "action": "create", "pid": 36552, "live_sync": true, "compile_after": true,
  "name": "PRG_新工艺", "folder": "", "pou_type": "PRG", "task": "NewTask1",
  "global_table": "内部变量", "global_vars": [{"name": "bRun", "type": "BOOL", "init": "FALSE"}],
  "local_vars": [{"name": "ton1", "type": "TON"}, {"name": "bDone", "type": "BOOL", "init": "FALSE"}],
  "ld_text": "// Rung 1: 启停定时\n( [ ] bRun | [ ] bDone ) -- [TON ton1 | IN:=bRun, PT:=T#2S => Q:bDone]\n"
}
```

### ④ 1 步建 DUT 结构体 + 顺带声明全局实例
```json
// cb_vars — 禁拆成 upsert_dut + upsert_global 两轮
{
  "action": "upsert_dut", "pid": 36552, "table": "工艺参数", "name": "ST_Cfg", "kind": "STRUCT",
  "members": [{"name": "bEnable", "type": "BOOL", "init": "TRUE"}, {"name": "rVel", "type": "REAL", "init": "100.0"}],
  "global_table": "内部变量", "global_vars": [{"name": "gCfg", "type": "ST_Cfg"}],
  "live_sync": true, "compile_after": true
}
```

## 2. 极简 `.ld` 语法与 ST 避坑速记（覆盖 99% 高频场景）
- **触点 / 线圈 / 跳转**：`[ ]`常开、`[/]`常闭、`[P]`上升沿、`[N]`下降沿；`( )`普通、`(S)`置位、`(R)`复位、`(/)`取反；并联双线圈 `( (S) a | (R) b )`；`>> LBL`跳转
- **串联 / 并联 / 特殊**：串联 `--`，并联 `( A | B )`；空梯级 `@EMPTY`；内嵌 ST `[ST] ... [/ST]`；复杂手画支路保留 `@RAW {...}` 勿动
- **指令盒（零猜参）**：`[FUNC inst | In1:=v1, In2:=v2 => Out1:var1]`；台达 FB 左侧能流默认接 `EN`，`TON`/`TOF`/`CTU` 等仍需显式写 `IN:=...` / `CU:=...`（前级已由触点控能流时可写条件变量或 `IN:=TRUE`）
- **免查引脚**：548 个官方 `.lib` 符号（含 FB/FC/STRUCT/ENUM）后台自动补 `EN("???")`/`ENO("")` 与空引脚并强校验拼写；**仅不确定选型、枚举值或参数含义时**才调 `cb_manual(batch_symbols)`。
- **台达 ST 3 条必守**：`EDGEPOS(x)`/`EDGENEG(x)` 必须放 `IF` 外每周期无条件执行；调用 FB 显式传 `EN := TRUE`；引脚名以 `.lib` 官方拼写为准（如 `MC_MoveAbsolute` 为 `ContinousUpdate`，CHM 手册偶有笔误）。
- **离线从零建工程提示**：`cb_project(create, device="DVP15MC11T", path=...)` 模板默认主任务常为 `NewTask1`，顺带写 `global_vars` 会自动建用户全局表；`cb_project(check)` 已内置完整工程 `summary`，无需再额外调 `info`。

## 3. 防冗余步序 6 条铁律
1. **单次尾编译 + 依赖严禁并行**：同一轮任务跨多步写入（如先 `upsert_dut` 再改 ST/LD 引用该结构体）时，**必须按依赖顺序串行调用**，前序步骤一律 `compile_after=false`，仅最后 1 步 `compile_after=true`，杜绝双编译耗时与依赖竞态。
2. **禁空转查询**：`sync_pull` 已返回 `pous`/`ld_pous`/`tasks`/`gvl_tables`/`dut_tables`，禁再调 `list`/`list_tables`/`status`；`edit_file` 后直接 `sync_push`，禁多插 1 轮 `sync_diff`。
3. **能合一绝不拆步**：改 ST/LD 顺带补变量走 `local_vars`/`global_vars`；建 DUT 顺带声明变量走 `upsert_dut` 的 `global_vars`；微调单梯级走 `cb_ld(update_rung)`。
4. **不抢前台焦点**：默认 `open_tab=false`、`save_disk=false`，不主动调 `open_pou` 或 `screenshot`（仅用户要求展示或排查显示异常时调用）。
5. **安全红线**：监控/联机态 4 信号硬拦截写入/编译/保存；严禁任何下载/联机/强置操作；重构重命名先 `cb_xref(rename, dry_run=true)`。
6. **闭环验收**：汇报明确 Error/Warning 计数，最终落盘由工程师在 CANopen Builder 按 `Ctrl+S`（或明确确认后 `cb_live(save)`）。
