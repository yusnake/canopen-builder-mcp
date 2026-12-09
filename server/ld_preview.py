# -*- coding: utf-8 -*-
"""
台达 CANopen Builder 6.10 梯形图（LD / CLD）高清可视化 PNG 渲染器。
使用 Pillow + Windows 原生中文清晰字体（微软雅黑 / Consolas），
支持绘制：
  - 梯级编号、标签（Label）、注释（Comment）、注释禁用灰显态
  - 左/右母线与能量流连线、并行分支（根据 CJoint 拓扑分组）
  - 触点：--| |-- / --|/|-- / --|P|-- / --|N|--
  - 线圈：--( )-- / --(S)-- / --(R)-- / --(/)-- / --(P)-- / --(N)--
  - 跳转：-->>LBL
  - 内嵌 ST 块：[ST] 多行代码块
  - FB / FC 指令盒：顶部功能名 + 实例名、左侧输入引脚与变量、右侧输出引脚与变量
"""

from __future__ import annotations

import os
from typing import Any, Dict, List, Optional, Tuple


def _require_pil():
    try:
        from PIL import Image, ImageDraw, ImageFont
        return Image, ImageDraw, ImageFont
    except ImportError as exc:
        raise RuntimeError("生成梯形图 PNG 预览需要安装 Pillow：pip install Pillow") from exc


def _load_font(size: int, bold: bool = False) -> Any:
    _, _, ImageFont = _require_pil()
    candidates = [
        r"C:\Windows\Fonts\msyhbd.ttc" if bold else r"C:\Windows\Fonts\msyh.ttc",
        r"C:\Windows\Fonts\simhei.ttf",
        r"C:\Windows\Fonts\consolab.ttf" if bold else r"C:\Windows\Fonts\consola.ttf",
        r"C:\Windows\Fonts\arial.ttf",
    ]
    for fp in candidates:
        if os.path.isfile(fp):
            try:
                return ImageFont.truetype(fp, size)
            except Exception:
                pass
    return ImageFont.load_default()


def _extract_rung_columns(net: Dict[str, Any]) -> List[List[Dict[str, Any]]]:
    """
    根据 CJoint 连接关系将梯级元件按拓扑层次从左到右分组为列（每列内多个元件即为并联支路）。
    """
    records = net.get("records", [])
    elems_by_id: Dict[int, Dict[str, Any]] = {}
    joints: List[Dict[str, Any]] = []
    elem_order: List[int] = []
    for rec in records:
        if rec.get("kind") == "JOINT":
            joints.append(rec)
        else:
            elems_by_id[rec["id"]] = rec
            elem_order.append(rec["id"])

    if not elem_order:
        return []

    # 从 Joint 构造前后继关系: in_elem -> joint -> out_elem
    # 并计算每个 elem 的拓扑深度（距左母线的最长步数）
    preds: Dict[int, List[int]] = {eid: [] for eid in elem_order}
    for j in joints:
        ins = [eid for eid, _ in j.get("ins", []) if eid in elems_by_id]
        outs = [eid for eid, _ in j.get("outs", []) if eid in elems_by_id]
        for o in outs:
            for i in ins:
                if i not in preds[o]:
                    preds[o].append(i)

    depth: Dict[int, int] = {}
    visiting: set = set()

    def get_depth(eid: int) -> int:
        if eid in depth:
            return depth[eid]
        if eid in visiting:
            return 0
        visiting.add(eid)
        ps = preds.get(eid, [])
        d = 0 if not ps else max(get_depth(p) for p in ps) + 1
        visiting.discard(eid)
        depth[eid] = d
        return d

    cols_map: Dict[int, List[Dict[str, Any]]] = {}
    for eid in elem_order:
        d = get_depth(eid)
        cols_map.setdefault(d, []).append(elems_by_id[eid])

    return [cols_map[k] for k in sorted(cols_map.keys())]


def _measure_elem(rec: Dict[str, Any]) -> Tuple[int, int]:
    """返回单个 LD 元件建议的绘制宽高 (w, h)。"""
    k = rec.get("kind")
    if k == "INST":
        n_pins = max(len(rec.get("in_pins", [])), len(rec.get("out_pins", [])), 2)
        h = 34 + n_pins * 22 + 12
        max_in_var = max((len(p["var"]) for p in rec.get("in_pins", []) if p.get("var") and p["var"] != "???"), default=0)
        max_out_var = max((len(p["var"]) for p in rec.get("out_pins", []) if p.get("var")), default=0)
        max_in_pin = max((len(p["pin"]) for p in rec.get("in_pins", [])), default=4)
        max_out_pin = max((len(p["pin"]) for p in rec.get("out_pins", [])), default=4)
        left_pad = max(28, min(140, max_in_var * 7 + 26))
        right_pad = max(28, min(140, max_out_var * 7 + 26))
        box_w = max(160, (max_in_pin + max_out_pin) * 7 + 44, (len(rec.get("func", "")) + len(rec.get("inst", "")) + 5) * 7 + 20)
        w = min(560, left_pad + box_w + right_pad)
        return w, h
    sub = rec.get("sub", 0)
    if sub == 4:  # 内嵌 ST 块
        lines = (rec.get("text", "") or "").splitlines() or [""]
        h = max(62, 26 + len(lines) * 18)
        w = min(420, max(200, max(len(ln) for ln in lines) * 8 + 30))
        return w, h
    # 触点 / 线圈 / 跳转
    txt = rec.get("text", "") or ""
    w = max(124, len(txt) * 9 + 36)
    w = min(w, 240)
    return w, 58


def render_ld_png(
    networks: List[Dict[str, Any]],
    out_path: str,
    pou_name: str = "LD",
    start_rung: int = 0,
    end_rung: Optional[int] = None,
) -> Dict[str, Any]:
    """将 LD 梯级列表渲染为高可读性 PNG 图像并保存到 out_path。"""
    Image, ImageDraw, _ = _require_pil()
    if end_rung is None:
        end_rung = len(networks)
    sliced = networks[start_rung:end_rung]

    font_title = _load_font(16, bold=True)
    font_hdr = _load_font(13, bold=True)
    font_txt = _load_font(12, bold=False)
    font_sm = _load_font(11, bold=False)

    # 第一遍：计算画布总宽高
    margin_x = 36
    header_h = 44
    rung_layouts: List[Dict[str, Any]] = []
    max_w = 960
    total_h = header_h + 16

    for local_i, net in enumerate(sliced):
        rung_no = start_rung + local_i
        cols = _extract_rung_columns(net)
        col_widths: List[int] = []
        col_heights: List[int] = []
        for col in cols:
            cw = 0
            ch = 0
            for rec in col:
                ew, eh = _measure_elem(rec)
                cw = max(cw, ew)
                ch += eh + 12
            col_widths.append(cw)
            col_heights.append(max(64, ch))
        rung_w = margin_x * 2 + 60 + sum(col_widths) + max(0, len(cols) - 1) * 34 + 60
        rung_h = 34 + max(col_heights, default=56) + 20
        max_w = max(max_w, rung_w)
        rung_layouts.append({
            "rung_no": rung_no,
            "net": net,
            "cols": cols,
            "col_widths": col_widths,
            "y": total_h,
            "h": rung_h,
        })
        total_h += rung_h + 14

    canvas_w = min(max_w, 3600)
    canvas_h = max(180, total_h + 16)

    # 现代浅冷灰工业底色 + 白卡
    img = Image.new("RGB", (canvas_w, canvas_h), (241, 245, 249))
    draw = ImageDraw.Draw(img)

    # 顶部标题栏
    draw.rectangle([0, 0, canvas_w, header_h], fill=(30, 41, 59))
    draw.text(
        (18, 12),
        f"CANopen Builder LD 预览  |  POU: {pou_name}  |  梯级 {start_rung}..{start_rung + max(0, len(sliced)-1)} (共 {len(networks)} 段)",
        fill=(248, 250, 252),
        font=font_title,
    )

    contact_sym = {0: "| |", 1: "|/|", 2: "|P|", 3: "|N|"}
    coil_sym = {0: "( )", 1: "(S)", 2: "(R)", 3: "(/)", 4: "(P)", 5: "(N)"}

    for lay in rung_layouts:
        net = lay["net"]
        y0 = lay["y"]
        rh = lay["h"]
        commented = bool(net.get("is_commented"))
        card_bg = (241, 245, 249) if commented else (255, 255, 255)
        border_col = (203, 213, 225)
        wire_col = (148, 163, 184) if commented else (51, 65, 85)

        # 梯级卡片
        draw.rounded_rectangle([14, y0, canvas_w - 14, y0 + rh], radius=6, fill=card_bg, outline=border_col, width=1)
        # 梯级头栏
        draw.rectangle([15, y0 + 1, canvas_w - 15, y0 + 28], fill=(226, 232, 240))
        hdr_txt = f"Network {lay['rung_no']}"
        if net.get("label"):
            hdr_txt += f"  [{net['label']}]"
        if commented:
            hdr_txt += "  (已注释)"
        if net.get("comment"):
            hdr_txt += f"   // {net['comment']}"
        draw.text((26, y0 + 6), hdr_txt, fill=(30, 41, 59), font=font_hdr)

        # 左母线与右母线
        rail_l = 36
        rail_r = canvas_w - 36
        body_top = y0 + 36
        body_bot = y0 + rh - 12
        draw.line([rail_l, body_top, rail_l, body_bot], fill=(37, 99, 235), width=3)
        draw.line([rail_r, body_top, rail_r, body_bot], fill=(100, 116, 139), width=2)

        cols = lay["cols"]
        col_widths = lay["col_widths"]
        if not cols:
            draw.line([rail_l, body_top + 24, rail_r, body_top + 24], fill=wire_col, width=2)
            draw.text((rail_l + 20, body_top + 6), "(空梯级)", fill=(148, 163, 184), font=font_txt)
            continue

        cur_x = rail_l + 28
        prev_rail_x = rail_l
        prev_wire_y = body_top + 28

        for ci, (col, cw) in enumerate(zip(cols, col_widths)):
            is_last_col = (ci == len(cols) - 1)
            # 若最后一列全是线圈/跳转，贴近右母线对齐
            all_right = is_last_col and all(r.get("kind") == "ELEM" and r.get("sub") in (1, 3) for r in col)
            draw_x = max(cur_x, rail_r - cw - 28) if all_right else cur_x

            # 左侧垂直汇流线（若有并联支路）
            branch_ys: List[int] = []
            cur_y = body_top + 4
            for rec in col:
                ew, eh = _measure_elem(rec)
                wire_y = cur_y + (36 if rec.get("kind") == "INST" else 28)
                branch_ys.append(wire_y)

                # 元件绘制
                if rec.get("kind") == "INST":
                    max_in_var = max((len(p["var"]) for p in rec.get("in_pins", []) if p.get("var") and p["var"] != "???"), default=0)
                    max_out_var = max((len(p["var"]) for p in rec.get("out_pins", []) if p.get("var")), default=0)
                    left_pad = max(28, min(140, max_in_var * 7 + 26))
                    right_pad = max(28, min(140, max_out_var * 7 + 26))
                    bx0, by0, bx1, by1 = draw_x + left_pad, cur_y + 2, draw_x + cw - right_pad, cur_y + eh - 4
                    if bx1 - bx0 < 130:
                        bx0, bx1 = draw_x + 28, draw_x + cw - 28
                    # 盒体
                    draw.rounded_rectangle([bx0, by0, bx1, by1], radius=4, fill=(239, 246, 255), outline=(37, 99, 235), width=2)
                    draw.rectangle([bx0 + 1, by0 + 1, bx1 - 1, by0 + 24], fill=(37, 99, 235))
                    title_str = rec.get("func", "FB")
                    if rec.get("inst"):
                        title_str = f"{title_str}  <{rec['inst']}>"
                    draw.text((bx0 + 8, by0 + 5), title_str, fill=(255, 255, 255), font=font_sm)
                    # 输入引脚（左侧实参紧贴引脚短线左端右对齐，杜绝侵入盒框与蓝色引脚名重叠）
                    for pi, pin in enumerate(rec.get("in_pins", [])):
                        py = by0 + 34 + pi * 22
                        draw.line([bx0 - 16, py, bx0, py], fill=wire_col, width=2)
                        draw.text((bx0 + 6, py - 7), pin["pin"], fill=(30, 64, 175), font=font_sm)
                        vtxt = pin.get("var", "")
                        if vtxt and vtxt != "???":
                            try:
                                tw = int(draw.textlength(vtxt, font=font_sm))
                            except Exception:
                                tw = len(vtxt) * 7
                            vx = max(draw_x + 2, bx0 - 20 - tw)
                            draw.text((vx, py - 8), vtxt, fill=(15, 23, 42), font=font_sm)
                    # 输出引脚
                    for pi, pin in enumerate(rec.get("out_pins", [])):
                        py = by0 + 34 + pi * 22
                        draw.line([bx1, py, bx1 + 16, py], fill=wire_col, width=2)
                        try:
                            pw = int(draw.textlength(pin["pin"], font=font_sm))
                        except Exception:
                            pw = len(pin["pin"]) * 7
                        draw.text((bx1 - pw - 6, py - 7), pin["pin"], fill=(21, 128, 61), font=font_sm)
                        vtxt = pin.get("var", "")
                        if vtxt:
                            draw.text((bx1 + 20, py - 8), vtxt, fill=(15, 23, 42), font=font_sm)
                    # 主能量连线接 EN / ENO
                    draw.line([draw_x, wire_y, bx0, wire_y], fill=wire_col, width=2)
                    draw.line([bx1, wire_y, draw_x + cw, wire_y], fill=wire_col, width=2)
                else:
                    sub = rec.get("sub", 0)
                    txt = rec.get("text", "") or ""
                    if sub == 4:  # 内嵌 ST 块
                        bx0, by0, bx1, by1 = draw_x + 8, cur_y + 2, draw_x + cw - 8, cur_y + eh - 4
                        draw.rounded_rectangle([bx0, by0, bx1, by1], radius=4, fill=(254, 252, 232), outline=(202, 138, 4), width=1)
                        draw.text((bx0 + 6, by0 + 4), "ST", fill=(161, 98, 7), font=font_sm)
                        for li, ln in enumerate(txt.splitlines()[:12]):
                            draw.text((bx0 + 8, by0 + 20 + li * 17), ln[:52], fill=(30, 41, 59), font=font_sm)
                        draw.line([draw_x, wire_y, bx0, wire_y], fill=wire_col, width=2)
                        draw.line([bx1, wire_y, draw_x + cw, wire_y], fill=wire_col, width=2)
                    elif sub == 0:  # 触点
                        sym = contact_sym.get(rec.get("flags", 0), "| |")
                        mid_x = draw_x + cw // 2
                        draw.line([draw_x, wire_y, mid_x - 18, wire_y], fill=wire_col, width=2)
                        draw.line([mid_x + 18, wire_y, draw_x + cw, wire_y], fill=wire_col, width=2)
                        draw.text((mid_x - 12, wire_y - 8), sym, fill=(37, 99, 235), font=font_hdr)
                        draw.text((draw_x + 6, wire_y - 24), txt[:28], fill=(15, 23, 42), font=font_txt)
                    elif sub == 1:  # 线圈
                        sym = coil_sym.get(rec.get("flags", 0), "( )")
                        mid_x = draw_x + cw // 2
                        draw.line([draw_x, wire_y, mid_x - 18, wire_y], fill=wire_col, width=2)
                        draw.line([mid_x + 18, wire_y, draw_x + cw, wire_y], fill=wire_col, width=2)
                        draw.text((mid_x - 12, wire_y - 8), sym, fill=(220, 38, 38), font=font_hdr)
                        draw.text((draw_x + 6, wire_y - 24), txt[:28], fill=(15, 23, 42), font=font_txt)
                    elif sub == 3:  # 跳转
                        draw.line([draw_x, wire_y, draw_x + cw - 12, wire_y], fill=wire_col, width=2)
                        draw.text((draw_x + 12, wire_y - 22), f">> {txt}", fill=(124, 58, 237), font=font_hdr)

                cur_y += eh + 12

            # 连接上一列出口与本列入口（含并联竖线）
            top_y, bot_y = min(branch_ys), max(branch_ys)
            join_l = draw_x - 14
            draw.line([prev_rail_x, prev_wire_y, join_l, prev_wire_y], fill=wire_col, width=2)
            draw.line([join_l, min(top_y, prev_wire_y), join_l, max(bot_y, prev_wire_y)], fill=wire_col, width=2)
            for by in branch_ys:
                draw.line([join_l, by, draw_x, by], fill=wire_col, width=2)

            # 右侧汇流线
            join_r = draw_x + cw + 14
            if len(branch_ys) > 1:
                draw.line([join_r, top_y, join_r, bot_y], fill=wire_col, width=2)
            for by in branch_ys:
                draw.line([draw_x + cw, by, join_r, by], fill=wire_col, width=2)

            prev_rail_x = join_r
            prev_wire_y = branch_ys[0]
            cur_x = draw_x + cw + 34

        # 连到右母线
        draw.line([prev_rail_x, prev_wire_y, rail_r, prev_wire_y], fill=wire_col, width=2)

    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    img.save(out_path, "PNG")
    return {
        "out_path": os.path.abspath(out_path),
        "width": canvas_w,
        "height": canvas_h,
        "rendered_rungs": len(sliced),
        "total_rungs": len(networks),
    }
