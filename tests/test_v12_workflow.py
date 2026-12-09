# -*- coding: utf-8 -*-
"""
CANopen Builder MCP v1.2.0 极速压缩工作流全链路实机验收测试（隔离副本，自动恢复 MRU）。
通过标准 JSON-RPC tools/call 入口实测：
1. 多开防串台拦截 + 1步开局 sync_pull（免传 path）
2. 4合1原子 cb_st(create)（全局变量 + 增量建POU + 挂任务 + F7编译，免传 path，零盘操作）
3. 实机内存叠加态 Live Shadow Overlay 累加准确性（连续不落盘改全局/局部变量不互相覆盖）
4. cb_st(read/replace) 实机内存优先读取与修改 + compile_after
5. 4合1原子 cb_ld(create) + 叠加态 append_rung + F7编译
6. cb_manual(batch_symbols) 1步批量查多条运动控制 FB 引脚
7. 2步 src_mirror 改码 -> sync_push(compile_after=true) + 原生 Ctrl+S 无损落盘验收
"""
import json
import os
import shutil
import subprocess
import sys
import time
import winreg

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "server")))
import cb_live
import elcx_codec as ec
import server

TEST_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "test_run"))
SRC = os.environ.get("CB_TEST_ELCX") or os.path.join(TEST_DIR, "live_verify_noauth.elcx")
DST = os.path.join(TEST_DIR, "v12_workflow.elcx")
MIRROR_DIR = os.path.join(TEST_DIR, "src_mirror")
MRU_BAK = os.path.join(TEST_DIR, "mru_backup.json")
MRU_KEY = r"Software\Delta Industrial Automation\Delta CANopen Builder\Recent File List"


def call_tool(name: str, args: dict):
    t0 = time.perf_counter()
    resp = server.handle_rpc_request({
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": name, "arguments": args},
    })
    ms = (time.perf_counter() - t0) * 1000.0
    res = resp["result"]
    txt = res["content"][0]["text"]
    if res.get("isError"):
        raise RuntimeError(f"Tool {name} failed ({ms:.0f}ms): {txt}")
    return json.loads(txt), ms, len(txt)


def restore_mru():
    if not os.path.isfile(MRU_BAK):
        return
    bak = json.load(open(MRU_BAK, "r", encoding="utf-8"))
    try:
        key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, MRU_KEY, 0, winreg.KEY_ALL_ACCESS)
        i = 0
        names = []
        while True:
            try:
                names.append(winreg.EnumValue(key, i)[0])
                i += 1
            except OSError:
                break
        for nm in names:
            winreg.DeleteValue(key, nm)
        for k, v in bak.items():
            winreg.SetValueEx(key, k, 0, winreg.REG_SZ, v)
        winreg.CloseKey(key)
        print("[CLEANUP] User MRU restored.")
    except Exception as e:
        print("[WARN] restore_mru:", e)


def main():
    shutil.copy2(SRC, DST)
    if os.path.isdir(MIRROR_DIR):
        shutil.rmtree(MIRROR_DIR, ignore_errors=True)
    disk_bytes_before = open(DST, "rb").read()
    pid = None
    try:
        print("[0] Launching isolated CANopen Builder 6.10...")
        lres = cb_live.launch_ide(DST, wait_seconds=15.0)
        pid = lres["pid"]
        # 等待冷启动加载完 .elcx 工程
        for _ in range(20):
            time.sleep(0.5)
            st0 = cb_live.live_status(pid)
            if st0.get("ok") and st0.get("project_open") and st0.get("project_path"):
                break

        # 1. 多实例防串台 + 1步开局 sync_pull（免传 path）
        print("[1] Testing multi-instance guard & 1-step sync_pull (no path)...")
        insts = cb_live.list_instances()
        if len([i for i in insts if i.get("accessible")]) > 1:
            g_res, _, _ = call_tool("cb_project", {"action": "sync_pull"})
            assert not g_res["ok"] and g_res.get("need_pid") is True, f"Expected need_pid guard: {g_res}"
            print("    Multi-instance guard OK (need_pid=True)!")

        pull_res, pull_ms, pull_sz = call_tool("cb_project", {"action": "sync_pull", "pid": pid})
        assert pull_res["ok"] and pull_res["live_pid"] == pid
        assert "tasks" in pull_res and "gvl_tables" in pull_res
        print(f"    1-step sync_pull: {pull_ms:.1f}ms, {pull_sz} chars, exported={pull_res['exported_count']}, tasks={pull_res['tasks']}")

        # 2. 1步 4合1 原子新建 ST（免传 path，补全局变量 + 增量建POU + 局部挂任务 + F7编译，且不写磁盘）
        print("[2] Testing 1-step 4-in-1 cb_st(create) (no path, zero disk write)...")
        st_res, st_ms, st_sz = call_tool("cb_st", {
            "action": "create",
            "pid": pid,
            "live_sync": True,
            "compile_after": True,
            "name": "Atomic_ST_V12",
            "comment": "v1.2四合一原子新建ST",
            "global_table": "全局变量",
            "global_vars": [
                {"name": "bV12Run", "type": "BOOL", "init": "FALSE", "comment": "v12运行"},
                {"name": "iV12Cnt", "type": "DINT", "init": "0", "comment": "v12计数"},
            ],
            "local_vars": [
                {"name": "iStepV12", "type": "INT", "scope": "VAR", "init": "0", "comment": "步号"},
            ],
            "code": "IF bV12Run THEN\r\n    iStepV12 := 10;\r\n    iV12Cnt := iV12Cnt + 1;\r\nEND_IF;\r\n",
            "task": "NewTask1",
        })
        assert st_res["ok"]
        assert st_res["global_vars"]["ok"]
        assert st_res["live_sync"]["ok"] and st_res["live_sync"]["tree_incremental"] is True
        assert st_res["task_attach"]["ok"] and st_res["task_attach"]["live_sync"]["task_incremental"] is True
        assert st_res["compile"]["compile_ok"] is True and st_res["compile"]["error_count"] == 0
        assert "lines" not in st_res["compile"], "clean compile should omit redundant lines"
        assert open(DST, "rb").read() == disk_bytes_before, "disk .elcx should be untouched when save_disk omitted in live mode"
        print(f"    4-in-1 cb_st(create): {st_ms:.0f}ms, {st_sz} chars, compile={st_res['compile']['summary']}")

        # 3. 验证实机内存叠加态（Live Shadow Overlay）：连续不落盘改全局/局部变量绝不互相冲掉
        print("[3] Testing Live Shadow Overlay accumulation (global + local on unsaved live POU)...")
        gv2, _, _ = call_tool("cb_vars", {
            "action": "upsert_global", "pid": pid, "live_sync": True,
            "table": "全局变量",
            "vars": [{"name": "bV12Aux", "type": "BOOL", "init": "FALSE", "comment": "第二次累加变量"}],
        })
        assert gv2["ok"]
        lv2, _, _ = call_tool("cb_vars", {
            "action": "upsert_local", "pid": pid, "live_sync": True,
            "pou": "Atomic_ST_V12",
            "vars": [{"name": "iLocalV12Extra", "type": "INT", "init": "0", "comment": "累加局部变量"}],
        })
        assert lv2["ok"] and lv2["var_count"] == 2, f"Expected 2 accumulated local vars: {lv2}"
        # 用 cb_st(replace) 直接改实机未落盘的新建 POU，同时引用第1次和第2次累加的所有变量并 F7 编译！
        rep_res, rep_ms, _ = call_tool("cb_st", {
            "action": "replace", "pid": pid, "live_sync": True, "compile_after": True,
            "pou": "Atomic_ST_V12",
            "target": "iV12Cnt := iV12Cnt + 1;",
            "replacement": "iV12Cnt := iV12Cnt + 1;\r\n    IF bV12Aux THEN iLocalV12Extra := iStepV12; END_IF;",
        })
        assert rep_res["ok"] and rep_res["compile"]["compile_ok"] is True, f"Overlay compile failed: {rep_res}"
        print(f"    Overlay + live replace + F7: {rep_ms:.0f}ms, 0 errors (all accumulated global & local vars preserved!)")

        # 4. 1步 4合1 原子新建 LD + 叠加态 append_rung + F7编译（免传 path）
        print("[4] Testing 1-step 4-in-1 cb_ld(create) + overlay append_rung...")
        ld_res, ld_ms, _ = call_tool("cb_ld", {
            "action": "create", "pid": pid, "live_sync": True, "compile_after": True,
            "name": "Atomic_LD_V12",
            "task": "NewTask1",
            "rungs": [{
                "comment": "v12原子新建梯级1",
                "stages": [
                    [{"type": "contact", "var": "bV12Run", "mode": "NO"}],
                    [{"type": "coil", "var": "bV12Aux", "mode": "NORMAL"}],
                ],
            }],
        })
        assert ld_res["ok"] and ld_res["live_sync"]["tree_incremental"] is True
        assert ld_res["task_attach"]["live_sync"]["task_incremental"] is True
        assert "Atomic_ST_V12" in ld_res["task_attach"]["pous"] and "Atomic_LD_V12" in ld_res["task_attach"]["pous"]
        assert ld_res["compile"]["compile_ok"] is True
        ap_res, _, _ = call_tool("cb_ld", {
            "action": "append_rung", "pid": pid, "live_sync": True, "compile_after": True,
            "pou": "Atomic_LD_V12",
            "rungs": [{
                "comment": "v12叠加追加梯级2",
                "stages": [
                    [{"type": "contact", "var": "bV12Aux", "mode": "NO"}],
                    [{"type": "coil", "var": "bV12Run", "mode": "NORMAL"}],
                ],
            }],
        })
        assert ap_res["ok"] and ap_res["rung_count"] == 2 and ap_res["compile"]["compile_ok"] is True
        print(f"    4-in-1 cb_ld(create) ({ld_ms:.0f}ms) + overlay append_rung -> 2 rungs, 0 errors!")

        # 5. 1步批量查系统库指令引脚
        print("[5] Testing 1-step cb_manual(batch_symbols)...")
        man_res, man_ms, _ = call_tool("cb_manual", {
            "action": "batch_symbols",
            "names": ["MC_Power", "MC_MoveAbsolute", "MC_Home", "TON"],
        })
        assert man_res["ok"] and man_res["count"] == 4 and not man_res["missing"]
        print(f"    batch_symbols (4 FBs): {man_ms:.1f}ms, found={list(man_res['symbols'].keys())}")

        # 6. 2步 src_mirror 改码 -> sync_push(compile_after=true)（免传 path）
        print("[6] Testing 2-step edit_file -> sync_push(no path, compile_after=true)...")
        st_fp = os.path.join(MIRROR_DIR, "POU", "轴控.st")
        orig_txt = open(st_fp, "r", encoding="utf-8").read()
        with open(st_fp, "w", encoding="utf-8", newline="\n") as f:
            f.write("// [V12_2STEP_PUSH_OK]\n" + orig_txt)
        push_res, push_ms, push_sz = call_tool("cb_project", {
            "action": "sync_push", "pid": pid, "pou": "轴控", "compile_after": True,
        })
        assert push_res["ok"] and push_res["pushed_count"] == 1
        assert push_res["compile"]["compile_ok"] is True
        print(f"    sync_push + F7: {push_ms:.0f}ms, {push_sz} chars, {push_res['compile']['summary']}")

        # 7. 原生 Ctrl+S 落盘 + 100% 字节无损往返校验 + 安全卸载
        print("[7] Native Ctrl+S save + byte-exact verification + EJECT...")
        sv, _, _ = call_tool("cb_live", {"action": "save", "pid": pid})
        assert sv["ok"]
        time.sleep(1.0)
        raw_saved = open(DST, "rb").read()
        saved_prj = ec.ElcxProject.load(DST)
        assert saved_prj.to_bytes() == raw_saved
        saved_pous = {p["name"] for p in saved_prj.list_pous()}
        assert "Atomic_ST_V12" in saved_pous and "Atomic_LD_V12" in saved_pous
        assert len(saved_prj.find_pou_node("Atomic_LD_V12")["pou"]["body"]) == 2
        assert "Atomic_ST_V12" in saved_prj.taskgro["tasks"][0]["pous"]
        assert "Atomic_LD_V12" in saved_prj.taskgro["tasks"][0]["pous"]
        ej, _, _ = call_tool("cb_live", {"action": "eject", "pid": pid})
        assert ej["ok"]
        print("=== ALL 7 v1.2.0 COMPRESSED WORKFLOW TESTS PASSED! ===")
    finally:
        if pid:
            subprocess.run(["taskkill", "/F", "/PID", str(pid)], capture_output=True)
        if os.path.isdir(MIRROR_DIR):
            shutil.rmtree(MIRROR_DIR, ignore_errors=True)
        restore_mru()


if __name__ == "__main__":
    main()
