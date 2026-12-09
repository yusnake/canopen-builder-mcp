# -*- coding: utf-8 -*-
"""
台达 CANopen Builder 6.10 实机零重载通信客户端（支持多实例防串台、降权启动、
x86 零重载探针热挂载/热卸载、原生 F7 编译报错解析与 PrintWindow 截图）。

严格安全红线：
- 严禁触发下载、上传、联机、运行、停止、强置、清除或固件更新命令；
- 探针内置 PE 版本指纹校验 + 在线状态写保护（Com::IsTask(ONLINE) 时拒绝任何内存写入）；
- 当目标进程以管理员权限运行而当前 MCP 为普通权限时，明确提示使用降权脚本启动，绝不尝试提权绕过。
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import json
import os
import re
import struct
import subprocess
import tempfile
import time
from typing import Any, Dict, List, Optional

from elcx_codec import (
    INSTALL_ROOT_DEFAULT,
    decode_cdtt_payload,
    decode_cld_payload,
    decode_ctask_payload,
    decode_cvdt_payload,
    encode_cdtt_payload,
    encode_cld_payload,
    encode_cpou_item_payload,
    encode_ctask_payload,
    encode_cvdt_payload,
)

_HERE = os.path.dirname(os.path.abspath(__file__))
PROBE_DLL_PATH = os.path.join(_HERE, "probe", "cb_probe_x86.dll")
INJECT_EXE_PATH = os.path.join(_HERE, "probe", "cb_inject_x86.exe")

IPC_WND_TITLE = "5CB2752E-3BA1-4272-9808-60377D21F6EA"

# Win32 API 声明（64位严格声明 argtypes/restype 防指针截断）
user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32
gdi32 = ctypes.windll.gdi32

WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

user32.EnumWindows.argtypes = [WNDENUMPROC, wintypes.LPARAM]
user32.EnumWindows.restype = wintypes.BOOL
user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
user32.GetWindowThreadProcessId.restype = wintypes.DWORD
user32.IsWindowVisible.argtypes = [wintypes.HWND]
user32.IsWindowVisible.restype = wintypes.BOOL
user32.GetWindow.argtypes = [wintypes.HWND, wintypes.UINT]
user32.GetWindow.restype = wintypes.HWND
user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
user32.GetClassNameW.restype = ctypes.c_int
user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
user32.GetWindowTextW.restype = ctypes.c_int
user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
user32.GetWindowRect.restype = wintypes.BOOL
user32.PrintWindow.argtypes = [wintypes.HWND, wintypes.HDC, wintypes.UINT]
user32.PrintWindow.restype = wintypes.BOOL
user32.SendMessageTimeoutW.argtypes = [
    wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM,
    wintypes.UINT, wintypes.UINT, ctypes.POINTER(ctypes.c_size_t),
]
user32.SendMessageTimeoutW.restype = wintypes.LPARAM

kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
kernel32.OpenProcess.restype = wintypes.HANDLE
kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
kernel32.CloseHandle.restype = wintypes.BOOL
kernel32.QueryFullProcessImageNameW.argtypes = [
    wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)
]
kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL

kernel32.CreateFileW.argtypes = [
    wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
    wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
]
kernel32.CreateFileW.restype = wintypes.HANDLE
kernel32.ReadFile.argtypes = [wintypes.HANDLE, wintypes.LPVOID, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), wintypes.LPVOID]
kernel32.ReadFile.restype = wintypes.BOOL
kernel32.WriteFile.argtypes = [wintypes.HANDLE, wintypes.LPCVOID, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), wintypes.LPVOID]
kernel32.WriteFile.restype = wintypes.BOOL
kernel32.WaitNamedPipeW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD]
kernel32.WaitNamedPipeW.restype = wintypes.BOOL

INVALID_HANDLE_VALUE = wintypes.HANDLE(-1).value
GENERIC_READ = 0x80000000
GENERIC_WRITE = 0x40000000
OPEN_EXISTING = 3
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
PROCESS_VM_OPERATION = 0x0008
PROCESS_VM_WRITE = 0x0020
PROCESS_CREATE_THREAD = 0x0002


class COPYDATASTRUCT(ctypes.Structure):
    _fields_ = [
        ("dwData", ctypes.c_size_t),
        ("cbData", wintypes.DWORD),
        ("lpData", wintypes.LPVOID),
    ]


def _get_process_exe(pid: int) -> str:
    h = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not h:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(512)
        sz = wintypes.DWORD(512)
        if kernel32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(sz)):
            return buf.value
        return ""
    finally:
        kernel32.CloseHandle(h)


def _check_inject_access(pid: int) -> tuple[bool, int]:
    h = kernel32.OpenProcess(PROCESS_CREATE_THREAD | PROCESS_VM_OPERATION | PROCESS_VM_WRITE, False, pid)
    if h:
        kernel32.CloseHandle(h)
        return True, 0
    return False, ctypes.GetLastError()


def _pipe_name(pid: int) -> str:
    return rf"\\.\pipe\CB_MCP_PROBE_{pid}"


def send_probe_cmd(pid: int, payload: Dict[str, Any], timeout_ms: int = 10000) -> Dict[str, Any]:
    """通过 Named Pipe 向指定 PID 内的 cb_probe_x86.dll 发送 JSON 指令并接收回复。"""
    pname = _pipe_name(pid)
    deadline = time.time() + max(0.5, timeout_ms / 1000.0)
    h = INVALID_HANDLE_VALUE
    last_err = 0
    while time.time() < deadline:
        h = kernel32.CreateFileW(pname, GENERIC_READ | GENERIC_WRITE, 0, None, OPEN_EXISTING, 0, None)
        if h != INVALID_HANDLE_VALUE and h:
            break
        last_err = ctypes.GetLastError()
        if last_err == 231:  # ERROR_PIPE_BUSY
            kernel32.WaitNamedPipeW(pname, 300)
        else:
            time.sleep(0.05)
    if h == INVALID_HANDLE_VALUE or not h:
        raise RuntimeError(f"连接探针管道失败 (pid={pid}, err={last_err})")

    try:
        raw_req = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        frame = struct.pack("<I", len(raw_req)) + raw_req
        written = wintypes.DWORD(0)
        if not kernel32.WriteFile(h, frame, len(frame), ctypes.byref(written), None):
            raise RuntimeError(f"写入探针管道失败: err={ctypes.GetLastError()}")

        # 读 4 字节长度头
        hdr = ctypes.create_string_buffer(4)
        got = wintypes.DWORD(0)
        if not kernel32.ReadFile(h, hdr, 4, ctypes.byref(got), None) or got.value != 4:
            raise RuntimeError(f"读取探针响应头失败: err={ctypes.GetLastError()}")
        rlen = struct.unpack("<I", hdr.raw)[0]
        if rlen == 0:
            return {"ok": False, "error": "empty probe response"}

        chunks: List[bytes] = []
        rem = rlen
        while rem > 0:
            buf = ctypes.create_string_buffer(min(rem, 65536))
            rd = wintypes.DWORD(0)
            if not kernel32.ReadFile(h, buf, min(rem, 65536), ctypes.byref(rd), None) or rd.value == 0:
                break
            chunks.append(buf.raw[:rd.value])
            rem -= rd.value
        text = b"".join(chunks).decode("utf-8", errors="replace")
        return json.loads(text)
    finally:
        kernel32.CloseHandle(h)


def is_probe_alive(pid: int) -> bool:
    try:
        resp = send_probe_cmd(pid, {"cmd": "PING"}, timeout_ms=400)
        return bool(resp.get("ok"))
    except Exception:
        return False


def query_ipc_match(ipc_hwnd: int, project_path: str) -> bool:
    """使用官方隐藏 IpcWnd WM_COPYDATA 查询某实例是否正打开目标 .elcx。"""
    if not ipc_hwnd or not project_path:
        return False
    wbytes = (os.path.abspath(project_path) + "\x00").encode("utf-16le")
    buf = ctypes.create_string_buffer(wbytes)
    cds = COPYDATASTRUCT()
    cds.dwData = 0
    cds.cbData = len(wbytes)
    cds.lpData = ctypes.addressof(buf)
    res = ctypes.c_size_t(0)
    ok = user32.SendMessageTimeoutW(ipc_hwnd, 0x004A, 0, ctypes.addressof(cds), 0x0002, 1000, ctypes.byref(res))
    return bool(ok and res.value == 1)


def list_instances() -> List[Dict[str, Any]]:
    """列出当前桌面会话中全部运行中的 CANopen Builder 6.10 实例（防多开串台）。"""
    by_pid: Dict[int, Dict[str, Any]] = {}

    def cb(hwnd, _lp):
        pid_dw = wintypes.DWORD(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid_dw))
        pid = pid_dw.value
        if not pid:
            return True
        cls = ctypes.create_unicode_buffer(128)
        user32.GetClassNameW(hwnd, cls, 128)
        title = ctypes.create_unicode_buffer(512)
        user32.GetWindowTextW(hwnd, title, 512)

        if title.value == IPC_WND_TITLE and cls.value == "#32770":
            info = by_pid.setdefault(pid, {"pid": pid, "main_hwnd": 0, "ipc_hwnd": 0, "title": "", "exe": ""})
            info["ipc_hwnd"] = int(hwnd)
        elif user32.IsWindowVisible(hwnd) and not user32.GetWindow(hwnd, 4):
            exe = _get_process_exe(pid)
            if exe.lower().endswith("canopen builder.exe") or "canopen builder" in title.value.lower():
                info = by_pid.setdefault(pid, {"pid": pid, "main_hwnd": 0, "ipc_hwnd": 0, "title": "", "exe": exe})
                has_cb_title = "canopen builder" in title.value.lower()
                old_has_cb = "canopen builder" in info.get("title", "").lower()
                if has_cb_title or (not old_has_cb and (not info["main_hwnd"] or cls.value.startswith("Afx:"))):
                    info["main_hwnd"] = int(hwnd)
                    info["title"] = title.value
                if exe:
                    info["exe"] = exe
        return True

    user32.EnumWindows(WNDENUMPROC(cb), 0)

    out: List[Dict[str, Any]] = []
    for pid, info in sorted(by_pid.items()):
        if not info["exe"]:
            info["exe"] = _get_process_exe(pid)
        if not info["exe"].lower().endswith("canopen builder.exe") and "canopen builder" not in info["title"].lower():
            continue
        accessible, err = _check_inject_access(pid)
        probe_on = is_probe_alive(pid) if accessible else False
        info["accessible"] = accessible
        info["access_error"] = err
        info["probe_attached"] = probe_on
        # 即使未挂探针或目标为管理员高权限进程，也直接从主窗口标题解析出当前打开的 .elcx 路径（用于双写硬拦截）
        sep = " - CANopen Builder - "
        if sep in info.get("title", ""):
            info["project_path"] = info["title"].split(sep, 1)[1].strip()
            info["project_open"] = True
        if not accessible and err == 5:
            info["hint"] = "目标进程以管理员权限运行，请使用 启动_CANopenBuilder_普通权限.bat（__COMPAT_LAYER=RunAsInvoker）降权启动以实现免重载实时更新。"
        if probe_on:
            try:
                st = send_probe_cmd(pid, {"cmd": "STATUS"}, timeout_ms=1000)
                if st.get("ok"):
                    info["project_path"] = st.get("project_path", "") or info.get("project_path", "")
                    info["project_open"] = st.get("project_open", False)
                    info["modified"] = st.get("modified", False)
                    info["online"] = st.get("online", False)
                    info["com_task"] = st.get("com_task", 0)
                    info["com_coming"] = st.get("com_coming", False)
            except Exception:
                pass
        out.append(info)
    return out


def find_open_instance_for_path(project_path: str) -> Optional[Dict[str, Any]]:
    """检查当前是否有任何 CANopen Builder 实例（含未挂探针或管理员实例）正打开指定 .elcx 工程。"""
    if not project_path:
        return None
    target = os.path.normcase(os.path.abspath(project_path))
    for it in list_instances():
        p = it.get("project_path") or ""
        if p and os.path.normcase(os.path.abspath(p)) == target:
            return it
        if it.get("ipc_hwnd") and query_ipc_match(it["ipc_hwnd"], project_path):
            return it
    return None


def guard_disk_write(project_path: str, force_disk: bool = False) -> None:
    """
    离线写盘双保护闸门：
    1. 若目标 .elcx 正被 CANopen Builder 打开且处于联机/监控态：绝对硬拦截（即使 force_disk=True 也不放行）！
    2. 若目标 .elcx 正被 CANopen Builder 打开（离线态）：默认硬拦截防双写冲突，提示改用 live_sync 或先关闭 IDE 中工程。
    """
    inst = find_open_instance_for_path(project_path)
    if not inst:
        return
    pid = inst["pid"]
    is_mon = bool(inst.get("online") or inst.get("com_coming") or inst.get("com_task"))
    # 若该实例可达且尚未挂探针、调用方试图 force_disk，也必须先查探针实时监控态防止监控中落盘
    if not is_mon and inst.get("accessible") and (inst.get("probe_attached") or force_disk):
        try:
            p = ensure_probe(pid)
            if p.get("online") or p.get("com_coming") or p.get("com_task"):
                is_mon = True
        except Exception:
            pass
    if is_mon:
        raise RuntimeError(
            f"安全红线拦截：CANopen Builder (PID={pid}) 当前正处于联机/监控态，严禁写入工程文件（内存与磁盘均已硬拦截）！"
            "请先在 CANopen Builder 中断开监控后再操作。"
        )
    if not force_disk:
        raise RuntimeError(
            f"双写保护拦截：CANopen Builder (PID={pid}) 当前正打开着 {os.path.basename(project_path)}！"
            "直接离线改写磁盘会与 IDE 内存冲突（后续 Ctrl+S 会冲掉改动）。"
            "请改用实机零重载模式（live_sync=true, save_disk=false，改完后在 IDE 按 Ctrl+S），或先关闭 IDE 中的工程再离线写入。"
        )


def resolve_pid(pid: Optional[int] = None, project_path: Optional[str] = None) -> int:
    """安全解析目标 PID：显式传 pid 时走极速直连免全桌面 EnumWindows；多开时防串台。"""
    if pid is not None:
        # 极速快路径：直接验证该 PID 访问权限，省去 EnumWindows 扫描全桌面开销
        accessible, err = _check_inject_access(pid)
        if accessible:
            return pid
        if err == 5:
            raise PermissionError(
                f"PID {pid} 无访问权限 (err={err})。"
                "请使用普通权限（~ RUNASINVOKER）启动 CANopen Builder。"
            )
        raise RuntimeError(f"未找到 PID={pid} 的 CANopen Builder 实例 (err={err})")

    insts = list_instances()
    if project_path:
        abs_p = os.path.abspath(project_path).lower()
        matches = []
        for it in insts:
            if it.get("project_path", "").lower() == abs_p:
                matches.append(it)
            elif it.get("ipc_hwnd") and query_ipc_match(it["ipc_hwnd"], project_path):
                matches.append(it)
        if len(matches) == 1:
            if not matches[0]["accessible"]:
                raise PermissionError(f"匹配的实例 PID={matches[0]['pid']} 为高权限，无法实时挂载探针。")
            return matches[0]["pid"]
        if len(matches) > 1:
            raise RuntimeError(f"检测到多个打开该工程的实例 {[m['pid'] for m in matches]}，请显式指定 pid")

    if len(insts) == 0:
        raise RuntimeError("当前未检测到运行中的 CANopen Builder 实例")
    if len(insts) > 1:
        raise RuntimeError(f"检测到多个运行中的 CANopen Builder 实例 ({[i['pid'] for i in insts]})，请显式传入 pid 或 project_path 防串台")
    if not insts[0]["accessible"]:
        raise PermissionError(
            f"实例 PID={insts[0]['pid']} 以管理员权限运行 (err={insts[0]['access_error']})，"
            "请使用 启动_CANopenBuilder_普通权限.bat 降权启动。"
        )
    return insts[0]["pid"]


def launch_ide(
    project_path: Optional[str] = None,
    install_root: str = INSTALL_ROOT_DEFAULT,
    wait_seconds: float = 10.0,
) -> Dict[str, Any]:
    """以标准普通用户权限（__COMPAT_LAYER=RunAsInvoker）启动 CANopen Builder 6.10。"""
    exe = os.path.join(install_root, "CANopen Builder.exe")
    if not os.path.isfile(exe):
        raise FileNotFoundError(f"未找到 CANopen Builder.exe: {exe}")

    env = os.environ.copy()
    env["__COMPAT_LAYER"] = "RunAsInvoker"
    cmd = [exe]
    if project_path:
        cmd.append(os.path.abspath(project_path))

    proc = subprocess.Popen(cmd, cwd=install_root, env=env)
    pid = proc.pid

    # 等待主窗口就绪（如果指定了工程，还等待标题或探针就绪）
    deadline = time.time() + wait_seconds
    main_hwnd = 0
    while time.time() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"CANopen Builder 启动后提前退出, exitcode={proc.returncode}")
        for it in list_instances():
            if it["pid"] == pid and it["main_hwnd"]:
                main_hwnd = it["main_hwnd"]
                if not project_path:
                    return {"ok": True, "pid": pid, "main_hwnd": main_hwnd, "title": it["title"]}
                # 有工程时多等一下加载完成（通过标题路径或 IpcWnd 匹配判断）
                loaded_by_title = bool(it.get("project_path")) and (
                    os.path.normcase(os.path.abspath(it["project_path"])) == os.path.normcase(os.path.abspath(project_path))
                )
                if loaded_by_title or (it.get("ipc_hwnd") and query_ipc_match(it["ipc_hwnd"], project_path)):
                    time.sleep(0.5)
                    return {"ok": True, "pid": pid, "main_hwnd": main_hwnd, "title": it["title"], "project_loaded": True}
        time.sleep(0.25)

    return {"ok": True, "pid": pid, "main_hwnd": main_hwnd, "note": "窗口已创建，若工程较大可能仍在后台加载"}


def ensure_probe(pid: int) -> Dict[str, Any]:
    """确保目标 CANopen Builder 进程已挂载零重载 x86 探针；若尚未挂载则通过 32 位辅助器自动挂载。"""
    if is_probe_alive(pid):
        return send_probe_cmd(pid, {"cmd": "PING"})

    if not os.path.isfile(PROBE_DLL_PATH) or not os.path.isfile(INJECT_EXE_PATH):
        raise FileNotFoundError(f"探针文件缺失: {PROBE_DLL_PATH} / {INJECT_EXE_PATH}")

    proc = subprocess.run(
        [INJECT_EXE_PATH, str(pid), PROBE_DLL_PATH],
        capture_output=True,
        text=True,
        timeout=10,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if proc.returncode != 0:
        raise RuntimeError(f"探针挂载失败 (rc={proc.returncode}): {proc.stderr.strip() or proc.stdout.strip()}")

    deadline = time.time() + 4.0
    while time.time() < deadline:
        try:
            resp = send_probe_cmd(pid, {"cmd": "PING"}, timeout_ms=500)
            if resp.get("ok"):
                return resp
        except Exception:
            time.sleep(0.1)
    raise RuntimeError(f"探针 DLL 已加载但 Named Pipe 未在 4 秒内响应 (pid={pid})")


def eject_probe(pid: int) -> Dict[str, Any]:
    """安全卸载目标进程中的零重载探针（自动恢复原始 WNDPROC 并 FreeLibrary）。"""
    if not is_probe_alive(pid):
        return {"ok": True, "already_ejected": True}
    return send_probe_cmd(pid, {"cmd": "EJECT"}, timeout_ms=3000)


# ============================================================================
# 高层零重载实机读写 API（省去冗余预 PING，仅管道缺失时按需自动挂载）
# ============================================================================

def _probe_rpc(pid: int, payload: Dict[str, Any], timeout_ms: int = 10000) -> Dict[str, Any]:
    """直发探针管道指令；仅当探针尚未挂载（err=2）时自动注入并重试一次，省去每次冗余 PING。"""
    pname = _pipe_name(pid)
    h = kernel32.CreateFileW(pname, GENERIC_READ | GENERIC_WRITE, 0, None, OPEN_EXISTING, 0, None)
    if h != INVALID_HANDLE_VALUE and h:
        kernel32.CloseHandle(h)
        return send_probe_cmd(pid, payload, timeout_ms=timeout_ms)
    err = ctypes.GetLastError()
    if err == 231:  # ERROR_PIPE_BUSY：探针已挂载仅短暂忙，直接等待
        return send_probe_cmd(pid, payload, timeout_ms=timeout_ms)
    ensure_probe(pid)
    return send_probe_cmd(pid, payload, timeout_ms=timeout_ms)


def live_status(pid: int) -> Dict[str, Any]:
    return _probe_rpc(pid, {"cmd": "STATUS"})


def live_read_st(pid: int, pou: str) -> Dict[str, Any]:
    return _probe_rpc(pid, {"cmd": "READ_ST", "pou": pou})


def live_read_all_st(pid: int) -> Dict[str, Any]:
    """单次 GUI 消息批量读取全部 ST POU 源码（< 5ms）。"""
    return _probe_rpc(pid, {"cmd": "READ_ALL_ST"})


def live_open_pou(pid: int, pou: str) -> Dict[str, Any]:
    return _probe_rpc(pid, {"cmd": "OPEN_POU", "pou": pou})


def live_write_st(pid: int, pou: str, code: str, open_tab: bool = False) -> Dict[str, Any]:
    """零重载实时更新 ST POU 代码（若标签已打开，直接 Scintilla 原地刷新并保留 Ctrl+Z）。"""
    fd, tmp_path = tempfile.mkstemp(prefix="cb_st_", suffix=".txt")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(code.encode("utf-8"))
        return _probe_rpc(pid, {
            "cmd": "WRITE_ST",
            "pou": pou,
            "text_file": tmp_path,
            "open_tab": bool(open_tab),
        })
    finally:
        try:
            os.remove(tmp_path)
        except OSError:
            pass


def _send_binary_payload(pid: int, cmd: str, payload_bytes: bytes, extra_args: Dict[str, Any]) -> Dict[str, Any]:
    fd, tmp_path = tempfile.mkstemp(prefix="cb_bin_", suffix=".bin")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(payload_bytes)
        req = {"cmd": cmd, "payload_file": tmp_path}
        req.update(extra_args)
        return _probe_rpc(pid, req)
    finally:
        try:
            os.remove(tmp_path)
        except OSError:
            pass


def _recv_binary_payload(pid: int, cmd: str, extra_args: Dict[str, Any]) -> bytes:
    fd, tmp_path = tempfile.mkstemp(prefix="cb_rd_", suffix=".bin")
    os.close(fd)
    try:
        req = {"cmd": cmd, "out_file": tmp_path}
        req.update(extra_args)
        r = _probe_rpc(pid, req)
        if not r.get("ok"):
            raise RuntimeError(r.get("error", f"{cmd} 失败"))
        with open(tmp_path, "rb") as f:
            return f.read()
    finally:
        try:
            os.remove(tmp_path)
        except OSError:
            pass


def live_read_global_vars(pid: int, table_name: str) -> Dict[str, Any]:
    """零闪烁直读实机内存中的全局变量表（含工程师尚未 Ctrl+S 的手改）。"""
    raw = _recv_binary_payload(pid, "READ_GLOBAL_VARS", {"table": table_name})
    return decode_cvdt_payload(raw)


def live_read_local_vars(pid: int, pou: str) -> Dict[str, Any]:
    """零闪烁直读实机内存中的 POU 局部变量表（含工程师尚未 Ctrl+S 的手改）。"""
    raw = _recv_binary_payload(pid, "READ_LOCAL_VARS", {"pou": pou})
    return decode_cvdt_payload(raw)


def live_read_task(pid: int, task_name: str) -> Dict[str, Any]:
    """零闪烁直读实机内存中的任务调度表（含工程师尚未 Ctrl+S 的手改）。"""
    raw = _recv_binary_payload(pid, "READ_TASK", {"task": task_name})
    return decode_ctask_payload(raw)


def live_read_ld(pid: int, pou: str) -> List[Dict[str, Any]]:
    """零闪烁直读实机内存中的 LD 梯形图（含工程师尚未 Ctrl+S 的手改）。"""
    raw = _recv_binary_payload(pid, "READ_LD", {"pou": pou})
    return decode_cld_payload(raw)


def live_read_dut(pid: int, table_name: str) -> Dict[str, Any]:
    """零闪烁直读实机内存中的数据类型表 DUT（含工程师尚未 Ctrl+S 的手改）。"""
    raw = _recv_binary_payload(pid, "READ_DUT", {"table": table_name})
    return decode_cdtt_payload(raw)


def live_write_dut(
    pid: int,
    table_name: str,
    dtt: Dict[str, Any],
    create_table: bool = True,
    open_tab: bool = False,
) -> Dict[str, Any]:
    """零重载实时更新或新建数据类型表 DUT（打开态原地重绘不关标签，新建表仅局部刷新数据类型分支）。"""
    return _send_binary_payload(
        pid, "WRITE_DUT", encode_cdtt_payload(dtt),
        {"table": table_name, "create_table": bool(create_table), "open_tab": bool(open_tab)},
    )


def live_write_ld(pid: int, pou: str, networks: List[Dict[str, Any]], open_tab: bool = False) -> Dict[str, Any]:
    """零重载实时更新 LD POU 梯形图（仅闭/开该单标签，不重载工程不碰其他标签）。"""
    return _send_binary_payload(
        pid, "WRITE_LD", encode_cld_payload(networks),
        {"pou": pou, "open_tab": bool(open_tab)},
    )


def live_write_local_vars(pid: int, pou: str, local_vdt: Dict[str, Any]) -> Dict[str, Any]:
    """零重载实时更新 POU 局部变量表。"""
    return _send_binary_payload(
        pid, "WRITE_LOCAL_VARS", encode_cvdt_payload(local_vdt),
        {"pou": pou},
    )


def live_write_global_vars(pid: int, table_name: str, vdt: Dict[str, Any], open_tab: bool = False) -> Dict[str, Any]:
    """零重载实时更新全局变量表。"""
    return _send_binary_payload(
        pid, "WRITE_GLOBAL_VARS", encode_cvdt_payload(vdt),
        {"table": table_name, "open_tab": bool(open_tab)},
    )


def live_write_task(pid: int, task_name: str, task_dict: Dict[str, Any]) -> Dict[str, Any]:
    """零重载实时更新任务调度（周期/优先级/挂载 POU 列表），即时刷新左侧工程树。"""
    return _send_binary_payload(
        pid, "WRITE_TASK", encode_ctask_payload(task_dict),
        {"task": task_name},
    )


def live_add_pou(pid: int, pou_item_dict: Dict[str, Any], folder: str = "", open_tab: bool = False) -> Dict[str, Any]:
    """零重载实时向运行中工程新增 ST/LD POU 节点，即时刷新左侧工程树且不关任何已有标签。"""
    return _send_binary_payload(
        pid, "ADD_POU", encode_cpou_item_payload(pou_item_dict),
        {"folder": folder, "name": pou_item_dict.get("name", ""), "open_tab": bool(open_tab)},
    )


def parse_build_output(lines: List[str]) -> Dict[str, Any]:
    """解析 CANopen Builder 原生编译输出窗口 CBuildPane 文本行，提取错误/警告计数与明细。"""
    err_cnt = 0
    warn_cnt = 0
    errors: List[str] = []
    warnings: List[str] = []
    summary_line = ""

    for ln in lines:
        s = ln.strip()
        if not s:
            continue
        # 典型汇总行: "0 个错误，0 个警告" 或 "0 Error(s), 0 Warning(s)" 或 "编译完成: 0 错误, 0 警告"
        m_cn = re.search(r"(\d+)\s*个?错误.*?(\d+)\s*个?警告", s)
        m_en = re.search(r"(\d+)\s*error\(s\).*?(\d+)\s*warning\(s\)", s, re.IGNORECASE)
        if m_cn:
            err_cnt = int(m_cn.group(1))
            warn_cnt = int(m_cn.group(2))
            summary_line = s
        elif m_en:
            err_cnt = int(m_en.group(1))
            warn_cnt = int(m_en.group(2))
            summary_line = s
        else:
            sl = s.lower()
            if "error" in sl or "错误" in s:
                errors.append(s)
            elif "warning" in sl or "警告" in s:
                warnings.append(s)

    if not summary_line:
        err_cnt = len(errors)
        warn_cnt = len(warnings)

    return {
        "compile_ok": err_cnt == 0,
        "error_count": err_cnt,
        "warning_count": warn_cnt,
        "summary": summary_line or (lines[-1] if lines else ""),
        "errors": errors,
        "warnings": warnings,
        "lines": lines,
    }


def live_compile(pid: int, timeout_ms: int = 25000) -> Dict[str, Any]:
    """触发原生 F7 编译并直接从进程内 CBuildPane (id=615) 读取完整编译报告。"""
    raw = _probe_rpc(pid, {"cmd": "COMPILE", "timeout_ms": int(timeout_ms)}, timeout_ms=timeout_ms + 5000)
    if not raw.get("ok"):
        return raw
    parsed = parse_build_output(raw.get("lines", []))
    parsed["ok"] = True
    return parsed


def live_save(pid: int) -> Dict[str, Any]:
    """触发原生 Ctrl+S 保存当前工程到磁盘。"""
    return _probe_rpc(pid, {"cmd": "SAVE"}, timeout_ms=10000)


def capture_window_png(hwnd: int, out_path: str) -> Dict[str, Any]:
    """使用 Win32 PrintWindow (PW_RENDERFULLCONTENT) 截取 IDE 窗口画面，零抢焦。"""
    from PIL import Image

    rect = wintypes.RECT()
    if not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
        raise RuntimeError(f"GetWindowRect 失败: hwnd=0x{hwnd:X}")
    w = max(1, rect.right - rect.left)
    h = max(1, rect.bottom - rect.top)

    hdc_win = user32.GetWindowDC(hwnd)
    hdc_mem = gdi32.CreateCompatibleDC(hdc_win)
    hbmp = gdi32.CreateCompatibleBitmap(hdc_win, w, h)
    old = gdi32.SelectObject(hdc_mem, hbmp)
    try:
        user32.PrintWindow(hwnd, hdc_mem, 2)  # PW_RENDERFULLCONTENT = 2

        class BITMAPINFOHEADER(ctypes.Structure):
            _fields_ = [
                ("biSize", wintypes.DWORD),
                ("biWidth", wintypes.LONG),
                ("biHeight", wintypes.LONG),
                ("biPlanes", wintypes.WORD),
                ("biBitCount", wintypes.WORD),
                ("biCompression", wintypes.DWORD),
                ("biSizeImage", wintypes.DWORD),
                ("biXPelsPerMeter", wintypes.LONG),
                ("biYPelsPerMeter", wintypes.LONG),
                ("biClrUsed", wintypes.DWORD),
                ("biClrImportant", wintypes.DWORD),
            ]

        bmi = BITMAPINFOHEADER()
        bmi.biSize = ctypes.sizeof(BITMAPINFOHEADER)
        bmi.biWidth = w
        bmi.biHeight = -h  # top-down
        bmi.biPlanes = 1
        bmi.biBitCount = 32
        bmi.biCompression = 0  # BI_RGB

        buf = ctypes.create_string_buffer(w * h * 4)
        gdi32.GetDIBits(hdc_mem, hbmp, 0, h, buf, ctypes.byref(bmi), 0)
        img = Image.frombuffer("RGBA", (w, h), buf, "raw", "BGRA", 0, 1).convert("RGB")
        os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
        img.save(out_path, "PNG")
        return {"ok": True, "out_path": os.path.abspath(out_path), "width": w, "height": h}
    finally:
        gdi32.SelectObject(hdc_mem, old)
        gdi32.DeleteObject(hbmp)
        gdi32.DeleteDC(hdc_mem)
        user32.ReleaseDC(hwnd, hdc_win)
