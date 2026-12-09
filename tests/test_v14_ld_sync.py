# -*- coding: utf-8 -*-
"""
CANopen Builder MCP v1.4.0 全栈闭环回归测试（隔离副本，自动恢复用户 MRU）：
验证：
1. ST + LD 双语言 1步开局 sync_pull（含真实 17 个 MC_* 指令盒的 LD POU 凸轮）；
2. 零误报三方 sync_diff（堆指针与纵坐标归一化）；
3. 1步 upsert_dut + 顺带声明全局结构体实例 + 编译；
4. 1步 cb_ld(create) 使用极简 ld_text DSL + 536 官方库自动补引脚 + 自动同步 src_mirror/LD；
5. 2步 LD 双向红绿 Diff（改 .ld + sync_push 顺带补 local_vars + 原地重排刷新 + 编译）；
6. LD 三方双边冲突精准拦截（防冲掉工程师在 IDE 中的手改梯形图）；
7. 1步 cb_ld(update_rung, index=...) 单梯级精修 + 实机内存 list 一致性 + 引脚拼写拦截；
8. 原生 Ctrl+S + 100% 字节无损往返校验。
"""
import json
import os
import shutil
import sys
import time
import winreg

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "server")))
import cb_live
import elcx_codec as ec
import server

TEST_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "test_run"))
SRC = os.environ.get("CB_TEST_ELCX") or os.path.join(TEST_DIR, "live_verify_noauth.elcx")
DST = os.path.join(TEST_DIR, "v14_ld_sync.elcx")
MIRROR = os.path.join(TEST_DIR, "src_mirror_v14")
MRU_BAK = os.path.join(TEST_DIR, "mru_backup.json")
MRU_KEY = r"Software\Delta Industrial Automation\Delta CANopen Builder\Recent File List"


def restore_mru():
    if not os.path.isfile(MRU_BAK):
        return
    bak = json.load(open(MRU_BAK, "r", encoding="utf-8"))
    key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, MRU_KEY, 0, winreg.KEY_ALL_ACCESS)
    names = []
    i = 0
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


def main():
    shutil.copy2(SRC, DST)
    if os.path.isdir(MIRROR):
        shutil.rmtree(MIRROR, ignore_errors=True)
    pid = None
    t0 = time.perf_counter()
    try:
        lres = cb_live.launch_ide(DST, wait_seconds=15.0)
        pid = lres["pid"]
        time.sleep(2.0)
        cb_live.ensure_probe(pid)

        # 1. 1步 sync_pull：同时拉取 ST 与 LD
        r_pull = server.tool_cb_project({"action": "sync_pull", "pid": pid, "path": DST, "mirror_dir": MIRROR})
        assert r_pull["ok"] and r_pull["exported_count"] >= 1, r_pull
        print(f"[PASS 1] sync_pull ST={r_pull['exported_count']} LD={r_pull['exported_ld_count']} {r_pull['ld_pous']}")

        # 2. 紧跟 sync_diff 必须全部 unchanged（零堆指针/纵坐标误报）
        r_diff0 = server.tool_cb_project({"action": "sync_diff", "pid": pid, "path": DST, "mirror_dir": MIRROR})
        assert r_diff0["ok"] and len(r_diff0["changes"]) == 0, r_diff0
        print("[PASS 2] sync_diff immediate idempotency: 0 phantom diffs (ST + real 17-box MC_* LD)")

        # 3. 1步 upsert_dut + 顺带声明全局结构体实例 + 编译
        r_dut = server.tool_cb_vars({
            "action": "upsert_dut",
            "pid": pid,
            "table": "V14_DUT表",
            "name": "ST_V14Cfg",
            "kind": "STRUCT",
            "members": [
                {"name": "bEnable", "type": "BOOL", "init": "TRUE", "comment": "使能"},
                {"name": "udiTarget", "type": "UDINT", "init": "10", "comment": "目标批次"},
            ],
            "global_table": "全局变量",
            "global_vars": [
                {"name": "gV14Cfg", "type": "ST_V14Cfg", "comment": "V14结构体全局实例"},
                {"name": "bV14Start", "type": "BOOL", "init": "FALSE"},
                {"name": "bV14Stop", "type": "BOOL", "init": "FALSE"},
                {"name": "bV14Run", "type": "BOOL", "init": "FALSE"},
            ],
            "live_sync": True,
            "compile_after": True,
        })
        assert r_dut["ok"] and r_dut["compile"]["compile_ok"] and r_dut["compile"]["error_count"] == 0, r_dut
        print("[PASS 3] 1-step upsert_dut + global struct var + silent compile (0 errors)")

        # 4. 1步 cb_ld(create) 使用极简 ld_text DSL（自动补 536 官方库引脚 + 挂任务 + 编译）
        ld_dsl = """// Rung 1: 启停自锁并联
( [ ] bV14Start | [ ] bV14Run ) -- [/] bV14Stop -- ( ) bV14Run

// Rung 2: 2秒节拍定时（自动补 EN/ENO/ET）
[ ] bV14Run -- [/] bDone -- [TON tonV14 | IN:=bV14Run, PT:=T#2S => Q:bDone]

// Rung 3: 批次计数（自动补 EN/ENO/Reset）
[ ] gV14Cfg.bEnable -- [CTU ctuV14 | CU:=bDone, PV:=10 => Q:bFull, CV:udiCnt]
"""
        r_ld = server.tool_cb_ld({
            "action": "create",
            "pid": pid,
            "name": "V14_LD_Sync",
            "pou_type": "PRG",
            "ld_text": ld_dsl,
            "local_vars": [
                {"name": "tonV14", "type": "TON"},
                {"name": "ctuV14", "type": "CTU"},
                {"name": "bDone", "type": "BOOL", "init": "FALSE"},
                {"name": "bFull", "type": "BOOL", "init": "FALSE"},
                {"name": "udiCnt", "type": "UDINT", "init": "0"},
            ],
            "task": r_pull["tasks"][0],
            "live_sync": True,
            "open_tab": True,
            "compile_after": True,
        })
        assert r_ld["ok"] and r_ld["compile"]["compile_ok"] and r_ld["compile"]["error_count"] == 0, r_ld
        print("[PASS 4] 1-step cb_ld(create) via ld_text DSL + auto .lib pins + compile (0 errors)")

        # 重新 sync_pull 单拉 V14_LD_Sync 到本次自定义 mirror_dir（默认 update_ld_mirror_entry 写默认 src_mirror）
        r_pull_ld = server.tool_cb_project({"action": "sync_pull", "pid": pid, "path": DST, "mirror_dir": MIRROR, "pou": "V14_LD_Sync"})
        assert r_pull_ld["ok"] and r_pull_ld["exported_ld_count"] == 1, r_pull_ld
        ld_file = os.path.join(MIRROR, "LD", "V14_LD_Sync.ld")
        assert os.path.isfile(ld_file)

        # 5. 2步 LD 双向红绿 Diff：改 .ld 文件 + sync_push 顺带补 local_vars + 原地重排刷新 + 编译
        cur_txt = open(ld_file, "r", encoding="utf-8").read()
        new_txt = cur_txt.replace("PT:=T#2S", "PT:=T#5S") + "\n// Rung 4: 停机3秒冷却\n[ ] gV14Cfg.bEnable -- [TOF tofV14 | IN:=bV14Run, PT:=T#3S => Q:bCool]\n"
        with open(ld_file, "w", encoding="utf-8", newline="\n") as f:
            f.write(new_txt)

        r_diff1 = server.tool_cb_project({"action": "sync_diff", "pid": pid, "path": DST, "mirror_dir": MIRROR, "pou": "V14_LD_Sync"})
        assert len(r_diff1["changes"]) == 1 and r_diff1["changes"][0]["status"] == "mirror_modified" and r_diff1["changes"][0]["lang"] == "LD", r_diff1
        print("[PASS 5a] LD sync_diff detected mirror_modified cleanly:\n" + r_diff1["changes"][0]["diff"])

        r_push = server.tool_cb_project({
            "action": "sync_push",
            "pid": pid,
            "path": DST,
            "mirror_dir": MIRROR,
            "pou": "V14_LD_Sync",
            "local_vars": [
                {"name": "tofV14", "type": "TOF"},
                {"name": "bCool", "type": "BOOL", "init": "FALSE"},
            ],
            "compile_after": True,
        })
        assert r_push["ok"] and r_push["pushed_count"] == 1 and r_push["pushed"][0]["inplace_refresh"] is True, r_push
        assert r_push["compile"]["compile_ok"] and r_push["compile"]["error_count"] == 0, r_push
        print("[PASS 5b] LD sync_push + sidecar local_vars + inplace_refresh=True + compile (0 errors)")

        # 6. LD 三方冲突检测：模拟工程师在 IDE 里改了梯形图，同时本地也改了 .ld -> 必须拦截！
        live_nets = cb_live.live_read_ld(pid, "V14_LD_Sync")
        live_nets[0]["comment"] = "工程师在IDE手工改了梯级1注释"
        cb_live.live_write_ld(pid, "V14_LD_Sync", live_nets, open_tab=True)
        with open(ld_file, "w", encoding="utf-8", newline="\n") as f:
            f.write(new_txt.replace("PT:=T#5S", "PT:=T#8S"))

        r_conflict = server.tool_cb_project({"action": "sync_push", "pid": pid, "path": DST, "mirror_dir": MIRROR, "pou": "V14_LD_Sync"})
        assert (not r_conflict["ok"]) and r_conflict.get("blocked_by_conflict") is True, r_conflict
        print("[PASS 6] LD 3-way conflict guard blocked dual-side edit cleanly!")

        # 单文件 sync_pull 拉回工程师手改版本
        server.tool_cb_project({"action": "sync_pull", "pid": pid, "path": DST, "mirror_dir": MIRROR, "pou": "V14_LD_Sync"})
        assert "工程师在IDE手工改了梯级1注释" in open(ld_file, "r", encoding="utf-8").read()

        # 7. 1步 cb_ld(update_rung, index=1) 单梯级精修 + 实机内存 list 一致性 + 引脚拼写校验
        r_upd = server.tool_cb_ld({
            "action": "update_rung",
            "pid": pid,
            "pou": "V14_LD_Sync",
            "index": 1,
            "ld_text": "// 梯级2单步精修：改为 1.5s 定时并串联满批常闭\n[ ] bV14Run -- [/] bFull -- [TON tonV14 | IN:=bV14Run, PT:=T#1500MS => Q:bDone]\n",
            "live_sync": True,
            "compile_after": True,
        })
        assert r_upd["ok"] and r_upd["rung_count"] == 4 and r_upd["live_sync"]["inplace_refresh"] is True, r_upd
        assert r_upd["compile"]["compile_ok"] and r_upd["compile"]["error_count"] == 0, r_upd

        r_ld_list = server.tool_cb_ld({"action": "list", "pid": pid})
        assert r_ld_list.get("source") == "live_memory" and any(p["name"] == "V14_LD_Sync" for p in r_ld_list["pous"]), r_ld_list
        r_tbl_list = server.tool_cb_vars({"action": "list_tables", "pid": pid})
        assert r_tbl_list.get("source") == "live_memory" and "V14_DUT表" in r_tbl_list.get("dut_tables", []), r_tbl_list

        try:
            server.tool_cb_ld({
                "action": "update_rung", "pid": pid, "pou": "V14_LD_Sync", "index": 0,
                "ld_text": "[MC_MoveAbsolute fbBad | Axis:=1, ContinuousUpdate:=FALSE]",
            })
            assert False, "Expected pin typo error!"
        except ValueError as e:
            assert "ContinousUpdate" in str(e)
        print("[PASS 7] 1-step update_rung + live list consistency + .lib pin typo rejection!")

        # 8. Ctrl+S + 100% 字节无损往返校验
        assert cb_live.live_save(pid)["ok"]
        time.sleep(1.0)
        raw = open(DST, "rb").read()
        prj2 = ec.ElcxProject.from_bytes(raw)
        assert prj2.to_bytes() == raw, "Saved .elcx byte round-trip mismatch!"
        print(f"[PASS 8] Native Ctrl+S 100% byte-exact roundtrip ({len(raw)}B) in {time.perf_counter()-t0:.1f}s!")
        print("\n=== ALL V1.4.0 LD BIDIRECTIONAL SYNC & COMPRESSION TESTS PASSED! ===")
    finally:
        if pid:
            try:
                cb_live.eject_probe(pid)
            except Exception:
                pass
            os.system(f"taskkill /PID {pid} /F >NUL 2>&1")
        if os.path.isdir(MIRROR):
            shutil.rmtree(MIRROR, ignore_errors=True)
        restore_mru()


if __name__ == "__main__":
    main()
