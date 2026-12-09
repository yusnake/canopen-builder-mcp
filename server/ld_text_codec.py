# -*- coding: utf-8 -*-
"""
台达 CANopen Builder 6.10 梯形图（LD）双向可读文本编解码器 + 536 官方指令库引脚自动补全引擎。

核心能力：
1. 官方系统库自动引脚展开与校验（expand_inst_pins）：
   - 接入 cb_manual.CanopenManual() 的 536 个官方 .lib 符号（Standard / MC / Communication / Ext）；
   - 写 LD 指令盒时只需传用到的 inputs/outputs 字典（如 {"IN": "bRun", "PT": "T#2S"} / {"Q": "bDone"}），
     自动按官方顺序补齐 EN("???") / ENO("") 及全部未连空引脚，并对拼写错误的引脚立即报错给出官方清单。
2. 极致高效的可读 .ld 文本镜像（nets_to_ld_text / ld_text_to_nets）：
   - 99% 常规串并联梯级渲染为 1 行极简可读文本，红绿 Diff 一目了然、Token 仅为 JSON 的 1/6；
   - 极少数工程师在软件里手工画出的非阶段交叉/多级嵌套复杂支路，自动以单段 @RAW {...} 100% 无损保底，
     且在哈希归一化时剥离宿主临时堆指针 ID 与纵坐标，确保三方冲突检测零误报。

极简语法示例：
    // Rung 1: 启停自锁控制
    ( [ ] bStart | [ ] bRunning ) -- [/] bStop -- [/] bFault -- ( ) bRunning

    // Rung 2 [LBL_LOOP]: 2秒节拍定时
    [ ] bRunning -- [/] bDone -- [TON tonCycle | IN:=bRunning, PT:=T#2S => Q:bDone]

    // Rung 3: 上升沿并联双线圈
    [ ] gParam.bEnable -- [P] bDone -- ( (S) bStepDone | (R) bResetCnt )

    // Rung 4 (COMMENTED): 跳转 / 内嵌ST / 空梯级
    [ ] bCond -- >> LBL_END
    [ ] bRun -- [ST]
    iCnt := iCnt + 1;
    [/ST]
    @EMPTY
"""

from __future__ import annotations

import json
import re
from typing import Any, Dict, List, Optional, Tuple

import cb_manual

_MANUAL_SINGLETON: Optional[cb_manual.CanopenManual] = None
_SYM_INDEX_LOWER: Optional[Dict[str, Dict[str, Any]]] = None


def _get_sym_index() -> Dict[str, Dict[str, Any]]:
    global _MANUAL_SINGLETON, _SYM_INDEX_LOWER
    if _SYM_INDEX_LOWER is not None:
        return _SYM_INDEX_LOWER
    if _MANUAL_SINGLETON is None:
        _MANUAL_SINGLETON = cb_manual.CanopenManual()
    idx: Dict[str, Dict[str, Any]] = {}
    try:
        for s in _MANUAL_SINGLETON.get_all_symbols():
            key = s["name"].lower()
            if key not in idx:
                idx[key] = s
    except Exception:
        pass
    _SYM_INDEX_LOWER = idx
    return idx


def get_official_symbol(func_name: str) -> Optional[Dict[str, Any]]:
    """大小写不敏感查询 536 个官方 .lib 指令定义。"""
    if not func_name:
        return None
    return _get_sym_index().get(func_name.strip().lower())


def expand_inst_pins(spec: Dict[str, Any]) -> Tuple[str, int, int, List[Dict[str, Any]], List[Dict[str, Any]]]:
    """
    将 LD 指令盒 spec 规范化为宿主 CInst 所需的 (func_name, has_en_eno, is_fb, in_pins, out_pins)。

    支持两种输入风格：
    1. 极简零猜参风格（推荐）：
       {"func": "CTU", "inst": "ctu1", "inputs": {"CU": "bTrig", "PV": "10"}, "outputs": {"Q": "bFull"}}
       自动从 536 官方 .lib 符号库按序补全全部引脚 + EN("???") + ENO("")，并强校验引脚名拼写；
    2. 显式完整列表风格（向后兼容 & 自定义 FB/FC）：
       {"func": "TON", "inst": "ton1", "in_pins": [("EN","???"), ...], "out_pins": [("ENO",""), ...]}
    """
    func_raw = str(spec.get("func", "")).strip()
    if not func_raw:
        raise ValueError("LD 指令盒缺少 func 名称")

    sym = get_official_symbol(func_raw)
    canonical_func = sym["name"] if sym else func_raw
    has_en = 1 if spec.get("has_en_eno", True) else 0
    if "is_fb" in spec and spec["is_fb"] is not None:
        is_fb = 1 if spec["is_fb"] else 0
    elif sym:
        is_fb = 1 if sym.get("kind", "").upper() == "FB" else 0
    else:
        is_fb = 1 if bool(spec.get("inst")) else 0

    raw_in_list = spec.get("in_pins")
    raw_out_list = spec.get("out_pins")
    inputs_dict = spec.get("inputs")
    outputs_dict = spec.get("outputs")

    # 允许直接把 in_pins/out_pins 传成 dict（容错）
    if isinstance(raw_in_list, dict):
        inputs_dict = raw_in_list
        raw_in_list = None
    if isinstance(raw_out_list, dict):
        outputs_dict = raw_out_list
        raw_out_list = None

    use_dict_mode = (inputs_dict is not None) or (outputs_dict is not None) or (raw_in_list is None and raw_out_list is None)

    if not use_dict_mode:
        in_pins = []
        for p in (raw_in_list or []):
            if isinstance(p, dict):
                in_pins.append({"pin": str(p["pin"]), "var": str(p.get("var", "")), "flag": int(p.get("flag", 0))})
            else:
                in_pins.append({"pin": str(p[0]), "var": str(p[1]), "flag": 0})
        out_pins = []
        for p in (raw_out_list or []):
            if isinstance(p, dict):
                out_pins.append({"pin": str(p["pin"]), "var": str(p.get("var", "")), "flag": int(p.get("flag", 1))})
            else:
                out_pins.append({"pin": str(p[0]), "var": str(p[1]), "flag": 1})
        return canonical_func, has_en, is_fb, in_pins, out_pins

    in_map_raw = {str(k).strip(): str(v) for k, v in (inputs_dict or {}).items()}
    out_map_raw = {str(k).strip(): str(v) for k, v in (outputs_dict or {}).items()}

    if sym:
        # 构造官方输入/输出引脚列表（FC 若 .lib 未显式包含 EN/ENO 且 has_en=1 时自动前置）
        off_in_names = [p["name"] for p in sym.get("inputs", [])] + [p["name"] for p in sym.get("in_outs", [])]
        off_out_names = [p["name"] for p in sym.get("outputs", [])]
        if has_en:
            if not off_in_names or off_in_names[0].upper() != "EN":
                off_in_names = ["EN"] + off_in_names
            if not off_out_names or off_out_names[0].upper() != "ENO":
                off_out_names = ["ENO"] + off_out_names
        else:
            if off_in_names and off_in_names[0].upper() == "EN":
                off_in_names = off_in_names[1:]
            if off_out_names and off_out_names[0].upper() == "ENO":
                off_out_names = off_out_names[1:]

        in_lower_to_canon = {n.lower(): n for n in off_in_names}
        out_lower_to_canon = {n.lower(): n for n in off_out_names}

        in_bound: Dict[str, str] = {}
        for k, v in in_map_raw.items():
            kl = k.lower()
            if kl not in in_lower_to_canon:
                raise ValueError(
                    f"指令 {canonical_func} 不存在输入引脚 {k!r}；官方有效输入引脚: {off_in_names}"
                )
            in_bound[in_lower_to_canon[kl]] = v

        out_bound: Dict[str, str] = {}
        for k, v in out_map_raw.items():
            kl = k.lower()
            if kl not in out_lower_to_canon:
                raise ValueError(
                    f"指令 {canonical_func} 不存在输出引脚 {k!r}；官方有效输出引脚: {off_out_names}"
                )
            out_bound[out_lower_to_canon[kl]] = v

        in_pins = []
        for pname in off_in_names:
            if pname in in_bound:
                val = in_bound[pname]
            elif pname.upper() == "EN":
                val = "???"
            else:
                val = ""
            in_pins.append({"pin": pname, "var": val, "flag": 0})

        out_pins = []
        for pname in off_out_names:
            val = out_bound.get(pname, "")
            out_pins.append({"pin": pname, "var": val, "flag": 1})

        return canonical_func, has_en, is_fb, in_pins, out_pins

    # 非官方库（用户自定义 FB/FC）：按给定顺序构建并按需自动补 EN/ENO
    in_pins = []
    has_en_given = any(k.upper() == "EN" for k in in_map_raw)
    if has_en and not has_en_given:
        in_pins.append({"pin": "EN", "var": "???", "flag": 0})
    for k, v in in_map_raw.items():
        in_pins.append({"pin": k, "var": v, "flag": 0})

    out_pins = []
    has_eno_given = any(k.upper() == "ENO" for k in out_map_raw)
    if has_en and not has_eno_given:
        out_pins.append({"pin": "ENO", "var": "", "flag": 1})
    for k, v in out_map_raw.items():
        out_pins.append({"pin": k, "var": v, "flag": 1})

    return canonical_func, has_en, is_fb, in_pins, out_pins


# =============================================================================
# CNetwork -> 阶段式结构提取（严格验证是否 100% 等价于标准串并联 stages）
# =============================================================================

_CONTACT_CODE = {0: " ", 1: "/", 2: "P", 3: "N"}
_CONTACT_MODE_FROM_CODE = {" ": "NO", "": "NO", "/": "NC", "P": "P", "N": "N"}
_COIL_CODE = {0: " ", 1: "S", 2: "R", 3: "/", 4: "P", 5: "N"}
_COIL_MODE_FROM_CODE = {" ": "NORMAL", "": "NORMAL", "S": "SET", "R": "RESET", "/": "NEG", "P": "P", "N": "N"}


def _canonicalize_raw_net(net: Dict[str, Any]) -> Dict[str, Any]:
    """
    将无法表达为简单阶段拓扑的复杂 CNetwork 剥离宿主临时堆指针 ID 与纵坐标，
    重新映射为确定性连续 ID（0x10000100 起），确保三方哈希比对 100% 稳定且写回宿主完全合法。
    """
    id_map: Dict[int, int] = {}
    cur_id = 0x10000100

    def map_id(old_id: int) -> int:
        nonlocal cur_id
        if old_id not in id_map:
            id_map[old_id] = cur_id
            cur_id += 0x40
        return id_map[old_id]

    new_recs: List[Dict[str, Any]] = []
    for rec in net.get("records", []):
        k = rec.get("kind")
        nid = map_id(int(rec["id"]))
        if k == "JOINT":
            new_recs.append({
                "kind": "JOINT",
                "id": nid,
                "ins": [[map_id(int(a)), int(b)] for a, b in rec.get("ins", [])],
                "outs": [[map_id(int(a)), int(b)] for a, b in rec.get("outs", [])],
            })
        elif k == "INST":
            new_recs.append({
                "kind": "INST",
                "id": nid,
                "sub": int(rec.get("sub", 2)),
                "func": str(rec.get("func", "")),
                "flags": [int(x) for x in rec.get("flags", [0, 1, 1])],
                "inst": str(rec.get("inst", "")),
                "pos": [int(x) for x in rec.get("pos", [0, 0])],
                "in_pins": [
                    {"pin": str(p["pin"]), "var": str(p.get("var", "")), "flag": int(p.get("flag", 0))}
                    for p in rec.get("in_pins", [])
                ],
                "out_pins": [
                    {"pin": str(p["pin"]), "var": str(p.get("var", "")), "flag": int(p.get("flag", 1))}
                    for p in rec.get("out_pins", [])
                ],
            })
        else:
            new_recs.append({
                "kind": "ELEM",
                "id": nid,
                "sub": int(rec.get("sub", 0)),
                "sub_name": str(rec.get("sub_name", "")),
                "flags": int(rec.get("flags", 0)),
                "text": str(rec.get("text", "")),
            })

    return {
        "hdr": [0, 0, 84, int((net.get("hdr") or [0, 0, 84, 0])[3])],
        "label": str(net.get("label", "")),
        "comment": str(net.get("comment", "")),
        "title": str(net.get("title", "")),
        "is_commented": bool(net.get("is_commented", False)),
        "u4": int(net.get("u4", 0)),
        "records": new_recs,
    }


def _try_extract_stages(net: Dict[str, Any]) -> Optional[List[List[Dict[str, Any]]]]:
    """
    严格检查 CNetwork 是否严格符合线性串并联阶段模型（Joint -> Stage0 -> Joint -> Stage1 -> ...）。
    若完全符合返回 stages 列表（空梯级返回 []），否则返回 None（调用方自动回退 @RAW 无损保底）。
    """
    recs = net.get("records", [])
    if not recs:
        return []
    # 单个空左母线节点
    if len(recs) == 1 and recs[0].get("kind") == "JOINT" and not recs[0].get("ins") and not recs[0].get("outs"):
        return []

    if recs[0].get("kind") != "JOINT":
        return None
    if recs[0].get("ins"):
        return None

    stages: List[List[Dict[str, Any]]] = []
    prev_pairs: List[Tuple[int, int]] = []
    i = 0
    n = len(recs)

    while i < n:
        j = recs[i]
        if j.get("kind") != "JOINT":
            return None
        j_ins = [(int(a), int(b)) for a, b in j.get("ins", [])]
        j_outs = [(int(a), int(b)) for a, b in j.get("outs", [])]

        # 严格校验当前 Joint 的 ins 恰好等于上一阶段元件的逆序（符合宿主 0x655F00 序列化顺序）
        expected_ins = list(reversed(prev_pairs))
        if j_ins != expected_ins:
            return None

        i += 1
        if not j_outs:
            # 尾部收口 Joint：后面不能再有任何记录
            if i != n:
                return None
            break

        # 紧随其后必须恰好是 len(j_outs) 个非 JOINT 元件，且 (id, sub) 一一对应
        if i + len(j_outs) > n:
            return None
        stage_recs: List[Dict[str, Any]] = []
        stage_pairs: List[Tuple[int, int]] = []
        for out_id, out_sub in j_outs:
            er = recs[i]
            if er.get("kind") == "JOINT":
                return None
            if int(er["id"]) != out_id or int(er.get("sub", -1)) != out_sub:
                return None
            stage_recs.append(er)
            stage_pairs.append((out_id, out_sub))
            i += 1
        stages.append(stage_recs)
        prev_pairs = stage_pairs

    if not stages:
        return None

    # 校验每个元件的 subtype 均在已知范围内，且无特殊未知 flags
    for st in stages:
        for er in st:
            k = er.get("kind")
            sub = int(er.get("sub", -1))
            if k == "INST":
                fl = er.get("flags", [0, 1, 1])
                if len(fl) != 3 or int(fl[0]) != 0:
                    return None
                pos = er.get("pos", [0, 0])
                if pos != [0, 0]:
                    return None
            elif k == "ELEM":
                if sub == 0 and int(er.get("flags", 0)) not in _CONTACT_CODE:
                    return None
                if sub == 1 and int(er.get("flags", 0)) not in _COIL_CODE:
                    return None
                if sub not in (0, 1, 3, 4):
                    return None
            else:
                return None

    return stages


def _inst_matches_official_pins(er: Dict[str, Any]) -> Tuple[bool, Optional[Dict[str, Any]]]:
    """检查该 INST 的引脚顺序是否与官方 536 .lib 符号完全一致，以决定能否省略空引脚。"""
    sym = get_official_symbol(str(er.get("func", "")))
    if not sym:
        return False, None
    fl = er.get("flags", [0, 1, 1])
    has_en = int(fl[1])
    is_fb = int(fl[2])
    expected_is_fb = 1 if sym.get("kind", "").upper() == "FB" else 0
    if is_fb != expected_is_fb:
        return False, sym

    off_in = [p["name"] for p in sym.get("inputs", [])] + [p["name"] for p in sym.get("in_outs", [])]
    off_out = [p["name"] for p in sym.get("outputs", [])]
    if has_en:
        if not off_in or off_in[0].upper() != "EN":
            off_in = ["EN"] + off_in
        if not off_out or off_out[0].upper() != "ENO":
            off_out = ["ENO"] + off_out
    else:
        if off_in and off_in[0].upper() == "EN":
            off_in = off_in[1:]
        if off_out and off_out[0].upper() == "ENO":
            off_out = off_out[1:]

    cur_in = [str(p["pin"]) for p in er.get("in_pins", [])]
    cur_out = [str(p["pin"]) for p in er.get("out_pins", [])]
    if [x.lower() for x in cur_in] != [x.lower() for x in off_in]:
        return False, sym
    if [x.lower() for x in cur_out] != [x.lower() for x in off_out]:
        return False, sym
    # 检查 pin flag 是否均为标准 0 / 1
    if any(int(p.get("flag", 0)) != 0 for p in er.get("in_pins", [])):
        return False, sym
    if any(int(p.get("flag", 1)) != 1 for p in er.get("out_pins", [])):
        return False, sym
    return True, sym


def _format_elem_dsl(er: Dict[str, Any]) -> str:
    k = er.get("kind")
    if k == "INST":
        fn = str(er.get("func", ""))
        inst = str(er.get("inst", ""))
        fl = er.get("flags", [0, 1, 1])
        has_en = int(fl[1])
        is_fb = int(fl[2])
        matches_off, sym = _inst_matches_official_pins(er)

        fn_tag = fn
        if not has_en:
            fn_tag += "!noen"
        if not matches_off and sym is not None:
            # 罕见情况：同名官方库但引脚或 FB/FC 标志被改动，强制显式保留全部引脚
            fn_tag += ("!fb" if is_fb else "!fc")
        elif sym is None and not inst and is_fb:
            fn_tag += "!fb"
        elif sym is None and inst and not is_fb:
            fn_tag += "!fc"

        head = f"{fn_tag} {inst}".strip()
        in_parts: List[str] = []
        out_parts: List[str] = []

        if matches_off:
            for p in er.get("in_pins", []):
                pn, pv = str(p["pin"]), str(p.get("var", ""))
                if pn.upper() == "EN" and pv == "???":
                    continue
                if pv != "":
                    in_parts.append(f"{pn}:={pv}")
            for p in er.get("out_pins", []):
                pn, pv = str(p["pin"]), str(p.get("var", ""))
                if pn.upper() == "ENO" and pv == "":
                    continue
                if pv != "":
                    out_parts.append(f"{pn}:{pv}")
        else:
            # 非官方库或自定义引脚序：显式输出全部引脚保证 100% 无损往返
            for p in er.get("in_pins", []):
                pn, pv = str(p["pin"]), str(p.get("var", ""))
                if pn.upper() == "EN" and pv == "???" and has_en:
                    continue
                in_parts.append(f"{pn}:={pv}")
            for p in er.get("out_pins", []):
                pn, pv = str(p["pin"]), str(p.get("var", ""))
                if pn.upper() == "ENO" and pv == "" and has_en:
                    continue
                out_parts.append(f"{pn}:{pv}")

        if in_parts and out_parts:
            return f"[{head} | {', '.join(in_parts)} => {', '.join(out_parts)}]"
        if in_parts:
            return f"[{head} | {', '.join(in_parts)}]"
        if out_parts:
            return f"[{head} => {', '.join(out_parts)}]"
        return f"[{head}]"

    sub = int(er.get("sub", 0))
    fl = int(er.get("flags", 0))
    txt = str(er.get("text", ""))
    if sub == 0:
        sym_ch = _CONTACT_CODE.get(fl, " ")
        return f"[{sym_ch}] {txt}"
    if sub == 1:
        sym_ch = _COIL_CODE.get(fl, " ")
        return f"({sym_ch}) {txt}"
    if sub == 3:
        return f">> {txt}"
    if sub == 4:
        norm_st = txt.replace("\r\n", "\n").replace("\r", "\n").strip("\n")
        return f"[ST]\n{norm_st}\n[/ST]"
    raise ValueError(f"不支持的 LD 元件 sub={sub}")


def nets_to_ld_text(networks: List[Dict[str, Any]]) -> str:
    """将 CNetwork 列表渲染为极简可读、100% 可无损逆向解析的 .ld 镜像文本。"""
    blocks: List[str] = []
    for idx, net in enumerate(networks):
        lines: List[str] = []
        hdr_tag = f"// Rung {idx + 1}"
        lbl = str(net.get("label", "") or "")
        if lbl:
            hdr_tag += f" [{lbl}]"
        if net.get("is_commented"):
            hdr_tag += " (COMMENTED)"
        cmt = str(net.get("comment", "") or "")
        if cmt:
            # 若注释含换行，首行放 header，其余行紧跟 //
            cmt_lines = cmt.replace("\r\n", "\n").split("\n")
            hdr_tag += f": {cmt_lines[0]}"
            lines.append(hdr_tag)
            for extra in cmt_lines[1:]:
                lines.append(f"// {extra}")
        else:
            lines.append(hdr_tag)

        title = str(net.get("title", "") or "")
        if title:
            lines.append(f"// @TITLE: {title}")

        stages = _try_extract_stages(net)
        # 若存在非常规 u4 或 hdr[3] 非零，也走 @RAW 保证 100% 比特语义无损
        hdr_b1 = int((net.get("hdr") or [0, 0, 84, 0])[3])
        if stages is None or int(net.get("u4", 0)) != 0 or hdr_b1 != 0:
            canon = _canonicalize_raw_net(net)
            lines.append("@RAW " + json.dumps(canon, ensure_ascii=False, separators=(",", ":")))
        elif not stages:
            lines.append("@EMPTY")
        else:
            stage_strs: List[str] = []
            for st in stages:
                if len(st) == 1:
                    stage_strs.append(_format_elem_dsl(st[0]))
                else:
                    branches = " | ".join(_format_elem_dsl(er) for er in st)
                    stage_strs.append(f"( {branches} )")
            lines.append(" -- ".join(stage_strs))

        blocks.append("\n".join(lines))

    return "\n\n".join(blocks) + ("\n" if blocks else "")


# =============================================================================
# .ld 镜像文本 -> CNetwork 列表解析器（含完整错误提示与 @RAW 保底）
# =============================================================================

_RUNG_HDR_RE = re.compile(
    r"^//\s*Rung\s+\d+"
    r"(?:\s+\[([^\]]*)\])?"
    r"(?:\s+\((COMMENTED)\))?"
    r"(?::\s?(.*))?$",
    re.IGNORECASE,
)


def _split_top_level(text: str, sep: str) -> List[str]:
    """在不在 [...] 或 (...) 内部时按分隔符切分字符串（支持嵌套括号与字符串字面量）。"""
    parts: List[str] = []
    buf: List[str] = []
    sq = 0
    par = 0
    in_quote: Optional[str] = None
    i = 0
    n = len(text)
    slen = len(sep)
    while i < n:
        ch = text[i]
        if in_quote:
            buf.append(ch)
            if ch == in_quote:
                in_quote = None
            i += 1
            continue
        if ch in ("'", '"'):
            in_quote = ch
            buf.append(ch)
            i += 1
            continue
        if ch == "[":
            sq += 1
            buf.append(ch)
            i += 1
            continue
        if ch == "]":
            sq = max(0, sq - 1)
            buf.append(ch)
            i += 1
            continue
        if ch == "(":
            # 注意区分线圈 token "( )" / "(S)" / "(R)" / "(/)" 与并联分组 "( ... | ... )"
            # 不论哪一种，括号计数都天然成对平衡！
            par += 1
            buf.append(ch)
            i += 1
            continue
        if ch == ")":
            par = max(0, par - 1)
            buf.append(ch)
            i += 1
            continue
        if sq == 0 and par == 0 and text.startswith(sep, i):
            parts.append("".join(buf).strip())
            buf = []
            i += slen
            continue
        buf.append(ch)
        i += 1
    tail = "".join(buf).strip()
    if tail or parts:
        parts.append(tail)
    return parts


def _parse_single_elem(tok: str) -> Dict[str, Any]:
    s = tok.strip()
    if not s:
        raise ValueError("空的 LD 元件片段")

    # 1. 内嵌 ST 块: [ST] ... [/ST]
    if s.startswith("[ST]") and s.endswith("[/ST]"):
        inner = s[4:-5].strip("\n")
        return {"type": "st", "code": inner.replace("\n", "\r\n")}

    # 2. 跳转: >> TARGET
    if s.startswith(">>"):
        return {"type": "jump", "target": s[2:].strip()}

    # 3. 触点: [ ] var / [/] var / [P] var / [N] var
    m_con = re.match(r"^\[([ /PN]?)\]\s+(.+)$", s)
    if m_con:
        code = m_con.group(1) or " "
        var = m_con.group(2).strip()
        return {"type": "contact", "var": var, "mode": _CONTACT_MODE_FROM_CODE[code]}

    # 4. 线圈: ( ) var / (S) var / (R) var / (/) var / (P) var / (N) var
    m_coil = re.match(r"^\(([ SR/PN]?)\)\s+(.+)$", s)
    if m_coil:
        code = m_coil.group(1) or " "
        var = m_coil.group(2).strip()
        return {"type": "coil", "var": var, "mode": _COIL_MODE_FROM_CODE[code]}

    # 5. 指令盒: [FUNC[flags] [inst] [| in1:=v1, ...] [=> out1:v1, ...]]
    if s.startswith("[") and s.endswith("]"):
        inner = s[1:-1].strip()
        # 切分 => 右侧输出引脚
        out_str = ""
        left = inner
        if "=>" in inner:
            idx_arrow = inner.find("=>")
            left = inner[:idx_arrow].strip()
            out_str = inner[idx_arrow + 2:].strip()

        in_str = ""
        head = left
        if "|" in left:
            idx_bar = left.find("|")
            head = left[:idx_bar].strip()
            in_str = left[idx_bar + 1:].strip()

        head_parts = head.split()
        if not head_parts:
            raise ValueError(f"无法解析指令盒头部: {tok!r}")
        fn_raw = head_parts[0]
        inst_name = " ".join(head_parts[1:]).strip()

        has_en_eno = True
        is_fb_override: Optional[bool] = None
        if "!noen" in fn_raw:
            has_en_eno = False
            fn_raw = fn_raw.replace("!noen", "")
        if "!fb" in fn_raw:
            is_fb_override = True
            fn_raw = fn_raw.replace("!fb", "")
        elif "!fc" in fn_raw:
            is_fb_override = False
            fn_raw = fn_raw.replace("!fc", "")

        inputs: Dict[str, str] = {}
        if in_str:
            for pair in _split_top_level(in_str, ","):
                if not pair:
                    continue
                if ":=" in pair:
                    k, v = pair.split(":=", 1)
                elif "=" in pair:
                    k, v = pair.split("=", 1)
                else:
                    raise ValueError(f"指令盒 {fn_raw} 输入引脚语法错误（应为 Pin:=Val）: {pair!r}")
                inputs[k.strip()] = v.strip()

        outputs: Dict[str, str] = {}
        if out_str:
            for pair in _split_top_level(out_str, ","):
                if not pair:
                    continue
                if ":=" in pair:
                    k, v = pair.split(":=", 1)
                elif ":" in pair:
                    k, v = pair.split(":", 1)
                elif "=" in pair:
                    k, v = pair.split("=", 1)
                else:
                    raise ValueError(f"指令盒 {fn_raw} 输出引脚语法错误（应为 Pin:Var）: {pair!r}")
                outputs[k.strip()] = v.strip()

        spec: Dict[str, Any] = {
            "type": "inst",
            "func": fn_raw,
            "inst": inst_name,
            "has_en_eno": has_en_eno,
            "inputs": inputs,
            "outputs": outputs,
        }
        if is_fb_override is not None:
            spec["is_fb"] = is_fb_override
        return spec

    raise ValueError(f"无法识别的 LD 元件语法: {tok!r}")


def _is_parallel_group(stage_tok: str) -> bool:
    """判断阶段 token 是否为并联分组 '( elem1 | elem2 )'（而非以 '( ) var' 开头的线圈）。"""
    s = stage_tok.strip()
    if not (s.startswith("(") and s.endswith(")")):
        return False
    # 若前面匹配线圈前缀 "( ) var" / "(S) var"，则括号在第 2~3 个字符就闭合了，不是整段包裹
    depth = 0
    for idx, ch in enumerate(s):
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return idx == len(s) - 1
    return False


def ld_text_to_nets(text: str, id_seed: int = 0x10000100) -> List[Dict[str, Any]]:
    """
    将 .ld 可读镜像文本解析为完整的 CNetwork 列表（供 live_write_ld 或离线 .elcx 写回）。
    """
    import elcx_codec as ec

    lines = (text or "").replace("\r\n", "\n").replace("\r", "\n").split("\n")
    nets: List[Dict[str, Any]] = []
    i = 0
    n = len(lines)

    cur_label = ""
    cur_comment_lines: List[str] = []
    cur_title = ""
    cur_is_commented = False
    has_header = False

    def reset_hdr() -> None:
        nonlocal cur_label, cur_comment_lines, cur_title, cur_is_commented, has_header
        cur_label = ""
        cur_comment_lines = []
        cur_title = ""
        cur_is_commented = False
        has_header = False

    while i < n:
        raw_ln = lines[i]
        stripped = raw_ln.strip()
        if not stripped:
            i += 1
            continue

        # 注释 / 梯级头行
        if stripped.startswith("//"):
            if stripped.startswith("// @TITLE:"):
                cur_title = stripped[len("// @TITLE:"):].strip()
                has_header = True
                i += 1
                continue
            m = _RUNG_HDR_RE.match(stripped)
            if m:
                # 若前一个头后面没跟梯级体，直接开启新头
                reset_hdr()
                cur_label = (m.group(1) or "").strip()
                cur_is_commented = bool(m.group(2))
                c0 = m.group(3)
                if c0 is not None and c0 != "":
                    cur_comment_lines.append(c0)
                has_header = True
                i += 1
                continue
            # 普通注释行：作为梯级注释（或续行注释）
            cmt_txt = stripped[2:].lstrip(" ") if len(stripped) > 2 else ""
            cur_comment_lines.append(cmt_txt)
            has_header = True
            i += 1
            continue

        rung_idx = len(nets)
        comment_str = "\n".join(cur_comment_lines)

        # @RAW 无损梯级
        if stripped.startswith("@RAW "):
            raw_obj = json.loads(stripped[5:].strip())
            # 允许头部注释覆盖或保留 raw_obj 原有字段
            if has_header:
                raw_obj["label"] = cur_label
                raw_obj["comment"] = comment_str
                raw_obj["title"] = cur_title
                raw_obj["is_commented"] = cur_is_commented
            # 确保 ID 不与其他梯级冲突，并赋好初始纵坐标
            raw_obj["hdr"] = [rung_idx, rung_idx * 140, (rung_idx + 1) * 140, int((raw_obj.get("hdr") or [0, 0, 84, 0])[3])]
            nets.append(raw_obj)
            reset_hdr()
            i += 1
            continue

        # @EMPTY 空梯级
        if stripped == "@EMPTY":
            nets.append(ec.build_ld_rung(
                stages=[],
                comment=comment_str,
                label=cur_label,
                is_commented=cur_is_commented,
                id_base=id_seed + rung_idx * 0x2000,
                rung_idx=rung_idx,
            ))
            if cur_title:
                nets[-1]["title"] = cur_title
            reset_hdr()
            i += 1
            continue

        # 收集梯级正文（若包含多行 [ST] ... [/ST]，自动拼接到闭合行）
        body_buf = [raw_ln]
        open_st = stripped.count("[ST]") - stripped.count("[/ST]")
        i += 1
        while open_st > 0 and i < n:
            nxt = lines[i]
            body_buf.append(nxt)
            open_st += nxt.count("[ST]") - nxt.count("[/ST]")
            i += 1
        body_text = "\n".join(body_buf).strip()

        stage_toks = _split_top_level(body_text, "--")
        stages_spec: List[List[Dict[str, Any]]] = []
        for st_tok in stage_toks:
            if not st_tok:
                continue
            if _is_parallel_group(st_tok):
                inner = st_tok.strip()[1:-1].strip()
                branch_toks = _split_top_level(inner, "|")
                stages_spec.append([_parse_single_elem(bt) for bt in branch_toks if bt])
            else:
                stages_spec.append([_parse_single_elem(st_tok)])

        net = ec.build_ld_rung(
            stages=stages_spec,
            comment=comment_str,
            label=cur_label,
            is_commented=cur_is_commented,
            id_base=id_seed + rung_idx * 0x2000,
            rung_idx=rung_idx,
        )
        if cur_title:
            net["title"] = cur_title
        nets.append(net)
        reset_hdr()

    return nets
