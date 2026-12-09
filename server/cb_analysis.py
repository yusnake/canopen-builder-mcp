# -*- coding: utf-8 -*-
"""
台达 CANopen Builder 6.10 工程静态分析、全工程交叉引用（XRef）与安全重命名模块。
支持扫描：
  - 全局变量表（CVdtGro）与各 POU 局部变量表（local_vdt）
  - 自定义数据类型（DUT STRUCT / ENUM）
  - ST 源码（按单词边界精确匹配行号与上下文）
  - LD 梯形图（触点、线圈、跳转、内嵌 ST 块、FB/FC 功能名、实例名、输入/输出引脚绑定）
  - 任务调度（CTaskGro）与监视表（Watch1 / Watch2）
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Tuple

from elcx_codec import ElcxProject


def _ident_pattern(symbol: str) -> re.Pattern:
    """构造 IEC 61131-3 标识符单词边界正则（兼容中英文变量名、大小写不敏感）。"""
    esc = re.escape(symbol)
    return re.compile(rf"(?<![A-Za-z0-9_\u4e00-\u9fff]){esc}(?![A-Za-z0-9_\u4e00-\u9fff])", re.IGNORECASE)


def _iter_pou_nodes(prj: ElcxProject) -> List[Tuple[str, Dict[str, Any]]]:
    res: List[Tuple[str, Dict[str, Any]]] = []
    if not prj.pou_root:
        return res

    def walk(node: Dict[str, Any], prefix: str) -> None:
        for ch in node.get("children", []):
            path = f"{prefix}/{ch['name']}" if prefix else ch["name"]
            if ch.get("pou") is not None:
                res.append((path, ch["pou"]))
            walk(ch, path)

    walk(prj.pou_root, "")
    return res


def xref_symbol(prj: ElcxProject, symbol: str, max_hits: int = 200) -> Dict[str, Any]:
    """查找指定符号（变量、FB/FC、DUT、POU）在全工程中的所有声明与引用位置。"""
    pat = _ident_pattern(symbol)
    decls: List[Dict[str, Any]] = []
    refs: List[Dict[str, Any]] = []

    # 1. DUT 声明
    if prj.dttgro:
        for tbl in prj.dttgro.get("tables", []):
            for item in tbl.get("items", []):
                if item["name"].lower() == symbol.lower():
                    decls.append({"scope": "DUT", "table": tbl["name"], "name": item["name"], "kind": item["type"]})
                for mem in item.get("children", []):
                    if mem["name"].lower() == symbol.lower() or pat.search(mem.get("type", "")):
                        refs.append({
                            "where": f"DUT/{tbl['name']}/{item['name']}",
                            "kind": "dut_member",
                            "member": mem["name"],
                            "type": mem.get("type", ""),
                        })

    # 2. 全局变量声明与类型引用
    if prj.vdtgro:
        for tbl in prj.vdtgro.get("tables", []):
            for v in tbl.get("vars", []):
                if v["name"].lower() == symbol.lower():
                    decls.append({
                        "scope": "GLOBAL",
                        "table": tbl["name"],
                        "name": v["name"],
                        "type": v["type"],
                        "address": v.get("address", ""),
                        "init": v.get("init", ""),
                        "comment": v.get("comment", ""),
                    })
                elif pat.search(v.get("type", "")) or pat.search(v.get("init", "")):
                    refs.append({
                        "where": f"GVL/{tbl['name']}",
                        "kind": "var_type_or_init",
                        "var": v["name"],
                        "type": v["type"],
                    })

    # 3. 各 POU 局部变量 + ST / LD 代码体
    for path, pou in _iter_pou_nodes(prj):
        if pou["name"].lower() == symbol.lower():
            decls.append({
                "scope": "POU",
                "path": path,
                "pou_type": pou.get("pou_type_name", ""),
                "lang": pou.get("lang_name", ""),
            })
        for v in pou.get("local_vdt", {}).get("vars", []):
            if v["name"].lower() == symbol.lower():
                decls.append({
                    "scope": f"LOCAL:{path}",
                    "name": v["name"],
                    "class": v.get("scope_name", ""),
                    "type": v["type"],
                    "address": v.get("address", ""),
                    "init": v.get("init", ""),
                })
            elif pat.search(v.get("type", "")):
                refs.append({"where": f"POU/{path}:LOCAL_VAR", "kind": "local_var_type", "var": v["name"], "type": v["type"]})

        lang = pou.get("lang")
        body = pou.get("body")
        if lang == 4 and isinstance(body, str):
            for ln_no, line in enumerate(body.splitlines(), 1):
                if pat.search(line):
                    refs.append({
                        "where": f"POU/{path}",
                        "kind": "ST",
                        "line": ln_no,
                        "snippet": line.strip()[:140],
                    })
                    if len(refs) >= max_hits:
                        break
        elif lang == 2 and isinstance(body, list):
            for net_idx, net in enumerate(body):
                for rec in net.get("records", []):
                    k = rec.get("kind")
                    if k == "ELEM":
                        txt = rec.get("text", "")
                        if txt and pat.search(txt):
                            sub_map = {0: "CONTACT", 1: "COIL", 3: "JUMP", 4: "ST_BLOCK"}
                            refs.append({
                                "where": f"POU/{path}",
                                "kind": f"LD:{sub_map.get(rec.get('sub', 0), 'ELEM')}",
                                "network": net_idx,
                                "text": txt[:120],
                            })
                    elif k == "INST":
                        if pat.search(rec.get("func", "")) or pat.search(rec.get("inst", "")):
                            refs.append({
                                "where": f"POU/{path}",
                                "kind": "LD:INST",
                                "network": net_idx,
                                "func": rec.get("func", ""),
                                "inst": rec.get("inst", ""),
                            })
                        for pdir, plist in (("IN", rec.get("in_pins", [])), ("OUT", rec.get("out_pins", []))):
                            for pin in plist:
                                if pin.get("var") and pat.search(pin["var"]):
                                    refs.append({
                                        "where": f"POU/{path}",
                                        "kind": f"LD:PIN_{pdir}",
                                        "network": net_idx,
                                        "func": rec.get("func", ""),
                                        "pin": pin["pin"],
                                        "var": pin["var"],
                                    })

    # 4. 任务引用
    if prj.taskgro:
        for t in prj.taskgro.get("tasks", []):
            for pn in t.get("pous", []):
                if pn.lower() == symbol.lower():
                    refs.append({"where": f"TASK/{t['name']}", "kind": "task_call", "pou": pn})

    # 5. 监视表引用
    for wname, wlist in (("Watch1", prj.watch1), ("Watch2", prj.watch2)):
        for idx, expr in enumerate(wlist):
            if pat.search(expr):
                refs.append({"where": wname, "kind": "watch", "index": idx, "expr": expr})

    return {
        "symbol": symbol,
        "decl_count": len(decls),
        "ref_count": len(refs),
        "declarations": decls,
        "references": refs[:max_hits],
        "truncated": len(refs) > max_hits,
    }


def rename_symbol(
    prj: ElcxProject,
    old_name: str,
    new_name: str,
    dry_run: bool = True,
) -> Dict[str, Any]:
    """
    安全执行全工程符号重命名（按 IEC 标识符边界匹配，覆盖全局变量、局部变量、ST源码、LD梯形图、监视表）。
    默认 dry_run=True，仅预览变更清单不改写模型。
    """
    if not old_name or not new_name:
        raise ValueError("old_name 与 new_name 均不能为空")
    if old_name == new_name:
        return {"dry_run": dry_run, "changes": [], "total_replacements": 0}

    pat = _ident_pattern(old_name)
    changes: List[Dict[str, Any]] = []
    total = 0

    def sub_str(s: str) -> Tuple[str, int]:
        return pat.subn(lambda _: new_name, s)

    # 1. 全局变量表
    if prj.vdtgro:
        for tbl in prj.vdtgro.get("tables", []):
            for v in tbl.get("vars", []):
                if v["name"].lower() == old_name.lower():
                    changes.append({"where": f"GVL/{tbl['name']}", "kind": "var_decl", "old": v["name"], "new": new_name})
                    total += 1
                    if not dry_run:
                        v["name"] = new_name
                new_t, n1 = sub_str(v.get("type", ""))
                if n1:
                    changes.append({"where": f"GVL/{tbl['name']}.{v['name']}.type", "kind": "var_type", "count": n1})
                    total += n1
                    if not dry_run:
                        v["type"] = new_t

    # 2. 各 POU 局部变量与代码体
    for path, pou in _iter_pou_nodes(prj):
        for v in pou.get("local_vdt", {}).get("vars", []):
            if v["name"].lower() == old_name.lower():
                changes.append({"where": f"POU/{path}:LOCAL", "kind": "local_var_decl", "old": v["name"], "new": new_name})
                total += 1
                if not dry_run:
                    v["name"] = new_name
            new_t, n1 = sub_str(v.get("type", ""))
            if n1:
                changes.append({"where": f"POU/{path}:LOCAL.{v['name']}.type", "kind": "local_var_type", "count": n1})
                total += n1
                if not dry_run:
                    v["type"] = new_t

        lang = pou.get("lang")
        body = pou.get("body")
        if lang == 4 and isinstance(body, str):
            new_body, cnt = sub_str(body)
            if cnt:
                changes.append({"where": f"POU/{path}", "kind": "ST", "count": cnt})
                total += cnt
                if not dry_run:
                    pou["body"] = new_body
        elif lang == 2 and isinstance(body, list):
            ld_cnt = 0
            for net in body:
                for rec in net.get("records", []):
                    k = rec.get("kind")
                    if k == "ELEM" and rec.get("text"):
                        nt, c = sub_str(rec["text"])
                        if c:
                            ld_cnt += c
                            if not dry_run:
                                rec["text"] = nt
                    elif k == "INST":
                        for fk in ("func", "inst"):
                            if rec.get(fk):
                                nt, c = sub_str(rec[fk])
                                if c:
                                    ld_cnt += c
                                    if not dry_run:
                                        rec[fk] = nt
                        for plist in (rec.get("in_pins", []), rec.get("out_pins", [])):
                            for pin in plist:
                                if pin.get("var"):
                                    nt, c = sub_str(pin["var"])
                                    if c:
                                        ld_cnt += c
                                        if not dry_run:
                                            pin["var"] = nt
            if ld_cnt:
                changes.append({"where": f"POU/{path}", "kind": "LD", "count": ld_cnt})
                total += ld_cnt

    # 3. 监视表
    for wname, wlist in (("Watch1", prj.watch1), ("Watch2", prj.watch2)):
        w_cnt = 0
        for i, expr in enumerate(wlist):
            ne, c = sub_str(expr)
            if c:
                w_cnt += c
                if not dry_run:
                    wlist[i] = ne
        if w_cnt:
            changes.append({"where": wname, "kind": "watch", "count": w_cnt})
            total += w_cnt

    return {
        "dry_run": dry_run,
        "old_name": old_name,
        "new_name": new_name,
        "total_replacements": total,
        "changes": changes,
    }


def check_project(prj: ElcxProject) -> Dict[str, Any]:
    """
    对工程执行离线静态一致性体检（零 IDE 依赖）：
      - 校验任务中引用的 POU 是否全部存在
      - 检查是否存在未挂入任何任务的 PRG POU（Warning）
      - 检查全局变量表/局部变量表中的重复变量名（Error）
      - 检查 LD 梯形图是否存在未绑定的 '???' 引脚占位符（Warning）
      - 检查电子凸轮表关键点主轴坐标是否单调递增（Error）
      - 提示加密工程保护状态
    """
    errors: List[Dict[str, Any]] = []
    warnings: List[Dict[str, Any]] = []
    infos: List[str] = []

    if prj.is_protected:
        infos.append("该工程包含用户权限保护块（CAuthorityManager），离线修改将原样无损保留保护区。")

    # 1. POU 名称与重复检测
    pou_nodes = _iter_pou_nodes(prj)
    pou_by_name: Dict[str, List[str]] = {}
    prg_names: set = set()
    for path, pou in pou_nodes:
        nm = pou["name"]
        pou_by_name.setdefault(nm.lower(), []).append(path)
        if pou.get("pou_type") == 0:
            prg_names.add(nm)
        # 局部变量重名检测
        seen_local: set = set()
        for v in pou.get("local_vdt", {}).get("vars", []):
            vl = v["name"].lower()
            if vl in seen_local:
                errors.append({"code": "DUP_LOCAL_VAR", "where": f"POU/{path}", "message": f"局部变量重复定义: {v['name']}"})
            seen_local.add(vl)
        # LD 空占位符检测
        if pou.get("lang") == 2 and isinstance(pou.get("body"), list):
            for nidx, net in enumerate(pou["body"]):
                for rec in net.get("records", []):
                    if rec.get("kind") == "INST":
                        for pin in rec.get("in_pins", []):
                            if pin.get("var") == "???" and pin.get("pin") != "EN":
                                warnings.append({
                                    "code": "LD_UNBOUND_PIN",
                                    "where": f"POU/{path} Network {nidx}",
                                    "message": f"指令盒 {rec.get('func')} 输入引脚 {pin['pin']} 仍为占位符 '???'",
                                })
                    elif rec.get("kind") == "ELEM" and rec.get("text") == "???":
                        warnings.append({
                            "code": "LD_UNBOUND_ELEM",
                            "where": f"POU/{path} Network {nidx}",
                            "message": "存在未绑定变量的梯形图元件 '???'",
                        })

    for nl, paths in pou_by_name.items():
        if len(paths) > 1:
            errors.append({"code": "DUP_POU", "where": ", ".join(paths), "message": f"POU 重名冲突: {paths}"})

    # 2. 任务引用检测
    scheduled: set = set()
    if prj.taskgro:
        for t in prj.taskgro.get("tasks", []):
            for pn in t.get("pous", []):
                scheduled.add(pn.lower())
                if pn.lower() not in pou_by_name:
                    errors.append({
                        "code": "TASK_MISSING_POU",
                        "where": f"TASK/{t['name']}",
                        "message": f"任务调用了不存在的 POU: {pn}",
                    })
    for prg in sorted(prg_names):
        if prg.lower() not in scheduled:
            warnings.append({
                "code": "UNSCHEDULED_PRG",
                "where": f"POU/{prg}",
                "message": f"PRG 程序 {prg} 未加入任何任务调度（运行时不会执行）",
            })

    # 3. 全局变量重名检测
    seen_global: Dict[str, str] = {}
    if prj.vdtgro:
        for tbl in prj.vdtgro.get("tables", []):
            for v in tbl.get("vars", []):
                vl = v["name"].lower()
                if vl in seen_global:
                    errors.append({
                        "code": "DUP_GLOBAL_VAR",
                        "where": f"GVL/{tbl['name']}",
                        "message": f"全局变量 {v['name']} 与 {seen_global[vl]} 重名",
                    })
                else:
                    seen_global[vl] = f"GVL/{tbl['name']}"

    # 4. 电子凸轮单调性检测
    if prj.camgro:
        for cam in prj.camgro.get("cams", []):
            pts = cam.get("points", [])
            for i in range(1, len(pts)):
                m_cur = pts[i].get("master_pos", pts[i].get("master", 0.0))
                m_prv = pts[i - 1].get("master_pos", pts[i - 1].get("master", 0.0))
                if m_cur <= m_prv:
                    errors.append({
                        "code": "CAM_NON_MONOTONIC",
                        "where": f"CAM/{cam['name']}",
                        "message": f"凸轮关键点 #{i} 主轴坐标 ({m_cur}) 未严格大于前一点 ({m_prv})",
                    })

    return {
        "ok": len(errors) == 0,
        "error_count": len(errors),
        "warning_count": len(warnings),
        "errors": errors,
        "warnings": warnings,
        "infos": infos,
    }
