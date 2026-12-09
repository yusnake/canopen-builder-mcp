# -*- coding: utf-8 -*-
"""
台达 CANopen Builder 6.10 全栈 MCP Server v1.2.0（纯 Python 标准库 JSON-RPC 2.0 stdio，零外部依赖）。

v1.2.0 极速压缩与准确率升级：
1. 1 步开局：cb_project(action="sync_pull") 无需先查 instances/status，单实例自动锁 PID + 批量拉 ST + 缓存 _readonly/ 快照 + 返回工程元信息；
2. 4 步合 1 步原子新建：cb_st(create) / cb_ld(create) 一次完成「补全局变量 + 增量新建 POU + 局部挂任务 + 原生 F7 编译」；
3. 全工具免传冗长 path：传 pid（或单开实例）自动走内存缓存解析工程路径；
4. .elcx (mtime_ns:size) 指纹缓存 + 实机内存叠加态（Live Shadow Overlay）：
   - 连续多次不落盘热更全局/局部变量、任务、追加 LD 梯级自动累加，绝不互相覆盖；
   - cb_st(read/replace) 在实机态直读实时内存，绝不拿旧磁盘覆盖未保存手改；
5. 全写入工具统一支持 compile_after=true（成功零报错时自动精简编译日志），并支持 cb_manual(batch_symbols) 一次批量查多条指令引脚；
6. 紧凑 JSON 序列化，显著降低每轮工具调用 token 与延迟。

严格安全红线：
- 严禁触发下载（33093）、上传（33098）、联机（33045）、运行/停止（32854/32856）、在线修改（33590）、
  变量强置（33051）、清除程序或固件升级；
- 探针内建 PE 指纹校验 + 在线状态写保护（Com::IsTask(ONLINE) 时硬拦截一切内存修改）；
- 所有离线落盘自动在同级 .canopen_mcp_backups/ 生成时间戳备份，严禁改写软件安装目录任何文件。
"""

from __future__ import annotations

import copy
import json
import os
import sys
import traceback
from typing import Any, Callable, Dict, List, Optional, Tuple

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import cb_analysis
import cb_live
from cb_manual import get_manual
import cb_sync
import elcx_codec as ec
from ld_preview import render_ld_png

SERVER_INFO = {
    "name": "canopen-builder-mcp",
    "version": "1.5.0",
}

MCP_INSTRUCTIONS = (
    "Delta CANopen Builder 6.10 (.elcx) 全栈零闪动 MCP 服务（v1.5.0）。\n"
    "【调用前必守】严禁猜测参数名！本服务已开启严格 Schema 校验（拒绝未知参数与空壳正文）：\n"
    "- ST 程序用 cb_st：正文参数名为 code（不是 body），不要传 language；write/create 禁止空正文（需空程序显式传 allow_empty=true）。\n"
    "- LD 梯形图用 cb_ld：正文参数名为 ld_text（极简DSL，推荐）或 rungs/stages（不是 body），548 官方库自动补全并校验引脚。\n"
    "- 变量/DUT 用 cb_vars：变量列表为 vars[]，结构体成员为 members[]，upsert_dut 可顺带 global_table/global_vars 一步声明并自动建用户表。\n"
    "- 交叉引用用 cb_xref：查引用传 symbol；重命名传 old_name/new_name（先 dry_run=true 预览）。\n"
    "- 运动/监视表：CNC 用 cb_motion(write_cnc, name, gcode)；监视表用 cb_project(watch_write, watch1/watch2)。\n"
    "【极速 1~2 步闭环】\n"
    "1) 开局 1 步：cb_project(action='sync_pull') 自动锁唯一实例并拉取全量 ST(POU/*.st) 与 LD(LD/*.ld) + _readonly/ 快照；锁 pid 后所有调用可省 path。\n"
    "2) 改现有 ST/LD（2 步）：改 src_mirror 文件 -> cb_project(action='sync_push', pou=..., pid=..., local_vars=[...], global_vars=[...], compile_after=true)。\n"
    "3) 新建 ST/LD（1 步 4 合 1）：cb_st(create, code=...) / cb_ld(create, ld_text=...) 顺带 global_vars/local_vars/task/compile_after；多步有依赖时串行，仅末步 compile_after=true。\n"
    "【台达 PLC 必守避坑】ST 中 EDGEPOS/EDGENEG 必须放 IF 外无条件每周期执行，FB 显式传 EN:=TRUE，引脚以 .lib 官方拼写为准（如 MC_MoveAbsolute 为 ContinousUpdate）；LD 中功能块左能流接 EN，TON/CTU 仍需显式给 IN/CU。\n"
    "【安全红线】严禁触发真机下载/上传/联机/强置/启停；监控联机态 4 信号硬拦截写入编译保存；IDE 打开工程时离线写盘自动双写拦截（实机默认 save_disk=false 由工程师 Ctrl+S 落盘）；严禁翻看 server/*.py 或用脚本旁路读写 .elcx。\n"
    "完整参数速查可通过 MCP Resource `canopen://workflow-guide` 读取。"
)

# 进程级 .elcx 磁盘指纹缓存: abs_path_lower -> (mtime_ns:size, ElcxProject)
_ELCX_CACHE: Dict[str, Tuple[str, ec.ElcxProject]] = {}
# PID -> project_path 缓存（避免每轮重复传超长中文路径或重复查 STATUS）
_PID_PATH_CACHE: Dict[int, str] = {}


def _elcx_sig(path: str) -> str:
    st = os.stat(path)
    return f"{st.st_mtime_ns}:{st.st_size}"


def _load_prj(path: str, mutable: bool = False) -> ec.ElcxProject:
    if not path or not os.path.isfile(path):
        raise FileNotFoundError(f"目标 .elcx 工程文件不存在: {path}")
    abs_p = os.path.abspath(path)
    key = abs_p.lower()
    sig = _elcx_sig(abs_p)
    hit = _ELCX_CACHE.get(key)
    if hit and hit[0] == sig:
        return copy.deepcopy(hit[1]) if mutable else hit[1]
    prj = ec.ElcxProject.load(abs_p)
    _ELCX_CACHE[key] = (sig, prj)
    return copy.deepcopy(prj) if mutable else prj


def _save_prj(prj: ec.ElcxProject, path: str, force_disk: bool = False) -> None:
    abs_p = os.path.abspath(path)
    # 离线写盘前强制通过双写与监控态硬拦截闸门（监控中即使 force_disk=True 也绝不放行！）
    cb_live.guard_disk_write(abs_p, force_disk=force_disk)
    prj.save(abs_p, backup=True)
    _ELCX_CACHE[abs_p.lower()] = (_elcx_sig(abs_p), copy.deepcopy(prj))


def _norm_var(v: Dict[str, Any], default_scope: int = 4) -> Dict[str, Any]:
    sc = v.get("scope", default_scope)
    if isinstance(sc, str):
        sc = ec.VAR_SCOPE_CODES.get(sc.upper(), default_scope)
    return {
        "scope": sc,
        "scope_name": ec.VAR_SCOPE_NAMES.get(sc, str(sc)),
        "const": bool(v.get("const", False)),
        "retain": bool(v.get("retain", False)),
        "flag3": bool(v.get("flag3", False)),
        "name": str(v.get("name", "")),
        "type": str(v.get("type", "BOOL")),
        "address": str(v.get("address", v.get("addr", ""))),
        "init": str(v.get("init", "")),
        "comment": str(v.get("comment", "")),
        "alias": str(v.get("alias", "")),
        "extra_u32": int(v.get("extra_u32", 0)),
        "flags": list(v.get("flags", [0, 0, 0, 0])),
    }


def _compact_compile(cmp_r: Dict[str, Any]) -> Dict[str, Any]:
    if cmp_r.get("ok") and cmp_r.get("compile_ok") and not cmp_r.get("warnings"):
        return {
            k: cmp_r[k]
            for k in ("ok", "compile_ok", "error_count", "warning_count", "summary")
            if k in cmp_r
        }
    return cmp_r


def _want_save_disk(args: Dict[str, Any], pid: Optional[int]) -> bool:
    if "save_disk" in args and args["save_disk"] is not None:
        return bool(args["save_disk"])
    # 实机模式默认不直接覆写磁盘 .elcx（由工程师 Ctrl+S 统一落盘，杜绝磁盘与内存冲突）；纯离线模式默认落盘
    return pid is None


def _resolve_pid_and_path(args: Dict[str, Any], need_path: bool = True) -> Tuple[Optional[int], str]:
    pid_in = args.get("pid")
    path = args.get("path") or ""
    want_live = bool(args.get("live_sync")) or (pid_in is not None)

    pid: Optional[int] = int(pid_in) if pid_in is not None else None
    if want_live and pid is None:
        pid = cb_live.resolve_pid(project_path=path or None)

    if not path and need_path:
        if pid is not None and pid in _PID_PATH_CACHE and os.path.isfile(_PID_PATH_CACHE[pid]):
            path = _PID_PATH_CACHE[pid]
        else:
            if pid is None:
                pid = cb_live.resolve_pid()
            st = cb_live.live_status(pid)
            path = st.get("project_path", "")
            if not path:
                raise ValueError("未能从实机窗口自动获取工程路径，请显式传入 path (.elcx)")
    if pid is not None and path:
        _PID_PATH_CACHE[pid] = os.path.abspath(path)
    return pid, path


def _build_pou_node(
    name: str,
    lang: str,
    pou_type: str,
    body: Any,
    ret_type: str = "",
    comment: str = "",
    local_vars: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    lang_code = {"LD": 2, "ST": 4, "CFC": 6}.get(lang.upper(), 4)
    pt_code = {"PRG": 0, "FB": 1, "FC": 2}.get(pou_type.upper(), 0)
    return {
        "auth": [],
        "name": name,
        "children": [],
        "pou": {
            "pou_type": pt_code,
            "pou_type_name": pou_type.upper(),
            "name": name,
            "comment": comment,
            "lang": lang_code,
            "lang_name": lang.upper(),
            "ret_type": ret_type,
            "flag_id": 0xFFFFFFFF,
            "local_vdt": {
                "auth": [],
                "s1": "",
                "name": name,
                "flag": 0,
                "vars": local_vars or [],
            },
            "has_body": True,
            "body": body,
        },
    }


def _upsert_global_helper(
    path: str,
    pid: Optional[int],
    tbl_name: str,
    vars_in: List[Dict[str, Any]],
    replace_all: bool = False,
    create_table: bool = False,
    save_disk: bool = False,
    open_tab: bool = False,
    force_disk: bool = False,
) -> Dict[str, Any]:
    prj = None
    tbl = None

    # 实机态优先直接从 IDE 实时内存读取该全局变量表（完整保留工程师未 Ctrl+S 的手改变量！）
    if pid is not None and not save_disk:
        try:
            tbl = cb_live.live_read_global_vars(pid, tbl_name)
        except Exception:
            tbl = None

    if tbl is None:
        prj = _load_prj(path, mutable=save_disk)
        raw_tbl = prj.get_global_var_table(tbl_name, create_if_missing=create_table)
        if not raw_tbl:
            raise KeyError(f"未找到全局变量表: {tbl_name}（可传 create_table=true 自动创建）")
        tbl = raw_tbl if save_disk else copy.deepcopy(raw_tbl)

    if replace_all:
        tbl["vars"] = [_norm_var(v, default_scope=0) for v in vars_in]
    else:
        idx_map = {v["name"].lower(): i for i, v in enumerate(tbl["vars"])}
        for raw_v in vars_in:
            nv = _norm_var(raw_v, default_scope=0)
            k = nv["name"].lower()
            if k in idx_map:
                tbl["vars"][idx_map[k]] = nv
            else:
                idx_map[k] = len(tbl["vars"])
                tbl["vars"].append(nv)

    if save_disk:
        assert prj is not None
        _save_prj(prj, path, force_disk=force_disk)

    out: Dict[str, Any] = {"ok": True, "table": tbl_name, "var_count": len(tbl["vars"])}
    if pid is not None:
        out["live_sync"] = cb_live.live_write_global_vars(pid, tbl_name, tbl, open_tab=open_tab)
    return out


def _upsert_local_helper(
    path: str,
    pid: Optional[int],
    pou_name: str,
    vars_in: List[Dict[str, Any]],
    replace_all: bool = False,
    save_disk: bool = False,
    force_disk: bool = False,
) -> Dict[str, Any]:
    prj = None
    vdt = None

    if pid is not None and not save_disk:
        try:
            vdt = cb_live.live_read_local_vars(pid, pou_name)
        except Exception:
            vdt = None

    if vdt is None:
        prj = _load_prj(path, mutable=save_disk)
        node = prj.find_pou_node(pou_name)
        if node and node.get("pou"):
            raw_vdt = node["pou"]["local_vdt"]
            vdt = raw_vdt if save_disk else copy.deepcopy(raw_vdt)
        elif pid is not None and not save_disk:
            vdt = {"auth": [], "s1": "", "name": pou_name.split("/")[-1], "flag": 0, "vars": []}
        else:
            raise KeyError(f"未找到 POU: {pou_name}")

    if replace_all:
        vdt["vars"] = [_norm_var(v, default_scope=4) for v in vars_in]
    else:
        idx_map = {v["name"].lower(): i for i, v in enumerate(vdt["vars"])}
        for raw_v in vars_in:
            nv = _norm_var(raw_v, default_scope=4)
            k = nv["name"].lower()
            if k in idx_map:
                vdt["vars"][idx_map[k]] = nv
            else:
                idx_map[k] = len(vdt["vars"])
                vdt["vars"].append(nv)

    if save_disk:
        assert prj is not None
        _save_prj(prj, path, force_disk=force_disk)
    out: Dict[str, Any] = {"ok": True, "pou": pou_name, "var_count": len(vdt["vars"])}
    if pid is not None:
        out["live_sync"] = cb_live.live_write_local_vars(pid, pou_name, vdt)
    return out


def _apply_sidecar_vars(
    args: Dict[str, Any],
    path: str,
    pid: Optional[int],
    pou_name: str,
    save_disk: bool,
    out: Dict[str, Any],
) -> None:
    """在修改已有 ST/LD 或 sync_push 时，顺带原子补齐 global_vars 与 local_vars，避免多拆 2~3 步。"""
    if args.get("global_vars"):
        gtbl = args.get("global_table", "全局变量")
        out["global_vars"] = _upsert_global_helper(
            path=path,
            pid=pid,
            tbl_name=gtbl,
            vars_in=args["global_vars"],
            create_table=bool(args.get("create_table", True)),
            save_disk=save_disk,
            force_disk=bool(args.get("force_disk", False)),
        )
    if args.get("local_vars") and pou_name:
        out["local_vars"] = _upsert_local_helper(
            path=path,
            pid=pid,
            pou_name=pou_name,
            vars_in=args["local_vars"],
            save_disk=save_disk,
            force_disk=bool(args.get("force_disk", False)),
        )


def _update_task_helper(
    path: str,
    pid: Optional[int],
    task_name: str,
    pous: Optional[List[str]] = None,
    add_pous: Optional[List[str]] = None,
    remove_pous: Optional[List[str]] = None,
    interval_ms: Optional[int] = None,
    priority: Optional[int] = None,
    watchdog_enable: Optional[bool] = None,
    watchdog_ms: Optional[int] = None,
    save_disk: bool = False,
    force_disk: bool = False,
) -> Dict[str, Any]:
    prj = None
    target = None

    # 实机态优先直接从 IDE 实时内存读取该任务（完整保留工程师未 Ctrl+S 的手挂 POU！）
    if pid is not None and not save_disk:
        try:
            target = cb_live.live_read_task(pid, task_name)
        except Exception:
            target = None

    if target is None:
        prj = _load_prj(path, mutable=save_disk)
        if not prj.taskgro:
            raise KeyError("工程不含任务表")
        raw_t = next((t for t in prj.taskgro["tasks"] if t["name"] == task_name), None)
        if not raw_t:
            raise KeyError(f"未找到任务: {task_name}")
        target = raw_t if save_disk else copy.deepcopy(raw_t)

    if pous is not None:
        target["pous"] = [str(x) for x in pous]
    if add_pous:
        for pn in add_pous:
            if pn not in target["pous"]:
                target["pous"].append(str(pn))
    if remove_pous:
        rm = set(remove_pous)
        target["pous"] = [x for x in target["pous"] if x not in rm]
    if interval_ms is not None:
        target["interval_ms"] = int(interval_ms)
    if priority is not None:
        target["priority"] = int(priority)
    if watchdog_enable is not None:
        target["watchdog_enable"] = bool(watchdog_enable)
    if watchdog_ms is not None:
        target["watchdog_ms"] = int(watchdog_ms)

    if save_disk:
        assert prj is not None
        _save_prj(prj, path, force_disk=force_disk)

    out: Dict[str, Any] = {"ok": True, "task": target["name"], "pous": target["pous"]}
    if pid is not None:
        out["live_sync"] = cb_live.live_write_task(pid, task_name, target)
    return out


def _create_pou_common(
    lang: str,
    args: Dict[str, Any],
    body: Any,
    path: str,
    pid: Optional[int],
) -> Dict[str, Any]:
    """ST / LD 4合1原子新建共用实现：补全局变量 + 建 POU + 同步镜像 + 局部挂任务 + 静默编译。"""
    name = args.get("name") or args.get("pou", "")
    if not name:
        raise ValueError("create 需要提供 name")
    folder = args.get("folder", "")
    pou_type = args.get("pou_type", "PRG")
    local_vars = [_norm_var(v, default_scope=4) for v in (args.get("local_vars") or [])]
    save_disk = _want_save_disk(args, pid)

    out: Dict[str, Any] = {"ok": True, "name": name, "folder": folder, "pou_type": pou_type}
    if lang == "LD":
        out["rung_count"] = len(body)
    else:
        out["chars"] = len(body)
        out["lines"] = len(body.splitlines())

    if args.get("global_vars"):
        out["global_vars"] = _upsert_global_helper(
            path=path,
            pid=pid,
            tbl_name=args.get("global_table", "全局变量"),
            vars_in=args["global_vars"],
            create_table=bool(args.get("create_table", True)),
            save_disk=save_disk,
            force_disk=bool(args.get("force_disk", False)),
        )

    if save_disk:
        prj = _load_prj(path, mutable=True)
        node = prj.upsert_pou(
            name=name, lang=lang, pou_type=pou_type, body=body, folder=folder,
            ret_type=args.get("ret_type", ""), comment=args.get("comment", ""), local_vars=local_vars,
        )
        _save_prj(prj, path)
    else:
        node = _build_pou_node(
            name=name, lang=lang, pou_type=pou_type, body=body,
            ret_type=args.get("ret_type", ""), comment=args.get("comment", ""), local_vars=local_vars,
        )

    full_pou_path = f"{folder}/{name}" if folder else name
    mirror_path = path or (_PID_PATH_CACHE.get(pid, "") if pid is not None else "")
    sync_fn = cb_sync.update_ld_mirror_entry if lang == "LD" else cb_sync.update_mirror_entry

    if pid is not None:
        lr = cb_live.live_add_pou(pid, node, folder=folder, open_tab=bool(args.get("open_tab", False)))
        out["live_sync"] = lr
        if lr.get("ok"):
            sync_fn(mirror_path, full_pou_path, body)
    elif save_disk and path:
        sync_fn(path, full_pou_path, body)

    if args.get("task"):
        out["task_attach"] = _update_task_helper(
            path=path, pid=pid, task_name=str(args["task"]), add_pous=[name], save_disk=save_disk,
        )
    if pid is not None and args.get("compile_after"):
        out["compile"] = _compact_compile(cb_live.live_compile(pid))
    return out


# =============================================================================
# 1. cb_project: 1步开局双向同步 / 工程摘要 / 体检 / 模板建工程 / 监视表
# =============================================================================

def tool_cb_project(args: Dict[str, Any]) -> Dict[str, Any]:
    action = args.get("action", "info")
    path = args.get("path") or ""

    if action == "templates":
        return {"templates": ec.list_available_templates()}

    if action == "create":
        device = args.get("device", "DVP50MC")
        if not path:
            raise ValueError("create 需要提供输出 path (.elcx)")
        if os.path.exists(path):
            cb_live.guard_disk_write(path, force_disk=bool(args.get("force_disk", False)))
        prj = ec.create_project_from_template(
            device_name=device,
            out_path=path,
            project_name=args.get("project_name"),
        )
        return {"ok": True, "path": os.path.abspath(path), "summary": prj.summary()}

    # 双向 src_mirror 同步（sync_pull 支持 1 步开局：自动锁唯一实例 + 拉全部 ST + 缓存只读快照 + 返回工程元信息）
    if action in ("sync_pull", "sync_diff", "sync_push"):
        pid_in = args.get("pid")
        live_meta: Optional[Dict[str, Any]] = None
        if not path:
            if pid_in is None:
                insts = cb_live.list_instances()
                acc = [i for i in insts if i.get("accessible")]
                if len(acc) == 0:
                    return {
                        "ok": False,
                        "error": "未检测到普通权限运行中的 CANopen Builder 实例；请传 path 走离线模式或用普通权限启动软件",
                        "instances": insts,
                    }
                if len(acc) > 1:
                    return {
                        "ok": False,
                        "need_pid": True,
                        "error": "检测到多个 CANopen Builder 实例，请显式传入 pid 防串台",
                        "instances": insts,
                    }
                pid_in = acc[0]["pid"]
            live_meta = cb_live.live_status(int(pid_in))
            path = live_meta.get("project_path", "")
            if not path:
                raise ValueError("未能从实机窗口自动获取工程路径，请显式传入 path (.elcx)")
            _PID_PATH_CACHE[int(pid_in)] = os.path.abspath(path)
        elif pid_in is not None:
            _PID_PATH_CACHE[int(pid_in)] = os.path.abspath(path)
            if action == "sync_pull" and not args.get("pou"):
                try:
                    live_meta = cb_live.live_status(int(pid_in))
                except Exception:
                    live_meta = None

        if action == "sync_pull":
            res = cb_sync.sync_pull(
                project_path=path,
                mirror_dir=args.get("mirror_dir"),
                pid=pid_in,
                include_snapshots=bool(args.get("include_snapshots", True)),
                pou=args.get("pou"),
                live_meta=live_meta,
            )
            if live_meta and live_meta.get("ok"):
                res["tasks"] = live_meta.get("tasks", [])
                res["gvl_tables"] = live_meta.get("gvl_tables", [])
                res["dut_tables"] = live_meta.get("dut_tables", [])
                res["online"] = live_meta.get("online", False)
            return res
        if action == "sync_diff":
            return cb_sync.sync_diff(
                project_path=path,
                mirror_dir=args.get("mirror_dir"),
                pid=pid_in,
                pou=args.get("pou"),
                max_diff_lines=int(args.get("max_diff_lines", 160)),
            )
        sidecar: Dict[str, Any] = {}
        eff_save = bool(args.get("save_disk")) if args.get("save_disk") is not None else (pid_in is None)
        _apply_sidecar_vars(args, path, int(pid_in) if pid_in is not None else None, args.get("pou") or "", eff_save, sidecar)
        res_push = cb_sync.sync_push(
            project_path=path,
            mirror_dir=args.get("mirror_dir"),
            pid=pid_in,
            pou=args.get("pou"),
            force=bool(args.get("force", False)),
            save_disk=args.get("save_disk"),
            compile_after=bool(args.get("compile_after", True)),
            open_tab=bool(args.get("open_tab", False)),
        )
        if sidecar:
            res_push.update(sidecar)
        return res_push

    pid, path = _resolve_pid_and_path(args, need_path=True)

    if action == "info":
        return _load_prj(path, mutable=False).summary()

    if action == "check":
        prj = _load_prj(path, mutable=False)
        res = cb_analysis.check_project(prj)
        res["summary"] = prj.summary()
        return res

    if action == "watch_read":
        prj = _load_prj(path, mutable=False)
        return {"watch1": prj.watch1, "watch2": prj.watch2}

    if action == "watch_write":
        prj = _load_prj(path, mutable=True)
        if "watch1" in args:
            prj.watch1 = [str(x) for x in args["watch1"]]
        if "watch2" in args:
            prj.watch2 = [str(x) for x in args["watch2"]]
        _save_prj(prj, path)
        return {"ok": True, "watch1": prj.watch1, "watch2": prj.watch2}

    raise ValueError(f"未知 cb_project action: {action}")


# =============================================================================
# 2. cb_vars: 全局变量表 / POU 局部变量表 / DUT 结构体与枚举
# =============================================================================

def tool_cb_vars(args: Dict[str, Any]) -> Dict[str, Any]:
    action = args.get("action", "list_tables")
    pid, path = _resolve_pid_and_path(args, need_path=True)

    if action == "list_tables":
        if pid is not None:
            st = cb_live.live_status(pid)
            if st.get("ok"):
                return {
                    "global_var_tables": st.get("gvl_tables", []),
                    "dut_tables": st.get("dut_tables", []),
                    "source": "live_memory",
                }
        prj = _load_prj(path, mutable=False)
        return {"global_var_tables": prj.list_global_var_tables(), "duts": prj.list_duts()}

    if action == "read_global":
        tbl_name = args.get("table", "")
        if tbl_name and pid is not None:
            try:
                tbl = cb_live.live_read_global_vars(pid, tbl_name)
                return {"table": tbl["name"], "var_count": len(tbl["vars"]), "vars": tbl["vars"], "source": "live_memory"}
            except Exception:
                pass
        prj = _load_prj(path, mutable=False)
        if not tbl_name:
            return {"tables": [
                {"name": t["name"], "flag": t["flag"], "vars": t["vars"]}
                for t in (prj.vdtgro or {}).get("tables", [])
            ]}
        tbl = prj.get_global_var_table(tbl_name)
        if not tbl:
            raise KeyError(f"未找到全局变量表: {tbl_name}")
        return {"table": tbl["name"], "var_count": len(tbl["vars"]), "vars": tbl["vars"]}

    if action == "upsert_global":
        tbl_name = args.get("table")
        vars_in = args.get("vars")
        if not tbl_name:
            raise ValueError("upsert_global 需要提供 table 名称")
        if vars_in is None or (not vars_in and not args.get("replace_all")):
            raise ValueError("upsert_global 需要提供非空参数 'vars'（变量定义列表）；如需清空表请显式传 replace_all=true")
        save_disk = _want_save_disk(args, pid)
        out = _upsert_global_helper(
            path=path,
            pid=pid,
            tbl_name=tbl_name,
            vars_in=vars_in,
            replace_all=bool(args.get("replace_all", False)),
            create_table=bool(args.get("create_table", False)),
            save_disk=save_disk,
            open_tab=bool(args.get("open_tab", False)),
            force_disk=bool(args.get("force_disk", False)),
        )
        if pid is not None and args.get("compile_after"):
            out["compile"] = _compact_compile(cb_live.live_compile(pid))
        return out

    if action == "delete_global":
        tbl_name = args.get("table", "")
        names = {n.lower() for n in (args.get("names") or [])}
        if not names:
            raise ValueError("delete_global 需要提供非空参数 'names'（待删除变量名列表）")
        save_disk = _want_save_disk(args, pid)
        prj = None
        tbl = None
        if pid is not None and not save_disk:
            try:
                tbl = cb_live.live_read_global_vars(pid, tbl_name)
            except Exception:
                tbl = None
        if tbl is None:
            prj = _load_prj(path, mutable=save_disk)
            raw_tbl = prj.get_global_var_table(tbl_name)
            if not raw_tbl:
                raise KeyError(f"未找到全局变量表: {tbl_name}")
            tbl = raw_tbl if save_disk else copy.deepcopy(raw_tbl)
        before = len(tbl["vars"])
        tbl["vars"] = [v for v in tbl["vars"] if v["name"].lower() not in names]
        if save_disk:
            assert prj is not None
            _save_prj(prj, path, force_disk=bool(args.get("force_disk", False)))
        out = {"ok": True, "table": tbl_name, "removed": before - len(tbl["vars"]), "var_count": len(tbl["vars"])}
        if pid is not None:
            out["live_sync"] = cb_live.live_write_global_vars(pid, tbl_name, tbl)
            if args.get("compile_after"):
                out["compile"] = _compact_compile(cb_live.live_compile(pid))
        return out

    if action == "read_local":
        pou_name = args.get("pou", "")
        if pid is not None:
            try:
                vdt = cb_live.live_read_local_vars(pid, pou_name)
                return {"pou": pou_name, "var_count": len(vdt["vars"]), "vars": vdt["vars"], "source": "live_memory"}
            except Exception:
                pass
        prj = _load_prj(path, mutable=False)
        node = prj.find_pou_node(pou_name)
        if not node or not node.get("pou"):
            raise KeyError(f"未找到 POU: {pou_name}")
        vdt = node["pou"]["local_vdt"]
        return {"pou": pou_name, "var_count": len(vdt["vars"]), "vars": vdt["vars"]}

    if action == "upsert_local":
        pou_name = args.get("pou", "")
        vars_in = args.get("vars")
        if vars_in is None or (not vars_in and not args.get("replace_all")):
            raise ValueError("upsert_local 需要提供非空参数 'vars'（局部变量列表）；如需清空请显式传 replace_all=true")
        save_disk = _want_save_disk(args, pid)
        out = _upsert_local_helper(
            path=path,
            pid=pid,
            pou_name=pou_name,
            vars_in=vars_in,
            replace_all=bool(args.get("replace_all", False)),
            save_disk=save_disk,
            force_disk=bool(args.get("force_disk", False)),
        )
        if pid is not None and args.get("compile_after"):
            out["compile"] = _compact_compile(cb_live.live_compile(pid))
        return out

    if action == "read_dut":
        table_filter = args.get("table", "")
        dut_name = (args.get("name") or "").lower()
        if pid is not None:
            try:
                if table_filter:
                    tbl_names = [table_filter]
                else:
                    st = cb_live.live_status(pid)
                    tbl_names = st.get("dut_tables", [])
                out_items = []
                for tnm in tbl_names:
                    tbl = cb_live.live_read_dut(pid, tnm)
                    for it in tbl.get("items", []):
                        if not dut_name or it["name"].lower() == dut_name:
                            out_items.append({"table": tbl["name"], **it})
                return {"duts": out_items, "source": "live_memory"}
            except Exception:
                pass
        prj = _load_prj(path, mutable=False)
        if not prj.dttgro:
            return {"duts": []}
        out_items = []
        for tbl in prj.dttgro.get("tables", []):
            if table_filter and tbl["name"].lower() != table_filter.lower():
                continue
            for it in tbl.get("items", []):
                if not dut_name or it["name"].lower() == dut_name:
                    out_items.append({"table": tbl["name"], **it})
        return {"duts": out_items}

    if action == "upsert_dut":
        table_name = args.get("table", "DtTable")
        dut_name = args.get("name", "")
        kind = args.get("kind", "STRUCT").upper()
        members = args.get("members") or []
        if not dut_name:
            raise ValueError("upsert_dut 需要提供 name")
        if not members and not args.get("allow_empty"):
            raise ValueError("upsert_dut 需要提供非空参数 'members'（结构体/枚举成员列表）；如确需空定义请传 allow_empty=true")
        save_disk = _want_save_disk(args, pid)
        create_table = bool(args.get("create_table", True))
        prj = None
        tbl = None

        # 实机态优先直接从 IDE 实时内存读取该 DUT 表（完整保留工程师未 Ctrl+S 的手改数据结构！）
        if pid is not None and not save_disk:
            try:
                tbl = cb_live.live_read_dut(pid, table_name)
            except Exception:
                tbl = None

        if tbl is None:
            if save_disk:
                prj = _load_prj(path, mutable=True)
                if not prj.dttgro:
                    prj.has_dtt = 1
                    prj.dttgro = {"auth": [], "s1": "", "s2": "", "tables": []}
                tbl = next((t for t in prj.dttgro["tables"] if t["name"] == table_name), None)
                if tbl is None:
                    if not create_table:
                        raise KeyError(f"未找到数据类型表: {table_name}")
                    tbl = {"auth": [], "s1": "", "s2": "", "name": table_name, "items": []}
                    prj.dttgro["tables"].append(tbl)
            else:
                if not create_table:
                    raise KeyError(f"实机未找到数据类型表: {table_name}（传 create_table=true 可自动新建）")
                tbl = {"auth": [], "s1": "", "s2": "", "name": table_name, "items": []}

        children = [
            {
                "flag": 1,
                "name": str(m.get("name", "")),
                "type": str(m.get("type", "BOOL")),
                "init": str(m.get("init", "")),
                "s4": "",
                "s5": "",
                "comment": str(m.get("comment", "")),
                "bits": [0, 0, 1, 0],
                "children": [],
            }
            for m in members
        ]
        new_item = {
            "flag": 0,
            "name": dut_name,
            "type": kind,
            "init": "",
            "s4": "",
            "s5": "",
            "comment": str(args.get("comment", "")),
            "bits": [0, 0, 0, 0],
            "children": children,
        }
        existing_i = next((i for i, x in enumerate(tbl["items"]) if x["name"].lower() == dut_name.lower()), -1)
        if existing_i >= 0:
            tbl["items"][existing_i] = new_item
        else:
            tbl["items"].append(new_item)

        out: Dict[str, Any] = {"ok": True, "table": table_name, "name": dut_name, "member_count": len(children)}

        # 离线写盘态且顺带声明 global_vars 时，在同一次内存事务内合并落盘（原子无半成功态、仅生成 1 份备份）
        if save_disk:
            assert prj is not None
            if args.get("global_vars"):
                gtbl_name = args.get("global_table", "全局变量")
                gtbl_obj = prj.get_global_var_table(gtbl_name, create_if_missing=create_table)
                if not gtbl_obj:
                    raise KeyError(f"未找到全局变量表: {gtbl_name}（可传 create_table=true 自动创建）")
                idx_map = {v["name"].lower(): i for i, v in enumerate(gtbl_obj["vars"])}
                for raw_v in args["global_vars"]:
                    nv = _norm_var(raw_v, default_scope=0)
                    k = nv["name"].lower()
                    if k in idx_map:
                        gtbl_obj["vars"][idx_map[k]] = nv
                    else:
                        idx_map[k] = len(gtbl_obj["vars"])
                        gtbl_obj["vars"].append(nv)
                out["global_vars"] = {"ok": True, "table": gtbl_name, "var_count": len(gtbl_obj["vars"])}
            _save_prj(prj, path, force_disk=bool(args.get("force_disk", False)))

        if pid is not None:
            out["live_sync"] = cb_live.live_write_dut(
                pid, table_name, tbl,
                create_table=create_table,
                open_tab=bool(args.get("open_tab", False)),
            )
            if args.get("global_vars"):
                gtbl = args.get("global_table", "全局变量")
                out["global_vars"] = _upsert_global_helper(
                    path=path,
                    pid=pid,
                    tbl_name=gtbl,
                    vars_in=args["global_vars"],
                    create_table=create_table,
                    save_disk=False,
                    force_disk=bool(args.get("force_disk", False)),
                )
        if pid is not None and args.get("compile_after"):
            out["compile"] = _compact_compile(cb_live.live_compile(pid))
        return out

    raise ValueError(f"未知 cb_vars action: {action}")


# =============================================================================
# 3. cb_st: ST 编程语言全控制（实机零盘直读直写 + 4合1原子新建 + 离线无损）
# =============================================================================

def tool_cb_st(args: Dict[str, Any]) -> Dict[str, Any]:
    action = args.get("action", "read")
    pou_name = args.get("pou", "")
    need_path = not (action in ("read", "write", "replace") and args.get("pid") is not None and not args.get("save_disk"))
    pid, path = _resolve_pid_and_path(args, need_path=need_path)

    if action == "list":
        if pid is not None:
            st = cb_live.live_status(pid)
            return {"pous": [p for p in st.get("pous", []) if p.get("lang") == "ST"], "source": "live"}
        prj = _load_prj(path, mutable=False)
        return {"pous": [p for p in prj.list_pous() if p["lang"] == "ST"]}

    if action == "read":
        start_line = int(args.get("start_line", 1))
        end_line = args.get("end_line")
        if pid is not None:
            rd = cb_live.live_read_st(pid, pou_name)
            if not rd.get("ok"):
                raise KeyError(rd.get("error", f"读取实机 ST 失败: {pou_name}"))
            code = rd.get("code", "")
            lines = code.splitlines()
            if end_line is not None:
                code_out = "\n".join(lines[max(0, start_line - 1):int(end_line)])
            elif start_line > 1:
                code_out = "\n".join(lines[start_line - 1:])
            else:
                code_out = code
            return {
                "pou": pou_name,
                "source": "live",
                "from_scintilla": rd.get("from_scintilla", False),
                "total_lines": len(lines),
                "code": code_out,
            }
        prj = _load_prj(path, mutable=False)
        node = prj.find_pou_node(pou_name)
        if not node or not node.get("pou"):
            raise KeyError(f"未找到 POU: {pou_name}")
        p = node["pou"]
        if p["lang"] != 4:
            raise ValueError(f"POU {pou_name!r} 语言是 {p['lang_name']}，不是 ST")
        code = p.get("body") or ""
        lines = code.splitlines()
        if end_line is not None:
            code_out = "\n".join(lines[max(0, start_line - 1):int(end_line)])
        elif start_line > 1:
            code_out = "\n".join(lines[start_line - 1:])
        else:
            code_out = code
        return {
            "pou": pou_name,
            "pou_type": p["pou_type_name"],
            "ret_type": p.get("ret_type", ""),
            "comment": p.get("comment", ""),
            "total_lines": len(lines),
            "local_var_count": len(p["local_vdt"]["vars"]),
            "code": code_out,
        }

    if action == "write":
        if "code" not in args:
            raise ValueError("cb_st(action='write') 缺少必需参数 'code'（ST 程序正文）；为防误清空已有程序已拦截")
        code = str(args.get("code") or "")
        if not code.strip() and not args.get("allow_empty"):
            raise ValueError("cb_st(action='write') 的参数 'code' 为空或纯空白！为防静默清空程序已拦截；如确需清空请显式传 allow_empty=true")
        save_disk = _want_save_disk(args, pid)
        out: Dict[str, Any] = {"ok": True, "pou": pou_name, "chars": len(code), "lines": len(code.splitlines())}
        _apply_sidecar_vars(args, path, pid, pou_name, save_disk, out)
        if save_disk:
            prj = _load_prj(path, mutable=True)
            node = prj.find_pou_node(pou_name)
            if not node or not node.get("pou"):
                raise KeyError(f"未找到 ST POU: {pou_name}（如需新建请使用 action='create'）")
            p = node["pou"]
            if p["lang"] != 4:
                raise ValueError(f"POU {pou_name!r} 不是 ST 语言")
            p["body"] = code
            _save_prj(prj, path)
        if pid is not None:
            out["live_sync"] = cb_live.live_write_st(pid, pou_name, code, open_tab=bool(args.get("open_tab", False)))
            if out["live_sync"].get("ok"):
                p_for_mirror = path or _PID_PATH_CACHE.get(pid, "")
                cb_sync.update_mirror_entry(p_for_mirror, pou_name, code)
            if args.get("compile_after"):
                out["compile"] = _compact_compile(cb_live.live_compile(pid))
        elif save_disk and path:
            cb_sync.update_mirror_entry(path, pou_name, code)
        return out

    if action == "replace":
        target = args.get("target", "")
        replacement = args.get("replacement", "")
        if not target:
            raise ValueError("replace 需要提供非空 target")
        save_disk = _want_save_disk(args, pid)
        if pid is not None:
            rd = cb_live.live_read_st(pid, pou_name)
            if not rd.get("ok"):
                raise KeyError(rd.get("error", f"读取实机 ST 失败: {pou_name}"))
            old_code = rd.get("code", "")
            cnt = old_code.count(target)
            if cnt == 0:
                # 兼容 LF/CRLF 换行差异
                t_crlf = target.replace("\r\n", "\n").replace("\n", "\r\n")
                r_crlf = replacement.replace("\r\n", "\n").replace("\n", "\r\n")
                cnt = old_code.count(t_crlf)
                if cnt == 0:
                    raise ValueError(f"在实机 ST POU {pou_name!r} 中未找到目标片段")
                new_code = old_code.replace(t_crlf, r_crlf)
            else:
                new_code = old_code.replace(target, replacement)
            out = {"ok": True, "pou": pou_name, "replacements": cnt}
            _apply_sidecar_vars(args, path, pid, pou_name, save_disk, out)
            if save_disk and path:
                prj = _load_prj(path, mutable=True)
                node = prj.find_pou_node(pou_name)
                if node and node.get("pou"):
                    node["pou"]["body"] = new_code
                    _save_prj(prj, path)
            out["live_sync"] = cb_live.live_write_st(pid, pou_name, new_code, open_tab=bool(args.get("open_tab", False)))
            if out["live_sync"].get("ok"):
                p_for_mirror = path or _PID_PATH_CACHE.get(pid, "")
                cb_sync.update_mirror_entry(p_for_mirror, pou_name, new_code)
            if args.get("compile_after"):
                out["compile"] = _compact_compile(cb_live.live_compile(pid))
            return out

        out_off: Dict[str, Any] = {"ok": True, "pou": pou_name}
        _apply_sidecar_vars(args, path, None, pou_name, save_disk, out_off)
        prj = _load_prj(path, mutable=True)
        node = prj.find_pou_node(pou_name)
        if not node or not node.get("pou"):
            raise KeyError(f"未找到 POU: {pou_name}")
        p = node["pou"]
        if p["lang"] != 4:
            raise ValueError(f"POU {pou_name!r} 不是 ST 语言")
        old_code = p.get("body") or ""
        cnt = old_code.count(target)
        if cnt == 0:
            raise ValueError(f"在 ST POU {pou_name!r} 中未找到目标片段")
        new_code = old_code.replace(target, replacement)
        p["body"] = new_code
        if save_disk:
            _save_prj(prj, path)
            cb_sync.update_mirror_entry(path, pou_name, new_code)
        out_off["replacements"] = cnt
        return out_off

    if action == "create":
        if "code" not in args:
            raise ValueError("cb_st(action='create') 缺少必需参数 'code'（ST 程序正文，注意参数名是 code 而不是 body）；如确需创建空壳程序请显式传 code=\"\" 与 allow_empty=true")
        code = str(args.get("code") or "")
        if not code.strip() and not args.get("allow_empty"):
            raise ValueError("cb_st(action='create') 的参数 'code' 为空或纯空白！为防静默创建“编译 0 错误”的空壳程序已自动拦截；如确需创建空程序请显式传 allow_empty=true")
        return _create_pou_common("ST", args, code, path, pid)

    if action == "delete":
        prj = _load_prj(path, mutable=True)
        ok = prj.delete_pou(pou_name)
        if not ok:
            raise KeyError(f"未找到 POU: {pou_name}")
        _save_prj(prj, path)
        return {"ok": True, "deleted": pou_name}

    raise ValueError(f"未知 cb_st action: {action}")


# =============================================================================
# 4. cb_ld: 梯形图（LD）全控制（声明式建梯级 + 4合1原子新建 + PNG 预览）
# =============================================================================

def _build_rungs_from_specs(rungs_spec: List[Dict[str, Any]], id_seed: int = 0x10000100, start_idx: int = 0) -> List[Dict[str, Any]]:
    nets: List[Dict[str, Any]] = []
    for i, sp in enumerate(rungs_spec):
        if "records" in sp:
            nets.append(sp)
        else:
            nets.append(ec.build_ld_rung(
                stages=sp.get("stages", []),
                comment=sp.get("comment", ""),
                label=sp.get("label", ""),
                is_commented=bool(sp.get("is_commented", False)),
                id_base=id_seed + i * 0x2000,
                rung_idx=start_idx + i,
            ))
    return nets


def _parse_ld_args_to_nets(args: Dict[str, Any], id_seed: int = 0x10000100, start_idx: int = 0) -> List[Dict[str, Any]]:
    """支持 ld_text (极简可读DSL) 或 rungs[] / stages[][] 声明式结构。"""
    if args.get("ld_text") is not None:
        import ld_text_codec as ltc
        nets = ltc.ld_text_to_nets(str(args["ld_text"]), id_seed=id_seed)
        for i, net in enumerate(nets):
            net["hdr"] = [start_idx + i, (start_idx + i) * 140, (start_idx + i + 1) * 140, int((net.get("hdr") or [0, 0, 84, 0])[3])]
        return nets
    rungs_in = args.get("rungs")
    if rungs_in is None and "stages" in args:
        rungs_in = [args]
    return _build_rungs_from_specs(rungs_in or [], id_seed=id_seed, start_idx=start_idx)


def _commit_ld_nets(
    pou_name: str,
    nets: List[Dict[str, Any]],
    path: str,
    pid: Optional[int],
    save_disk: bool,
    args: Dict[str, Any],
    out: Dict[str, Any],
    prj: Optional[ec.ElcxProject] = None,
) -> Dict[str, Any]:
    """write_rungs / append_rung / update_rung 共用的落盘、实机原地刷写、镜像联动与编译收口。"""
    _apply_sidecar_vars(args, path, pid, pou_name, save_disk, out)
    if save_disk:
        if prj is None:
            prj = _load_prj(path, mutable=True)
        node = prj.find_pou_node(pou_name)
        if not node or not node.get("pou"):
            raise KeyError(f"未找到 LD POU: {pou_name}")
        if node["pou"]["lang"] != 2:
            raise ValueError(f"POU {pou_name!r} 语言不是 LD")
        node["pou"]["body"] = nets
        _save_prj(prj, path)
    if pid is not None:
        lr = cb_live.live_write_ld(pid, pou_name, nets, open_tab=bool(args.get("open_tab", False)))
        out["live_sync"] = lr
        if lr.get("ok"):
            cb_sync.update_ld_mirror_entry(path or _PID_PATH_CACHE.get(pid, ""), pou_name, nets)
        if args.get("compile_after"):
            out["compile"] = _compact_compile(cb_live.live_compile(pid))
    elif save_disk and path:
        cb_sync.update_ld_mirror_entry(path, pou_name, nets)
    return out


def tool_cb_ld(args: Dict[str, Any]) -> Dict[str, Any]:
    import ld_text_codec as ltc

    action = args.get("action", "read")
    pou_name = args.get("pou", "")
    need_path = not (action in ("list", "read", "write_rungs", "append_rung", "update_rung") and args.get("pid") is not None and not args.get("save_disk"))
    pid, path = _resolve_pid_and_path(args, need_path=need_path)

    if action == "list":
        if pid is not None:
            st = cb_live.live_status(pid)
            if st.get("ok"):
                return {"pous": [p for p in st.get("pous", []) if p.get("lang") == "LD"], "source": "live_memory"}
        prj = _load_prj(path, mutable=False)
        return {"pous": [p for p in prj.list_pous() if p["lang"] == "LD"]}

    if action == "create":
        has_ld_input = any(k in args for k in ("ld_text", "rungs", "stages"))
        nets_new = _parse_ld_args_to_nets(args) if has_ld_input else []
        if (not has_ld_input or not nets_new) and not args.get("allow_empty"):
            raise ValueError("cb_ld(action='create') 缺少非空梯形图内容（请传 'ld_text' 极简 DSL 或 'rungs' / 'stages'）；为防生成空壳 LD 已拦截，如确需空程序请传 allow_empty=true")
        return _create_pou_common("LD", args, nets_new, path, pid)

    save_disk = _want_save_disk(args, pid)

    if action == "write_rungs":
        has_ld_input = any(k in args for k in ("ld_text", "rungs", "stages"))
        new_nets = _parse_ld_args_to_nets(args) if has_ld_input else []
        if (not has_ld_input or not new_nets) and not args.get("allow_empty"):
            raise ValueError("cb_ld(action='write_rungs') 缺少非空梯形图内容（请传 'ld_text' 或 'rungs' / 'stages'）；如确需清空请传 allow_empty=true")
        out = {"ok": True, "pou": pou_name, "rung_count": len(new_nets)}
        return _commit_ld_nets(pou_name, new_nets, path, pid, save_disk, args, out)

    # 读取已有梯级（实机态优先直读 IDE 实时内存，保留工程师未保存的手改梯级！）
    nets_live: Optional[List[Dict[str, Any]]] = None
    if pid is not None and not save_disk:
        try:
            nets_live = cb_live.live_read_ld(pid, pou_name)
        except Exception:
            nets_live = None

    if nets_live is not None:
        nets: List[Dict[str, Any]] = nets_live
        prj = None
    else:
        prj = _load_prj(path, mutable=(action in ("append_rung", "update_rung") and save_disk))
        node = prj.find_pou_node(pou_name)
        if not node or not node.get("pou"):
            raise KeyError(f"未找到 LD POU: {pou_name}")
        p = node["pou"]
        if p["lang"] != 2:
            raise ValueError(f"POU {pou_name!r} 语言是 {p['lang_name']}，不是 LD")
        nets = p.get("body") or [] if save_disk else copy.deepcopy(p.get("body") or [])

    if action == "read":
        start = int(args.get("start_rung", 0))
        end = args.get("end_rung")
        sliced = nets[start:int(end)] if end is not None else nets[start:]
        res: Dict[str, Any] = {
            "pou": pou_name,
            "total_rungs": len(nets),
            "ld_text": ltc.nets_to_ld_text(sliced),
            "source": "live_memory" if nets_live is not None else "disk_elcx",
        }
        if args.get("include_raw"):
            res["rungs_raw"] = sliced
        return res

    if action == "append_rung":
        has_ld_input = any(k in args for k in ("ld_text", "rungs", "stages"))
        added = _parse_ld_args_to_nets(args, id_seed=0x10000100 + len(nets) * 0x2000, start_idx=len(nets)) if has_ld_input else []
        if not added:
            raise ValueError("cb_ld(action='append_rung') 缺少非空梯级内容（请传 'ld_text' 或 'rungs' / 'stages'）")
        nets.extend(added)
        out = {"ok": True, "pou": pou_name, "added": len(added), "rung_count": len(nets)}
        return _commit_ld_nets(pou_name, nets, path, pid, save_disk, args, out, prj=prj)

    if action == "update_rung":
        if "index" not in args:
            raise ValueError("update_rung 需要提供 0 基梯级序号 index")
        idx = int(args["index"])
        if idx < 0:
            idx = len(nets) + idx
        if idx < 0 or idx >= len(nets):
            raise IndexError(f"梯级索引越界: index={args['index']}, 当前共 {len(nets)} 段梯级")
        repl = _parse_ld_args_to_nets(args, id_seed=0x10000100 + (len(nets) + idx + 1) * 0x2000, start_idx=idx)
        if not repl:
            raise ValueError("update_rung 需要提供新梯级内容（ld_text / rungs / stages）")
        nets[idx:idx + 1] = repl
        out = {"ok": True, "pou": pou_name, "updated_index": idx, "rung_count": len(nets)}
        return _commit_ld_nets(pou_name, nets, path, pid, save_disk, args, out, prj=prj)

    if action == "preview_png":
        out_png = args.get("out_path") or os.path.join(
            os.path.dirname(os.path.abspath(path)),
            f"preview_{pou_name.replace('/', '_')}.png",
        )
        return render_ld_png(
            nets,
            out_path=out_png,
            pou_name=pou_name,
            start_rung=int(args.get("start_rung", 0)),
            end_rung=int(args["end_rung"]) if args.get("end_rung") is not None else None,
        )

    raise ValueError(f"未知 cb_ld action: {action}")


# =============================================================================
# 5. cb_tasks: 任务调度配置（周期 / 优先级 / 看门狗 / 挂载 POU 列表）
# =============================================================================

def tool_cb_tasks(args: Dict[str, Any]) -> Dict[str, Any]:
    action = args.get("action", "list")
    pid, path = _resolve_pid_and_path(args, need_path=True)

    if action == "list":
        if pid is not None:
            st = cb_live.live_status(pid)
            live_tasks = []
            for tname in st.get("tasks", []):
                try:
                    live_tasks.append(cb_live.live_read_task(pid, tname))
                except Exception:
                    pass
            if live_tasks:
                return {"tasks": live_tasks, "source": "live_memory"}
        prj = _load_prj(path, mutable=False)
        return {"tasks": prj.list_tasks()}

    if action in ("update", "set_pous"):
        task_name = args.get("task", "NewTask1")
        save_disk = _want_save_disk(args, pid)
        out = _update_task_helper(
            path=path,
            pid=pid,
            task_name=task_name,
            pous=args.get("pous"),
            add_pous=args.get("add_pous"),
            remove_pous=args.get("remove_pous"),
            interval_ms=args.get("interval_ms"),
            priority=args.get("priority"),
            watchdog_enable=args.get("watchdog_enable"),
            watchdog_ms=args.get("watchdog_ms"),
            save_disk=save_disk,
        )
        if pid is not None and args.get("compile_after"):
            out["compile"] = _compact_compile(cb_live.live_compile(pid))
        return out

    raise ValueError(f"未知 cb_tasks action: {action}")


# =============================================================================
# 6. cb_motion: 电子凸轮（CAM）与 CNC G 代码程序读写
# =============================================================================

def tool_cb_motion(args: Dict[str, Any]) -> Dict[str, Any]:
    action = args.get("action", "list")
    _, path = _resolve_pid_and_path(args, need_path=True)

    if action == "list":
        prj = _load_prj(path, mutable=False)
        return {"cams": prj.list_cams(), "cncs": prj.list_cncs()}

    if action == "read_cam":
        prj = _load_prj(path, mutable=False)
        name = args.get("name", "")
        for c in (prj.camgro or {}).get("cams", []):
            if c["name"] == name:
                return {"cam": c}
        raise KeyError(f"未找到电子凸轮表: {name}")

    if action == "update_cam_points":
        prj = _load_prj(path, mutable=True)
        name = args.get("name", "")
        pts_in = args.get("points") or []
        for c in (prj.camgro or {}).get("cams", []):
            if c["name"] == name:
                new_pts = []
                for p in pts_in:
                    new_pts.append({
                        "master_pos": float(p.get("master_pos", p.get("master", 0.0))),
                        "slave_pos": float(p.get("slave_pos", p.get("slave", 0.0))),
                        "slave_vel": float(p.get("slave_vel", 0.0)),
                        "slave_acc": float(p.get("slave_acc", 0.0)),
                        "extra_doubles": list(p.get("extra_doubles", [0.0] * 11)),
                        "curve_type": int(p.get("curve_type", 0)),
                        "flag": int(p.get("flag", 1)),
                    })
                c["points"] = new_pts
                _save_prj(prj, path)
                return {"ok": True, "name": name, "point_count": len(new_pts)}
        raise KeyError(f"未找到电子凸轮表: {name}")

    if action == "read_cnc":
        prj = _load_prj(path, mutable=False)
        name = args.get("name", "")
        for c in (prj.cncgro or {}).get("cncs", []):
            if c["name"] == name:
                return {"cnc": c}
        raise KeyError(f"未找到 CNC 程序: {name}")

    if action == "write_cnc":
        name = args.get("name", "")
        if not name:
            raise ValueError("cb_motion(action='write_cnc') 缺少必需参数 'name'")
        if "gcode" not in args:
            raise ValueError("cb_motion(action='write_cnc') 缺少必需参数 'gcode'")
        prj = _load_prj(path, mutable=True)
        gcode = str(args.get("gcode") or "")
        if not prj.cncgro:
            prj.has_cnc = 1
            prj.cncgro = {"auth": [], "s1": "", "cncs": []}
        hit = next((c for c in prj.cncgro["cncs"] if c["name"] == name), None)
        if hit:
            hit["gcode"] = gcode
            if "comment" in args:
                hit["comment"] = str(args["comment"])
        else:
            prj.cncgro["cncs"].append({
                "auth": [], "name": name, "flag": 0,
                "comment": str(args.get("comment", "")), "gcode": gcode,
            })
        _save_prj(prj, path)
        return {"ok": True, "name": name, "lines": len(gcode.splitlines())}

    raise ValueError(f"未知 cb_motion action: {action}")


# =============================================================================
# 7. cb_xref: 全工程交叉引用与安全重命名
# =============================================================================

def tool_cb_xref(args: Dict[str, Any]) -> Dict[str, Any]:
    action = args.get("action", "xref")
    _, path = _resolve_pid_and_path(args, need_path=True)

    if action == "xref":
        prj = _load_prj(path, mutable=False)
        symbol = args.get("symbol", "")
        if not symbol:
            raise ValueError("xref 需要提供 symbol")
        return cb_analysis.xref_symbol(prj, symbol, max_hits=int(args.get("max_hits", 200)))

    if action == "rename":
        dry_run = bool(args.get("dry_run", True))
        prj = _load_prj(path, mutable=not dry_run)
        old_name = args.get("old_name", "")
        new_name = args.get("new_name", "")
        res = cb_analysis.rename_symbol(prj, old_name, new_name, dry_run=dry_run)
        if not dry_run and res["total_replacements"] > 0:
            _save_prj(prj, path)
            res["saved"] = True
        return res

    raise ValueError(f"未知 cb_xref action: {action}")


# =============================================================================
# 8. cb_manual: 官方中文 CHM 手册与 536 个系统 FB/FC/STRUCT 引脚签名速查
# =============================================================================

def tool_cb_manual(args: Dict[str, Any]) -> Dict[str, Any]:
    action = args.get("action", "search_symbols")
    man = get_manual()

    if action == "search_symbols":
        hits = man.search_symbols(
            query=args.get("query", ""),
            lib=args.get("lib", ""),
            kind=args.get("kind", ""),
            limit=int(args.get("limit", 30)),
        )
        return {
            "count": len(hits),
            "symbols": [
                {
                    "lib": s["lib"],
                    "name": s["name"],
                    "kind": s["kind"],
                    "category": s.get("category", ""),
                    "pin_count": s["pin_count"],
                }
                for s in hits
            ],
        }

    if action == "symbol_detail":
        name = args.get("name") or args.get("query", "")
        d = man.get_symbol_detail(name)
        if not d:
            return {"ok": False, "error": f"未找到系统符号: {name!r}", "suggestions": [x["name"] for x in man.search_symbols(name, limit=8)]}
        return {"ok": True, "symbol": d}

    if action == "batch_symbols":
        names = args.get("names") or []
        if not names and args.get("query"):
            names = [x.strip() for x in str(args["query"]).split(",") if x.strip()]
        found: Dict[str, Any] = {}
        missing: List[str] = []
        for nm in names:
            d = man.get_symbol_detail(str(nm))
            if d:
                found[d["name"]] = d
            else:
                missing.append(str(nm))
        return {"ok": True, "count": len(found), "symbols": found, "missing": missing}

    if action == "search_topics":
        hits = man.search_topics(args.get("query", ""), limit=int(args.get("limit", 20)))
        return {"count": len(hits), "topics": hits}

    if action == "read_topic":
        topic = args.get("topic") or args.get("query", "")
        return man.read_chm_topic(topic, max_chars=int(args.get("max_chars", 6000)))

    raise ValueError(f"未知 cb_manual action: {action}")


# =============================================================================
# 9. cb_live: 实机零重载控制（多实例枚举 / 降权启动 / 实时读写 / 原生 F7 编译 / 保存 / 截图）
# =============================================================================

def tool_cb_live(args: Dict[str, Any]) -> Dict[str, Any]:
    action = args.get("action", "instances")

    if action == "instances":
        insts = cb_live.list_instances()
        for it in insts:
            if it.get("pid") and it.get("project_path"):
                _PID_PATH_CACHE[it["pid"]] = os.path.abspath(it["project_path"])
        return {"instances": insts}

    if action == "launch":
        return cb_live.launch_ide(
            project_path=args.get("path"),
            wait_seconds=float(args.get("wait_seconds", 12.0)),
        )

    pid = cb_live.resolve_pid(pid=args.get("pid"), project_path=args.get("path"))

    if action == "attach":
        return cb_live.ensure_probe(pid)
    if action == "eject":
        return cb_live.eject_probe(pid)
    if action == "status":
        st = cb_live.live_status(pid)
        if st.get("project_path"):
            _PID_PATH_CACHE[pid] = os.path.abspath(st["project_path"])
        return st
    if action == "open_pou":
        return cb_live.live_open_pou(pid, args.get("pou", ""))
    if action == "read_st":
        return cb_live.live_read_st(pid, args.get("pou", ""))
    if action == "write_st":
        if "code" not in args:
            raise ValueError("cb_live(action='write_st') 缺少必需参数 'code'（ST 正文）")
        code_str = str(args.get("code") or "")
        if not code_str.strip() and not args.get("allow_empty"):
            raise ValueError("cb_live(action='write_st') 的参数 'code' 为空或纯空白！如确需清空请显式传 allow_empty=true")
        res = cb_live.live_write_st(
            pid,
            args.get("pou", ""),
            code_str,
            open_tab=bool(args.get("open_tab", False)),
        )
        if res.get("ok"):
            p_for_mirror = args.get("path") or _PID_PATH_CACHE.get(pid, "")
            cb_sync.update_mirror_entry(p_for_mirror, args.get("pou", ""), code_str)
            if args.get("compile_after"):
                res["compile"] = _compact_compile(cb_live.live_compile(pid))
        return res
    if action == "compile":
        return _compact_compile(cb_live.live_compile(pid, timeout_ms=int(args.get("timeout_ms", 25000))))
    if action == "save":
        return cb_live.live_save(pid)
    if action == "screenshot":
        insts = [i for i in cb_live.list_instances() if i["pid"] == pid]
        if not insts or not insts[0]["main_hwnd"]:
            raise RuntimeError(f"未找到 PID={pid} 的主窗口句柄")
        out_png = args.get("out_path") or os.path.join(_HERE, "test_run", f"live_pid_{pid}.png")
        return cb_live.capture_window_png(insts[0]["main_hwnd"], out_png)

    raise ValueError(f"未知 cb_live action: {action}")


# =============================================================================
# MCP Tool Schema 注册表
# =============================================================================

TOOL_DEFS: List[Dict[str, Any]] = [
    {
        "name": "cb_project",
        "description": "台达 CANopen Builder 6.10 (.elcx) 工程管理与 CODESYS 同款全栈 ST+LD 双向 src_mirror 同步：1步开局直拉全部 ST(POU/*.st) 与 LD(LD/*.ld)(sync_pull)、三方红绿 Diff(sync_diff)、冲突拦截+顺带补全局/局部变量+零重载原地推回+静默 F7 编译(sync_push)、摘要(info)、静态体检(check)、模板建工程(templates/create)、监视表(watch_read/watch_write)。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["info", "check", "templates", "create", "sync_pull", "sync_diff", "sync_push", "watch_read", "watch_write"]},
                "path": {"type": "string", "description": ".elcx 路径（实机模式可省略，自动按 pid 或唯一实例解析）"},
                "device": {"type": "string", "description": "create 时的控制器型号，如 DVP50MC / DVP15MC / AS524C / AS516E"},
                "project_name": {"type": "string"},
                "mirror_dir": {"type": "string", "description": "镜像目录，默认 <工程目录>/src_mirror"},
                "pou": {"type": "string", "description": "仅拉取/比对/推送指定 ST 或 LD POU"},
                "local_vars": {"type": "array", "items": {"type": "object"}, "description": "sync_push 时顺带补齐 pou 的局部变量"},
                "global_table": {"type": "string", "default": "全局变量", "description": "sync_push 时顺带补齐全局变量的表名"},
                "global_vars": {"type": "array", "items": {"type": "object"}, "description": "sync_push 时顺带补齐的全局变量"},
                "include_snapshots": {"type": "boolean", "default": True},
                "force_snapshots": {"type": "boolean", "default": False},
                "create_table": {"type": "boolean", "default": True},
                "force": {"type": "boolean", "default": False},
                "force_disk": {"type": "boolean", "default": False},
                "save_disk": {"type": "boolean", "description": "实机模式默认 false（由工程师 Ctrl+S）；离线模式默认 true"},
                "compile_after": {"type": "boolean", "default": True},
                "open_tab": {"type": "boolean", "default": False},
                "max_diff_lines": {"type": "integer", "default": 160},
                "live_sync": {"type": "boolean"},
                "pid": {"type": "integer"},
                "watch1": {"type": "array", "items": {"type": "string"}},
                "watch2": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["action"],
            "additionalProperties": False,
        },
    },
    {
        "name": "cb_vars",
        "description": "读写全局变量表、POU 局部变量表与 DUT 结构体/枚举；支持 live_sync=true 免关标签原地刷新、upsert_dut 顺带声明全局实例(global_table/global_vars)与 compile_after=true 一步编译验收（实机态可省略 path）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["list_tables", "read_global", "upsert_global", "delete_global", "read_local", "upsert_local", "read_dut", "upsert_dut"]},
                "path": {"type": "string", "description": ".elcx 路径（实机态传 pid 时可省略）"},
                "table": {"type": "string", "description": "全局变量表名或 DUT 表名"},
                "pou": {"type": "string", "description": "POU 路径或名称（read_local/upsert_local 用）"},
                "vars": {"type": "array", "items": {"type": "object"}, "description": "[{name, type, scope, address, init, comment, retain, const}]"},
                "global_table": {"type": "string", "default": "全局变量", "description": "upsert_dut 时顺带声明全局变量的表名"},
                "global_vars": {"type": "array", "items": {"type": "object"}, "description": "upsert_dut 时顺带声明的全局结构体实例变量"},
                "names": {"type": "array", "items": {"type": "string"}},
                "name": {"type": "string"},
                "kind": {"type": "string", "description": "STRUCT 或 ENUM"},
                "members": {"type": "array", "items": {"type": "object"}},
                "comment": {"type": "string"},
                "create_table": {"type": "boolean"},
                "replace_all": {"type": "boolean"},
                "allow_empty": {"type": "boolean", "default": False},
                "force_disk": {"type": "boolean", "default": False},
                "save_disk": {"type": "boolean", "description": "实机态默认 false，离线默认 true"},
                "live_sync": {"type": "boolean"},
                "compile_after": {"type": "boolean", "default": False},
                "open_tab": {"type": "boolean", "default": False},
                "pid": {"type": "integer"},
            },
            "required": ["action"],
            "additionalProperties": False,
        },
    },
    {
        "name": "cb_st",
        "description": "读写/增量替换/4合1原子新建/删除 ST POU：write/replace/create 均支持同一次调用顺带补齐 global_vars + local_vars + 原生静默编译(compile_after)，create 还可顺带局部挂任务(task)（实机态可省略 path）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["list", "read", "write", "replace", "create", "delete"]},
                "path": {"type": "string", "description": ".elcx 路径（实机态传 pid 时可省略）"},
                "pou": {"type": "string", "description": "POU 路径（如 PRG/MAIN 或 轴控）"},
                "name": {"type": "string", "description": "create 时的新 POU 名称"},
                "folder": {"type": "string", "description": "create 时的所属文件夹（空为根目录）"},
                "pou_type": {"type": "string", "enum": ["PRG", "FB", "FC"], "default": "PRG"},
                "ret_type": {"type": "string"},
                "comment": {"type": "string"},
                "code": {"type": "string", "description": "ST 程序正文（注意参数名必须是 code，不是 body；write/create 默认禁止空正文）"},
                "allow_empty": {"type": "boolean", "default": False, "description": "显式允许写入/创建空 ST 程序"},
                "target": {"type": "string"},
                "replacement": {"type": "string"},
                "local_vars": {"type": "array", "items": {"type": "object"}, "description": "create/write/replace 时顺带补齐的局部变量"},
                "global_table": {"type": "string", "default": "全局变量", "description": "create/write/replace 时顺带写入全局变量的表名"},
                "global_vars": {"type": "array", "items": {"type": "object"}, "description": "create/write/replace 时顺带追加的全局变量列表"},
                "create_table": {"type": "boolean", "default": True},
                "force_disk": {"type": "boolean", "default": False},
                "task": {"type": "string", "description": "create 时顺带局部挂入的任务名（如 NewTask1）"},
                "start_line": {"type": "integer"},
                "end_line": {"type": "integer"},
                "save_disk": {"type": "boolean", "description": "实机态默认 false，离线默认 true"},
                "live_sync": {"type": "boolean"},
                "compile_after": {"type": "boolean", "default": False},
                "open_tab": {"type": "boolean", "default": False},
                "pid": {"type": "integer"},
            },
            "required": ["action"],
            "additionalProperties": False,
        },
    },
    {
        "name": "cb_ld",
        "description": "读写/新建/改写/追加/单梯级精修(update_rung)梯形图(LD) POU 并自动联动 src_mirror/LD/*.ld：支持极简 ld_text DSL 或声明式 stages（指令盒支持 inputs/outputs 字典自动按 536 官方库补全与校验全部引脚），全部写操作均支持顺带补齐 local_vars/global_vars + 免关标签原地重排刷新 + 静默编译。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["list", "read", "write_rungs", "append_rung", "update_rung", "create", "preview_png"]},
                "path": {"type": "string"},
                "pou": {"type": "string"},
                "name": {"type": "string"},
                "folder": {"type": "string"},
                "pou_type": {"type": "string", "enum": ["PRG", "FB", "FC"], "default": "PRG"},
                "comment": {"type": "string"},
                "label": {"type": "string"},
                "is_commented": {"type": "boolean", "default": False},
                "ld_text": {"type": "string", "description": "极简可读 .ld DSL 文本（推荐，可替代 rungs/stages，注意参数名不是 body）"},
                "rungs": {"type": "array", "items": {"type": "object"}, "description": "[{comment, label, stages: [[{type, var, mode, func, inst, inputs, outputs}]]}]"},
                "stages": {"type": "array", "items": {"type": "array"}},
                "allow_empty": {"type": "boolean", "default": False},
                "index": {"type": "integer", "description": "update_rung 时的 0 基梯级序号（支持负数如 -1）"},
                "local_vars": {"type": "array", "items": {"type": "object"}, "description": "顺带补齐的局部变量"},
                "global_table": {"type": "string", "default": "全局变量"},
                "global_vars": {"type": "array", "items": {"type": "object"}, "description": "顺带补齐的全局变量"},
                "create_table": {"type": "boolean", "default": True},
                "force_disk": {"type": "boolean", "default": False},
                "task": {"type": "string"},
                "start_rung": {"type": "integer"},
                "end_rung": {"type": "integer"},
                "include_raw": {"type": "boolean"},
                "out_path": {"type": "string"},
                "save_disk": {"type": "boolean"},
                "live_sync": {"type": "boolean"},
                "compile_after": {"type": "boolean", "default": False},
                "open_tab": {"type": "boolean", "default": False},
                "pid": {"type": "integer"},
            },
            "required": ["action"],
            "additionalProperties": False,
        },
    },
    {
        "name": "cb_tasks",
        "description": "查询或修改任务调度表（周期/优先级/看门狗/挂载 POU），支持 live_sync=true 局部零闪烁刷新任务树与 compile_after=true（实机态可省略 path）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["list", "update", "set_pous"]},
                "path": {"type": "string"},
                "task": {"type": "string", "default": "NewTask1"},
                "pous": {"type": "array", "items": {"type": "string"}},
                "add_pous": {"type": "array", "items": {"type": "string"}},
                "remove_pous": {"type": "array", "items": {"type": "string"}},
                "interval_ms": {"type": "integer"},
                "priority": {"type": "integer"},
                "watchdog_enable": {"type": "boolean"},
                "watchdog_ms": {"type": "integer"},
                "force_disk": {"type": "boolean", "default": False},
                "save_disk": {"type": "boolean"},
                "live_sync": {"type": "boolean"},
                "compile_after": {"type": "boolean", "default": False},
                "pid": {"type": "integer"},
            },
            "required": ["action"],
            "additionalProperties": False,
        },
    },
    {
        "name": "cb_motion",
        "description": "读写电子凸轮表（CAM 关键点）与 CNC G代码程序（实机态传 pid 时可省略 path）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["list", "read_cam", "update_cam_points", "read_cnc", "write_cnc"]},
                "path": {"type": "string"},
                "pid": {"type": "integer"},
                "name": {"type": "string"},
                "points": {"type": "array", "items": {"type": "object"}},
                "gcode": {"type": "string"},
                "comment": {"type": "string"},
                "force_disk": {"type": "boolean", "default": False},
            },
            "required": ["action"],
            "additionalProperties": False,
        },
    },
    {
        "name": "cb_xref",
        "description": "全工程符号交叉引用（ST/LD/全局与局部变量/DUT/任务/监视表）与安全重命名（默认 dry_run=true 预览，实机态传 pid 可省略 path）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["xref", "rename"]},
                "path": {"type": "string"},
                "pid": {"type": "integer"},
                "symbol": {"type": "string", "description": "xref 查引用时的目标符号名"},
                "old_name": {"type": "string", "description": "rename 重命名时的旧符号名"},
                "new_name": {"type": "string", "description": "rename 重命名时的新符号名"},
                "dry_run": {"type": "boolean", "default": True},
                "max_hits": {"type": "integer", "default": 200},
                "force_disk": {"type": "boolean", "default": False},
            },
            "required": ["action"],
            "additionalProperties": False,
        },
    },
    {
        "name": "cb_manual",
        "description": "台达 CANopen Builder 6.10 官方手册（含全书 960+ 章节/错误码/ST语法目录）与 548 个系统库 FB/FC/STRUCT/ENUM 速查：支持单查(symbol_detail)、一次批量查多个引脚/枚举值(batch_symbols)、搜索符号/CHM主题与正文提取。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["search_symbols", "symbol_detail", "batch_symbols", "search_topics", "read_topic"]},
                "query": {"type": "string"},
                "name": {"type": "string"},
                "names": {"type": "array", "items": {"type": "string"}, "description": "batch_symbols 一次查询多个指令或枚举名，如 ['MC_Power','MC_MoveAbsolute','MC_Buffer_Mode']"},
                "topic": {"type": "string", "description": "read_topic 的主题名或 search_topics 返回的精确 html_path（同名不同机型页面可直接传 html_path 消歧）"},
                "lib": {"type": "string", "description": "Standard / MC / Standard_Ext / MC_Ext / Communication"},
                "kind": {"type": "string", "description": "FB / FC / STRUCT / ENUM"},
                "limit": {"type": "integer", "default": 30},
                "max_chars": {"type": "integer", "default": 6000},
            },
            "required": ["action"],
            "additionalProperties": False,
        },
    },
    {
        "name": "cb_live",
        "description": "实机零重载 IDE 操控：枚举实例(instances)、普通权限启动(launch)、实时状态(status)、挂载/卸载探针(attach/eject)、打开标签(open_pou)、读写 ST(read_st/write_st，支持 compile_after)、原生 F7 编译(compile)、原生 Ctrl+S 保存(save)、后台零抢焦截图(screenshot)。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["instances", "launch", "status", "attach", "eject", "open_pou", "read_st", "write_st", "compile", "save", "screenshot"]},
                "pid": {"type": "integer", "description": "多开实例时必须显式传入防串台"},
                "path": {"type": "string"},
                "pou": {"type": "string"},
                "code": {"type": "string", "description": "write_st 时的 ST 程序正文（注意不是 body）"},
                "allow_empty": {"type": "boolean", "default": False},
                "open_tab": {"type": "boolean", "default": False},
                "compile_after": {"type": "boolean", "default": False},
                "timeout_ms": {"type": "integer", "default": 25000},
                "wait_seconds": {"type": "number", "default": 12.0},
                "out_path": {"type": "string"},
            },
            "required": ["action"],
            "additionalProperties": False,
        },
    },
]

TOOL_SCHEMA_MAP: Dict[str, Dict[str, Any]] = {t["name"]: t["inputSchema"] for t in TOOL_DEFS}

_COMMON_ARG_HINTS: Dict[str, Dict[str, str]] = {
    "cb_st": {
        "body": "'body' 请改用 'code'",
        "content": "'content' 请改用 'code'",
        "source": "'source' 请改用 'code'",
        "text": "'text' 请改用 'code'",
        "st_code": "'st_code' 请改用 'code'",
        "language": "ST 程序固定由 cb_st 处理、LD 固定由 cb_ld 处理，无需传 'language'",
        "lang": "ST 程序固定由 cb_st 处理、LD 固定由 cb_ld 处理，无需传 'lang'",
        "old": "'old' 请改用 'target'",
        "new": "'new' 请改用 'replacement'",
        "pou_name": "'pou_name' 请改用 'pou'（新建时可用 'name'）",
    },
    "cb_ld": {
        "body": "'body' 请改用 'ld_text'（极简 DSL）或 'rungs'",
        "content": "'content' 请改用 'ld_text' 或 'rungs'",
        "code": "'code' 请改用 'ld_text'（LD 梯形图）或换用 cb_st（ST 程序）",
        "rung": "'rung' 请改用 'ld_text' 或 'rungs'（数组）",
        "language": "LD 梯形图固定由 cb_ld 处理，无需传 'language'",
        "lang": "LD 梯形图固定由 cb_ld 处理，无需传 'lang'",
        "pou_name": "'pou_name' 请改用 'pou'（新建时可用 'name'）",
    },
    "cb_vars": {
        "var": "'var' 请改用 'vars'（数组）",
        "variables": "'variables' 请改用 'vars'",
        "fields": "'fields' 请改用 'members'（upsert_dut）",
        "table_name": "'table_name' 请改用 'table'",
        "dut_name": "'dut_name' 请改用 'name'",
        "pou_name": "'pou_name' 请改用 'pou'",
    },
    "cb_xref": {
        "name": "查引用请用 'symbol'，重命名请用 'old_name'/'new_name'",
        "old": "'old' 请改用 'old_name'",
        "new": "'new' 请改用 'new_name'",
    },
    "cb_motion": {
        "code": "'code' 请改用 'gcode'",
        "body": "'body' 请改用 'gcode'",
        "content": "'content' 请改用 'gcode'",
    },
    "cb_live": {
        "body": "'body' 请改用 'code'",
        "content": "'content' 请改用 'code'",
        "pou_name": "'pou_name' 请改用 'pou'",
    },
}

_GLOBAL_ARG_HINTS: Dict[str, str] = {
    "project_path": "'project_path' 请改用 'path'（实机态传 pid 可省略）",
    "file": "'file' 请改用 'path'",
    "elcx_path": "'elcx_path' 请改用 'path'",
    "compile": "'compile' 请改用 'compile_after'",
    "auto_build": "'auto_build' 请改用 'compile_after'",
    "auto_compile": "'auto_compile' 请改用 'compile_after'",
    "save": "'save' 请改用 'save_disk'（实机请用 cb_live(save) 或 Ctrl+S）",
    "auto_save": "'auto_save' 请改用 'save_disk'",
    "local_var": "'local_var' 请改用 'local_vars'（数组）",
    "global_var": "'global_var' 请改用 'global_vars'（数组）",
}


def _validate_tool_args(tname: str, targs: Any) -> Optional[str]:
    """严格校验 tools/call 参数：拒绝任何未在 inputSchema 声明的未知参数及非法 action，杜绝静默忽略。"""
    if not isinstance(targs, dict):
        return f"参数格式错误: 工具 {tname} 的 arguments 必须是 JSON 对象"
    schema = TOOL_SCHEMA_MAP.get(tname)
    if not schema:
        return None
    props: Dict[str, Any] = schema.get("properties") or {}

    if "action" in (schema.get("required") or []) and not targs.get("action"):
        valid_actions = (props.get("action") or {}).get("enum") or []
        return f"缺少必需参数 'action'。工具 {tname} 支持的 action: {valid_actions}"

    act = targs.get("action")
    valid_actions = (props.get("action") or {}).get("enum")
    if act is not None and valid_actions and act not in valid_actions:
        return f"非法 action={act!r}。工具 {tname} 支持的 action: {valid_actions}"

    unknown = [k for k in targs.keys() if k not in props]
    if unknown:
        tool_hints = _COMMON_ARG_HINTS.get(tname, {})
        tips = []
        for k in unknown:
            h = tool_hints.get(k) or _GLOBAL_ARG_HINTS.get(k)
            if h:
                tips.append(h)
        tip_str = f"（纠偏提示: {'；'.join(tips)}）" if tips else ""
        return (
            f"参数校验拦截: 工具 {tname} 不支持未知参数 {unknown}{tip_str}。"
            f"请先核对 tools/list Schema，严禁猜测参数名！该工具合法参数: {sorted(props.keys())}"
        )
    return None


def _load_workflow_guide_text() -> str:
    """读取完整参数速查指南供 MCP Resource `canopen://workflow-guide` 返回（跨 Agent 零翻源码开箱即用）。"""
    candidates = [
        os.path.join(os.path.dirname(_HERE), "skills", "canopen-builder-workflow", "references", "params_cheatsheet.md"),
        os.path.join(_HERE, "params_cheatsheet.md"),
    ]
    for p in candidates:
        if os.path.isfile(p):
            try:
                return open(p, "r", encoding="utf-8").read()
            except Exception:
                pass
    return MCP_INSTRUCTIONS


MCP_RESOURCES = [
    {
        "uri": "canopen://workflow-guide",
        "name": "Delta CANopen Builder 6.10 极速工作流与 9 大工具参数速查手册",
        "description": "完整覆盖 9 大工具 56 动作参数契约、.ld 极简 DSL 语法、台达 ST/LD 避坑规范与安全红线",
        "mimeType": "text/markdown",
    }
]

TOOL_HANDLERS: Dict[str, Callable[[Dict[str, Any]], Dict[str, Any]]] = {
    "cb_project": tool_cb_project,
    "cb_vars": tool_cb_vars,
    "cb_st": tool_cb_st,
    "cb_ld": tool_cb_ld,
    "cb_tasks": tool_cb_tasks,
    "cb_motion": tool_cb_motion,
    "cb_xref": tool_cb_xref,
    "cb_manual": tool_cb_manual,
    "cb_live": tool_cb_live,
}


# =============================================================================
# JSON-RPC 2.0 MCP stdio 主循环
# =============================================================================

def handle_rpc_request(req: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    method = req.get("method", "")
    req_id = req.get("id")
    params = req.get("params") or {}

    if method.startswith("notifications/"):
        return None
    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}
    if method == "resources/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"resources": MCP_RESOURCES}}
    if method == "resources/read":
        uri = params.get("uri", "")
        if uri == "canopen://workflow-guide":
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "contents": [{
                        "uri": uri,
                        "mimeType": "text/markdown",
                        "text": _load_workflow_guide_text(),
                    }]
                },
            }
        return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32602, "message": f"未知资源 URI: {uri}"}}
    if method == "prompts/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"prompts": []}}
    if method == "initialize":
        proto = params.get("protocolVersion", "2024-11-05")
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": proto,
                "capabilities": {"tools": {}, "resources": {}},
                "serverInfo": SERVER_INFO,
                "instructions": MCP_INSTRUCTIONS,
            },
        }
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOL_DEFS}}
    if method == "tools/call":
        tname = params.get("name", "")
        targs = params.get("arguments") or {}
        handler = TOOL_HANDLERS.get(tname)
        if not handler:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"isError": True, "content": [{"type": "text", "text": f"未知工具: {tname}"}]},
            }
        val_err = _validate_tool_args(tname, targs)
        if val_err:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"isError": True, "content": [{"type": "text", "text": val_err}]},
            }
        try:
            out = handler(targs)
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "isError": False,
                    "content": [{"type": "text", "text": json.dumps(out, ensure_ascii=False, separators=(",", ":"))}],
                },
            }
        except (ValueError, KeyError, IndexError, FileNotFoundError, RuntimeError) as exc:
            # 预期参数校验 / 双写锁 / 引脚拼写 / 业务拦截错误：返回干净直达提示，不输出冗长 Python 堆栈
            msg = exc.args[0] if (isinstance(exc, KeyError) and exc.args) else str(exc)
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "isError": True,
                    "content": [{"type": "text", "text": f"工具执行失败: {msg}"}],
                },
            }
        except Exception as exc:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "isError": True,
                    "content": [{"type": "text", "text": f"工具内部异常: {exc}\n{traceback.format_exc()}"}],
                },
            }
    if req_id is not None:
        return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Method not found: {method}"}}
    return None


def main() -> None:
    if hasattr(sys.stdin, "reconfigure"):
        sys.stdin.reconfigure(encoding="utf-8")
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError as e:
            err = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": f"Parse error: {e}"}}
            sys.stdout.write(json.dumps(err, ensure_ascii=False) + "\n")
            sys.stdout.flush()
            continue
        resp = handle_rpc_request(req)
        if resp is not None:
            sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()
