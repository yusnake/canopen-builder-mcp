# Delta CANopen Builder 6.10 MCP 参数速查表（v1.4，1 次读取覆盖全部 9 工具）

> **铁律**：严禁翻阅 `server/*.py` 源码或用终端 `python -c` 绕行；实机态传 `pid` 后**所有工具均可省略 `path`**，且 `live_sync=true` 时默认 `save_disk=false`（零盘操作、不冲掉 IDE 未保存改动，由工程师 `Ctrl+S` 落盘）。

---

## 一、5 条极速标准闭环（全部压缩至 1~2 步）

1. **1 步开局（新对话第 1 次）**
   ```json
   // cb_project — 自动锁唯一实例 + 直读实机拉取全部 ST(POU/*.st) 与 LD(LD/*.ld) + 缓存 _readonly/ 快照
   {"action": "sync_pull"}
   ```
   *(若多开实例会返回 `need_pid: true` 和实例列表，补传 `pid` 即可)*
2. **2 步改现有 ST 或 LD（红绿 Diff + 顺带补变量 + 原地重绘 + 静默编译）**
   - 第 1 步：`edit_file` 编辑 `src_mirror/POU/<目标>.st` 或 `src_mirror/LD/<目标>.ld`
   - 第 2 步：`cb_project`（可选直接顺带声明新变量，无需再拆 `cb_vars`！）
     ```json
     {
       "action": "sync_push", "pou": "MCP_梯形图PG演示", "pid": 4204, "compile_after": true,
       "local_vars": [{"name": "tofCool", "type": "TOF"}, {"name": "bCool", "type": "BOOL", "init": "FALSE"}]
     }
     ```
   *(双边冲突自动拦截，此时仅需 `cb_project(action="sync_pull", pou="...", pid=4204)` 单文件拉取合并)*
3. **1 步 4 合 1 原子新建 ST / LD（补全局变量 + 建 POU + 局部挂任务 + 静默编译）**
   ```json
   // cb_ld — 推荐用极简 ld_text DSL（自动按 536 官方库补全与校验全部引脚！）
   {
     "action": "create", "pid": 4204, "live_sync": true, "compile_after": true,
     "name": "PRG_新梯形图", "pou_type": "PRG", "task": "NewTask1",
     "global_table": "内部变量",
     "global_vars": [{"name": "bStart", "type": "BOOL", "init": "FALSE"}],
     "local_vars": [{"name": "ton1", "type": "TON"}, {"name": "bDone", "type": "BOOL", "init": "FALSE"}],
     "ld_text": "// Rung 1: 启停与定时\n( [ ] bStart | [ ] bDone ) -- [TON ton1 | IN:=bStart, PT:=T#2S => Q:bDone]\n"
   }
   ```
4. **1 步建 DUT 结构体 + 声明全局实例 + 静默编译**
   ```json
   // cb_vars
   {
     "action": "upsert_dut", "pid": 4204, "table": "工艺参数表", "name": "ST_Param", "kind": "STRUCT",
     "members": [{"name": "bEnable", "type": "BOOL", "init": "TRUE"}, {"name": "rSpeed", "type": "REAL", "init": "100.0"}],
     "global_table": "内部变量", "global_vars": [{"name": "gParam", "type": "ST_Param"}],
     "live_sync": true, "compile_after": true
   }
   ```
5. **1 步单梯级精修 / 单点替换 / 批量查官方库引脚**
   - `cb_ld`: `{"action": "update_rung", "pid": 4204, "pou": "主控LD", "index": 1, "ld_text": "...", "local_vars": [...], "live_sync": true, "compile_after": true}`
   - `cb_manual`: `{"action": "batch_symbols", "names": ["MC_Power", "MC_MoveAbsolute", "MC_Home", "TON"]}`

---

## 二、极简可读 `.ld` DSL 语法（用于 `src_mirror/LD/*.ld` 与 `cb_ld` 的 `ld_text`）
```text
// Rung 1: 启停自锁（并联用 ( A | B )，串联用 --）
( [ ] bStart | [ ] bRunning ) -- [/] bStop -- [/] bFault -- ( ) bRunning

// Rung 2 [LBL_LOOP]: 2秒节拍定时（官方库指令盒只写用到的引脚，后台自动补全 EN/ENO/ET 并强校验拼写）
[ ] bRunning -- [/] bDone -- [TON tonCycle | IN:=bRunning, PT:=T#2S => Q:bDone]

// Rung 3 (COMMENTED): 上升沿并联双线圈（触点 [ ] [/] [P] [N]；线圈 ( ) (S) (R) (/) (P) (N)）
[ ] gParam.bEnable -- [P] bDone -- ( (S) bStepDone | (R) bResetCnt )

// Rung 4: 跳转 / 内嵌ST / 空梯级 / 手工复杂支路自动无损保底
[N] bRunning -- >> LBL_END
[ ] bRunning -- [ST]
iCnt := iCnt + 1;
[/ST]
@EMPTY
@RAW {...}
```

---

## 三、全部 9 个工具与嵌套参数速查

### 1. `cb_project`
- `action`: `"sync_pull" | "sync_diff" | "sync_push" | "info" | "check" | "templates" | "create" | "watch_read" | "watch_write"`
- 常用参数：`pid`, `path`(实机可省；离线建工程必填目标 `.elcx` 路径), `device`(建工程模板机型如 `"DVP15MC11T"`), `project_name`, `pou`(单 ST/LD POU 过滤), `local_vars`, `global_table`, `global_vars`(支持 `sync_push` 顺带补变量并自动建用户表), `watch1` / `watch2`(`watch_write` 监视表达式数组，仅传单表时自动保留另一表), `include_snapshots`(默认 `true`, 落盘于 `src_mirror/_readonly/`), `compile_after`(默认 `true`), `force`(默认 `false`), `save_disk`(实机默认 `false`), `open_tab`(默认 `false`)
- 提示：`check` 返回已内置完整工程 `summary`（POU/任务/全局表/DUT 清单），离线验收无需再重复调 `info`。

### 2. `cb_vars`（全对象直读实机内存 + 免关标签原地刷新）
- `action`: `"list_tables" | "read_global" | "upsert_global" | "delete_global" | "read_local" | "upsert_local" | "read_dut" | "upsert_dut"`
- 常用参数：`pid`, `path`(可省), `table`, `pou`, `vars[]`, `global_table`, `global_vars`(`upsert_dut` 顺带建全局实例), `live_sync`, `compile_after`, `replace_all`, `create_table`, `open_tab`
- **`vars[]` 元素**：`{"name": "bStart", "type": "BOOL", "scope": 0, "address": "", "init": "FALSE", "comment": "说明", "retain": false, "const": false}`
  - `scope`: `0`/`"VAR_GLOBAL"`、`1`/`"VAR_INPUT"`、`2`/`"VAR_OUTPUT"`、`3`/`"VAR_IN_OUT"`、`4`/`"VAR"`。
- **`upsert_dut` 的 `members[]`**：`[{"name": "fSpeed", "type": "REAL", "init": "0.0", "comment": "速度"}]`，`kind`: `"STRUCT" | "ENUM"`。

### 3. `cb_st`
- `action`: `"list" | "read" | "write" | "replace" | "create" | "delete"`
- 常用参数：`pou` / `name`(`create`), `code`(ST 正文，**注意不是 `body`**，默认禁止空正文；需空程序显式传 `allow_empty=true`), `target` / `replacement`(`replace`), `local_vars`, `global_table`, `global_vars`, `task`(`create`), `live_sync`, `compile_after`, `open_tab`。
- 实机态下 `list`/`read`/`replace` 均直读实机内存；`write`/`replace`/`create` 均支持顺带补变量与静默编译并自动同步 `src_mirror/POU/*.st`。

### 4. `cb_ld`
- `action`: `"list" | "read" | "write_rungs" | "append_rung" | "update_rung" | "create" | "preview_png"`
- 实机态下 `list`/`read` 均直读实机内存；全部写操作均支持 `ld_text`（推荐）或 `rungs[]`/`stages[][]`、支持顺带 `local_vars` + `global_table`/`global_vars` + `compile_after=true`，并自动同步 `src_mirror/LD/*.ld` 与原生全梯级重排刷新。
- **声明式 `rungs[]` 指令盒零猜参写法**：
  ```json
  {"type": "inst", "func": "CTU", "inst": "ctu1", "inputs": {"CU": "bDone", "PV": "10"}, "outputs": {"Q": "bFull", "CV": "udiCnt"}}
  ```
  *(后台按 536 官方 `.lib` 自动补全 `EN("???")`、`ENO("")` 及全部未连引脚并校验拼写；仍向下兼容 `in_pins`/`out_pins` 列表)*

### 5. `cb_tasks`
- `action`: `"list" | "update" | "set_pous"`（`list` 直读实机内存；改写仅局部刷新任务分支 `task_incremental=true`，支持 `add_pous`/`remove_pous`/`compile_after`）。

### 6. `cb_motion`
- `action`: `"list" | "read_cam" | "update_cam_points" | "read_cnc" | "write_cnc"`
- 常用参数：`name`(CAM/CNC 名), `gcode` / `comment`(`write_cnc`), `points[]`(`update_cam_points`: `[{"master_pos": 0.0, "slave_pos": 0.0, "slave_vel": 0.0, "slave_acc": 0.0, "curve_type": 0}]`)。

### 7. `cb_xref`
- `action`: `"xref" | "rename"`
- 常用参数：`xref` 用 `symbol`（加可选 `max_hits`）；`rename` 用 `old_name` / `new_name` / `dry_run`（默认 `dry_run=true` 先预览影响清单，确认后再 `dry_run=false` 落盘，自动联动 GVL/ST/LD/Watch）。

### 8. `cb_manual`
- `action`: `"search_symbols" | "symbol_detail" | "batch_symbols" | "search_topics" | "read_topic"`
- 常用参数：`names`(批量查多个 FB/FC/STRUCT/ENUM，如 `["MC_MoveAbsolute","MC_Buffer_Mode"]`), `query`(`search_symbols`/`search_topics` 关键词，覆盖 960+ 章节含 BufferMode/ErrorID/ST语法/EDGEPOS), `topic`(`read_topic` 主题名或 `search_topics` 返回的精确 `html_path`，同名不同机型页直接传 `html_path` 消歧), `lib`(`"Standard" | "MC" | "Standard_Ext" | "MC_Ext" | "Communication"`), `kind`(`"FB" | "FC" | "STRUCT" | "ENUM"`), `max_chars`(默认 `6000`)。

### 9. `cb_live`
- `action`: `"instances" | "launch" | "status" | "attach" | "eject" | "open_pou" | "read_st" | "write_st" | "compile" | "save" | "screenshot"`

---

## 四、台达 CANopen Builder 6.10 实战避坑与安全红线
- **边沿检测**：ST 中用 `EDGEPOS(x)` / `EDGENEG(x)`，务必在 `IF` 外每周期无条件执行，防短路漏沿。
- **定时器**：ST 标准写法 `ton1(EN := TRUE, IN := bCond, PT := T#500MS);`；LD 用 `[TON ton1 | IN:=bCond, PT:=T#500MS => Q:bOut]`。
- **官方引脚拼写陷阱**：例如 `MC_MoveAbsolute` 官方库输入引脚拼写为 `ContinousUpdate`（缺一个 `u`），使用 `inputs`/`outputs` 字典或 `.ld` DSL 时会自动强校验并给出官方列表。
- **权限、监控与双写红线**：普通权限（`~ RUNASINVOKER`）运行软件；联机/监控态 4 信号硬拦截一切写入/编译/保存；IDE 打开工程时离线写盘自动双写拦截。
