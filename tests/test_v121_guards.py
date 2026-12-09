# -*- coding: utf-8 -*-
"""
CANopen Builder MCP v1.2.1 安全与准确率专项实机验收（隔离副本，自动恢复 MRU）：
1. 离线双写锁硬拦截（未挂探针前即能按窗口标题/IPC拦截所有离线写盘动作）
2. 监控/联机 4 信号探针状态上报（online / com_task / com_coming / online_edit）
3. 全对象实机内存直读（READ_GLOBAL_VARS / READ_LOCAL_VARS / READ_TASK / READ_LD）
   + 模拟工程师手改全局变量未保存时，MCP 追加变量绝不冲掉未保存手改！
4. cb_st(create / replace) 自动同步 src_mirror 镜像与基线哈希（零误报冲突）
5. 关闭 IDE 后离线写盘恢复放行 + 100% 字节级无损校验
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
DST = os.path.join(TEST_DIR, "v121_guards.elcx")
MIRROR_DIR = os.path.join(TEST_DIR, "src_mirror")
MRU_BAK = os.path.join(TEST_DIR, "mru_backup.json")
MRU_KEY = r"Software\Delta Industrial Automation\Delta CANopen Builder\Recent File List"


def call_tool_raw(name: str, args: dict):
    resp = server.handle_rpc_request({
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": name, "arguments": args},
    })
    res = resp["result"]
    txt = res["content"][0]["text"]
    return not res.get("isError", False), txt


def call_tool(name: str, args: dict):
    ok, txt = call_tool_raw(name, args)
    if not ok:
        raise RuntimeError(f"Tool {name} failed: {txt}")
    return json.loads(txt)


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
    pid = None
    try:
        print("[0] Launching isolated CANopen Builder 6.10 (NO probe attached yet)...")
        lres = cb_live.launch_ide(DST, wait_seconds=15.0)
        pid = lres["pid"]
        # 等待主窗口标题显示 .elcx 路径（此时故意不挂载探针！）
        for _ in range(25):
            time.sleep(0.4)
            inst = cb_live.find_open_instance_for_path(DST)
            if inst:
                break
        assert inst and inst["pid"] == pid and not inst["probe_attached"], f"Expected open unprobed instance: {inst}"
        print(f"    Detected open instance BEFORE probe attach: pid={pid}, title_path={inst.get('project_path')}")

        # 1. 未挂探针状态下的离线双写拦截验证
        print("[1] Verifying offline dual-write guard while IDE is open (unprobed)...")
        blocked_cases = [
            ("cb_vars", {"action": "upsert_dut", "path": DST, "name": "ST_GuardTest", "members": [{"name": "a", "type": "BOOL"}]}),
            ("cb_motion", {"action": "write_cnc", "path": DST, "name": "CNC_Guard", "gcode": "G00 X10"}),
            ("cb_st", {"action": "delete", "path": DST, "pou": "轴控"}),
            ("cb_st", {"action": "write", "path": DST, "pou": "轴控", "code": "// bad", "save_disk": True}),
            ("cb_project", {"action": "create", "path": DST, "device": "DVP50MC"}),
        ]
        for tname, targs in blocked_cases:
            ok, txt = call_tool_raw(tname, targs)
            assert not ok and "双写保护拦截" in txt, f"Expected dual-write block for {tname}/{targs['action']}, got ok={ok}, txt={txt[:200]}"
        print(f"    [PASS] All {len(blocked_cases)} offline disk-write paths cleanly blocked while IDE has .elcx open!")

        # 2. 挂载新版探针并验证 4 信号监控态上报
        print("[2] Attaching v1.2.1 probe & checking 4-signal online/monitor telemetry...")
        ping = cb_live.ensure_probe(pid)
        assert ping["ok"] and ping["online"] is False and ping["com_task"] == 0 and ping["com_coming"] is False and ping["online_edit"] is False
        st = cb_live.live_status(pid)
        assert st["ok"] and st["online"] is False and st["com_task"] == 0 and st["com_coming"] is False
        print(f"    [PASS] PING & STATUS 4-signal telemetry: online={ping['online']}, com_task={ping['com_task']}, com_coming={ping['com_coming']}, online_edit={ping['online_edit']}")

        # 3. 实机内存直读验证（含“模拟工程师未保存手改不被冲掉”测试！）
        print("[3] Verifying live memory direct-read (GVL / Local / Task / LD) + unsaved manual edit preservation...")
        rg0 = call_tool("cb_vars", {"action": "read_global", "pid": pid, "table": "全局变量"})
        assert rg0["source"] == "live_memory" and rg0["var_count"] > 0
        rl0 = call_tool("cb_vars", {"action": "read_local", "pid": pid, "pou": "轴控"})
        assert rl0["source"] == "live_memory"
        rt0 = call_tool("cb_tasks", {"action": "list", "pid": pid})
        assert rt0["source"] == "live_memory" and len(rt0["tasks"]) >= 1

        # 模拟“工程师在 IDE 里自己手加了一个 bEngineerManualUnsaved 变量（没按 Ctrl+S，且绕过 server.py 叠加态）”
        raw_gvl = cb_live.live_read_global_vars(pid, "全局变量")
        raw_gvl["vars"].append({
            "scope": 0, "name": "bEngineerManualUnsaved", "type": "BOOL",
            "address": "", "init": "FALSE", "comment": "模拟工程师未保存手改",
            "alias": "", "const": False, "retain": False, "flag3": False,
            "extra_u32": 0, "flags": [0, 0, 0, 0],
        })
        assert cb_live.live_write_global_vars(pid, "全局变量", raw_gvl)["ok"]
        # 直接通过实机内存直读修改（已彻底移除旧版 _LIVE_OVERLAY 叠加态）

        # 现在 MCP 往同一张全局变量表再加一个 bMcpAdded，然后直读内存检查两者是否都在！
        ug = call_tool("cb_vars", {
            "action": "upsert_global", "pid": pid, "live_sync": True,
            "table": "全局变量",
            "vars": [{"name": "bMcpAdded", "type": "BOOL", "init": "FALSE", "comment": "MCP新增"}],
        })
        assert ug["ok"]
        rg1 = call_tool("cb_vars", {"action": "read_global", "pid": pid, "table": "全局变量"})
        names1 = {v["name"] for v in rg1["vars"]}
        assert "bEngineerManualUnsaved" in names1 and "bMcpAdded" in names1, f"Unsaved manual edit lost! names={names1}"
        print(f"    [PASS] Unsaved manual variable preserved alongside MCP upsert! ({rg0['var_count']} -> {rg1['var_count']} vars)")

        # 测试 LD 实机直读 + 追加梯级
        ld_c = call_tool("cb_ld", {
            "action": "create", "pid": pid, "live_sync": True, "name": "LD_LiveRead_Test",
            "rungs": [{"comment": "R0", "stages": [[{"type": "contact", "var": "bEngineerManualUnsaved", "mode": "NO"}], [{"type": "coil", "var": "bMcpAdded", "mode": "NORMAL"}]]}],
        })
        assert ld_c["ok"]
        ld_r = call_tool("cb_ld", {"action": "read", "pid": pid, "pou": "LD_LiveRead_Test"})
        assert ld_r["total_rungs"] == 1
        ld_a = call_tool("cb_ld", {
            "action": "append_rung", "pid": pid, "live_sync": True, "compile_after": True,
            "pou": "LD_LiveRead_Test",
            "rungs": [{"comment": "R1", "stages": [[{"type": "contact", "var": "bMcpAdded", "mode": "NO"}], [{"type": "coil", "var": "bEngineerManualUnsaved", "mode": "NORMAL"}]]}],
        })
        assert ld_a["ok"] and ld_a["rung_count"] == 2 and ld_a["compile"]["compile_ok"] is True
        print("    [PASS] Live READ_LD + append_rung + F7 compile = 0 errors!")

        # 4. src_mirror 自动联动验证（cb_st create & replace 后 sync_diff 为 unchanged！）
        print("[4] Verifying cb_st(create / replace) auto-sync with src_mirror...")
        pull = call_tool("cb_project", {"action": "sync_pull", "pid": pid})
        assert pull["ok"]
        cr = call_tool("cb_st", {
            "action": "create", "pid": pid, "live_sync": True, "compile_after": True,
            "name": "AutoMirror_ST", "task": "NewTask1",
            "code": "IF bEngineerManualUnsaved THEN\r\n    bMcpAdded := TRUE;\r\nEND_IF;\r\n",
        })
        assert cr["ok"] and cr["compile"]["compile_ok"] is True
        st_fp = os.path.join(MIRROR_DIR, "POU", "AutoMirror_ST.st")
        assert os.path.isfile(st_fp), "AutoMirror_ST.st not auto-created in src_mirror!"
        d1 = call_tool("cb_project", {"action": "sync_diff", "pid": pid, "pou": "AutoMirror_ST"})
        assert d1["counts"]["unchanged"] == 1 and d1["counts"]["conflict"] == 0, f"Unexpected diff after create: {d1}"

        rp = call_tool("cb_st", {
            "action": "replace", "pid": pid, "live_sync": True, "compile_after": True,
            "pou": "AutoMirror_ST",
            "target": "bMcpAdded := TRUE;",
            "replacement": "bMcpAdded := FALSE;",
        })
        assert rp["ok"] and rp["compile"]["compile_ok"] is True
        assert "bMcpAdded := FALSE;" in open(st_fp, "r", encoding="utf-8").read()
        d2 = call_tool("cb_project", {"action": "sync_diff", "pid": pid, "pou": "AutoMirror_ST"})
        assert d2["counts"]["unchanged"] == 1 and d2["counts"]["conflict"] == 0, f"Unexpected diff after replace: {d2}"
        print("    [PASS] cb_st(create/replace) auto-updated src_mirror & baseline hash (0 false conflicts)!")

        # 5. 关闭 IDE 后验证离线写盘自动放行 + 字节无损
        print("[5] Closing isolated IDE & verifying offline disk write succeeds cleanly...")
        cb_live.eject_probe(pid)
        subprocess.run(["taskkill", "/F", "/PID", str(pid)], capture_output=True)
        pid = None
        time.sleep(0.6)
        dut_r = call_tool("cb_vars", {
            "action": "upsert_dut", "path": DST, "name": "ST_GuardTest",
            "members": [{"name": "bOk", "type": "BOOL", "init": "FALSE", "comment": "离线写入放行"}],
        })
        assert dut_r["ok"]
        raw = open(DST, "rb").read()
        assert ec.ElcxProject.load(DST).to_bytes() == raw
        print("    [PASS] Offline write succeeded cleanly after IDE closed & 100% round-trip exact!")
        print("=== ALL 5 v1.2.1 SAFETY & LIVE-READ VERIFICATIONS PASSED! ===")
    finally:
        if pid:
            subprocess.run(["taskkill", "/F", "/PID", str(pid)], capture_output=True)
        if os.path.isdir(MIRROR_DIR):
            shutil.rmtree(MIRROR_DIR, ignore_errors=True)
        restore_mru()


if __name__ == "__main__":
    main()
