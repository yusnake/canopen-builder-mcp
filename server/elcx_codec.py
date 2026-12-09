# -*- coding: utf-8 -*-
"""
台达 CANopen Builder 6.x (.elcx) 100% 比特无损编解码引擎

支持范围：
- DVP15MC / DVP50MC / AS5xx / AHxxEMC 全系列 .elcx 工程（VersionTable v1/v2，Project v5~v10）
- 完整结构化读写：
  1. 工程头 / 版本表 / 权限块（受保护工程原样保留，严禁破解）/ 元数据 / 系统库列表
  2. 自定义数据类型表 DUT (CDttGro -> CDtt -> CDt: STRUCT / ENUM / ALIAS / ARRAY)
  3. 硬件配置与网络配置 (CHwCfg + CNetGro：比特无损保留 + 轴/从站摘要提取)
  4. 电子凸轮曲线表 (CCamGro -> CCam：关键点与挺杆点)
  5. CNC G代码程序 (CCncGro -> CCnc)
  6. 全局变量表 (CVdtGro -> CVdt -> CVar)
  7. 任务配置 (CTaskGro -> CTask)
  8. 递归 POU 文件夹树 (CPouItm -> CPou -> 局部 CVdt + ST / LD / CFC)
  9. 底部监视窗 Watch1 / Watch2
- 提供零重载进程内探针所需的原生 CArchive 片段编码器（CLD / CVdt / CDtt / CTask / CCam / CCnc / CPou）
"""

from __future__ import annotations

import os
import re
import glob
import time
import copy
import shutil
import struct
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

ELCX_MAGIC = 0xDACBBF90
LD_MAGIC = 0x0000002E
LD_END_SENTINEL = 0xFFFFFFFF

def detect_install_root() -> str:
    """自动探测本机台达 CANopen Builder 6.10 安装根目录（支持环境变量与多盘符自动回退）。"""
    env_root = os.environ.get("CANOPEN_BUILDER_ROOT", "").strip()
    if env_root and os.path.isdir(env_root):
        return env_root
    rel_candidates = [
        r"Delta Industrial Automation\Communication\CANopen Builder 6.10",
        r"Delta Industrial Automation\CANopen Builder 6.10",
    ]
    prog_roots = [
        os.environ.get("ProgramFiles(x86)", ""),
        os.environ.get("ProgramFiles", ""),
        r"C:\Program Files (x86)",
        r"C:\Program Files",
        r"D:\Program Files (x86)",
        r"D:\Program Files",
        r"E:\Program Files (x86)",
        r"E:\Program Files",
    ]
    seen = set()
    for pr in prog_roots:
        if not pr or pr.lower() in seen:
            continue
        seen.add(pr.lower())
        for rel in rel_candidates:
            cand = os.path.join(pr, rel)
            if os.path.isfile(os.path.join(cand, "CANopen Builder.exe")):
                return cand
    return r"C:\Program Files (x86)\Delta Industrial Automation\Communication\CANopen Builder 6.10"


INSTALL_ROOT_DEFAULT = detect_install_root()

# POU 类型映射
POU_TYPE_NAMES = {0: "PRG", 1: "FB", 2: "FC"}
POU_TYPE_CODES = {"PRG": 0, "PROGRAM": 0, "FB": 1, "FUNCTION_BLOCK": 1, "FC": 2, "FUNCTION": 2}

# 编程语言映射
LANG_NAMES = {1: "IL", 2: "LD", 3: "FBD", 4: "ST", 5: "SFC", 6: "CFC"}
LANG_CODES = {"IL": 1, "LD": 2, "FBD": 3, "ST": 4, "SFC": 5, "CFC": 6}

# 变量作用域映射 (CVar::flags bits 0..2)
# 实证自真机工程 (普拉达1出6 / 3段20260618) 与 CVar::Serialize (0x0069A720):
#   0 = VAR_GLOBAL (全局变量表)
#   1 = VAR_INPUT  (FB/FC 输入参数)
#   2 = VAR_OUTPUT (FB/FC 输出参数)
#   3 = VAR_IN_OUT (FB/FC 输入输出参数)
#   4 = VAR        (PRG/FB/FC 局部变量)
#   5 = VAR_EXTERNAL
VAR_SCOPE_NAMES = {
    0: "VAR_GLOBAL",
    1: "VAR_INPUT",
    2: "VAR_OUTPUT",
    3: "VAR_IN_OUT",
    4: "VAR",
    5: "VAR_EXTERNAL",
    6: "VAR_TEMP",
}
VAR_SCOPE_CODES = {v: k for k, v in VAR_SCOPE_NAMES.items()}

# LD 元件子类型与标志
LD_SUBTYPE_NAMES = {0: "CONTACT", 1: "COIL", 2: "INST", 3: "JUMP", 4: "ST_BLOCK"}
LD_CONTACT_FLAGS = {0: "NO", 1: "NC", 2: "P", 3: "N"}
LD_COIL_FLAGS = {0: "NORMAL", 1: "SET", 2: "RESET", 3: "NEG", 4: "P", 5: "N"}


# =============================================================================
# 基础 MFC CArchive 二进制读写器
# =============================================================================

class MfcReader:
    """标准 32位 Unicode MFC CArchive 读取器。"""

    def __init__(self, data: bytes, pos: int = 0):
        self.data = data
        self.pos = pos

    def tell(self) -> int:
        return self.pos

    def left(self) -> int:
        return len(self.data) - self.pos

    def read_bytes(self, n: int) -> bytes:
        if n < 0 or self.pos + n > len(self.data):
            raise EOFError(f"MfcReader 越界: pos=0x{self.pos:X}, need={n}, total=0x{len(self.data):X}")
        out = self.data[self.pos:self.pos + n]
        self.pos += n
        return out

    def u8(self) -> int:
        v = self.data[self.pos]
        self.pos += 1
        return v

    def u16(self) -> int:
        return struct.unpack("<H", self.read_bytes(2))[0]

    def u32(self) -> int:
        return struct.unpack("<I", self.read_bytes(4))[0]

    def i32(self) -> int:
        return struct.unpack("<i", self.read_bytes(4))[0]

    def f64(self) -> float:
        return struct.unpack("<d", self.read_bytes(8))[0]

    def cstr(self) -> str:
        start = self.pos
        tag = self.read_bytes(3)
        if tag != b"\xff\xfe\xff":
            ctx = self.data[max(0, start - 8):start + 24].hex()
            raise ValueError(f"期望 MFC CStringW 标签 ff fe ff @ 0x{start:X}, 实际 {tag.hex()} (ctx={ctx})")
        b = self.u8()
        if b < 0xFF:
            length = b
        else:
            w = self.u16()
            if w < 0xFFFF:
                length = w
            else:
                length = self.u32()
        raw = self.read_bytes(length * 2)
        return raw.decode("utf-16le")


class MfcWriter:
    """标准 32位 Unicode MFC CArchive 写入器。"""

    def __init__(self):
        self.buf = bytearray()

    def write_bytes(self, b: bytes) -> None:
        self.buf.extend(b)

    def u8(self, v: int) -> None:
        self.buf.append(v & 0xFF)

    def u16(self, v: int) -> None:
        self.buf.extend(struct.pack("<H", v & 0xFFFF))

    def u32(self, v: int) -> None:
        self.buf.extend(struct.pack("<I", v & 0xFFFFFFFF))

    def i32(self, v: int) -> None:
        self.buf.extend(struct.pack("<i", v))

    def f64(self, v: float) -> None:
        self.buf.extend(struct.pack("<d", v))

    def cstr(self, s: str) -> None:
        raw = s.encode("utf-16le")
        n = len(s)
        self.buf.extend(b"\xff\xfe\xff")
        if n < 0xFF:
            self.u8(n)
        elif n < 0xFFFF:
            self.u8(0xFF)
            self.u16(n)
        else:
            self.u8(0xFF)
            self.u16(0xFFFF)
            self.u32(n)
        self.buf.extend(raw)

    def getvalue(self) -> bytes:
        return bytes(self.buf)


# =============================================================================
# 权限块与基础子结构读写
# =============================================================================

def read_authority(r: MfcReader) -> List[bytes]:
    """读取 Base.dll!CAuthority（u32 条目数 + 每条 8 字节）。"""
    cnt = r.u32()
    return [r.read_bytes(8) for _ in range(cnt)]


def write_authority(w: MfcWriter, entries: List[bytes]) -> None:
    w.u32(len(entries))
    for e in entries:
        w.write_bytes(e)


def read_authority_manager(r: MfcReader) -> bytes:
    """读取 Base.dll!CAuthorityManager 并以原始字节保存（严禁修改/破解受保护权限区）。"""
    start = r.tell()
    has_auth = r.u8()
    if has_auth:
        r.read_bytes(24)
        _key = r.cstr()
        blob_len = r.u32()
        r.read_bytes(blob_len)
    return r.data[start:r.tell()]


# =============================================================================
# 数据类型表 (CDttGro -> CDtt -> CDt)
# =============================================================================

def read_dt(r: MfcReader) -> Dict[str, Any]:
    flag = r.u8()
    name = r.cstr()
    dtype = r.cstr()
    init_val = r.cstr()
    s4 = r.cstr()
    s5 = r.cstr()
    comment = r.cstr()
    bits = (r.u8(), r.u8(), r.u8(), r.u8())
    cnt = r.u32()
    children = [read_dt(r) for _ in range(cnt)]
    return {
        "flag": flag,
        "name": name,
        "type": dtype,
        "init": init_val,
        "s4": s4,
        "s5": s5,
        "comment": comment,
        "bits": list(bits),
        "children": children,
    }


def write_dt(w: MfcWriter, dt: Dict[str, Any]) -> None:
    w.u8(dt.get("flag", 0))
    w.cstr(dt.get("name", ""))
    w.cstr(dt.get("type", ""))
    w.cstr(dt.get("init", ""))
    w.cstr(dt.get("s4", ""))
    w.cstr(dt.get("s5", ""))
    w.cstr(dt.get("comment", ""))
    bits = dt.get("bits", [0, 0, 0, 0])
    for i in range(4):
        w.u8(bits[i] if i < len(bits) else 0)
    children = dt.get("children", [])
    w.u32(len(children))
    for ch in children:
        write_dt(w, ch)


def read_dtt(r: MfcReader) -> Dict[str, Any]:
    auth = read_authority(r)
    s1 = r.cstr()
    s2 = r.cstr()
    name = r.cstr()
    cnt = r.u32()
    items = [read_dt(r) for _ in range(cnt)]
    return {"auth": auth, "s1": s1, "s2": s2, "name": name, "items": items}


def write_dtt(w: MfcWriter, dtt: Dict[str, Any]) -> None:
    write_authority(w, dtt.get("auth", []))
    w.cstr(dtt.get("s1", ""))
    w.cstr(dtt.get("s2", ""))
    w.cstr(dtt.get("name", "DtTable"))
    items = dtt.get("items", [])
    w.u32(len(items))
    for it in items:
        write_dt(w, it)


def read_dttgro(r: MfcReader) -> Dict[str, Any]:
    auth = read_authority(r)
    s1 = r.cstr()
    s2 = r.cstr()
    cnt = r.u32()
    tables = [read_dtt(r) for _ in range(cnt)]
    return {"auth": auth, "s1": s1, "s2": s2, "tables": tables}


def write_dttgro(w: MfcWriter, g: Dict[str, Any]) -> None:
    write_authority(w, g.get("auth", []))
    w.cstr(g.get("s1", ""))
    w.cstr(g.get("s2", ""))
    tables = g.get("tables", [])
    w.u32(len(tables))
    for t in tables:
        write_dtt(w, t)


# =============================================================================
# 电子凸轮 (CCamGro -> CCam)
# =============================================================================

def read_cam(r: MfcReader) -> Dict[str, Any]:
    auth = read_authority(r)
    s1 = r.cstr()
    name = r.cstr()
    cam_no = r.u8()
    master_start = r.f64()
    master_end = r.f64()
    master_unit = r.cstr()
    slave_unit = r.cstr()
    slave_start = r.f64()
    slave_end = r.f64()
    pt_cnt = r.u32()
    points = []
    for _ in range(pt_cnt):
        vals = [r.f64() for _ in range(15)]
        b1 = r.u8()
        b2 = r.u8()
        points.append({
            "master_pos": vals[0],
            "slave_pos": vals[1],
            "slave_vel": vals[2],
            "slave_acc": vals[3],
            "extra_doubles": vals[4:],
            "curve_type": b1,
            "flag": b2,
        })
    tap_cnt = r.u32()
    tappets = []
    for _ in range(tap_cnt):
        mpos = r.f64()
        tb1, tb2, tb3 = r.u8(), r.u8(), r.u8()
        tappets.append({"master_pos": mpos, "b1": tb1, "b2": tb2, "b3": tb3})
    tail_flags = [r.u8() for _ in range(5)]
    return {
        "auth": auth,
        "s1": s1,
        "name": name,
        "cam_no": cam_no,
        "master_start": master_start,
        "master_end": master_end,
        "master_unit": master_unit,
        "slave_unit": slave_unit,
        "slave_start": slave_start,
        "slave_end": slave_end,
        "points": points,
        "tappets": tappets,
        "tail_flags": tail_flags,
    }


def write_cam(w: MfcWriter, cam: Dict[str, Any]) -> None:
    write_authority(w, cam.get("auth", []))
    w.cstr(cam.get("s1", ""))
    w.cstr(cam.get("name", "Cam1"))
    w.u8(cam.get("cam_no", 1))
    w.f64(cam.get("master_start", 0.0))
    w.f64(cam.get("master_end", 360.0))
    w.cstr(cam.get("master_unit", ""))
    w.cstr(cam.get("slave_unit", ""))
    w.f64(cam.get("slave_start", 0.0))
    w.f64(cam.get("slave_end", 100.0))
    pts = cam.get("points", [])
    w.u32(len(pts))
    for pt in pts:
        w.f64(pt.get("master_pos", 0.0))
        w.f64(pt.get("slave_pos", 0.0))
        w.f64(pt.get("slave_vel", 0.0))
        w.f64(pt.get("slave_acc", 0.0))
        ex = pt.get("extra_doubles", [0.0] * 11)
        for i in range(11):
            w.f64(ex[i] if i < len(ex) else 0.0)
        w.u8(pt.get("curve_type", 0))
        w.u8(pt.get("flag", 0))
    taps = cam.get("tappets", [])
    w.u32(len(taps))
    for tp in taps:
        w.f64(tp.get("master_pos", 0.0))
        w.u8(tp.get("b1", 0))
        w.u8(tp.get("b2", 0))
        w.u8(tp.get("b3", 0))
    tf = cam.get("tail_flags", [0, 1, 1, 1, 1])
    for i in range(5):
        w.u8(tf[i] if i < len(tf) else 0)


def read_camgro(r: MfcReader) -> Dict[str, Any]:
    auth = read_authority(r)
    s1 = r.cstr()
    s2 = r.cstr()
    cnt = r.u32()
    cams = [read_cam(r) for _ in range(cnt)]
    return {"auth": auth, "s1": s1, "s2": s2, "cams": cams}


def write_camgro(w: MfcWriter, g: Dict[str, Any]) -> None:
    write_authority(w, g.get("auth", []))
    w.cstr(g.get("s1", ""))
    w.cstr(g.get("s2", ""))
    cams = g.get("cams", [])
    w.u32(len(cams))
    for c in cams:
        write_cam(w, c)


# =============================================================================
# CNC G代码程序 (CCncGro -> CCnc)
# =============================================================================

def read_cnc(r: MfcReader) -> Dict[str, Any]:
    auth = read_authority(r)
    comment = r.cstr()  # CCnc+0x14
    flag = r.u8()       # CCnc+0x20
    name = r.cstr()     # CCnc+0x24 (如 "1段模")
    gcode = r.cstr()    # CCnc+0x28
    return {"auth": auth, "name": name, "flag": flag, "comment": comment, "gcode": gcode}


def write_cnc(w: MfcWriter, cnc: Dict[str, Any]) -> None:
    write_authority(w, cnc.get("auth", []))
    w.cstr(cnc.get("comment", ""))
    w.u8(cnc.get("flag", 0))
    w.cstr(cnc.get("name", "CNC1"))
    w.cstr(cnc.get("gcode", ""))


def read_cncgro(r: MfcReader) -> Dict[str, Any]:
    auth = read_authority(r)
    s1 = r.cstr()
    cnt = r.u32()
    items = [read_cnc(r) for _ in range(cnt)]
    return {"auth": auth, "s1": s1, "cncs": items}


def write_cncgro(w: MfcWriter, g: Dict[str, Any]) -> None:
    write_authority(w, g.get("auth", []))
    w.cstr(g.get("s1", ""))
    items = g.get("cncs", [])
    w.u32(len(items))
    for it in items:
        write_cnc(w, it)


# =============================================================================
# 变量表 (CVdtGro -> CVdt -> CVar)
# =============================================================================

def read_var(r: MfcReader, var_ver: int = 2) -> Dict[str, Any]:
    """
    解析 CVar（实证自 CVar::Serialize @ 0x0069A720 与 5 份真机工程）:
      +0x04 bit0..2 : scope (0=VAR_GLOBAL, 1=VAR_INPUT, 2=VAR_OUTPUT, 3=VAR_IN_OUT, 4=VAR)
      +0x04 bit3    : constant (常值, 如轴号常数)
      +0x04 bit4    : retain   (掉电保持)
      +0x04 bit5    : persistent / flag3
      +0x08 (s0)    : type     (数据类型, 如 BOOL / USINT / MC_Power / sAxisCtrl)
      +0x0C (s1)    : name     (变量标识符名)
      +0x10 (s2)    : comment  (变量注释)
      +0x14 (s3)    : address  (硬件/寄存器绑定地址, 如 %IX0.0 / %MW2.1)
      +0x1C (s4)    : alias    (保留/别名字符串)
      +0x20 (s5)    : init     (初始值, 如 1 / TRUE / T#1S)
      +0x24         : extra_u32
      +0x30         : 4 字节标志位 (含 HMI/网络发布/属性位)
    """
    scope = r.u8()
    const = r.u8()
    retain = r.u8()
    flag3 = r.u8()
    dtype = r.cstr()
    name = r.cstr()
    comment = r.cstr()
    address = r.cstr()
    alias = r.cstr()
    init_val = r.cstr()
    extra_u32 = r.u32()
    flags = [r.u8(), r.u8(), r.u8(), r.u8()]
    return {
        "scope": scope,
        "scope_name": VAR_SCOPE_NAMES.get(scope, str(scope)),
        "const": bool(const),
        "retain": bool(retain),
        "flag3": bool(flag3),
        "name": name,
        "type": dtype,
        "address": address,
        "init": init_val,
        "comment": comment,
        "alias": alias,
        "extra_u32": extra_u32,
        "flags": flags,
    }


def write_var(w: MfcWriter, v: Dict[str, Any]) -> None:
    scope = v.get("scope", 4)
    if isinstance(scope, str):
        scope = VAR_SCOPE_CODES.get(scope.upper(), 4)
    w.u8(scope)
    w.u8(1 if v.get("const") else 0)
    w.u8(1 if v.get("retain") else 0)
    w.u8(1 if v.get("flag3", v.get("commented")) else 0)
    w.cstr(v.get("type", "BOOL"))
    w.cstr(v.get("name", ""))
    w.cstr(v.get("comment", ""))
    w.cstr(v.get("address", v.get("addr", "")))
    w.cstr(v.get("alias", ""))
    w.cstr(v.get("init", ""))
    w.u32(v.get("extra_u32", 0))
    fl = v.get("flags", [0, 0, 0, 0])
    for i in range(4):
        w.u8(fl[i] if i < len(fl) else 0)


def read_vdt(r: MfcReader, vdt_ver: int = 2) -> Dict[str, Any]:
    auth = read_authority(r)
    s1 = r.cstr()
    name = r.cstr()
    flag = r.u8()
    cnt = r.u32()
    vars_list = [read_var(r) for _ in range(cnt)]
    return {"auth": auth, "s1": s1, "name": name, "flag": flag, "vars": vars_list}


def write_vdt(w: MfcWriter, vdt: Dict[str, Any]) -> None:
    write_authority(w, vdt.get("auth", []))
    w.cstr(vdt.get("s1", ""))
    w.cstr(vdt.get("name", ""))
    w.u8(vdt.get("flag", 0))
    vs = vdt.get("vars", [])
    w.u32(len(vs))
    for v in vs:
        write_var(w, v)


def read_vdtgro(r: MfcReader) -> Dict[str, Any]:
    auth = read_authority(r)
    cnt = r.u32()
    tables = [read_vdt(r) for _ in range(cnt)]
    return {"auth": auth, "tables": tables}


def write_vdtgro(w: MfcWriter, g: Dict[str, Any]) -> None:
    write_authority(w, g.get("auth", []))
    tables = g.get("tables", [])
    w.u32(len(tables))
    for t in tables:
        write_vdt(w, t)


# =============================================================================
# 任务表 (CTaskGro -> CTask)
# =============================================================================

def read_task(r: MfcReader, task_ver: int = 2) -> Dict[str, Any]:
    auth = read_authority(r)
    s1 = r.cstr()
    name = r.cstr()
    interval = r.u32()
    task_type = r.u8()
    prio = r.u8()
    w1 = r.u16()
    wd_en = r.u8()
    wd_ms = r.u32()
    cnt = r.u32()
    pous = [r.cstr() for _ in range(cnt)]
    return {
        "auth": auth,
        "s1": s1,
        "name": name,
        "interval_ms": interval,
        "task_type": task_type,
        "priority": prio,
        "w1": w1,
        "watchdog_enable": bool(wd_en),
        "watchdog_ms": wd_ms,
        "pous": pous,
    }


def write_task(w: MfcWriter, t: Dict[str, Any]) -> None:
    write_authority(w, t.get("auth", []))
    w.cstr(t.get("s1", ""))
    w.cstr(t.get("name", "NewTask1"))
    w.u32(t.get("interval_ms", 20))
    w.u8(t.get("task_type", 1))
    w.u8(t.get("priority", 4))
    w.u16(t.get("w1", 1))
    w.u8(1 if t.get("watchdog_enable", True) else 0)
    w.u32(t.get("watchdog_ms", 500))
    pous = t.get("pous", [])
    w.u32(len(pous))
    for p in pous:
        w.cstr(p)


def read_taskgro(r: MfcReader) -> Dict[str, Any]:
    auth = read_authority(r)
    cnt = r.u32()
    tasks = [read_task(r) for _ in range(cnt)]
    return {"auth": auth, "tasks": tasks}


def write_taskgro(w: MfcWriter, g: Dict[str, Any]) -> None:
    write_authority(w, g.get("auth", []))
    tasks = g.get("tasks", [])
    w.u32(len(tasks))
    for t in tasks:
        write_task(w, t)


# =============================================================================
# LD 梯形图 (CLD -> CNetwork -> CJoint / CSwitch / CCoil / CInst / ST块)
# =============================================================================

def read_ld_network(r: MfcReader) -> Dict[str, Any]:
    u1, u2, u3 = r.u32(), r.u32(), r.u32()
    b1 = r.u8()
    label = r.cstr()
    comment = r.cstr()
    title = r.cstr()
    is_commented = r.u8()
    u4 = r.u32()
    records = []
    while True:
        pid = r.u32()
        if pid == LD_END_SENTINEL:
            break
        kind = r.u32()
        if kind == 1:  # CJoint
            in_cnt = r.u32()
            ins = [(r.u32(), r.u32()) for _ in range(in_cnt)]
            out_cnt = r.u32()
            outs = [(r.u32(), r.u32()) for _ in range(out_cnt)]
            records.append({"kind": "JOINT", "id": pid, "ins": ins, "outs": outs})
        elif kind == 2:  # Element
            sub = r.u32()
            if sub == 2:  # CInst (FB/FC 盒)
                fn = r.cstr()
                f1, f2, f3 = r.u32(), r.u32(), r.u32()
                inst = r.cstr()
                x, y = r.u32(), r.u32()
                in_n = r.u32()
                in_pins = [{"pin": r.cstr(), "var": r.cstr(), "flag": r.u32()} for _ in range(in_n)]
                out_n = r.u32()
                out_pins = [{"pin": r.cstr(), "var": r.cstr(), "flag": r.u32()} for _ in range(out_n)]
                records.append({
                    "kind": "INST",
                    "id": pid,
                    "sub": sub,
                    "func": fn,
                    "flags": [f1, f2, f3],
                    "inst": inst,
                    "pos": [x, y],
                    "in_pins": in_pins,
                    "out_pins": out_pins,
                })
            else:
                flags = r.u32()
                text = r.cstr()
                records.append({
                    "kind": "ELEM",
                    "id": pid,
                    "sub": sub,
                    "sub_name": LD_SUBTYPE_NAMES.get(sub, f"SUB_{sub}"),
                    "flags": flags,
                    "text": text,
                })
        else:
            raise ValueError(f"未知 LD 记录类型 kind={kind} @ 0x{r.tell():X}")
    return {
        "hdr": [u1, u2, u3, b1],
        "label": label,
        "comment": comment,
        "title": title,
        "is_commented": bool(is_commented),
        "u4": u4,
        "records": records,
    }


def write_ld_network(w: MfcWriter, net: Dict[str, Any]) -> None:
    hdr = net.get("hdr", [0, 0, 84, 0])
    w.u32(hdr[0])
    w.u32(hdr[1])
    w.u32(hdr[2])
    w.u8(hdr[3])
    w.cstr(net.get("label", ""))
    w.cstr(net.get("comment", ""))
    w.cstr(net.get("title", ""))
    w.u8(1 if net.get("is_commented") else 0)
    w.u32(net.get("u4", 0))
    for rec in net.get("records", []):
        k = rec["kind"]
        if k == "JOINT":
            w.u32(rec["id"])
            w.u32(1)
            ins = rec.get("ins", [])
            w.u32(len(ins))
            for a, b in ins:
                w.u32(a)
                w.u32(b)
            outs = rec.get("outs", [])
            w.u32(len(outs))
            for a, b in outs:
                w.u32(a)
                w.u32(b)
        elif k == "INST":
            w.u32(rec["id"])
            w.u32(2)
            w.u32(rec.get("sub", 2))
            w.cstr(rec.get("func", ""))
            fl = rec.get("flags", [0, 1, 1])
            w.u32(fl[0])
            w.u32(fl[1])
            w.u32(fl[2])
            w.cstr(rec.get("inst", ""))
            pos = rec.get("pos", [0, 0])
            w.u32(pos[0])
            w.u32(pos[1])
            in_pins = rec.get("in_pins", [])
            w.u32(len(in_pins))
            for p in in_pins:
                w.cstr(p["pin"])
                w.cstr(p["var"])
                w.u32(p.get("flag", 0))
            out_pins = rec.get("out_pins", [])
            w.u32(len(out_pins))
            for p in out_pins:
                w.cstr(p["pin"])
                w.cstr(p["var"])
                w.u32(p.get("flag", 1))
        else:
            w.u32(rec["id"])
            w.u32(2)
            w.u32(rec.get("sub", 0))
            w.u32(rec.get("flags", 0))
            w.cstr(rec.get("text", ""))
    w.u32(LD_END_SENTINEL)


def read_cld(r: MfcReader) -> List[Dict[str, Any]]:
    magic = r.u32()
    if magic != LD_MAGIC:
        raise ValueError(f"期望 LD 魔数 0x2E, 实际 0x{magic:X} @ 0x{r.tell()-4:X}")
    n_nets = r.u32()
    return [read_ld_network(r) for _ in range(n_nets)]


def write_cld(w: MfcWriter, networks: List[Dict[str, Any]]) -> None:
    w.u32(LD_MAGIC)
    w.u32(len(networks))
    for net in networks:
        write_ld_network(w, net)


# =============================================================================
# 高层友好的 LD 梯级构建器（串联/并联触点、线圈、FB/FC 指令盒、内嵌 ST 块）
# =============================================================================

class LdIdGen:
    """为新建 LD 节点生成唯一非零 32位 ID（模拟宿主指针 ID）。"""
    def __init__(self, start: int = 0x10000100):
        self.cur = start
    def next(self) -> int:
        v = self.cur
        self.cur += 0x40
        return v


def build_ld_rung(
    stages: List[List[Dict[str, Any]]],
    comment: str = "",
    label: str = "",
    is_commented: bool = False,
    id_base: int = 0x10000100,
    rung_idx: int = 0,
) -> Dict[str, Any]:
    """
    从高级声明式结构快速构造 100% 合法的 CANopen Builder LD 梯级（CNetwork）。

    stages 为从左到右串联的“阶段列表”，每个阶段是 1 个或多个并联支路元件：
      - 触点: {"type": "contact", "var": "bStart", "mode": "NO"|"NC"|"P"|"N"}
      - 线圈: {"type": "coil", "var": "bMotor", "mode": "NORMAL"|"SET"|"RESET"|"NEG"|"P"|"N"}
      - 跳转: {"type": "jump", "target": "LBL_END"}
      - 内嵌 ST 块: {"type": "st", "code": "iCount := iCount + 1;"}
      - 功能块/指令盒: {
            "type": "inst",
            "func": "MC_Power",
            "inst": "fbPower1",
            "has_en_eno": True,
            "is_fb": True,
            "in_pins": [("EN", "???"), ("Axis", "1"), ("Enable", "TRUE")],
            "out_pins": [("ENO", ""), ("Status", "bAxisReady")],
        }
    """
    gen = LdIdGen(id_base)
    if not stages:
        # 空梯级：仅 1 个空左母线节点
        j0 = gen.next()
        return {
            "hdr": [rung_idx, rung_idx * 140, (rung_idx + 1) * 140, 0],
            "label": label,
            "comment": comment,
            "title": "",
            "is_commented": is_commented,
            "u4": 0,
            "records": [{"kind": "JOINT", "id": j0, "ins": [], "outs": []}],
        }

    contact_mode_map = {"NO": 0, "NC": 1, "P": 2, "N": 3}
    coil_mode_map = {"NORMAL": 0, "SET": 1, "RESET": 2, "NEG": 3, "P": 4, "N": 5}

    # 先为每一阶段生成元件记录与 (id, subType) 对
    stage_elems: List[List[Tuple[int, int, Dict[str, Any]]]] = []
    for st in stages:
        elems = []
        for spec in st:
            eid = gen.next()
            t = spec.get("type", "contact").lower()
            if t == "contact":
                sub = 0
                fl = contact_mode_map.get(spec.get("mode", "NO").upper(), 0)
                rec = {"kind": "ELEM", "id": eid, "sub": 0, "sub_name": "CONTACT", "flags": fl, "text": spec.get("var", "")}
            elif t == "coil":
                sub = 1
                fl = coil_mode_map.get(spec.get("mode", "NORMAL").upper(), 0)
                rec = {"kind": "ELEM", "id": eid, "sub": 1, "sub_name": "COIL", "flags": fl, "text": spec.get("var", "")}
            elif t == "jump":
                sub = 3
                rec = {"kind": "ELEM", "id": eid, "sub": 3, "sub_name": "JUMP", "flags": 0, "text": spec.get("target", "")}
            elif t in ("st", "st_block"):
                sub = 4
                rec = {"kind": "ELEM", "id": eid, "sub": 4, "sub_name": "ST_BLOCK", "flags": 0, "text": spec.get("code", "")}
            elif t in ("inst", "fb", "fc", "box"):
                sub = 2
                import ld_text_codec as _ltc
                fn_canon, has_en, is_fb, in_pins, out_pins = _ltc.expand_inst_pins(spec)
                rec = {
                    "kind": "INST",
                    "id": eid,
                    "sub": 2,
                    "func": fn_canon,
                    "flags": [0, has_en, is_fb],
                    "inst": spec.get("inst", ""),
                    "pos": [0, 0],
                    "in_pins": in_pins,
                    "out_pins": out_pins,
                }
            else:
                raise ValueError(f"不支持的 LD 元件类型: {t}")
            elems.append((eid, sub, rec))
        stage_elems.append(elems)

    # 按 CANopen Builder 序列化顺序生成 Joint -> Elements -> Joint -> ...
    # 关键宿主契约（实证自 CNetwork::Serialize @ 0x00655F00 与 Load @ 0x0065624B）：
    #   - Joint.outs 按从上到下正序序列化，加载时 push_back；
    #   - Joint.ins  必须按从下到上【逆序】序列化（加载时逐个 insert(begin(), elem) 头插还原为正序）！
    #     若并联多支路的 Joint.ins 未逆序，宿主内存 m_vIn 与 m_vOut 上下交叉，编译时会递归栈溢出 (0xC00000FD)。
    #   - 最后阶段若纯为线圈/跳转，宿主不再输出尾部 Joint；否则（如 FB/ST 块）追加尾部收口 Joint。
    records: List[Dict[str, Any]] = []
    n = len(stage_elems)
    for idx in range(n):
        jid = gen.next()
        ins = [(e[0], e[1]) for e in reversed(stage_elems[idx - 1])] if idx > 0 else []
        outs = [(e[0], e[1]) for e in stage_elems[idx]]
        records.append({"kind": "JOINT", "id": jid, "ins": ins, "outs": outs})
        for _, _, rec in stage_elems[idx]:
            records.append(rec)

    last_subs = {e[1] for e in stage_elems[-1]}
    if not last_subs.issubset({1, 3}):  # 非纯线圈/跳转结尾时追加尾部收口 Joint
        records.append({
            "kind": "JOINT",
            "id": gen.next(),
            "ins": [(e[0], e[1]) for e in reversed(stage_elems[-1])],
            "outs": [],
        })

    return {
        "hdr": [rung_idx, rung_idx * 140, (rung_idx + 1) * 140, 0],
        "label": label,
        "comment": comment,
        "title": "",
        "is_commented": is_commented,
        "u4": 0,
        "records": records,
    }


# =============================================================================
# POU 树 (CPouItm -> CPou)
# =============================================================================

def read_pou(r: MfcReader) -> Dict[str, Any]:
    pou_type = r.u8()
    name = r.cstr()
    comment = r.cstr()      # CPou+0x0C: 注释
    lang = r.u8()           # CPou+0x14: 语言 (2=LD, 4=ST, 6=CFC)
    ret_type = r.cstr()     # CPou+0x18: 返回值类型 (FC 有效, 新建默认可为 BOOL 或空)
    flag_id = r.u32()       # CPou+0x1C: 标志/ID
    local_vdt = read_vdt(r)
    has_body = r.u8()
    body: Any = None
    if has_body:
        if lang == 4:  # ST
            body = r.cstr()
        elif lang == 2:  # LD
            body = read_cld(r)
        elif lang in (1, 3, 5):  # IL/FBD/SFC 空桩
            body = b""
        else:
            raise NotImplementedError(f"暂未实现 lang={lang} (POU={name!r}) 的解析 @ 0x{r.tell():X}")
    return {
        "pou_type": pou_type,
        "pou_type_name": POU_TYPE_NAMES.get(pou_type, str(pou_type)),
        "name": name,
        "comment": comment,
        "lang": lang,
        "lang_name": LANG_NAMES.get(lang, str(lang)),
        "ret_type": ret_type,
        "flag_id": flag_id,
        "local_vdt": local_vdt,
        "has_body": bool(has_body),
        "body": body,
    }


def write_pou(w: MfcWriter, pou: Dict[str, Any]) -> None:
    pt = pou.get("pou_type", 0)
    if isinstance(pt, str):
        pt = POU_TYPE_CODES.get(pt.upper(), 0)
    lang = pou.get("lang", 4)
    if isinstance(lang, str):
        lang = LANG_CODES.get(lang.upper(), 4)
    w.u8(pt)
    w.cstr(pou.get("name", "POU1"))
    w.cstr(pou.get("comment", ""))
    w.u8(lang)
    w.cstr(pou.get("ret_type", ""))
    w.u32(pou.get("flag_id", 0xFFFFFFFF))
    write_vdt(w, pou.get("local_vdt", {"auth": [], "s1": "", "name": pou.get("name", "POU1"), "flag": 0, "vars": []}))
    has_body = pou.get("has_body", True)
    w.u8(1 if has_body else 0)
    if has_body:
        if lang == 4:
            w.cstr(pou.get("body", "") or "")
        elif lang == 2:
            write_cld(w, pou.get("body", []))
        elif lang in (1, 3, 5):
            pass
        else:
            raise NotImplementedError(f"暂未实现 lang={lang} 的序列化")


def read_pou_item(r: MfcReader) -> Dict[str, Any]:
    auth = read_authority(r)
    name = r.cstr()
    has_pou = r.u8()
    pou = read_pou(r) if has_pou else None
    cnt = r.u32()
    children = [read_pou_item(r) for _ in range(cnt)]
    return {"auth": auth, "name": name, "pou": pou, "children": children}


def write_pou_item(w: MfcWriter, item: Dict[str, Any]) -> None:
    write_authority(w, item.get("auth", []))
    w.cstr(item.get("name", ""))
    has_pou = item.get("pou") is not None
    w.u8(1 if has_pou else 0)
    if has_pou:
        write_pou(w, item["pou"])
    children = item.get("children", [])
    w.u32(len(children))
    for ch in children:
        write_pou_item(w, ch)


# =============================================================================
# 零重载进程内探针专用片段编码器（原生 CArchive 内存流）
# =============================================================================

def encode_cld_payload(networks: List[Dict[str, Any]]) -> bytes:
    w = MfcWriter()
    write_cld(w, networks)
    return w.getvalue()


def encode_cvdt_payload(vdt: Dict[str, Any]) -> bytes:
    w = MfcWriter()
    write_vdt(w, vdt)
    return w.getvalue()


def encode_cdtt_payload(dtt: Dict[str, Any]) -> bytes:
    w = MfcWriter()
    write_dtt(w, dtt)
    return w.getvalue()


def encode_ctask_payload(task: Dict[str, Any]) -> bytes:
    w = MfcWriter()
    write_task(w, task)
    return w.getvalue()


def encode_cpou_item_payload(item: Dict[str, Any]) -> bytes:
    w = MfcWriter()
    write_pou_item(w, item)
    return w.getvalue()


def decode_cld_payload(data: bytes) -> List[Dict[str, Any]]:
    return read_cld(MfcReader(data))


def decode_cvdt_payload(data: bytes) -> Dict[str, Any]:
    return read_vdt(MfcReader(data))


def decode_ctask_payload(data: bytes) -> Dict[str, Any]:
    return read_task(MfcReader(data))


def decode_cdtt_payload(data: bytes) -> Dict[str, Any]:
    return read_dtt(MfcReader(data))


# =============================================================================
# 工程级对象 ElcxProject（全量 12 段比特无损解析 + 写回）
# =============================================================================

def _extract_hw_net_summary(raw: bytes) -> Dict[str, Any]:
    """从 CHwCfg + CNetGro 原始字节块中提取只读硬件/网络/伺服/轴摘要。"""
    strs = []
    pos = 0
    while pos < len(raw) - 4:
        i = raw.find(b"\xff\xfe\xff", pos)
        if i == -1:
            break
        ln = raw[i + 3]
        if ln < 0xFF and i + 4 + ln * 2 <= len(raw):
            try:
                s = raw[i + 4:i + 4 + ln * 2].decode("utf-16le")
                if s:
                    strs.append(s)
                pos = i + 4 + ln * 2
                continue
            except Exception:
                pass
        pos = i + 1
    slaves = []
    for s in strs:
        if any(k in s for k in ("ASDA", "EtherCAT", "Drive", "Servo", "Slave", "DVP", "AS0", "AS5", "AH", "Axis", "Virtual", "Encoder")):
            slaves.append(s)
    return {
        "raw_size": len(raw),
        "has_ethercat": any("EtherCAT" in s for s in strs),
        "has_canopen": any("CANopen" in s for s in strs),
        "has_motion": any("Motion" in s for s in strs),
        "detected_devices": slaves[:60],
    }


def _find_cam_section_offset(data: bytes, search_start: int, vdt_start_hint: int) -> int:
    """
    在 [search_start, vdt_start_hint] 内精确定位 CCamGro 起始位置（u8 has_cam）。
    利用 CCamGro -> CCncGro -> CVdtGro 的严格 MFC 结构前向验证，100% 确定性无歧义。
    """
    # 在 search_start..vdt_start_hint 内搜索所有可能的 has_cam(1) + CAuthority + CStringW + CStringW
    # 倒序扫描最快且能直接命中 CCamGro（紧贴在 CCncGro + CVdtGro 前面）
    candidates = []
    pos = search_start
    while pos < vdt_start_hint - 12:
        idx = data.find(b"\x01\x00\x00\x00\x00\xff\xfe\xff", pos, vdt_start_hint)
        if idx == -1:
            break
        candidates.append(idx)
        pos = idx + 1

    # 逐个验证：从 idx 起依次严格解析 has_cam + CCamGro + has_cnc + CCncGro，必须精确落到 vdt_start_hint!
    for idx in reversed(candidates):
        try:
            r = MfcReader(data, idx)
            has_cam = r.u8()
            if has_cam not in (0, 1):
                continue
            if has_cam:
                _ = read_camgro(r)
            has_cnc = r.u8()
            if has_cnc not in (0, 1):
                continue
            if has_cnc:
                _ = read_cncgro(r)
            if r.tell() == vdt_start_hint:
                return idx
        except Exception:
            continue

    # 兜底检查 has_cam=0 的情况
    for idx in range(max(search_start, vdt_start_hint - 64), vdt_start_hint):
        if data[idx] == 0:
            try:
                r = MfcReader(data, idx + 1)
                has_cnc = r.u8()
                if has_cnc in (0, 1):
                    if has_cnc:
                        _ = read_cncgro(r)
                    if r.tell() == vdt_start_hint:
                        return idx
            except Exception:
                continue

    raise ValueError(f"无法精确定位 CCamGro 起始偏移（search_start=0x{search_start:X}, vdt_start=0x{vdt_start_hint:X}）")


def _find_vdtgro_offset(data: bytes, search_start: int) -> int:
    """
    精确定位 CVdtGro 起始位置（u8 has_vdt=1 + CAuthority + u32 tableCount + CVdt[0]）。
    通过解析 CVdtGro -> CMonGro -> CTraceGro -> CTaskGro -> CPouItm -> CVisGro -> Watch1/2 直到精确到达 EOF 验证！
    """
    # CANopen Builder 全部语言模板（SC/TC/EN）首个系统全局变量表名均为 CANopen配置 / CANopen組態 / CANopen Config / Hardware 等
    # 更通用做法：找到 CPouItm 根节点位置，或搜索首个含 "CANopen" 的全局表位置，并验证能无损走通至精确 EOF！
    anchors = []
    for kw in ("CANopen配置", "CANopen組態", "CANopen Config", "CANopen"):
        b = kw.encode("utf-16le")
        p = search_start
        while True:
            i = data.find(b, p)
            if i == -1:
                break
            anchors.append(i)
            p = i + 2

    tried = set()
    for a in anchors:
        # CVdt[0] 之前最多 64 字节处是 has_vdt(1) + auth(>=4) + count(4)
        win_start = max(search_start, a - 48)
        for cand in range(win_start, a):
            if cand in tried:
                continue
            if data[cand] != 1:
                continue
            tried.add(cand)
            try:
                r = MfcReader(data, cand)
                assert r.u8() == 1
                _ = read_vdtgro(r)
                has_mon = r.u8()
                assert has_mon in (0, 1)
                has_trc = r.u8()
                assert has_trc in (0, 1)
                has_tsk = r.u8()
                assert has_tsk in (0, 1)
                if has_tsk:
                    _ = read_taskgro(r)
                has_pou = r.u8()
                assert has_pou in (0, 1)
                if has_pou:
                    _ = read_pou_item(r)
                has_vis = r.u8()
                assert has_vis in (0, 1)
                if has_vis:
                    _ = read_authority(r)
                    vc = r.u32()
                    assert vc == 0
                # Watch1 & Watch2（proj_ver >= 10 或 v5 模板略有差异，兼容处理）
                rem = r.left()
                if rem == 0:
                    return cand
                # 尝试读 Watch1 + Watch2
                w1c = r.u32()
                if w1c < 10000:
                    for _ in range(w1c):
                        r.cstr()
                    if r.left() == 0:
                        return cand
                    w2c = r.u32()
                    if w2c < 10000:
                        for _ in range(w2c):
                            r.cstr()
                        if r.left() == 0:
                            return cand
            except Exception:
                continue

    raise ValueError(f"无法定位 CVdtGro 起始偏移（search_start=0x{search_start:X}）")


class ElcxProject:
    """台达 CANopen Builder .elcx 工程内存模型（100% 比特无损往返）。"""

    def __init__(self):
        self.source_path: Optional[str] = None
        self.vt_ver: int = 2
        self.version_table: List[int] = []
        self.sw_ver: int = 0x060A0AC2
        self.fmt_date: int = 0x20160824
        self.auth_mgr_raw: bytes = b"\x00"
        self.is_protected: bool = False

        # 工程元数据
        self.proj_ver: int = 10
        self.name: str = ""
        self.author: str = ""
        self.version_str: str = ""
        self.comment: str = ""
        self.meta_w1: int = 256
        self.meta_b1: int = 0
        self.meta_b2: int = 0
        self.create_time: str = ""
        self.guid1: str = ""
        self.guid2: str = ""
        self.meta_extra_str: str = ""
        self.meta_tail_bytes: bytes = b""
        self.device_name: str = ""
        self.libraries: List[str] = []
        self.dev_ids: Tuple[int, int, int, int] = (0, 0, 0, 0)

        # 11 大模块 + Watch
        self.has_dtt: int = 1
        self.dttgro: Optional[Dict[str, Any]] = None
        self.hw_net_raw: bytes = b""  # CHwCfg + CNetGro 原样比特保留
        self.has_cam: int = 1
        self.camgro: Optional[Dict[str, Any]] = None
        self.has_cnc: int = 1
        self.cncgro: Optional[Dict[str, Any]] = None
        self.has_vdt: int = 1
        self.vdtgro: Optional[Dict[str, Any]] = None
        self.has_mon: int = 1
        self.has_trace: int = 1
        self.has_task: int = 1
        self.taskgro: Optional[Dict[str, Any]] = None
        self.has_pou: int = 1
        self.pou_root: Optional[Dict[str, Any]] = None
        self.has_vis: int = 1
        self.vis_auth: List[bytes] = []
        self.vis_cnt: int = 0
        self.watch_mode: int = 2  # 0=无, 1=仅Watch1, 2=Watch1+Watch2
        self.watch1: List[str] = []
        self.watch2: List[str] = []

    @classmethod
    def load(cls, path: str) -> "ElcxProject":
        with open(path, "rb") as f:
            data = f.read()
        prj = cls.from_bytes(data)
        prj.source_path = os.path.abspath(path)
        return prj

    @classmethod
    def from_bytes(cls, data: bytes) -> "ElcxProject":
        r = MfcReader(data)
        magic = r.u32()
        if magic != ELCX_MAGIC:
            raise ValueError(f"非法的 .elcx 魔数: 0x{magic:08X}（期望 0x{ELCX_MAGIC:08X}）")

        prj = cls()
        prj.vt_ver = r.u32()
        n_vers = 36 if prj.vt_ver == 0 else (38 if prj.vt_ver == 1 else 39)
        prj.version_table = [r.u32() for _ in range(n_vers)]
        prj.proj_ver = prj.version_table[0]
        prj.sw_ver = r.u32()
        prj.fmt_date = r.u32()

        prj.auth_mgr_raw = read_authority_manager(r)
        prj.is_protected = (len(prj.auth_mgr_raw) > 1 and prj.auth_mgr_raw[0] != 0)

        # 工程元数据（按 proj_ver 区分 v5 模板 vs v10 工程）
        prj.name = r.cstr()
        prj.author = r.cstr()
        prj.version_str = r.cstr()
        prj.comment = r.cstr()
        prj.meta_w1 = r.u16()
        prj.meta_b1 = r.u8()
        prj.meta_b2 = r.u8()
        prj.create_time = r.cstr()
        prj.guid1 = r.cstr()
        if prj.proj_ver >= 8:
            prj.guid2 = r.cstr()
            prj.meta_extra_str = r.cstr()
            prj.meta_tail_bytes = r.read_bytes(7)  # 3x u8 + 2x u16
        else:
            # v5 模板 (000001DD...47_SC.elcx)：guid1 后直接跟 7 字节(3x u8 + 2x u16)
            prj.meta_tail_bytes = r.read_bytes(7)

        prj.device_name = r.cstr()
        lib_cnt = r.u32()
        prj.libraries = [r.cstr() for _ in range(lib_cnt)]
        prj.dev_ids = (r.u32(), r.u32(), r.u32(), r.u32())

        # 1. CDttGro
        prj.has_dtt = r.u8()
        if prj.has_dtt:
            prj.dttgro = read_dttgro(r)

        hw_net_start = r.tell()

        # 精确定位 CVdtGro -> 向前精准切出 CCamGro + CCncGro -> 中间即为 CHwCfg + CNetGro
        vdt_start = _find_vdtgro_offset(data, hw_net_start)
        cam_start = _find_cam_section_offset(data, hw_net_start, vdt_start)

        prj.hw_net_raw = data[hw_net_start:cam_start]

        # 从 cam_start 严格顺序读取至精确 EOF
        r2 = MfcReader(data, cam_start)
        prj.has_cam = r2.u8()
        if prj.has_cam:
            prj.camgro = read_camgro(r2)
        prj.has_cnc = r2.u8()
        if prj.has_cnc:
            prj.cncgro = read_cncgro(r2)

        assert r2.tell() == vdt_start, f"CAM/CNC 结束偏移不匹配: 0x{r2.tell():X} != 0x{vdt_start:X}"
        prj.has_vdt = r2.u8()
        if prj.has_vdt:
            prj.vdtgro = read_vdtgro(r2)
        prj.has_mon = r2.u8()
        prj.has_trace = r2.u8()
        prj.has_task = r2.u8()
        if prj.has_task:
            prj.taskgro = read_taskgro(r2)
        prj.has_pou = r2.u8()
        if prj.has_pou:
            prj.pou_root = read_pou_item(r2)
        prj.has_vis = r2.u8()
        if prj.has_vis:
            prj.vis_auth = read_authority(r2)
            prj.vis_cnt = r2.u32()

        if r2.left() == 0:
            prj.watch_mode = 0
        else:
            w1c = r2.u32()
            prj.watch1 = [r2.cstr() for _ in range(w1c)]
            if r2.left() == 0:
                prj.watch_mode = 1
            else:
                w2c = r2.u32()
                prj.watch2 = [r2.cstr() for _ in range(w2c)]
                prj.watch_mode = 2

        if r2.tell() != len(data):
            raise ValueError(f"解析未到达文件末尾: pos=0x{r2.tell():X}, total=0x{len(data):X}")

        return prj

    def to_bytes(self) -> bytes:
        w = MfcWriter()
        w.u32(ELCX_MAGIC)
        w.u32(self.vt_ver)
        for v in self.version_table:
            w.u32(v)
        w.u32(self.sw_ver)
        w.u32(self.fmt_date)
        w.write_bytes(self.auth_mgr_raw)

        w.cstr(self.name)
        w.cstr(self.author)
        w.cstr(self.version_str)
        w.cstr(self.comment)
        w.u16(self.meta_w1)
        w.u8(self.meta_b1)
        w.u8(self.meta_b2)
        w.cstr(self.create_time)
        w.cstr(self.guid1)
        if self.proj_ver >= 8:
            w.cstr(self.guid2)
            w.cstr(self.meta_extra_str)
        w.write_bytes(self.meta_tail_bytes)

        w.cstr(self.device_name)
        w.u32(len(self.libraries))
        for lib in self.libraries:
            w.cstr(lib)
        for did in self.dev_ids:
            w.u32(did)

        w.u8(self.has_dtt)
        if self.has_dtt and self.dttgro is not None:
            write_dttgro(w, self.dttgro)

        w.write_bytes(self.hw_net_raw)

        w.u8(self.has_cam)
        if self.has_cam and self.camgro is not None:
            write_camgro(w, self.camgro)

        w.u8(self.has_cnc)
        if self.has_cnc and self.cncgro is not None:
            write_cncgro(w, self.cncgro)

        w.u8(self.has_vdt)
        if self.has_vdt and self.vdtgro is not None:
            write_vdtgro(w, self.vdtgro)

        w.u8(self.has_mon)
        w.u8(self.has_trace)

        w.u8(self.has_task)
        if self.has_task and self.taskgro is not None:
            write_taskgro(w, self.taskgro)

        w.u8(self.has_pou)
        if self.has_pou and self.pou_root is not None:
            write_pou_item(w, self.pou_root)

        w.u8(self.has_vis)
        if self.has_vis:
            write_authority(w, self.vis_auth)
            w.u32(self.vis_cnt)

        if self.watch_mode >= 1:
            w.u32(len(self.watch1))
            for s in self.watch1:
                w.cstr(s)
        if self.watch_mode >= 2:
            w.u32(len(self.watch2))
            for s in self.watch2:
                w.cstr(s)

        return w.getvalue()

    def save(self, path: Optional[str] = None, backup: bool = True) -> str:
        """原子写回 .elcx 并在同级 .canopen_mcp_backups/ 自动生成时间戳备份。"""
        out_path = os.path.abspath(path or self.source_path or "")
        if not out_path:
            raise ValueError("未指定保存路径")
        if backup and os.path.exists(out_path):
            bak_dir = os.path.join(os.path.dirname(out_path), ".canopen_mcp_backups")
            os.makedirs(bak_dir, exist_ok=True)
            ts = time.strftime("%Y%m%d_%H%M%S")
            bak_path = os.path.join(bak_dir, f"{os.path.basename(out_path)}.{ts}.bak")
            shutil.copy2(out_path, bak_path)

        raw = self.to_bytes()
        tmp_path = out_path + ".tmp_mcp"
        with open(tmp_path, "wb") as f:
            f.write(raw)
        os.replace(tmp_path, out_path)
        self.source_path = out_path
        return out_path

    # -------------------------------------------------------------------------
    # 高层查询与编辑辅助方法
    # -------------------------------------------------------------------------

    def summary(self) -> Dict[str, Any]:
        pous = self.list_pous()
        duts = self.list_duts()
        gvars = self.list_global_var_tables()
        tasks = self.list_tasks()
        cams = self.list_cams()
        cncs = self.list_cncs()
        return {
            "path": self.source_path,
            "project_name": self.name,
            "device_name": self.device_name,
            "sw_version": f"{self.sw_ver>>24}.{(self.sw_ver>>16)&0xFF}.{(self.sw_ver>>8)&0xFF}.{self.sw_ver&0xFF}",
            "proj_ver": self.proj_ver,
            "is_protected": self.is_protected,
            "libraries": list(self.libraries),
            "hw_network": _extract_hw_net_summary(self.hw_net_raw),
            "counts": {
                "duts": len(duts),
                "global_var_tables": len(gvars),
                "global_vars_total": sum(t["var_count"] for t in gvars),
                "tasks": len(tasks),
                "pous": len(pous),
                "cams": len(cams),
                "cncs": len(cncs),
                "watch1": len(self.watch1),
                "watch2": len(self.watch2),
            },
            "pous": pous,
            "tasks": tasks,
            "global_var_tables": gvars,
            "duts": duts,
            "cams": cams,
            "cncs": cncs,
        }

    def list_pous(self) -> List[Dict[str, Any]]:
        out = []
        if not self.pou_root:
            return out
        def walk(node: Dict[str, Any], folder: str):
            pou = node.get("pou")
            if pou is not None:
                body = pou.get("body")
                size_info = len(body) if isinstance(body, str) else (len(body) if isinstance(body, list) else 0)
                full_path = f"{folder}/{pou['name']}" if folder else pou["name"]
                out.append({
                    "path": full_path,
                    "name": pou["name"],
                    "folder": folder,
                    "pou_type": POU_TYPE_NAMES.get(pou["pou_type"], str(pou["pou_type"])),
                    "lang": LANG_NAMES.get(pou["lang"], str(pou["lang"])),
                    "ret_type": pou.get("ret_type", ""),
                    "local_var_count": len(pou.get("local_vdt", {}).get("vars", [])),
                    "body_size": size_info,
                    "comment": pou.get("comment", ""),
                })
            next_folder = folder
            if pou is None and node.get("name") and node is not self.pou_root:
                next_folder = f"{folder}/{node['name']}" if folder else node["name"]
            for ch in node.get("children", []):
                walk(ch, next_folder)
        walk(self.pou_root, "")
        return out

    def find_pou_node(self, name_or_path: str) -> Optional[Dict[str, Any]]:
        """按 POU 名称或 '文件夹/名称' 查找 CPouItm 节点。"""
        if not self.pou_root:
            return None
        target = name_or_path.strip().replace("\\", "/")
        found = []
        def walk(node: Dict[str, Any], folder: str):
            pou = node.get("pou")
            if pou is not None:
                full = f"{folder}/{pou['name']}" if folder else pou["name"]
                if full == target or pou["name"] == target:
                    found.append((full == target, node))
            nf = folder
            if pou is None and node.get("name") and node is not self.pou_root:
                nf = f"{folder}/{node['name']}" if folder else node["name"]
            for ch in node.get("children", []):
                walk(ch, nf)
        walk(self.pou_root, "")
        if not found:
            return None
        # 优先精确路径命中
        found.sort(key=lambda x: not x[0])
        return found[0][1]

    def ensure_folder_node(self, folder_path: str) -> Dict[str, Any]:
        """在 POU 树中查找或递归创建文件夹节点。"""
        if not self.pou_root:
            self.has_pou = 1
            self.pou_root = {"auth": [], "name": "程序", "pou": None, "children": []}
        cur = self.pou_root
        parts = [p for p in folder_path.strip().replace("\\", "/").split("/") if p]
        for part in parts:
            nxt = None
            for ch in cur["children"]:
                if ch.get("pou") is None and ch.get("name") == part:
                    nxt = ch
                    break
            if nxt is None:
                nxt = {"auth": [], "name": part, "pou": None, "children": []}
                cur["children"].append(nxt)
            cur = nxt
        return cur

    def upsert_pou(
        self,
        name: str,
        lang: str = "ST",
        pou_type: str = "PRG",
        body: Any = "",
        folder: str = "",
        ret_type: str = "",
        comment: str = "",
        local_vars: Optional[List[Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        """新建或覆盖指定 POU（支持 ST / LD）。"""
        lang_code = LANG_CODES.get(lang.upper(), 4)
        ptype_code = POU_TYPE_CODES.get(pou_type.upper(), 0)
        full = f"{folder}/{name}" if folder else name
        existing = self.find_pou_node(full)
        if existing is None:
            existing = self.find_pou_node(name)

        if existing is not None and existing.get("pou") is not None:
            p = existing["pou"]
            p["lang"] = lang_code
            p["lang_name"] = LANG_NAMES[lang_code]
            p["pou_type"] = ptype_code
            p["pou_type_name"] = POU_TYPE_NAMES[ptype_code]
            if ret_type:
                p["ret_type"] = ret_type
            if comment:
                p["comment"] = comment
            p["has_body"] = True
            p["body"] = body
            if local_vars is not None:
                p["local_vdt"]["vars"] = local_vars
            return existing

        parent = self.ensure_folder_node(folder)
        v_list = local_vars if local_vars is not None else []
        new_pou = {
            "pou_type": ptype_code,
            "pou_type_name": POU_TYPE_NAMES[ptype_code],
            "name": name,
            "ret_type": ret_type,
            "lang": lang_code,
            "lang_name": LANG_NAMES[lang_code],
            "comment": comment,
            "flag_id": 0xFFFFFFFF,
            "local_vdt": {"auth": [], "s1": "", "name": name, "flag": 0, "vars": v_list},
            "has_body": True,
            "body": body if body is not None else ("" if lang_code == 4 else []),
        }
        node = {"auth": [], "name": name, "pou": new_pou, "children": []}
        parent["children"].append(node)
        return node

    def delete_pou(self, name_or_path: str) -> bool:
        if not self.pou_root:
            return False
        target_node = self.find_pou_node(name_or_path)
        if not target_node:
            return False
        def remove_rec(parent: Dict[str, Any]) -> bool:
            for i, ch in enumerate(parent.get("children", [])):
                if ch is target_node:
                    parent["children"].pop(i)
                    return True
                if remove_rec(ch):
                    return True
            return False
        return remove_rec(self.pou_root)

    def list_duts(self) -> List[Dict[str, Any]]:
        out = []
        if not self.dttgro:
            return out
        for tbl in self.dttgro.get("tables", []):
            for it in tbl.get("items", []):
                out.append({
                    "table": tbl["name"],
                    "name": it["name"],
                    "kind": it["type"],
                    "member_count": len(it.get("children", [])),
                    "comment": it.get("comment", ""),
                })
        return out

    def list_global_var_tables(self) -> List[Dict[str, Any]]:
        out = []
        if not self.vdtgro:
            return out
        for tbl in self.vdtgro.get("tables", []):
            out.append({
                "name": tbl["name"],
                "flag": tbl.get("flag", 0),
                "var_count": len(tbl.get("vars", [])),
            })
        return out

    def get_global_var_table(self, table_name: str, create_if_missing: bool = False) -> Optional[Dict[str, Any]]:
        if not self.vdtgro:
            if not create_if_missing:
                return None
            self.has_vdt = 1
            self.vdtgro = {"auth": [], "tables": []}
        for tbl in self.vdtgro["tables"]:
            if tbl["name"] == table_name:
                return tbl
        if create_if_missing:
            tbl = {"auth": [], "s1": "", "name": table_name, "flag": 0, "vars": []}
            self.vdtgro["tables"].append(tbl)
            return tbl
        return None

    def list_tasks(self) -> List[Dict[str, Any]]:
        if not self.taskgro:
            return []
        return [
            {
                "name": t["name"],
                "interval_ms": t["interval_ms"],
                "task_type": t["task_type"],
                "priority": t["priority"],
                "watchdog_enable": t["watchdog_enable"],
                "watchdog_ms": t["watchdog_ms"],
                "pous": list(t["pous"]),
            }
            for t in self.taskgro.get("tasks", [])
        ]

    def list_cams(self) -> List[Dict[str, Any]]:
        if not self.camgro:
            return []
        return [
            {
                "name": c["name"],
                "cam_no": c["cam_no"],
                "master_range": [c["master_start"], c["master_end"]],
                "slave_range": [c["slave_start"], c["slave_end"]],
                "point_count": len(c["points"]),
                "tappet_count": len(c["tappets"]),
            }
            for c in self.camgro.get("cams", [])
        ]

    def list_cncs(self) -> List[Dict[str, Any]]:
        if not self.cncgro:
            return []
        return [
            {
                "name": c["name"],
                "comment": c["comment"],
                "lines": len(c["gcode"].splitlines()) if c["gcode"] else 0,
            }
            for c in self.cncgro.get("cncs", [])
        ]


# =============================================================================
# 从官方 Template\*.elcx 创建新工程
# =============================================================================

def list_available_templates(install_root: str = INSTALL_ROOT_DEFAULT) -> List[Dict[str, str]]:
    """枚举官方安装目录下全部简体中文 .elcx 模板及其控制器型号。"""
    tpl_dir = os.path.join(install_root, "Template")
    results = []
    if not os.path.isdir(tpl_dir):
        return results
    for p in sorted(glob.glob(os.path.join(tpl_dir, "*_SC.elcx"))):
        try:
            prj = ElcxProject.load(p)
            results.append({
                "device_name": prj.device_name,
                "template_file": os.path.basename(p),
                "path": p,
                "proj_ver": str(prj.proj_ver),
            })
        except Exception:
            pass
    return results


def create_project_from_template(
    device_name: str,
    out_path: str,
    project_name: Optional[str] = None,
    install_root: str = INSTALL_ROOT_DEFAULT,
) -> ElcxProject:
    """基于官方模板创建指定机型的新 .elcx 工程。"""
    templates = list_available_templates(install_root)
    match = None
    dn = device_name.strip().upper()
    for t in templates:
        if t["device_name"].upper() == dn or dn in t["device_name"].upper():
            match = t
            break
    if not match:
        avail = [t["device_name"] for t in templates]
        raise ValueError(f"未找到机型 {device_name!r} 的模板，可用机型: {avail}")

    prj = ElcxProject.load(match["path"])
    prj.name = project_name or os.path.splitext(os.path.basename(out_path))[0]
    prj.create_time = time.strftime("%Y/%m/%d    %H:%M:%S.000")
    prj.save(out_path, backup=False)
    return prj
