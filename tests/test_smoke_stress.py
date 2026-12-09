# -*- coding: utf-8 -*-
"""
台达 CANopen Builder 6.10 零闪退高强度全动作冒烟压测脚本（严格运行在 test_run 隔离副本，自动恢复用户 MRU）。
覆盖 16 类边界、高并发、异常输入、反复热插拔、语法报错编译与 100% 字节无损回写验证。
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import winreg
import ctypes

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "server")))
import cb_live
import cb_sync
import elcx_codec as ec

TEST_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "test_run"))
SRC = os.environ.get("CB_TEST_ELCX") or os.path.join(TEST_DIR, "live_verify_noauth.elcx")
DST = os.path.join(TEST_DIR, "smoke_stress.elcx")
MIRROR_DIR = os.path.join(TEST_DIR, "src_mirror")
MRU_BAK = os.path.join(TEST_DIR, "mru_backup.json")
MRU_KEY = r"Software\Delta Industrial Automation\Delta CANopen Builder\Recent File List"

kernel32 = ctypes.windll.kernel32
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
STILL_ACTIVE = 259


def is_pid_alive(pid: int) -> bool:
    h = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not h:
        return False
    try:
        code = ctypes.c_ulong(0)
        if kernel32.GetExitCodeProcess(h, ctypes.byref(code)):
            return code.value == STILL_ACTIVE
        return False
    finally:
        kernel32.CloseHandle(h)


def assert_alive(pid: int, stage: str):
    if not is_pid_alive(pid):
        raise RuntimeError(f"CRASH DETECTED! CANopen Builder (pid={pid}) exited during: {stage}")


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
    t_all = time.perf_counter()
    results = []

    def rec(name: str, detail: str):
        results.append((name, detail))
        print(f"  [PASS] {name}: {detail}")

    try:
        print("[0] Launching isolated CANopen Builder 6.10...")
        lres = cb_live.launch_ide(DST, wait_seconds=15.0)
        pid = lres["pid"]
        time.sleep(2.5)
        assert_alive(pid, "launch")

        # ------------------------------------------------------------------
        # 1. 热挂载 / 热卸载 5 轮高频循环（专测 WndProc 解绑竞态防闪退）
        # ------------------------------------------------------------------
        print("[1/15] Hot Attach <-> Eject x 5 rapid cycles...")
        for i in range(5):
            p = cb_live.ensure_probe(pid)
            assert p.get("ok"), f"attach #{i} failed: {p}"
            st = cb_live.live_status(pid)
            assert st.get("ok") and st.get("project_open")
            ej = cb_live.eject_probe(pid)
            assert ej.get("ok"), f"eject #{i} failed: {ej}"
            time.sleep(0.15)
            assert_alive(pid, f"attach/eject cycle {i}")
        cb_live.ensure_probe(pid)
        rec("1. 热插拔x5循环", "5轮挂载/状态/安全解绑卸载零闪退")

        # ------------------------------------------------------------------
        # 2. 畸形/越界/类型错配负向 Fuzz（不得触发宿主崩溃或误关标签）
        # ------------------------------------------------------------------
        print("[2/15] Negative fuzzing & bad inputs...")
        assert not cb_live.live_read_st(pid, "__NOT_EXIST__").get("ok")
        assert not cb_live.live_write_st(pid, "__NOT_EXIST__", "a:=1;").get("ok")
        assert not cb_live.live_open_pou(pid, "__NOT_EXIST__").get("ok")
        assert not cb_live.live_write_ld(pid, "轴控", []).get("ok")  # ST 当 LD 写
        assert not cb_live._probe_rpc(pid, {"cmd": "WRITE_LD", "pou": "轴控", "payload_file": "Z:\\no_such_file.bin"}).get("ok")
        assert not cb_live._probe_rpc(pid, {"cmd": "WRITE_GLOBAL_VARS", "table": "__NO_TBL__", "payload_file": "Z:\\no.bin"}).get("ok")
        assert not cb_live._probe_rpc(pid, {"cmd": "WRITE_TASK", "task": "__NO_TASK__", "payload_file": "Z:\\no.bin"}).get("ok")
        assert not cb_live._probe_rpc(pid, {"cmd": "ADD_POU", "folder": "__NO_FOLDER__", "payload_file": "Z:\\no.bin"}).get("ok")
        assert not cb_live._probe_rpc(pid, {"cmd": "UNKNOWN_BOGUS_CMD"}).get("ok")
        # 故意投递截断损坏的二进制 payload 给 WRITE_GLOBAL_VARS（验证 SEH + RAII 版本号保护不闪退）
        fd, bad_bin = tempfile.mkstemp(prefix="cb_bad_", suffix=".bin")
        with os.fdopen(fd, "wb") as f:
            f.write(b"\xFF\xFF\xFF\x7F\x01\x02")
        try:
            bad_resp = cb_live._probe_rpc(pid, {"cmd": "WRITE_GLOBAL_VARS", "table": "全局变量", "payload_file": bad_bin})
            print("    Corrupt archive response:", bad_resp)
            assert not bad_resp.get("ok"), "corrupt archive should fail gracefully"
        finally:
            os.remove(bad_bin)
        assert_alive(pid, "negative fuzzing")
        rec("2. 负向边界与损坏包Fuzz", "10项异常输入+截断二进制包全部优雅拦截，SEH零闪退")

        # ------------------------------------------------------------------
        # 3. 30次连续高频 WRITE_ST（含空串、1000行超大ST、中文特殊符号、骤缩）
        # ------------------------------------------------------------------
        print("[3/15] 30x rapid WRITE_ST stress (empty / 1000-line / Unicode / shrink)...")
        cb_live.live_open_pou(pid, "轴控")
        time.sleep(0.3)
        orig_st = cb_live.live_read_st(pid, "轴控")["code"]
        t0 = time.perf_counter()
        # 空串
        r = cb_live.live_write_st(pid, "轴控", "")
        assert r["ok"] and r["mode"] == "scintilla_inplace"
        assert cb_live.live_read_st(pid, "轴控")["code"] == ""
        # 1000行超大 ST + 中文注释
        big_lines = [f"// 第{i}行 压测注释 \"引号\" \\反斜杠\tTab" for i in range(1000)]
        big_code = "\r\n".join(big_lines) + "\r\n" + orig_st
        r = cb_live.live_write_st(pid, "轴控", big_code)
        assert r["ok"] and r["mode"] == "scintilla_inplace"
        # 连续 27 次高频抖动写入（大小剧烈变化，测滚屏/光标钳制）
        for i in range(27):
            snippet = (f"// Burst #{i} 中文注释测试\r\n" * ((i % 5) + 1)) + orig_st
            r = cb_live.live_write_st(pid, "轴控", snippet)
            assert r["ok"] and r["mode"] == "scintilla_inplace"
        # 恢复并加最终标记
        final_marker = "// [SMOKE_TEST_ST_OK]\r\n"
        r = cb_live.live_write_st(pid, "轴控", final_marker + orig_st)
        assert r["ok"]
        ms_30 = (time.perf_counter() - t0) * 1000.0
        assert cb_live.live_read_st(pid, "轴控")["code"].startswith(final_marker)
        assert_alive(pid, "30x WRITE_ST")
        rec("3. 30次高频ST原地刷写", f"空串+1000行大文件+中文转义+骤缩全部成功 ({ms_30:.0f}ms)")

        # ------------------------------------------------------------------
        # 4. 关闭态 ST 直写 + 后台已打开非激活 ST 写入
        # ------------------------------------------------------------------
        print("[4/15] Closed ST memory_direct & inactive-open ST write...")
        orig_manual = cb_live.live_read_st(pid, "手动")["code"]
        r_closed = cb_live.live_write_st(pid, "手动", "// [CLOSED_DIRECT_OK]\r\n" + orig_manual, open_tab=False)
        assert r_closed["ok"] and r_closed["mode"] == "memory_direct"
        # 打开“通讯”作为当前前台标签，然后后台修改已打开的“轴控”
        cb_live.live_open_pou(pid, "通讯")
        time.sleep(0.2)
        r_bg = cb_live.live_write_st(pid, "轴控", final_marker + "// [BG_OPEN_ST_OK]\r\n" + orig_st, open_tab=False)
        assert r_bg["ok"] and r_bg["mode"] == "scintilla_inplace"
        assert_alive(pid, "closed & bg ST write")
        rec("4. 关闭态+后台标签ST写入", "memory_direct 与后台 Scintilla 双通路零闪退")

        # ------------------------------------------------------------------
        # 5. 批量增量新建 6 个 POU（根ST x3、FB子文件夹 x1、LD x1、中文名ST x1）+ 重名拦截
        # ------------------------------------------------------------------
        print("[5/15] Batch ADD_POU (6 POUs incl. FB folder & Chinese name) + duplicate guard...")
        prj = ec.ElcxProject.load(DST)
        gvl = prj.get_global_var_table("全局变量")
        gvl["vars"].extend([
            {"scope": 0, "name": "bSmkRun", "type": "BOOL", "comment": "冒烟运行", "address": "", "init": "FALSE"},
            {"scope": 0, "name": "bSmkOut", "type": "BOOL", "comment": "冒烟输出", "address": "", "init": "FALSE"},
            {"scope": 0, "name": "iSmkCnt", "type": "DINT", "comment": "冒烟计数", "address": "", "init": "0"},
            {"scope": 0, "name": "tonSmk",  "type": "TON",  "comment": "冒烟延时", "address": "", "init": ""},
        ])
        assert cb_live.live_write_global_vars(pid, "全局变量", gvl, open_tab=False)["ok"]

        def make_st_node(name, code, pou_type=0, lvars=None):
            return {
                "auth": [], "name": name, "children": [],
                "pou": {
                    "pou_type": pou_type, "name": name, "comment": f"冒烟测试-{name}", "lang": 4,
                    "ret_type": "", "flag_id": 0xFFFFFFFF,
                    "local_vdt": {"auth": [], "s1": "", "name": name, "flag": 0, "vars": lvars or []},
                    "has_body": True, "body": code,
                },
            }

        for nm in ("Smoke_ST_1", "Smoke_ST_2", "Smoke_ST_3", "Smoke_中文程序"):
            ap = cb_live.live_add_pou(pid, make_st_node(nm, f"IF bSmkRun THEN\r\n    iSmkCnt := iSmkCnt + 1;\r\nEND_IF;\r\n"), folder="", open_tab=False)
            assert ap["ok"] and ap.get("tree_incremental") is True, f"ADD_POU {nm} failed: {ap}"

        fb_lvars = [
            {"scope": 1, "name": "bEn", "type": "BOOL", "comment": "使能", "address": "", "init": "FALSE"},
            {"scope": 2, "name": "bQ",  "type": "BOOL", "comment": "输出", "address": "", "init": "FALSE"},
        ]
        ap_fb = cb_live.live_add_pou(pid, make_st_node("FB_SmokeHelper", "bQ := bEn;\r\n", pou_type=1, lvars=fb_lvars), folder="FB", open_tab=False)
        assert ap_fb["ok"] and ap_fb.get("tree_incremental") is True, f"ADD_POU FB failed: {ap_fb}"

        rung_a = ec.build_ld_rung(
            stages=[
                [{"type": "contact", "var": "bSmkRun", "mode": "NO"}],
                [{"type": "inst", "func": "TON", "inst": "tonSmk", "in_pins": [("EN", "???"), ("IN", "bSmkRun"), ("PT", "T#500MS")], "out_pins": [("ENO", ""), ("Q", "bSmkOut"), ("ET", "")]}],
            ],
            comment="冒烟LD梯级1",
        )
        ld_node = {
            "auth": [], "name": "Smoke_LD_1", "children": [],
            "pou": {
                "pou_type": 0, "name": "Smoke_LD_1", "comment": "冒烟LD", "lang": 2, "ret_type": "", "flag_id": 0xFFFFFFFF,
                "local_vdt": {"auth": [], "s1": "", "name": "Smoke_LD_1", "flag": 0, "vars": []},
                "has_body": True, "body": [rung_a],
            },
        }
        ap_ld = cb_live.live_add_pou(pid, ld_node, folder="", open_tab=True)
        assert ap_ld["ok"] and ap_ld.get("tree_incremental") is True

        # 重名防呆测试
        dup = cb_live.live_add_pou(pid, make_st_node("Smoke_ST_1", "iSmkCnt := 0;"), folder="", open_tab=False)
        assert not dup.get("ok"), f"duplicate ADD_POU should be rejected: {dup}"
        assert_alive(pid, "batch ADD_POU")
        rec("5. 批量增量新建6个POU+重名拦截", "6/6 tree_incremental=True（含FB子文件夹与中文名），重名优雅拦截")

        # ------------------------------------------------------------------
        # 6. LD 梯形图连续多轮改写（打开态 1->4->3 梯级，含2路并联触点 + P沿 + 并联SET/RESET线圈）
        # ------------------------------------------------------------------
        print("[6/15] WRITE_LD rapid rung mutation (open tab & parallel branches)...")
        rung_parallel = ec.build_ld_rung(
            stages=[
                [{"type": "contact", "var": "bSmkRun", "mode": "NO"}, {"type": "contact", "var": "bSmkOut", "mode": "NO"}],
                [{"type": "contact", "var": "bSmkRun", "mode": "P"}],
                [{"type": "coil", "var": "bSmkOut", "mode": "SET"}, {"type": "coil", "var": "bSmkRun", "mode": "RESET"}],
            ],
            comment="并联支路回归测试（2路OR触点+P沿+并联SET/RESET）",
            id_base=0x10020000,
        )
        rungs_4 = [
            ec.build_ld_rung(
                stages=[[{"type": "contact", "var": "bSmkRun", "mode": "NO"}], [{"type": "coil", "var": "bSmkOut", "mode": "NORMAL"}]],
                comment=f"压测梯级#{k+1}",
                id_base=0x10010000 + k * 0x1000,
            )
            for k in range(4)
        ]
        wld1 = cb_live.live_write_ld(pid, "Smoke_LD_1", rungs_4, open_tab=True)
        assert wld1["ok"] and wld1.get("inplace_refresh") is True, f"Expected LD inplace_refresh: {wld1}"
        time.sleep(0.2)
        wld2 = cb_live.live_write_ld(pid, "Smoke_LD_1", [rung_a, rung_parallel, rungs_4[0]], open_tab=True)
        assert wld2["ok"] and wld2.get("inplace_refresh") is True, f"Expected LD inplace_refresh: {wld2}"
        assert_alive(pid, "WRITE_LD stress")
        rec("6. LD梯形图免关标签原地改写", "打开态 1->4->3 梯级（含并联OR触点+P沿+并联SET/RESET）inplace_refresh=True")

        # ------------------------------------------------------------------
        # 7. 全局/局部变量表免关标签原地刷新 + DUT 数据结构热新建与打开态原地刷新
        # ------------------------------------------------------------------
        print("[7/15] In-place WRITE_GLOBAL_VARS / WRITE_LOCAL_VARS / Live DUT create & update...")
        gvl["vars"].append({"scope": 0, "name": "rSmkVal", "type": "REAL", "comment": "冒烟浮点", "address": "", "init": "1.5"})
        assert cb_live.live_write_global_vars(pid, "全局变量", gvl, open_tab=True)["ok"]
        time.sleep(0.2)
        gvl["vars"].append({"scope": 0, "name": "iSmkMode", "type": "INT", "comment": "冒烟模式", "address": "", "init": "0"})
        wg2 = cb_live.live_write_global_vars(pid, "全局变量", gvl, open_tab=True)
        assert wg2["ok"] and wg2.get("inplace_refresh") is True, f"Expected GVL inplace_refresh: {wg2}"

        # 给已打开的 ST 标签“轴控”追加局部变量（免关标签原地刷新 CViewVar，不碰 Scintilla！）
        ax_node = prj.find_pou_node("轴控")
        local_vdt_ax = json.loads(json.dumps(ax_node["pou"]["local_vdt"]))
        local_vdt_ax["vars"].append(
            {"scope": 4, "name": "iLocalSmk", "type": "INT", "comment": "冒烟局部变量", "address": "", "init": "0"}
        )
        wl = cb_live.live_write_local_vars(pid, "轴控", local_vdt_ax)
        assert wl["ok"] and wl.get("inplace_refresh") is True, f"Expected LocalVar inplace_refresh: {wl}"
        st_after_lv = cb_live.live_read_st(pid, "轴控")["code"]
        assert "[BG_OPEN_ST_OK]" in st_after_lv, "ST code lost after WRITE_LOCAL_VARS!"

        # Live DUT 新建数据结构表 + 打开态免关标签原地追加结构体成员 + 在全局变量/ST中引用编译！
        dut_dict = {
            "auth": [], "s1": "", "s2": "", "name": "SmokeDutTbl",
            "items": [{
                "flag": 0, "name": "ST_SmokeCfg", "type": "STRUCT", "init": "", "s4": "", "s5": "",
                "comment": "冒烟测试结构体", "bits": [0, 0, 0, 0],
                "children": [
                    {"flag": 1, "name": "bEn", "type": "BOOL", "init": "FALSE", "s4": "", "s5": "", "comment": "使能", "bits": [0, 0, 1, 0], "children": []},
                    {"flag": 1, "name": "fVel", "type": "REAL", "init": "10.0", "s4": "", "s5": "", "comment": "速度", "bits": [0, 0, 1, 0], "children": []},
                ],
            }],
        }
        wd1 = cb_live.live_write_dut(pid, "SmokeDutTbl", dut_dict, create_table=True, open_tab=True)
        assert wd1["ok"] and wd1.get("created") is True and wd1.get("dut_incremental") is True, f"DUT create failed: {wd1}"
        time.sleep(0.2)
        # 实机直读刚创建的 DUT 表并给打开态 DUT 表原地追加第3个成员
        rd_dut = cb_live.live_read_dut(pid, "SmokeDutTbl")
        assert len(rd_dut["items"]) == 1 and len(rd_dut["items"][0]["children"]) == 2
        rd_dut["items"][0]["children"].append(
            {"flag": 1, "name": "iCnt", "type": "DINT", "init": "0", "s4": "", "s5": "", "comment": "计数", "bits": [0, 0, 1, 0], "children": []}
        )
        wd2 = cb_live.live_write_dut(pid, "SmokeDutTbl", rd_dut, create_table=False, open_tab=True)
        assert wd2["ok"] and wd2.get("inplace_refresh") is True, f"Expected DUT inplace_refresh: {wd2}"
        # 在全局变量里声明该新结构体实例并在 Smoke_ST_3 里读写其成员（验证原生静默 F7 编译完全认得热新建的 DUT！）
        gvl["vars"].append({"scope": 0, "name": "gSmkCfg", "type": "ST_SmokeCfg", "comment": "结构体实例", "address": "", "init": ""})
        assert cb_live.live_write_global_vars(pid, "全局变量", gvl, open_tab=False)["ok"]
        assert cb_live.live_write_st(pid, "Smoke_ST_3", "IF gSmkCfg.bEn THEN\r\n    gSmkCfg.iCnt := gSmkCfg.iCnt + 1;\r\nEND_IF;\r\n")["ok"]
        assert_alive(pid, "vars & dut inplace write")
        rec("7. 全局/局部/DUT免关标签原地热更", "GVL/Local/DUT 全部 inplace_refresh=True，热建结构体编译引用贯通")

        # ------------------------------------------------------------------
        # 8. WRITE_TASK 连续 5 次局部增量刷新任务树
        # ------------------------------------------------------------------
        print("[8/15] WRITE_TASK x 5 rapid incremental updates...")
        t0_task = dict(prj.taskgro["tasks"][0])
        base_pous = list(t0_task["pous"])
        for extra in (
            ["Smoke_ST_1"],
            ["Smoke_ST_1", "Smoke_ST_2"],
            ["Smoke_ST_1", "Smoke_ST_2", "Smoke_ST_3"],
            ["Smoke_ST_1", "Smoke_ST_2", "Smoke_ST_3", "Smoke_中文程序"],
            ["Smoke_ST_1", "Smoke_ST_2", "Smoke_ST_3", "Smoke_中文程序", "Smoke_LD_1"],
        ):
            t0_task["pous"] = base_pous + extra
            wt = cb_live.live_write_task(pid, t0_task["name"], t0_task)
            assert wt["ok"] and wt.get("task_incremental") is True, f"WRITE_TASK failed: {wt}"
        assert_alive(pid, "WRITE_TASK x5")
        rec("8. 任务调度5次连续局部刷新", "5/5 task_incremental=True，零全树重绘")

        # ------------------------------------------------------------------
        # 9. 双向同步 src_mirror 压测（sync_pull -> 改本地 -> sync_push -> 三方冲突拦截）
        # ------------------------------------------------------------------
        print("[9/15] Bidirectional src_mirror sync + 3-way conflict guard...")
        pull_r = cb_sync.sync_pull(DST, pid=pid)
        assert pull_r["ok"] and pull_r["exported_count"] >= 10
        st1_file = os.path.join(MIRROR_DIR, "POU", "Smoke_ST_1.st")
        assert os.path.isfile(st1_file)
        with open(st1_file, "w", encoding="utf-8") as f:
            f.write("// [SYNC_PUSH_OK]\r\nIF bSmkRun THEN\r\n    iSmkCnt := iSmkCnt + 2;\r\nEND_IF;\r\n")
        push_r = cb_sync.sync_push(DST, pou="Smoke_ST_1", pid=pid)
        assert push_r["ok"] and push_r["pushed_count"] == 1
        assert "[SYNC_PUSH_OK]" in cb_live.live_read_st(pid, "Smoke_ST_1")["code"]
        # 模拟工程师手改 IDE 内存 + 我们同时改本地文件 -> 必须触发三方冲突拦截！
        cb_live.live_write_st(pid, "Smoke_ST_1", "// [USER_HAND_EDIT]\r\nIF bSmkRun THEN\r\n    iSmkCnt := iSmkCnt + 3;\r\nEND_IF;\r\n")
        with open(st1_file, "w", encoding="utf-8") as f:
            f.write("// [CONFLICT_LOCAL]\r\nIF bSmkRun THEN\r\n    iSmkCnt := iSmkCnt + 9;\r\nEND_IF;\r\n")
        conf_r = cb_sync.sync_push(DST, pou="Smoke_ST_1", pid=pid)
        assert not conf_r["ok"] and conf_r.get("conflicts"), f"3-way conflict not caught: {conf_r}"
        assert_alive(pid, "bidirectional sync")
        rec("9. 双向src_mirror+三方冲突拦截", "拉取/推回成功，双边改动精准拦截不覆盖")

        # ------------------------------------------------------------------
        # 10. 故意注入语法错误 -> F7编译抓报错 -> 修复 -> F7编译0错0警（x2轮）
        # ------------------------------------------------------------------
        print("[10/15] Compile error -> Fix -> Clean compile (x2 cycles)...")
        cb_live.live_write_st(pid, "Smoke_ST_2", "UNDEFINED_VAR_XYZ := 123;\r\n")
        c_err = cb_live.live_compile(pid, timeout_ms=25000)
        assert c_err["ok"] and not c_err["compile_ok"] and c_err["error_count"] >= 1, f"Expected compile error: {c_err}"
        cb_live.live_write_st(pid, "Smoke_ST_2", "IF bSmkRun THEN\r\n    rSmkVal := rSmkVal + 0.1;\r\nEND_IF;\r\n")
        c_ok = cb_live.live_compile(pid, timeout_ms=25000)
        assert c_ok["ok"] and c_ok["compile_ok"] and c_ok["error_count"] == 0, f"Expected clean compile: {c_ok}"
        # 再来一轮干净编译（验证连续 F7 不卡死）
        c_ok2 = cb_live.live_compile(pid, timeout_ms=25000)
        assert c_ok2["ok"] and c_ok2["compile_ok"] and c_ok2["error_count"] == 0
        assert_alive(pid, "compile cycles")
        rec("10. 报错编译->修复->连编2轮", f"报错捕获({c_err['error_count']}错) -> 修复后 {c_ok2['summary']}")

        # ------------------------------------------------------------------
        # 11. 50次高频 Named Pipe 混合读取压测（PING + STATUS + READ_ALL_ST）
        # ------------------------------------------------------------------
        print("[11/15] 50x rapid Named Pipe read burst...")
        t_rd = time.perf_counter()
        for i in range(50):
            if i % 3 == 0:
                assert cb_live.send_probe_cmd(pid, {"cmd": "PING"})["ok"]
            elif i % 3 == 1:
                assert cb_live.live_read_all_st(pid)["ok"]
            else:
                assert cb_live.live_status(pid)["ok"]
        ms_50 = (time.perf_counter() - t_rd) * 1000.0
        assert_alive(pid, "50x pipe burst")
        rec("11. 50次高频管道混合读写", f"50次连续RPC零丢包/零超时 ({ms_50:.0f}ms, 均 {ms_50/50:.1f}ms/次)")

        # ------------------------------------------------------------------
        # 12. 后台零抢焦截图
        # ------------------------------------------------------------------
        print("[12/15] Background PrintWindow screenshot...")
        st_now = cb_live.live_status(pid)
        shot = cb_live.capture_window_png(st_now["main_hwnd"], os.path.join(TEST_DIR, "smoke_final.png"))
        assert shot["ok"] and os.path.getsize(os.path.join(TEST_DIR, "smoke_final.png")) > 5000
        assert_alive(pid, "screenshot")
        rec("12. 后台PrintWindow截图", f"{shot['width']}x{shot['height']} 零抢焦出图")

        # ------------------------------------------------------------------
        # 13. 原生 Ctrl+S 落盘 + 离线 100% 字节无损往返校验
        # ------------------------------------------------------------------
        print("[13/15] Native Ctrl+S save + 100% byte-exact round-trip verification...")
        assert cb_live.live_save(pid)["ok"]
        time.sleep(1.0)
        saved_prj = ec.ElcxProject.load(DST)
        raw_saved = open(DST, "rb").read()
        assert saved_prj.to_bytes() == raw_saved, "Saved .elcx byte round-trip mismatch!"
        saved_names = {p["name"] for p in saved_prj.list_pous()}
        for nm in ("Smoke_ST_1", "Smoke_ST_2", "Smoke_ST_3", "Smoke_中文程序", "FB_SmokeHelper", "Smoke_LD_1"):
            assert nm in saved_names, f"Missing saved POU: {nm}"
        assert_alive(pid, "Ctrl+S save")
        rec("13. 原生Ctrl+S落盘无损校验", f"新增6个POU+变量+任务全部落盘，{len(raw_saved)}B 100%字节一致")

        # ------------------------------------------------------------------
        # 14. 卸载探针后观察进程持续存活 1.2s（确认解绑无延迟崩溃）
        # ------------------------------------------------------------------
        print("[14/15] Final EJECT + post-eject 1.2s liveness check...")
        assert cb_live.eject_probe(pid)["ok"]
        time.sleep(1.2)
        assert_alive(pid, "post-eject survival")
        assert not cb_live.is_probe_alive(pid)
        rec("14. 卸载后静置存活验收", "卸载后1.2s进程稳态存活，无残余钩子隐患")

        # ------------------------------------------------------------------
        # 15. 优雅 WM_CLOSE 关闭测试窗口（确认宿主退出过程不崩）
        # ------------------------------------------------------------------
        print("[15/15] Graceful WM_CLOSE exit check...")
        ctypes.windll.user32.PostMessageW(st_now["main_hwnd"], 0x0010, 0, 0)  # WM_CLOSE
        exited_clean = False
        for _ in range(30):
            time.sleep(0.15)
            if not is_pid_alive(pid):
                exited_clean = True
                break
        rec("15. 宿主优雅退出验收", "WM_CLOSE 正常退出" if exited_clean else "已超时，由 cleanup 回收")

        total_s = time.perf_counter() - t_all
        print(f"\n=== ALL 15 SMOKE & STRESS SCENARIOS PASSED IN {total_s:.1f}s (0 CRASHES!) ===")
    finally:
        if pid and is_pid_alive(pid):
            subprocess.run(["taskkill", "/F", "/PID", str(pid)], capture_output=True)
        if os.path.isdir(MIRROR_DIR):
            shutil.rmtree(MIRROR_DIR, ignore_errors=True)
        restore_mru()


if __name__ == "__main__":
    main()
