# -*- coding: utf-8 -*-
"""
台达 CANopen Builder 6.10 官方手册与系统指令库离线查询引擎：
1. 系统库解析：直接解析 syslib\\MC.lib / Standard.lib / libst\\MC_Ext.lib / Standard_Ext.lib / Communication.lib，
   精确提取全部系统 FB/FC/STRUCT 名称、库归属、分类、输入/输出/输入输出引脚与数据类型。
2. CHM 手册速查：解析 ChmIndexConfig_SC.xml（F1 主题索引）并按需调用 7z.exe 从 205MB 的
   CANopen Builder-SC.chm 毫秒级提取指定主题 HTML，自动解码 GB18030/UTF-8 并清洗为纯文本。
"""

from __future__ import annotations

import html
import os
import re
import shutil
import subprocess
import tempfile
import urllib.parse
import xml.etree.ElementTree as ET
from functools import lru_cache
from typing import Any, Dict, List, Optional, Tuple

from elcx_codec import INSTALL_ROOT_DEFAULT, MfcReader


# syslib 内置基础类型代码表（实证自 MC.lib / Standard.lib / Communication.lib）
LIB_TYPE_CODES: Dict[int, str] = {
    0x00: "ANY",
    0x01: "BOOL",
    0x02: "SINT",
    0x03: "INT",
    0x04: "DINT",
    0x05: "LINT",
    0x06: "USINT",
    0x07: "UINT",
    0x08: "UDINT",
    0x09: "ULINT",
    0x0A: "REAL",
    0x0B: "LREAL",
    0x0C: "TIME",
    0x0D: "DATE",
    0x0E: "TOD",
    0x0F: "DT",
    0x10: "STRING",
    0x11: "BYTE",
    0x12: "WORD",
    0x13: "DWORD",
    0x14: "LWORD",
    0x15: "ANY_BIT",
    0x16: "ANY_NUM",
    0x17: "ANY_INT",
    0x18: "ANY_REAL",
    0x19: "ANY_MAGNITUDE",
    0x1A: "ANY_ELEMENTARY",
    0x1B: "POINTER",
    0x1C: "WSTRING",
}

LIB_DIR_MAP: Dict[int, str] = {
    0: "LOCAL",
    1: "IN",
    2: "OUT",
    3: "IN_OUT",
    4: "MEMBER",
}

LIB_KIND_MAP: Dict[int, str] = {
    0x1C: "ENUM",
    0x1E: "STRUCT",
    0x1F: "FB",
    0x20: "FC",
    0x21: "ENUM",
    0x22: "PRG",
}


def find_7z_exe() -> Optional[str]:
    """查找本机支持 CHM 的 7z.exe（注意：安装目录自带的 7za.exe 16.02 不支持 CHM）。"""
    candidates = [
        shutil.which("7z"),
        os.path.expandvars(r"%LOCALAPPDATA%\Microsoft\WindowsApps\7z.exe"),
        r"C:\Program Files\7-Zip\7z.exe",
        r"C:\Program Files (x86)\7-Zip\7z.exe",
    ]
    for p in candidates:
        if p and os.path.isfile(p):
            return p
    return None


def _parse_lib_pin_type(raw: bytes, pos: int) -> Tuple[str, int]:
    """从 .lib 二进制引脚记录的 type_code 起始偏移解析类型名并返回新位置。"""
    if pos >= len(raw):
        return "UNKNOWN", pos
    tc = raw[pos]
    pos += 1
    if tc == 0x5B:  # 引用用户/库结构体或枚举: CStringW
        r = MfcReader(raw, pos)
        tname = r.cstr()
        return tname, r.tell()
    if tc == 0x5A:  # ARRAY: 跳过维数与元素类型，尽量提取元素类型名
        # 典型模式: 5a <u8 dims> [CStringW?] <u32 low> <u32 high> ... <elem_tc>
        # 安全扫描到下一个 0xFF 哨兵前最后一个类型标识
        end_ff = raw.find(b"\xff\x05\xff\xfe\xff", pos, min(len(raw), pos + 128))
        if end_ff == -1:
            end_ff = raw.find(b"\xff\x03\xff\xfe\xff", pos, min(len(raw), pos + 128))
        if end_ff == -1:
            end_ff = min(len(raw), pos + 32)
        chunk = raw[pos:end_ff]
        # 尝试提取内嵌类型名（如 MC._Shield_SysVar_MAPPING_STRUCT）
        idx = chunk.find(b"\x5b\xff\xfe\xff")
        if idx != -1:
            try:
                r = MfcReader(chunk, idx + 1)
                elem = r.cstr()
                return f"ARRAY OF {elem}", end_ff
            except Exception:
                pass
        return "ARRAY", end_ff
    return LIB_TYPE_CODES.get(tc, f"TYPE_0x{tc:02X}"), pos


def parse_syslib_file(lib_path: str) -> List[Dict[str, Any]]:
    """
    解析台达 CANopen Builder 官方 .lib 文件（同时完整支持 X.YJ 核心库与 x.yj 扩展 ST 库），
    提取全部 FB（tag=0x03）、STRUCT/ENUM（tag=0x03）与 FC 函数（tag=0x04）及其精确引脚签名。
    """
    raw = open(lib_path, "rb").read()
    lib_name = os.path.splitext(os.path.basename(lib_path))[0]
    is_xyj_ext = raw[:4] == b"x.yj"
    symbols: List[Dict[str, Any]] = []
    seen: Dict[str, Dict[str, Any]] = {}

    n = len(raw)
    pos = 8
    cur_category = ""
    while pos < n - 12:
        idx = raw.find(b"\xff\xfe\xff", pos)
        if idx == -1 or idx < 1:
            break
        tag = raw[idx - 1]
        try:
            r = MfcReader(raw, idx)
            name = r.cstr()
            after = r.tell()
        except Exception:
            pos = idx + 1
            continue

        if tag == 0x01 and name and len(name) <= 64 and not name.startswith("_"):
            cur_category = name
            pos = after
            continue

        # FC 函数（tag=0x04，如 ADD/SUB/MUL/DIV/SHL/AND/REAL_TO_DINT 等）
        if tag == 0x04 and name and 1 <= len(name) <= 64 and re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", name):
            if after + 10 < n:
                ret_tc = raw[after + 4]
                pin_cnt = int.from_bytes(raw[after + 5:after + 9], "little")
                if 1 <= pin_cnt <= 32 and raw[after + 9] == 0x05 and raw[after + 10:after + 13] == b"\xff\xfe\xff":
                    pcur = after + 9
                    pins: List[Dict[str, Any]] = []
                    for _ in range(pin_cnt):
                        if pcur + 4 >= n or raw[pcur] != 0x05 or raw[pcur + 1:pcur + 4] != b"\xff\xfe\xff":
                            break
                        pr = MfcReader(raw, pcur + 1)
                        try:
                            pname = pr.cstr()
                        except Exception:
                            break
                        q = pr.tell()
                        if q + 2 > n:
                            break
                        pdir = raw[q]
                        ptype, q2 = _parse_lib_pin_type(raw, q + 1)
                        pins.append({"name": pname, "dir": LIB_DIR_MAP.get(pdir, str(pdir)), "type": ptype})
                        pcur = q2
                    if pins and name not in seen:
                        entry = {
                            "lib": lib_name,
                            "name": name,
                            "kind": "FC",
                            "return_type": LIB_TYPE_CODES.get(ret_tc, f"TYPE_0x{ret_tc:02X}"),
                            "category": cur_category,
                            "inputs": [p for p in pins if p["dir"] == "IN"],
                            "outputs": [p for p in pins if p["dir"] == "OUT"],
                            "in_outs": [p for p in pins if p["dir"] == "IN_OUT"],
                            "members": [],
                            "pin_count": len(pins),
                        }
                        seen[name] = entry
                        symbols.append(entry)
                    pos = after
                    continue
            pos = after
            continue

        # FB / STRUCT / ENUM（tag=0x03）
        if tag == 0x03 and name and 2 <= len(name) <= 64 and re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", name):
            matched = False
            # X.YJ 头部 12B (u32 id + u32 size + u32 align)，x.yj 头部 13B (u8 + u32 + u32 + u32)
            for hdr_len in (12, 13, 14, 16, 8, 4):
                kpos = after + hdr_len
                if kpos + 9 >= n:
                    continue
                kind_b = raw[kpos]
                # ENUM 枚举类型（kind_b=0x1C，成员以 0x07 ff fe ff <CStringW> <i64 val> 存储）
                if kind_b == 0x1C:
                    enum_cnt = int.from_bytes(raw[kpos + 1:kpos + 5], "little")
                    if 1 <= enum_cnt <= 200 and raw[kpos + 5] == 0x07 and raw[kpos + 6:kpos + 9] == b"\xff\xfe\xff":
                        matched = True
                        pcur = kpos + 5
                        enum_members: List[Dict[str, Any]] = []
                        for mi in range(enum_cnt):
                            if pcur + 4 >= n or raw[pcur] != 0x07 or raw[pcur + 1:pcur + 4] != b"\xff\xfe\xff":
                                break
                            mr = MfcReader(raw, pcur + 1)
                            try:
                                mname = mr.cstr()
                            except Exception:
                                break
                            q = mr.tell()
                            if is_xyj_ext and q < n and raw[q] == 0x00:
                                q += 1
                            if q + 8 > n:
                                break
                            mval = int.from_bytes(raw[q:q + 8], "little", signed=True)
                            enum_members.append({"name": mname, "dir": "ENUM", "value": mval})
                            q += 8
                            if mi + 1 < enum_cnt:
                                nxt = raw.find(b"\x07\xff\xfe\xff", q, min(n, q + 16))
                                if nxt != -1:
                                    pcur = nxt
                                else:
                                    break
                        if name not in seen and enum_members:
                            entry = {
                                "lib": lib_name,
                                "name": name,
                                "kind": "ENUM",
                                "category": cur_category,
                                "inputs": [],
                                "outputs": [],
                                "in_outs": [],
                                "members": enum_members,
                                "pin_count": len(enum_members),
                            }
                            seen[name] = entry
                            symbols.append(entry)
                        pos = after
                        break
                    continue

                if kind_b not in (0x1E, 0x1F, 0x20, 0x21, 0x22):
                    continue
                pin_cnt = int.from_bytes(raw[kpos + 1:kpos + 5], "little")
                if pin_cnt > 120:
                    continue
                if pin_cnt == 0 or (raw[kpos + 5] == 0x05 and raw[kpos + 6:kpos + 9] == b"\xff\xfe\xff"):
                    matched = True
                    pcur = kpos + 5
                    pins = []
                    for pi in range(pin_cnt):
                        if pcur + 4 >= n or raw[pcur] != 0x05 or raw[pcur + 1:pcur + 4] != b"\xff\xfe\xff":
                            break
                        pr = MfcReader(raw, pcur + 1)
                        try:
                            pname = pr.cstr()
                        except Exception:
                            break
                        q = pr.tell()
                        if is_xyj_ext and q < n and raw[q] == 0x00:
                            q += 1  # x.yj 格式每个引脚名前后多 1 字节 0x00 标志
                        if q + 5 > n:
                            break
                        pdir = int.from_bytes(raw[q:q + 4], "little")
                        ptype, q2 = _parse_lib_pin_type(raw, q + 4)
                        pins.append({
                            "name": pname,
                            "dir": LIB_DIR_MAP.get(pdir, str(pdir)),
                            "type": ptype,
                        })
                        # 仅当还有后续引脚时才向前找下一个 0xFF 0x05 fffeff，绝不跨过本符号结尾！
                        if pi + 1 < pin_cnt:
                            nxt_pin = raw.find(b"\xff\x05\xff\xfe\xff", q2, min(n, q2 + 96))
                            nxt_sym = raw.find(b"\xff\x03\xff\xfe\xff", q2, min(n, q2 + 96))
                            if nxt_pin != -1 and (nxt_sym == -1 or nxt_pin < nxt_sym):
                                pcur = nxt_pin + 1
                            else:
                                pcur = min(n, q2 + 6)
                                break
                        else:
                            # 本符号最后一个引脚：跳到其 0xFF 结束符之后，绝不越界吞掉下一符号
                            end_ff = raw.find(b"\xff", q2, min(n, q2 + 32))
                            pcur = (end_ff + 1) if end_ff != -1 else min(n, q2 + 6)

                    if name not in seen and (pins or pin_cnt == 0):
                        kind_str = LIB_KIND_MAP.get(kind_b, f"0x{kind_b:02X}")
                        entry = {
                            "lib": lib_name,
                            "name": name,
                            "kind": kind_str,
                            "category": cur_category,
                            "inputs": [p for p in pins if p["dir"] == "IN"],
                            "outputs": [p for p in pins if p["dir"] == "OUT"],
                            "in_outs": [p for p in pins if p["dir"] == "IN_OUT"],
                            "members": [p for p in pins if p["dir"] not in ("IN", "OUT", "IN_OUT")],
                            "pin_count": len(pins),
                        }
                        seen[name] = entry
                        symbols.append(entry)
                    pos = after
                    break
            if not matched:
                pos = after
        else:
            pos = after

    return symbols


class CanopenManual:
    """CANopen Builder 6.10 官方中文手册 + 系统指令库查询门面。"""

    def __init__(self, install_root: str = INSTALL_ROOT_DEFAULT):
        self.install_root = install_root
        self._symbols_cache: Optional[List[Dict[str, Any]]] = None
        self._chm_index_cache: Optional[List[Dict[str, str]]] = None

    def get_all_symbols(self) -> List[Dict[str, Any]]:
        if self._symbols_cache is not None:
            return self._symbols_cache
        lib_paths = [
            os.path.join(self.install_root, "syslib", "Standard.lib"),
            os.path.join(self.install_root, "syslib", "MC.lib"),
            os.path.join(self.install_root, "syslib", "libst", "Standard_Ext.lib"),
            os.path.join(self.install_root, "syslib", "libst", "MC_Ext.lib"),
            os.path.join(self.install_root, "syslib", "libst", "Communication.lib"),
        ]
        all_syms: List[Dict[str, Any]] = []
        for lp in lib_paths:
            if os.path.isfile(lp):
                all_syms.extend(parse_syslib_file(lp))
        self._symbols_cache = all_syms
        return all_syms

    def search_symbols(self, query: str = "", lib: str = "", kind: str = "", limit: int = 30) -> List[Dict[str, Any]]:
        """按名称/库名/类型搜索系统 FB/FC/STRUCT。"""
        q = query.strip().lower()
        lib_l = lib.strip().lower()
        kind_u = kind.strip().upper()
        exact: List[Dict[str, Any]] = []
        partial: List[Dict[str, Any]] = []
        for s in self.get_all_symbols():
            if lib_l and s["lib"].lower() != lib_l:
                continue
            if kind_u and s["kind"].upper() != kind_u:
                continue
            if not q:
                partial.append(s)
            elif s["name"].lower() == q:
                exact.append(s)
            elif q in s["name"].lower() or q in s.get("category", "").lower():
                partial.append(s)
        res = exact + partial
        return res[:limit]

    def get_symbol_detail(self, name: str) -> Optional[Dict[str, Any]]:
        nl = name.strip().lower()
        for s in self.get_all_symbols():
            if s["name"].lower() == nl:
                return s
        return None

    def get_chm_index(self) -> List[Dict[str, str]]:
        """联合加载 ChmIndexConfig_SC.xml（F1 指令索引）与 CANopen Builder-SC.hhc（全书 960+ 章节/概念/错误码目录）。"""
        if self._chm_index_cache is not None:
            return self._chm_index_cache
        items: List[Dict[str, str]] = []
        seen_paths: set = set()

        # 1. 官方 F1 指令索引 XML
        xml_path = os.path.join(self.install_root, "ChmIndexConfig_SC.xml")
        if os.path.isfile(xml_path):
            try:
                tree = ET.parse(xml_path)
                for elem in tree.getroot().findall(".//index"):
                    hp = elem.attrib.get("html_path", "").lstrip("/\\")
                    it = {
                        "topic": elem.attrib.get("index_topic", ""),
                        "name": elem.attrib.get("index_name", ""),
                        "html_path": hp,
                        "anchor": elem.attrib.get("anchor_name", ""),
                    }
                    items.append(it)
                    if hp:
                        seen_paths.add(urllib.parse.unquote(hp).replace("\\", "/").lower())
            except Exception:
                pass

        # 2. 合并 205MB CHM 内置完整目录 CANopen Builder-SC.hhc（覆盖 BufferMode/ErrorID/ST语法/EDGEPOS/凸轮概念页）
        chm_path = os.path.join(self.install_root, "CANopen Builder-SC.chm")
        exe_7z = find_7z_exe()
        if os.path.isfile(chm_path) and exe_7z:
            try:
                with tempfile.TemporaryDirectory(prefix="cb_hhc_") as td:
                    subprocess.run(
                        [exe_7z, "e", chm_path, "CANopen Builder-SC.hhc", f"-o{td}", "-y"],
                        capture_output=True, timeout=10,
                    )
                    hhc_file = os.path.join(td, "CANopen Builder-SC.hhc")
                    if os.path.isfile(hhc_file):
                        hhc_txt = open(hhc_file, "rb").read().decode("gb18030", errors="replace")
                        for block in re.findall(r'<OBJECT[^>]*type="text/sitemap"[^>]*>(.*?)</OBJECT>', hhc_txt, re.I | re.S):
                            nm_m = re.search(r'name="Name"\s+value="([^"]*)"', block, re.I)
                            loc_m = re.search(r'name="Local"\s+value="([^"]*)"', block, re.I)
                            if not nm_m or not loc_m:
                                continue
                            name = html.unescape(nm_m.group(1)).strip()
                            raw_loc = html.unescape(loc_m.group(1)).strip()
                            if "#" in raw_loc:
                                hp_raw, anchor = raw_loc.split("#", 1)
                            else:
                                hp_raw, anchor = raw_loc, ""
                            hp = urllib.parse.unquote(hp_raw).lstrip("/\\")
                            key = hp.replace("\\", "/").lower()
                            if not hp or key in seen_paths:
                                continue
                            seen_paths.add(key)
                            items.append({
                                "topic": name,
                                "name": name,
                                "html_path": hp,
                                "anchor": anchor,
                            })
            except Exception:
                pass

        self._chm_index_cache = items
        return items

    def search_topics(self, query: str, limit: int = 20) -> List[Dict[str, str]]:
        q = query.strip().lower()
        exact, partial = [], []
        for it in self.get_chm_index():
            t = it["topic"].lower()
            n = it["name"].lower()
            p = it["html_path"].lower()
            if t == q or n == q:
                exact.append(it)
            elif q in t or q in n or q in p:
                partial.append(it)
        return (exact + partial)[:limit]

    def read_chm_topic(self, topic_or_path: str, max_chars: int = 6000) -> Dict[str, Any]:
        """提取指定 F1 主题或 CHM 内部 HTML 路径的纯文本说明。"""
        chm_path = os.path.join(self.install_root, "CANopen Builder-SC.chm")
        if not os.path.isfile(chm_path):
            return {"ok": False, "error": f"未找到 CHM 文件: {chm_path}"}

        html_rel = urllib.parse.unquote(topic_or_path).lstrip("/\\")
        matched_meta: Optional[Dict[str, str]] = None
        if not html_rel.lower().endswith((".htm", ".html")):
            hits = self.search_topics(topic_or_path, limit=5)
            if not hits:
                return {"ok": False, "error": f"未在手册索引中找到主题: {topic_or_path!r}"}
            matched_meta = hits[0]
            html_rel = urllib.parse.unquote(matched_meta["html_path"]).lstrip("/\\")

        exe_7z = find_7z_exe()
        if not exe_7z:
            return {
                "ok": False,
                "error": "未找到支持 CHM 解压的 7z.exe（可通过 ChmIndexConfig_SC.xml 索引，但无法提取 HTML 正文）",
                "matched": matched_meta,
            }

        # 用 7z.exe 毫秒级提取单个 HTML 到临时目录
        with tempfile.TemporaryDirectory(prefix="cb_chm_") as td:
            cmd = [exe_7z, "e", chm_path, html_rel, f"-o{td}", "-y"]
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
            extracted = None
            for fn in os.listdir(td):
                if fn.lower().endswith((".htm", ".html")):
                    extracted = os.path.join(td, fn)
                    break
            if not extracted:
                # 兼容路径带子目录或不同斜杠
                cmd2 = [exe_7z, "e", chm_path, f"*{os.path.basename(html_rel)}", f"-o{td}", "-y"]
                subprocess.run(cmd2, capture_output=True, text=True, timeout=15)
                for fn in os.listdir(td):
                    if fn.lower().endswith((".htm", ".html")):
                        extracted = os.path.join(td, fn)
                        break
            if not extracted:
                return {
                    "ok": False,
                    "error": f"7z 未能提取 {html_rel!r}",
                    "stderr": (proc.stderr or "")[:400],
                    "matched": matched_meta,
                }
            raw_html = open(extracted, "rb").read()

        # 解码 HTML（台达简体中文 CHM 常见 gb2312 / gb18030 或 utf-8）
        text_html = ""
        if b"utf-8" in raw_html[:600].lower():
            text_html = raw_html.decode("utf-8", errors="replace")
        else:
            try:
                text_html = raw_html.decode("gb18030")
            except UnicodeDecodeError:
                text_html = raw_html.decode("utf-8", errors="replace")

        plain = _html_to_clean_text(text_html)
        truncated = len(plain) > max_chars
        return {
            "ok": True,
            "topic": matched_meta["topic"] if matched_meta else topic_or_path,
            "name": matched_meta["name"] if matched_meta else os.path.basename(html_rel),
            "html_path": html_rel,
            "truncated": truncated,
            "total_chars": len(plain),
            "content": plain[:max_chars],
        }


def _html_to_clean_text(s: str) -> str:
    """将 CHM HTML 清洗为结构清晰的纯文本。"""
    s = re.sub(r"(?is)<(script|style|head).*?>.*?</\1>", "", s)
    s = re.sub(r"(?i)<br\s*/?>", "\n", s)
    s = re.sub(r"(?i)</(p|div|tr|li|h[1-6]|table)>", "\n", s)
    s = re.sub(r"(?i)<t[dh][^>]*>", " | ", s)
    s = re.sub(r"<[^>]+>", "", s)
    s = html.unescape(s)
    lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in s.splitlines()]
    out: List[str] = []
    blank = 0
    for ln in lines:
        if not ln:
            blank += 1
            if blank <= 1:
                out.append("")
        else:
            blank = 0
            out.append(ln)
    return "\n".join(out).strip()


# 单例缓存
_DEFAULT_MANUAL: Optional[CanopenManual] = None


def get_manual(install_root: str = INSTALL_ROOT_DEFAULT) -> CanopenManual:
    global _DEFAULT_MANUAL
    if _DEFAULT_MANUAL is None or _DEFAULT_MANUAL.install_root != install_root:
        _DEFAULT_MANUAL = CanopenManual(install_root)
    return _DEFAULT_MANUAL
