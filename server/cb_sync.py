# -*- coding: utf-8 -*-
"""
台达 CANopen Builder 6.10 双向 .st 镜像同步引擎（CODESYS 同款红绿 Diff + 零重载推回 + 三方冲突拦截）。

工作流：
1. sync_pull : 优先直接从运行中的 CANopen Builder 实时内存/Scintilla 拉取全部 ST POU 到
               <工程同级>/src_mirror/POU/**/*.st（未按 Ctrl+S 的手改也会完整拉出），
               同时生成 _readonly/ 只读快照（全局变量、DUT 结构体、局部变量、任务与 LD/CNC），
               并在 .cb_sync_state.json 记录每个 POU 的基线 SHA-256。
2. sync_diff : 三方比对（基线哈希 vs src_mirror 磁盘文件 vs 实机内存/磁盘 .elcx），
               精确识别 unchanged / mirror_modified / ide_modified / conflict，并输出 unified diff。
3. sync_push : 冲突保护（检测到实机与镜像双边修改时自动拦截防冲掉手改），仅增量推送有改动的 POU：
               - 若实机 IDE 已打开：零重载原地写回 Scintilla（保留 Ctrl+Z、不关标签），并可自动触发原生 F7 编译；
               - 若纯离线模式：无损写回 .elcx 并自动生成时间戳备份。
"""

from __future__ import annotations

import difflib
import hashlib
import json
import os
import time
from typing import Any, Dict, List, Optional, Tuple

import cb_live
import elcx_codec as ec
import ld_text_codec as ltc

STATE_FILENAME = ".cb_sync_state.json"


def _norm_lf(text: str) -> str:
    return (text or "").replace("\r\n", "\n").replace("\r", "\n")


def _to_crlf(text: str) -> str:
    return _norm_lf(text).replace("\n", "\r\n")


def _sha256_norm(text: str) -> str:
    return hashlib.sha256(_norm_lf(text).encode("utf-8")).hexdigest()


def _safe_seg(name: str) -> str:
    for ch in r'\/:*?"<>|':
        name = name.replace(ch, "_")
    return name


def default_mirror_dir(project_path: str) -> str:
    return os.path.join(os.path.dirname(os.path.abspath(project_path)), "src_mirror")


def _pou_rel_file(pou_path: str) -> str:
    parts = [_safe_seg(p) for p in pou_path.split("/") if p]
    return os.path.join("POU", *parts) + ".st"


def _ld_rel_file(pou_path: str) -> str:
    parts = [_safe_seg(p) for p in pou_path.split("/") if p]
    return os.path.join("LD", *parts) + ".ld"


def _canon_ld_text(text: str) -> Tuple[str, Optional[str]]:
    """尝试将本地 .ld 文本规范化（解析再回写）以消除空白/梯级编号差异；解析失败时返回原文与错误。"""
    try:
        nets = ltc.ld_text_to_nets(text)
        return ltc.nets_to_ld_text(nets), None
    except Exception as e:
        return _norm_lf(text), str(e)


def _try_resolve_live_pid(project_path: str, pid: Optional[int] = None) -> Optional[int]:
    """尝试定位打开目标工程的普通权限 CANopen Builder PID；未打开或无权限时返回 None（不报错）。"""
    try:
        if pid is not None:
            return cb_live.resolve_pid(pid=pid, project_path=project_path)
        abs_p = os.path.abspath(project_path).lower()
        insts = cb_live.list_instances()
        matches = []
        for it in insts:
            if not it.get("accessible"):
                continue
            if it.get("project_path", "").lower() == abs_p:
                matches.append(it)
            elif it.get("ipc_hwnd") and cb_live.query_ipc_match(it["ipc_hwnd"], project_path):
                matches.append(it)
        if len(matches) == 1:
            return matches[0]["pid"]
        # 若仅 1 个可达实例且尚未挂探针导致 project_path 为空，用 STATUS 复核一次
        if len(matches) == 0 and len(insts) == 1 and insts[0].get("accessible"):
            st = cb_live.live_status(insts[0]["pid"])
            if st.get("ok") and st.get("project_path", "").lower() == abs_p:
                return insts[0]["pid"]
        return None
    except Exception:
        return None


def _load_state(mirror_dir: str) -> Dict[str, Any]:
    fp = os.path.join(mirror_dir, STATE_FILENAME)
    if not os.path.isfile(fp):
        return {}
    try:
        return json.load(open(fp, "r", encoding="utf-8"))
    except Exception:
        return {}


def _save_state(mirror_dir: str, state: Dict[str, Any]) -> None:
    os.makedirs(mirror_dir, exist_ok=True)
    fp = os.path.join(mirror_dir, STATE_FILENAME)
    with open(fp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)


def _upsert_mirror_entry(
    project_path: str,
    pou_path: str,
    state_section: str,
    rel_builder,
    content: str,
    extra_meta: Optional[Dict[str, Any]] = None,
) -> bool:
    """若工程同级已初始化 src_mirror/.cb_sync_state.json，则顺手同步写入对应镜像与基线 SHA-256。"""
    if not project_path or not pou_path:
        return False
    mdir = default_mirror_dir(project_path)
    if not os.path.isfile(os.path.join(mdir, STATE_FILENAME)):
        return False
    try:
        state = _load_state(mdir)
        bucket = state.setdefault(state_section, {})
        target_key = pou_path
        if target_key not in bucket:
            for k in bucket:
                if k.split("/")[-1].lower() == pou_path.lower():
                    target_key = k
                    break
        rel = bucket.get(target_key, {}).get("rel_file") or rel_builder(target_key)
        fp = os.path.join(mdir, rel)
        os.makedirs(os.path.dirname(fp), exist_ok=True)
        norm = _norm_lf(content)
        with open(fp, "w", encoding="utf-8", newline="\n") as f:
            f.write(norm)
        meta: Dict[str, Any] = {
            "rel_file": rel.replace("\\", "/"),
            "sha256": _sha256_norm(norm),
            "lines": len(norm.splitlines()),
            "chars": len(norm),
        }
        if extra_meta:
            meta.update(extra_meta)
        bucket[target_key] = meta
        _save_state(mdir, state)
        return True
    except Exception:
        return False


def update_mirror_entry(project_path: str, pou_path: str, code: str) -> bool:
    return _upsert_mirror_entry(project_path, pou_path, "pous", _pou_rel_file, code)


def update_ld_mirror_entry(project_path: str, pou_path: str, networks: List[Dict[str, Any]]) -> bool:
    return _upsert_mirror_entry(
        project_path, pou_path, "ld_pous", _ld_rel_file,
        ltc.nets_to_ld_text(networks), extra_meta={"rungs": len(networks)},
    )


def _format_var_decl(v: Dict[str, Any]) -> str:
    addr = f" AT {v['address']}" if v.get("address") else ""
    init = f" := {v['init']}" if v.get("init") else ""
    tags = []
    if v.get("retain"):
        tags.append("RETAIN")
    if v.get("const"):
        tags.append("CONSTANT")
    tag_s = f" (* {' '.join(tags)} *)" if tags else ""
    cmt = f" // {v['comment']}" if v.get("comment") else ""
    return f"    {v['name']}{addr} : {v['type']}{init};{tag_s}{cmt}"


def _write_readonly_snapshots(prj: ec.ElcxProject, mirror_dir: str) -> List[str]:
    """导出只读参考快照（全局变量、DUT、局部变量、任务与 LD/CNC），便于阅读与交叉核对。"""
    ro_dir = os.path.join(mirror_dir, "_readonly")
    os.makedirs(ro_dir, exist_ok=True)
    written: List[str] = []

    # 1. GLOBAL_VARS.st
    g_lines = ["// [只读快照] 全局变量表（修改请使用 cb_vars 工具，勿直接编辑本文件）", ""]
    for tbl in (prj.vdtgro or {}).get("tables", []):
        if not tbl.get("vars"):
            continue
        g_lines.append(f"// ===== 表: {tbl['name']} ({len(tbl['vars'])} 项) =====")
        g_lines.append("VAR_GLOBAL")
        for v in tbl["vars"]:
            g_lines.append(_format_var_decl(v))
        g_lines.append("END_VAR")
        g_lines.append("")
    fp_g = os.path.join(ro_dir, "GLOBAL_VARS.st")
    with open(fp_g, "w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(g_lines))
    written.append(fp_g)

    # 2. DUTS.st
    d_lines = ["// [只读快照] 自定义数据类型 DUT（修改请使用 cb_vars 工具）", ""]
    for tbl in (prj.dttgro or {}).get("tables", []):
        for it in tbl.get("items", []):
            d_lines.append(f"// 表: {tbl['name']}")
            d_lines.append(f"TYPE {it['name']} : {it.get('type', 'STRUCT')}")
            for m in it.get("children", []):
                init = f" := {m['init']}" if m.get("init") else ""
                cmt = f" // {m['comment']}" if m.get("comment") else ""
                d_lines.append(f"    {m['name']} : {m['type']}{init};{cmt}")
            d_lines.append("END_STRUCT")
            d_lines.append("END_TYPE")
            d_lines.append("")
    fp_d = os.path.join(ro_dir, "DUTS.st")
    with open(fp_d, "w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(d_lines))
    written.append(fp_d)

    # 3. LOCAL_VARS.st
    l_lines = ["// [只读快照] 各 POU 局部变量声明（修改请使用 cb_vars action='upsert_local'）", ""]
    for info in prj.list_pous():
        node = prj.find_pou_node(info["path"])
        if not node or not node.get("pou"):
            continue
        vlist = node["pou"]["local_vdt"]["vars"]
        l_lines.append(f"// ===== {info['pou_type']} {info['path']} ({info['lang']}, {len(vlist)} 项) =====")
        by_scope: Dict[str, List[Dict[str, Any]]] = {}
        for v in vlist:
            sc = v.get("scope_name") or ec.VAR_SCOPE_NAMES.get(v.get("scope", 4), "VAR")
            by_scope.setdefault(sc, []).append(v)
        for sc in ("VAR_INPUT", "VAR_OUTPUT", "VAR_IN_OUT", "VAR", "VAR_EXTERNAL", "VAR_TEMP"):
            items = by_scope.get(sc)
            if not items:
                continue
            l_lines.append(sc)
            for v in items:
                l_lines.append(_format_var_decl(v))
            l_lines.append("END_VAR")
        l_lines.append("")
    fp_l = os.path.join(ro_dir, "LOCAL_VARS.st")
    with open(fp_l, "w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(l_lines))
    written.append(fp_l)

    # 4. TASKS_AND_LD.md
    t_lines = ["# 任务调度 / LD 梯形图 / CNC 只读快照", ""]
    t_lines.append("## 任务表")
    for t in prj.list_tasks():
        t_lines.append(f"- **{t['name']}**: 周期 `{t['interval_ms']}ms`, 优先级 `{t['priority']}`, 看门狗 `{t['watchdog_ms']}ms`")
        t_lines.append(f"  - 调用顺序: `{' -> '.join(t['pous'])}`")
    ld_pous = [p for p in prj.list_pous() if p["lang"] == "LD"]
    if ld_pous:
        t_lines.append("\n## LD 梯形图文本视图")
        for info in ld_pous:
            node = prj.find_pou_node(info["path"])
            nets = node["pou"].get("body") or []
            t_lines.append(f"\n### {info['path']} ({len(nets)} 梯级)")
            t_lines.append("```text")
            t_lines.append(ltc.nets_to_ld_text(nets).rstrip("\n"))
            t_lines.append("```")
    cncs = (prj.cncgro or {}).get("cncs", [])
    if cncs:
        t_lines.append("\n## CNC G代码程序")
        for c in cncs:
            t_lines.append(f"\n### {c.get('name') or '(未命名)'}")
            t_lines.append("```gcode")
            t_lines.append(c.get("gcode", ""))
            t_lines.append("```")
    fp_t = os.path.join(ro_dir, "TASKS_AND_LD.md")
    with open(fp_t, "w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(t_lines))
    written.append(fp_t)
    return written


def _collect_current_st_sources(
    project_path: str,
    live_pid: Optional[int],
    pou_filter: Optional[str] = None,
    state_pous: Optional[Dict[str, Dict[str, Any]]] = None,
) -> Tuple[Dict[str, str], str, List[str]]:
    """
    极速收集工程 ST POU 当前代码：
    - 实机模式 + 指定单个 pou_filter：单次 READ_ST 管道调用（~2ms，完全不解析磁盘 .elcx）；
    - 实机模式 + 全量：单次 READ_ALL_ST 批量管道调用（~4ms，完全不解析磁盘 .elcx）；
    - 纯离线模式：从磁盘 .elcx 加载读取。
    """
    codes: Dict[str, str] = {}
    live_from_sci: List[str] = []

    if live_pid is not None:
        if pou_filter:
            # 若 state_pous 中能找到完整路径，优先用完整路径；否则直接传 pou_filter（探针支持短名和全路径）
            full_path = pou_filter
            if state_pous:
                for k in state_pous:
                    if pou_filter in (k, k.split("/")[-1]):
                        full_path = k
                        break
            rd = cb_live.live_read_st(live_pid, full_path)
            if rd.get("ok"):
                codes[full_path] = rd.get("code", "")
                if rd.get("from_scintilla"):
                    live_from_sci.append(full_path)
                return codes, "live_memory", live_from_sci

        batch = cb_live.live_read_all_st(live_pid)
        if batch.get("ok") and "items" in batch:
            for it in batch["items"]:
                p = it["path"]
                if pou_filter and pou_filter not in (p, p.split("/")[-1]):
                    continue
                codes[p] = it.get("code", "")
                if it.get("from_scintilla"):
                    live_from_sci.append(p)
            return codes, "live_memory", live_from_sci

    prj = ec.ElcxProject.load(project_path)
    for info in prj.list_pous():
        if info["lang"] != "ST":
            continue
        pp = info["path"]
        if pou_filter and pou_filter not in (pp, info["name"]):
            continue
        node = prj.find_pou_node(pp)
        if node and node.get("pou"):
            codes[pp] = node["pou"].get("body") or ""
    return codes, "disk_elcx", live_from_sci


def _collect_current_ld_sources(
    project_path: str,
    live_pid: Optional[int],
    pou_filter: Optional[str] = None,
    state_ld_pous: Optional[Dict[str, Any]] = None,
    live_meta: Optional[Dict[str, Any]] = None,
) -> Tuple[Dict[str, Tuple[str, int]], str]:
    """
    收集工程全部（或指定单个）LD POU 的规范化 .ld 可读文本与梯级数：
    - 实机模式：通过探针 READ_LD 直读 IDE 实时内存（保留未 Ctrl+S 的手改梯形图）；
    - 纯离线模式：从磁盘 .elcx 加载读取。
    返回 ({pou_path: (ld_text, rung_count)}, source)。
    """
    ld_map: Dict[str, Tuple[str, int]] = {}

    if live_pid is not None:
        if pou_filter:
            full_path = pou_filter
            if state_ld_pous:
                for k in state_ld_pous:
                    if pou_filter in (k, k.split("/")[-1]):
                        full_path = k
                        break
            try:
                nets = cb_live.live_read_ld(live_pid, full_path)
                ld_map[full_path] = (ltc.nets_to_ld_text(nets), len(nets))
                return ld_map, "live_memory"
            except Exception:
                # 可能是 ST POU，不在此报错
                pass

        st = live_meta if (live_meta and live_meta.get("ok")) else cb_live.live_status(live_pid)
        if st.get("ok") and st.get("project_open"):
            for p in st.get("pous", []):
                if p.get("lang") != "LD":
                    continue
                pp = p["path"]
                if pou_filter and pou_filter not in (pp, pp.split("/")[-1]):
                    continue
                try:
                    nets = cb_live.live_read_ld(live_pid, pp)
                    ld_map[pp] = (ltc.nets_to_ld_text(nets), len(nets))
                except Exception:
                    pass
            return ld_map, "live_memory"

    prj = ec.ElcxProject.load(project_path)
    for info in prj.list_pous():
        if info["lang"] != "LD":
            continue
        pp = info["path"]
        if pou_filter and pou_filter not in (pp, info["name"]):
            continue
        node = prj.find_pou_node(pp)
        if node and node.get("pou"):
            nets = node["pou"].get("body") or []
            ld_map[pp] = (ltc.nets_to_ld_text(nets), len(nets))
    return ld_map, "disk_elcx"


def sync_pull(
    project_path: str,
    mirror_dir: Optional[str] = None,
    pid: Optional[int] = None,
    include_snapshots: bool = True,
    pou: Optional[str] = None,
    force_snapshots: bool = False,
    live_meta: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    拉取工程 ST（POU/**/*.st）与 LD（LD/**/*.ld）双向源码（实机内存极速直读）及只读声明快照到 mirror_dir。
    当磁盘 .elcx 的 mtime+size 未变化且 _readonly/ 已存在时，自动跳过重复解析磁盘 .elcx。
    """
    if not project_path or not os.path.isfile(project_path):
        raise FileNotFoundError(f"工程文件不存在: {project_path}")
    mdir = os.path.abspath(mirror_dir) if mirror_dir else default_mirror_dir(project_path)
    os.makedirs(mdir, exist_ok=True)

    old_state = _load_state(mdir)
    live_pid = _try_resolve_live_pid(project_path, pid=pid)
    codes, source, from_sci = _collect_current_st_sources(
        project_path, live_pid, pou_filter=pou, state_pous=old_state.get("pous")
    )
    ld_map, ld_source = _collect_current_ld_sources(
        project_path, live_pid, pou_filter=pou, state_ld_pous=old_state.get("ld_pous"), live_meta=live_meta
    )

    exported: List[Dict[str, Any]] = []
    entries: Dict[str, Dict[str, Any]] = dict(old_state.get("pous", {})) if pou else {}
    for pou_path, code in sorted(codes.items()):
        rel = _pou_rel_file(pou_path)
        fp = os.path.join(mdir, rel)
        os.makedirs(os.path.dirname(fp), exist_ok=True)
        norm = _norm_lf(code)
        with open(fp, "w", encoding="utf-8", newline="\n") as f:
            f.write(norm)
        sha = _sha256_norm(norm)
        entries[pou_path] = {
            "rel_file": rel.replace("\\", "/"),
            "sha256": sha,
            "lines": len(norm.splitlines()),
            "chars": len(norm),
        }
        exported.append({
            "pou_path": pou_path,
            "file": fp,
            "lines": len(norm.splitlines()),
            "from_scintilla": pou_path in from_sci,
        })

    exported_ld: List[Dict[str, Any]] = []
    ld_entries: Dict[str, Dict[str, Any]] = dict(old_state.get("ld_pous", {})) if pou else {}
    for pou_path, (ld_text, rung_cnt) in sorted(ld_map.items()):
        rel = _ld_rel_file(pou_path)
        fp = os.path.join(mdir, rel)
        os.makedirs(os.path.dirname(fp), exist_ok=True)
        with open(fp, "w", encoding="utf-8", newline="\n") as f:
            f.write(ld_text)
        sha = _sha256_norm(ld_text)
        ld_entries[pou_path] = {
            "rel_file": rel.replace("\\", "/"),
            "sha256": sha,
            "rungs": rung_cnt,
            "lines": len(ld_text.splitlines()),
            "chars": len(ld_text),
        }
        exported_ld.append({
            "pou_path": pou_path,
            "file": fp,
            "rungs": rung_cnt,
            "lines": len(ld_text.splitlines()),
        })

    st_stat = os.stat(project_path)
    elcx_sig = f"{int(st_stat.st_mtime)}:{st_stat.st_size}"
    ro_marker = os.path.join(mdir, "_readonly", "GLOBAL_VARS.st")
    snapshots: List[str] = []
    snapshots_skipped = False
    if include_snapshots and not pou:
        if (not force_snapshots) and old_state.get("elcx_sig") == elcx_sig and os.path.isfile(ro_marker):
            snapshots_skipped = True
        else:
            prj = ec.ElcxProject.load(project_path)
            snapshots = _write_readonly_snapshots(prj, mdir)

    state = {
        "version": 2,
        "project_path": os.path.abspath(project_path),
        "project_name": os.path.splitext(os.path.basename(project_path))[0],
        "elcx_sig": elcx_sig,
        "source": source,
        "live_pid": live_pid,
        "pulled_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "pous": entries,
        "ld_pous": ld_entries,
    }
    _save_state(mdir, state)

    ro_rel_list = [f"_readonly/{os.path.basename(x)}" for x in snapshots]
    if snapshots_skipped:
        ro_dir = os.path.join(mdir, "_readonly")
        if os.path.isdir(ro_dir):
            ro_rel_list = [
                f"_readonly/{fn}"
                for fn in ("GLOBAL_VARS.st", "DUTS.st", "LOCAL_VARS.st", "TASKS_AND_LD.md")
                if os.path.isfile(os.path.join(ro_dir, fn))
            ]

    return {
        "ok": True,
        "project_path": os.path.abspath(project_path),
        "mirror_dir": mdir,
        "source": source,
        "live_pid": live_pid,
        "from_scintilla": from_sci,
        "exported_count": len(exported),
        "exported_ld_count": len(exported_ld),
        "pous": [
            f"{e['pou_path']}({e['lines']}L{'*' if e['from_scintilla'] else ''})"
            for e in exported
        ],
        "ld_pous": [
            f"{e['pou_path']}({e['rungs']}R)"
            for e in exported_ld
        ],
        "readonly_snapshots": ro_rel_list,
        "snapshots_cached": snapshots_skipped,
    }


def sync_diff(
    project_path: str,
    mirror_dir: Optional[str] = None,
    pid: Optional[int] = None,
    pou: Optional[str] = None,
    max_diff_lines: int = 160,
) -> Dict[str, Any]:
    """
    三方比对 src_mirror/POU/*.st 与 src_mirror/LD/*.ld 与当前实机内存及上次 pull 基线哈希。
    """
    if not project_path or not os.path.isfile(project_path):
        raise FileNotFoundError(f"工程文件不存在: {project_path}")
    mdir = os.path.abspath(mirror_dir) if mirror_dir else default_mirror_dir(project_path)
    state = _load_state(mdir)
    state_pous: Dict[str, Dict[str, Any]] = state.get("pous", {})
    state_ld_pous: Dict[str, Dict[str, Any]] = state.get("ld_pous", {})

    live_pid = _try_resolve_live_pid(project_path, pid=pid)
    cur_codes, source, _ = _collect_current_st_sources(
        project_path, live_pid, pou_filter=pou, state_pous=state_pous
    )
    cur_lds, _ = _collect_current_ld_sources(
        project_path, live_pid, pou_filter=pou, state_ld_pous=state_ld_pous
    )

    items: List[Dict[str, Any]] = []
    counts = {"unchanged": 0, "mirror_modified": 0, "ide_modified": 0, "conflict": 0, "missing_mirror": 0}

    def _diff_one(
        pou_path: str,
        lang: str,
        cur_text: str,
        rel: str,
        base_sha: Optional[str],
        is_ld: bool,
    ) -> None:
        fp = os.path.join(mdir, rel)
        if not os.path.isfile(fp):
            counts["missing_mirror"] += 1
            items.append({"pou_path": pou_path, "lang": lang, "status": "missing_mirror", "file": fp})
            return

        mirror_raw = open(fp, "r", encoding="utf-8").read()
        mirror_cmp, parse_err = _canon_ld_text(mirror_raw) if is_ld else (mirror_raw, None)
        mir_sha = _sha256_norm(mirror_cmp)
        cur_sha = _sha256_norm(cur_text)

        if parse_err:
            status = "conflict" if (base_sha and cur_sha != base_sha) else "mirror_modified"
        elif mir_sha == cur_sha:
            status = "unchanged"
        elif base_sha is None or (cur_sha == base_sha and mir_sha != base_sha):
            status = "mirror_modified"
        elif mir_sha == base_sha and cur_sha != base_sha:
            status = "ide_modified"
        else:
            status = "conflict"

        counts[status] += 1
        entry: Dict[str, Any] = {"pou_path": pou_path, "lang": lang, "status": status, "file": fp}
        if parse_err:
            entry["parse_error"] = parse_err
        if status != "unchanged":
            udiff = list(difflib.unified_diff(
                _norm_lf(cur_text).splitlines(),
                _norm_lf(mirror_raw if parse_err else mirror_cmp).splitlines(),
                fromfile=f"{source}:{pou_path}",
                tofile=f"mirror:{rel}",
                lineterm="",
                n=2,
            ))
            entry["diff_lines"] = len(udiff)
            entry["diff"] = "\n".join(udiff[:max_diff_lines])
            if len(udiff) > max_diff_lines:
                entry["diff_truncated"] = True
        items.append(entry)

    for pou_path, cur_code in sorted(cur_codes.items()):
        if pou and pou not in (pou_path, pou_path.split("/")[-1]):
            continue
        rel = state_pous.get(pou_path, {}).get("rel_file") or _pou_rel_file(pou_path)
        _diff_one(pou_path, "ST", cur_code, rel, state_pous.get(pou_path, {}).get("sha256"), False)

    for pou_path, (cur_ld_text, _) in sorted(cur_lds.items()):
        if pou and pou not in (pou_path, pou_path.split("/")[-1]):
            continue
        rel = state_ld_pous.get(pou_path, {}).get("rel_file") or _ld_rel_file(pou_path)
        _diff_one(pou_path, "LD", cur_ld_text, rel, state_ld_pous.get(pou_path, {}).get("sha256"), True)

    changed_items = [x for x in items if x["status"] != "unchanged"]
    return {
        "ok": True,
        "mirror_dir": mdir,
        "source": source,
        "live_pid": live_pid,
        "has_baseline": bool(state_pous or state_ld_pous),
        "counts": counts,
        "changes": changed_items,
    }


def sync_push(
    project_path: str,
    mirror_dir: Optional[str] = None,
    pid: Optional[int] = None,
    pou: Optional[str] = None,
    force: bool = False,
    save_disk: Optional[bool] = None,
    compile_after: bool = True,
    open_tab: bool = False,
) -> Dict[str, Any]:
    """
    增量推回 src_mirror/POU/*.st 与 src_mirror/LD/*.ld 中已修改的文件：
    - 三方冲突检查：若 IDE 与镜像双边均被修改，默认拦截拒绝覆盖（除非 force=True）；
    - 实机已打开时：ST 原地刷新 Scintilla（保 Ctrl+Z），LD 原地重排刷新 CViewLD（不关标签），
      并默认自动跑静默原生 F7 编译；save_disk 默认为 False；
    - 纯离线模式时：无损写回 .elcx（自动在 .canopen_mcp_backups/ 备份）。
    """
    if not project_path or not os.path.isfile(project_path):
        raise FileNotFoundError(f"工程文件不存在: {project_path}")
    mdir = os.path.abspath(mirror_dir) if mirror_dir else default_mirror_dir(project_path)

    diff_res = sync_diff(project_path, mirror_dir=mdir, pid=pid, pou=pou)
    live_pid = diff_res["live_pid"]
    changes = diff_res["changes"]

    conflicts = [c for c in changes if c["status"] == "conflict"]
    if conflicts and not force:
        return {
            "ok": False,
            "blocked_by_conflict": True,
            "conflicts": conflicts,
            "hint": "检测到 CANopen Builder 实机代码/梯形图与 src_mirror 同时发生了修改！为防冲掉手改已自动拦截；请先 sync_pull 合并，或确认覆盖时显式传入 force=true。",
        }

    ide_only = [c for c in changes if c["status"] == "ide_modified"]
    to_push = [c for c in changes if c["status"] == "mirror_modified" or (force and c["status"] == "conflict")]

    # 先校验全部待推送 LD 语法与官方引脚名（避免推一半报错）
    parsed_ld_cache: Dict[str, Tuple[List[Dict[str, Any]], str]] = {}
    for item in to_push:
        if item.get("lang") == "LD":
            raw_txt = open(item["file"], "r", encoding="utf-8").read()
            nets = ltc.ld_text_to_nets(raw_txt)
            canon_txt = ltc.nets_to_ld_text(nets)
            parsed_ld_cache[item["pou_path"]] = (nets, canon_txt)

    if not to_push:
        return {
            "ok": True,
            "pushed_count": 0,
            "pushed": [],
            "ide_modified_only": [c["pou_path"] for c in ide_only],
            "note": "src_mirror 中没有待推送的修改。",
        }

    state = _load_state(mdir)
    state_pous = state.setdefault("pous", {})
    state_ld_pous = state.setdefault("ld_pous", {})
    pushed: List[Dict[str, Any]] = []

    if live_pid is not None:
        for item in to_push:
            pou_path = item["pou_path"]
            lang = item.get("lang", "ST")
            if lang == "LD":
                nets, canon_txt = parsed_ld_cache[pou_path]
                r = cb_live.live_write_ld(live_pid, pou_path, nets, open_tab=open_tab)
                if not r.get("ok"):
                    return {
                        "ok": False,
                        "error": f"零重载推送 LD {pou_path} 失败: {r.get('error')}",
                        "pushed_so_far": pushed,
                    }
                sha = _sha256_norm(canon_txt)
                state_ld_pous[pou_path] = {
                    "rel_file": os.path.relpath(item["file"], mdir).replace("\\", "/"),
                    "sha256": sha,
                    "rungs": len(nets),
                    "lines": len(canon_txt.splitlines()),
                    "chars": len(canon_txt),
                }
                pushed.append({
                    "pou_path": pou_path,
                    "lang": "LD",
                    "inplace_refresh": r.get("inplace_refresh", False),
                    "rungs": len(nets),
                })
            else:
                mirror_code = open(item["file"], "r", encoding="utf-8").read()
                crlf_code = _to_crlf(mirror_code)
                r = cb_live.live_write_st(live_pid, pou_path, crlf_code, open_tab=open_tab)
                if not r.get("ok"):
                    return {
                        "ok": False,
                        "error": f"零重载推送 ST {pou_path} 失败: {r.get('error')}",
                        "pushed_so_far": pushed,
                    }
                sha = _sha256_norm(mirror_code)
                state_pous[pou_path] = {
                    "rel_file": os.path.relpath(item["file"], mdir).replace("\\", "/"),
                    "sha256": sha,
                    "lines": len(_norm_lf(mirror_code).splitlines()),
                    "chars": len(_norm_lf(mirror_code)),
                }
                pushed.append({
                    "pou_path": pou_path,
                    "lang": "ST",
                    "mode": r.get("mode", "live"),
                    "lines": state_pous[pou_path]["lines"],
                })

        res: Dict[str, Any] = {
            "ok": True,
            "mode": "live_zero_reload",
            "live_pid": live_pid,
            "pushed_count": len(pushed),
            "pushed": pushed,
            "ide_modified_skipped": [c["pou_path"] for c in ide_only],
        }
        if compile_after:
            cmp_r = cb_live.live_compile(live_pid)
            if cmp_r.get("ok") and cmp_r.get("compile_ok") and not cmp_r.get("warnings"):
                cmp_r = {k: cmp_r[k] for k in ("ok", "compile_ok", "error_count", "warning_count", "summary") if k in cmp_r}
            res["compile"] = cmp_r
        if save_disk is True:
            res["save"] = cb_live.live_save(live_pid)
        state["last_push_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
        _save_state(mdir, state)
        return res

    # 纯离线模式：无损写回 .elcx
    prj = ec.ElcxProject.load(project_path)
    for item in to_push:
        pou_path = item["pou_path"]
        lang = item.get("lang", "ST")
        node = prj.find_pou_node(pou_path)
        if not node or not node.get("pou"):
            continue
        if lang == "LD":
            nets, canon_txt = parsed_ld_cache[pou_path]
            node["pou"]["body"] = nets
            state_ld_pous[pou_path] = {
                "rel_file": os.path.relpath(item["file"], mdir).replace("\\", "/"),
                "sha256": _sha256_norm(canon_txt),
                "rungs": len(nets),
                "lines": len(canon_txt.splitlines()),
                "chars": len(canon_txt),
            }
            pushed.append({"pou_path": pou_path, "lang": "LD", "mode": "offline_elcx", "rungs": len(nets)})
        else:
            mirror_code = open(item["file"], "r", encoding="utf-8").read()
            node["pou"]["body"] = _to_crlf(mirror_code)
            sha = _sha256_norm(mirror_code)
            state_pous[pou_path] = {
                "rel_file": os.path.relpath(item["file"], mdir).replace("\\", "/"),
                "sha256": sha,
                "lines": len(_norm_lf(mirror_code).splitlines()),
                "chars": len(_norm_lf(mirror_code)),
            }
            pushed.append({"pou_path": pou_path, "lang": "ST", "mode": "offline_elcx", "lines": state_pous[pou_path]["lines"]})

    do_save = True if save_disk is None else bool(save_disk)
    if do_save:
        cb_live.guard_disk_write(project_path, force_disk=False)
        prj.save(project_path, backup=True)
    state["last_push_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
    _save_state(mdir, state)
    return {
        "ok": True,
        "mode": "offline_elcx",
        "saved_disk": do_save,
        "pushed_count": len(pushed),
        "pushed": pushed,
    }
