// -*- coding: utf-8 -*-
// Delta CANopen Builder 6.10 零重载进程内探针 (x86 / 32-bit)
// 编译: vcvars32.bat && cl /LD /O2 /MT /EHsc cb_probe_x86.cpp user32.lib comctl32.lib /Fe:cb_probe_x86.dll
//
// 严格安全红线:
// - 绝不触发任何在线下载、在线修改、PLC 启停、强置变量或破解工程保护操作；
// - 所有内存修改前强制检测 PE 时间戳指纹 (0x6895687E)、工程已打开状态及 Com::IsTask(ONLINE) 离线保护；
// - 全部宿主对象操作统一通过 SendMessageW 投递到 CMFrame 主 GUI 线程同步执行，杜绝跨线程竞态；
// - 打开的 ST 标签直接通过 Scintilla SCI_BEGINUNDOACTION / SCI_SETTEXT / SCI_ENDUNDOACTION 原地更新（保留 Ctrl+Z，零关闭标签）；
// - LD / 变量表 / 任务 / DUT / CNC 修改通过宿主原生 CFile + CArchive + Load 就地刷新，仅关闭受影响单标签并恢复，绝不重载整份工程。

#define _CRT_SECURE_NO_WARNINGS
#define WIN32_LEAN_AND_MEAN
#include <windows.h>
#include <commctrl.h>
#include <malloc.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <string>
#include <vector>

// ============================================================================
// 宿主版本指纹与 ASLR 相对偏移 (ImageBase = 0x00400000)
// ============================================================================
static const DWORD EXPECTED_TIMESTAMP = 0x6895687E;
static const uintptr_t LINK_BASE      = 0x00400000;

static HMODULE   g_hSelf     = NULL;
static uintptr_t g_exeBase   = 0;
static uintptr_t g_delta     = 0;
static bool      g_verOk     = false;
static HWND      g_hMainWnd  = NULL;
static WNDPROC   g_origProc  = NULL;
static HANDLE    g_hThread   = NULL;
static volatile LONG g_stopFlag  = 0;
static volatile LONG g_inWndProc = 0;

static const UINT WM_CB_PROBE_EXEC       = WM_APP + 0x4321;
static const UINT WM_CB_PROBE_UNSUBCLASS = WM_APP + 0x4322;

// Scintilla 消息常量
static const UINT SCI_GETLENGTH           = 2006;
static const UINT SCI_GETCURRENTPOS       = 2008;
static const UINT SCI_GOTOPOS             = 2025;
static const UINT SCI_BEGINUNDOACTION     = 2078;
static const UINT SCI_ENDUNDOACTION       = 2079;
static const UINT SCI_GETCODEPAGE         = 2137;
static const UINT SCI_GETFIRSTVISIBLELINE = 2152;
static const UINT SCI_GETLINECOUNT        = 2154;
static const UINT SCI_SETTEXT             = 2181;
static const UINT SCI_GETTEXT             = 2182;
static const UINT SCI_SETFIRSTVISIBLELINE = 2613;

// RAII 保护宿主全局版本号：即使反序列化抛出 SEH 异常也必然恢复原值，绝不污染宿主状态
struct ScopedDwordRestore {
    DWORD* ptr;
    DWORD  saved;
    ScopedDwordRestore(DWORD* p, DWORD newVal) : ptr(p), saved(*p) { *ptr = newVal; }
    ~ScopedDwordRestore() { if (ptr) *ptr = saved; }
};

static inline uintptr_t VA(uintptr_t origVa) {
    return origVa + g_delta;
}

template<typename T>
static inline T* PTR(uintptr_t origVa) {
    return reinterpret_cast<T*>(origVa + g_delta);
}

template<typename Fn>
static inline Fn IAT_FN(uintptr_t origIatVa) {
    return *reinterpret_cast<Fn*>(origIatVa + g_delta);
}

// ============================================================================
// 宿主成员函数与 IAT 函数指针原型 (x86 __thiscall / __cdecl)
// ============================================================================
typedef void    (__thiscall *FnCFileCtor)(void* self);
typedef BOOL    (__thiscall *FnCFileOpen)(void* self, const wchar_t* path, UINT flags, void* pErr);
typedef void    (__thiscall *FnCFileClose)(void* self);
typedef void    (__thiscall *FnCFileDtor)(void* self);

typedef void    (__thiscall *FnCArchCtor)(void* self, void* pFile, UINT nMode, int nBufSize, void* lpBuf);
typedef void    (__thiscall *FnCArchClose)(void* self);
typedef void    (__thiscall *FnCArchDtor)(void* self);

typedef void    (__thiscall *FnCStrCtorW)(void* self, const wchar_t* s);
typedef void    (__thiscall *FnCStrAssign)(void* self, const void* other);
typedef void    (__thiscall *FnCStrDtor)(void* self);
typedef void*   (__cdecl    *FnOpNew)(size_t sz);

typedef bool    (__cdecl    *FnIsCmp)();
typedef bool    (__cdecl    *FnComIsTask)(void* pCom, int task);
typedef int     (__cdecl    *FnComGetTask)(void* pCom);
typedef bool    (__cdecl    *FnComIsOnlineEdit)(void* pCom);

typedef void    (__thiscall *FnSetModified)(void* pProj, unsigned char flag);
typedef void    (__thiscall *FnPreCompile)(void* pProj);
typedef void    (__thiscall *FnProjCompile)(void* pProj, unsigned char mode, void* pArg2);
typedef void*   (__thiscall *FnFindDoc)(void* pProj, DWORD viewId);
typedef void*   (__cdecl    *FnFindOpenView)(DWORD viewId);
typedef void*   (__thiscall *FnActivateView)(void* pItem);
typedef void    (__thiscall *FnSyncFromView)(void* pSt);
typedef bool    (__thiscall *FnArchiveLoad)(void* pObj, void* pArchive);
typedef void    (__thiscall *FnVoidThis)(void* pObj);
typedef void    (__cdecl    *FnVoidCdecl)();
typedef bool    (__cdecl    *FnRegFilter)(void* pFilter);
typedef void    (__thiscall *FnVecPushPtr)(void* pVec, void** ppItem);
typedef void*   (__thiscall *FnGetPane)(void* pSplitter, int row, int col);
typedef void    (__thiscall *FnUpdateViewArg)(void* pObj, void* pView);
typedef void    (__thiscall *FnShowPane)(void* pPane, BOOL bShow, BOOL bDelay, BOOL bActivate);

// ============================================================================
// 工具函数: UTF-8 <-> UTF-16LE 与最小 JSON 编解码
// ============================================================================
static std::string w2u8(const wchar_t* ws, int len = -1) {
    if (!ws) return "";
    int n = WideCharToMultiByte(CP_UTF8, 0, ws, len, NULL, 0, NULL, NULL);
    if (n <= 0) return "";
    std::string out(n, '\0');
    WideCharToMultiByte(CP_UTF8, 0, ws, len, &out[0], n, NULL, NULL);
    if (len == -1 && !out.empty() && out.back() == '\0') out.pop_back();
    return out;
}

static std::wstring u82w(const std::string& s) {
    if (s.empty()) return L"";
    int n = MultiByteToWideChar(CP_UTF8, 0, s.c_str(), (int)s.size(), NULL, 0);
    if (n <= 0) return L"";
    std::wstring out(n, L'\0');
    MultiByteToWideChar(CP_UTF8, 0, s.c_str(), (int)s.size(), &out[0], n);
    return out;
}

static std::string json_esc(const std::string& s) {
    std::string r;
    r.reserve(s.size() + 8);
    for (unsigned char c : s) {
        switch (c) {
            case '\"': r += "\\\""; break;
            case '\\': r += "\\\\"; break;
            case '\b': r += "\\b"; break;
            case '\f': r += "\\f"; break;
            case '\n': r += "\\n"; break;
            case '\r': r += "\\r"; break;
            case '\t': r += "\\t"; break;
            default:
                if (c < 0x20) {
                    char buf[8];
                    sprintf(buf, "\\u%04x", c);
                    r += buf;
                } else {
                    r.push_back((char)c);
                }
        }
    }
    return r;
}

static std::string json_str(const std::string& s) {
    return "\"" + json_esc(s) + "\"";
}

// 轻量提取简单扁平 JSON 中的字符串字段: "key":"value"
static bool json_get_string(const std::string& json, const char* key, std::string& out) {
    std::string pat = std::string("\"") + key + "\"";
    size_t pos = json.find(pat);
    if (pos == std::string::npos) return false;
    pos = json.find(':', pos + pat.size());
    if (pos == std::string::npos) return false;
    pos++;
    while (pos < json.size() && (json[pos] == ' ' || json[pos] == '\t')) pos++;
    if (pos >= json.size() || json[pos] != '\"') return false;
    pos++;
    std::string val;
    while (pos < json.size()) {
        char c = json[pos++];
        if (c == '\"') {
            out = val;
            return true;
        }
        if (c == '\\' && pos < json.size()) {
            char e = json[pos++];
            switch (e) {
                case '\"': val.push_back('\"'); break;
                case '\\': val.push_back('\\'); break;
                case '/':  val.push_back('/'); break;
                case 'n':  val.push_back('\n'); break;
                case 'r':  val.push_back('\r'); break;
                case 't':  val.push_back('\t'); break;
                case 'u': {
                    if (pos + 4 <= json.size()) {
                        char hex[5] = { json[pos], json[pos+1], json[pos+2], json[pos+3], 0 };
                        wchar_t wc = (wchar_t)strtoul(hex, NULL, 16);
                        val += w2u8(&wc, 1);
                        pos += 4;
                    }
                    break;
                }
                default: val.push_back(e); break;
            }
        } else {
            val.push_back(c);
        }
    }
    return false;
}

static bool json_get_bool(const std::string& json, const char* key, bool defVal = false) {
    std::string pat = std::string("\"") + key + "\"";
    size_t pos = json.find(pat);
    if (pos == std::string::npos) return defVal;
    pos = json.find(':', pos + pat.size());
    if (pos == std::string::npos) return defVal;
    pos++;
    while (pos < json.size() && (json[pos] == ' ' || json[pos] == '\t')) pos++;
    if (json.compare(pos, 4, "true") == 0) return true;
    if (json.compare(pos, 5, "false") == 0) return false;
    return defVal;
}

static int json_get_int(const std::string& json, const char* key, int defVal = 0) {
    std::string pat = std::string("\"") + key + "\"";
    size_t pos = json.find(pat);
    if (pos == std::string::npos) return defVal;
    pos = json.find(':', pos + pat.size());
    if (pos == std::string::npos) return defVal;
    return atoi(json.c_str() + pos + 1);
}

static std::string read_cstr_u8(const void* pCStr) {
    if (!pCStr) return "";
    const wchar_t* ws = *reinterpret_cast<const wchar_t* const*>(pCStr);
    if (!ws) return "";
    return w2u8(ws);
}

static std::wstring read_cstr_w(const void* pCStr) {
    if (!pCStr) return L"";
    const wchar_t* ws = *reinterpret_cast<const wchar_t* const*>(pCStr);
    return ws ? std::wstring(ws) : L"";
}

// ============================================================================
// 宿主安全状态查询与对象遍历辅助
// ============================================================================
static inline void* get_project()   { return reinterpret_cast<void*>(VA(0x007D22F8)); }
static inline void* get_mainframe() { return *PTR<void*>(0x007D22C4); }

static bool is_project_open() {
    uint8_t* proj = reinterpret_cast<uint8_t*>(get_project());
    return proj && (proj[4] != 0);
}

static int get_com_task() {
    void* pCom = *PTR<void*>(0x007D17F8);
    if (!pCom) return 0;
    auto fnGetTask = IAT_FN<FnComGetTask>(0x0072628C);
    return fnGetTask ? fnGetTask(pCom) : 0;
}

static bool is_com_coming() {
    auto fnIsComing = IAT_FN<FnIsCmp>(0x007262CC);
    return fnIsComing ? fnIsComing() : false;
}

static bool is_online_edit() {
    void* pCom = *PTR<void*>(0x007D17F8);
    if (!pCom) return false;
    auto fn = IAT_FN<FnComIsOnlineEdit>(0x007262A0);
    return fn ? fn(pCom) : false;
}

// 全覆盖联机/监控/下载/上传/在线修改检测：只要任何一项活跃即硬拦截全部写入与保存
static bool is_online() {
    if (is_com_coming()) return true;
    if (get_com_task() != 0) return true;
    if (is_online_edit()) return true;
    void* pCom = *PTR<void*>(0x007D17F8);
    if (!pCom) return false;
    auto fnIsTask = IAT_FN<FnComIsTask>(0x0072626C);
    if (fnIsTask && !fnIsTask(pCom, 0)) return true;
    return false;
}

static bool is_compiling() {
    auto fnIsCmp = IAT_FN<FnIsCmp>(0x00726B14);
    return fnIsCmp ? fnIsCmp() : false;
}

static void mark_modified_and_precompile() {
    void* proj = get_project();
    reinterpret_cast<FnSetModified>(VA(0x00494AA0))(proj, 1);
    reinterpret_cast<FnPreCompile>(VA(0x00530110))(proj);
}

static bool close_view_by_id(DWORD viewId) {
    if (viewId == 0) return false;
    auto fnFindDoc = reinterpret_cast<FnFindDoc>(VA(0x0052FC90));
    void* pDoc = fnFindDoc(get_project(), viewId);
    if (!pDoc) return false;
    void** vtbl = *reinterpret_cast<void***>(pDoc);
    // CDocument::OnCloseDocument() 在 vtable + 0x68（实证自 0x004D50EB）
    auto fnCloseDoc = reinterpret_cast<FnVoidThis>(vtbl[0x68 / 4]);
    fnCloseDoc(pDoc);
    return true;
}

static bool is_view_open(DWORD viewId) {
    if (viewId == 0) return false;
    auto fnFindOpen = reinterpret_cast<FnFindOpenView>(VA(0x005F1F40));
    return fnFindOpen(viewId) != NULL;
}

static void* find_open_child(DWORD viewId) {
    if (viewId == 0) return NULL;
    return reinterpret_cast<FnFindOpenView>(VA(0x005F1F40))(viewId);
}

// 调用宿主原生 CChildFrame::GetViewAt(row, col) @ 0x004D1690（自动兼容双窗格 CSplitterWnd 与单窗格 GetActiveView）
static void* get_checked_pane(void* pChild, int row, int col, uintptr_t expectedVtableOrigVa) {
    if (!pChild) return NULL;
    void* pPane = reinterpret_cast<FnGetPane>(VA(0x004D1690))(pChild, row, col);
    if (!pPane) return NULL;
    uintptr_t vt = *reinterpret_cast<uintptr_t*>(pPane);
    if (vt != VA(expectedVtableOrigVa)) return NULL;
    HWND hView = *reinterpret_cast<HWND*>(reinterpret_cast<uint8_t*>(pPane) + 0x20);
    if (!hView || !IsWindow(hView)) return NULL;
    return pPane;
}

// 通用 std::vector<void*> 遍历
static size_t vec_size(const void* pVec) {
    const uintptr_t* v = reinterpret_cast<const uintptr_t*>(pVec);
    if (!v || !v[0] || v[1] < v[0]) return 0;
    return (v[1] - v[0]) / sizeof(void*);
}

static void* vec_at(const void* pVec, size_t idx) {
    const uintptr_t* v = reinterpret_cast<const uintptr_t*>(pVec);
    return reinterpret_cast<void**>(v[0])[idx];
}

// 递归查找 CPouItm (支持 "PRG/MAIN" 完整路径或 "MAIN" 短名)
static void* find_pou_item_rec(void* node, const std::wstring& prefix, const std::wstring& target, bool wantFolder) {
    if (!node) return NULL;
    uint8_t* p = reinterpret_cast<uint8_t*>(node);
    void* pVec = p + 0x24;
    size_t n = vec_size(pVec);
    for (size_t i = 0; i < n; ++i) {
        void* ch = vec_at(pVec, i);
        if (!ch) continue;
        uint8_t* cp = reinterpret_cast<uint8_t*>(ch);
        std::wstring nm = read_cstr_w(cp + 0x20);
        std::wstring full = prefix.empty() ? nm : (prefix + L"/" + nm);
        void* pPou = *reinterpret_cast<void**>(cp + 0x1C);
        bool isFolder = (pPou == NULL);
        if (isFolder == wantFolder) {
            if (_wcsicmp(full.c_str(), target.c_str()) == 0 || _wcsicmp(nm.c_str(), target.c_str()) == 0) {
                return ch;
            }
        }
        void* sub = find_pou_item_rec(ch, full, target, wantFolder);
        if (sub) return sub;
    }
    return NULL;
}

static void* find_pou_item(const std::wstring& target) {
    uint8_t* proj = reinterpret_cast<uint8_t*>(get_project());
    void* root = *reinterpret_cast<void**>(proj + 0x9C);
    return find_pou_item_rec(root, L"", target, false);
}

static void* find_folder_item(const std::wstring& folder) {
    uint8_t* proj = reinterpret_cast<uint8_t*>(get_project());
    void* root = *reinterpret_cast<void**>(proj + 0x9C);
    if (folder.empty()) return root;
    return find_pou_item_rec(root, L"", folder, true);
}

// 在 CProject 某 Group (+0x78 CDttGro / +0x84 CCamGro / +0x88 CCncGro / +0x8C CVdtGro / +0x98 CTaskGro) 中按名称找子项
static void* find_group_item(size_t projGroOffset, size_t itemNameOffset, const std::wstring& target) {
    uint8_t* proj = reinterpret_cast<uint8_t*>(get_project());
    void* gro = *reinterpret_cast<void**>(proj + projGroOffset);
    if (!gro) return NULL;
    void* pVec = reinterpret_cast<uint8_t*>(gro) + 0x20;
    size_t n = vec_size(pVec);
    for (size_t i = 0; i < n; ++i) {
        void* it = vec_at(pVec, i);
        if (!it) continue;
        std::wstring nm = read_cstr_w(reinterpret_cast<uint8_t*>(it) + itemNameOffset);
        if (_wcsicmp(nm.c_str(), target.c_str()) == 0) return it;
    }
    return NULL;
}

// 辅助：用宿主自身 CFile + CArchive(load) 打开二进制 payload 文件，调用目标加载回调
struct ScopedHostArchive {
    unsigned char fileBuf[0x80];
    unsigned char archBuf[0xC0];
    bool fileOpened;
    bool archCreated;

    ScopedHostArchive() : fileOpened(false), archCreated(false) {
        memset(fileBuf, 0, sizeof(fileBuf));
        memset(archBuf, 0, sizeof(archBuf));
        IAT_FN<FnCFileCtor>(0x00727558)(fileBuf);
    }

    bool open_read(const std::wstring& path) {
        // CFile::modeRead | CFile::shareDenyNone = 0x0000 | 0x0040
        BOOL ok = IAT_FN<FnCFileOpen>(0x00727550)(fileBuf, path.c_str(), 0x0040, NULL);
        if (!ok) return false;
        fileOpened = true;
        // CArchive::load = 1
        IAT_FN<FnCArchCtor>(0x007270E8)(archBuf, fileBuf, 1, 4096, NULL);
        archCreated = true;
        return true;
    }

    bool open_write(const std::wstring& path) {
        // CFile::modeCreate | CFile::modeWrite | CFile::shareDenyNone = 0x1000 | 0x0001 | 0x0040
        BOOL ok = IAT_FN<FnCFileOpen>(0x00727550)(fileBuf, path.c_str(), 0x1041, NULL);
        if (!ok) return false;
        fileOpened = true;
        // CArchive::store = 0
        IAT_FN<FnCArchCtor>(0x007270E8)(archBuf, fileBuf, 0, 4096, NULL);
        archCreated = true;
        return true;
    }

    void close() {
        if (archCreated) {
            IAT_FN<FnCArchClose>(0x007280A8)(archBuf);
            IAT_FN<FnCArchDtor>(0x007280B0)(archBuf);
            archCreated = false;
        }
        if (fileOpened) {
            IAT_FN<FnCFileClose>(0x00727544)(fileBuf);
            fileOpened = false;
        }
    }

    ~ScopedHostArchive() {
        close();
        IAT_FN<FnCFileDtor>(0x00727554)(fileBuf);
    }
};

static bool read_file_bytes(const std::wstring& path, std::string& out) {
    HANDLE hf = CreateFileW(path.c_str(), GENERIC_READ, FILE_SHARE_READ, NULL, OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL, NULL);
    if (hf == INVALID_HANDLE_VALUE) return false;
    DWORD sz = GetFileSize(hf, NULL);
    if (sz == INVALID_FILE_SIZE) { CloseHandle(hf); return false; }
    out.resize(sz);
    DWORD rd = 0;
    BOOL ok = (sz == 0) ? TRUE : ReadFile(hf, &out[0], sz, &rd, NULL);
    CloseHandle(hf);
    if (!ok) return false;
    out.resize(rd);
    return true;
}

// 查找子窗口 (按控制 ID)
struct FindCtrlCtx { int id; HWND found; };
static BOOL CALLBACK enum_child_by_id(HWND h, LPARAM lp) {
    FindCtrlCtx* ctx = reinterpret_cast<FindCtrlCtx*>(lp);
    if (GetDlgCtrlID(h) == ctx->id) {
        ctx->found = h;
        return FALSE;
    }
    return TRUE;
}
static HWND find_child_ctrl(HWND parent, int ctrlId) {
    FindCtrlCtx ctx = { ctrlId, NULL };
    EnumChildWindows(parent, enum_child_by_id, (LPARAM)&ctx);
    return ctx.found;
}

// 在左侧工程树 SysTreeView32 中按 lParam (m_nViewId) 递归查找目标 HTREEITEM
static HTREEITEM find_tree_item_by_param(HWND hTree, HTREEITEM hStart, LPARAM targetParam) {
    for (HTREEITEM h = hStart; h != NULL; h = TreeView_GetNextSibling(hTree, h)) {
        TVITEMW tvi;
        memset(&tvi, 0, sizeof(tvi));
        tvi.mask = TVIF_PARAM;
        tvi.hItem = h;
        if (TreeView_GetItem(hTree, &tvi) && tvi.lParam == targetParam) {
            return h;
        }
        HTREEITEM hChild = TreeView_GetChild(hTree, h);
        if (hChild) {
            HTREEITEM found = find_tree_item_by_param(hTree, hChild, targetParam);
            if (found) return found;
        }
    }
    return NULL;
}

// 增量单节点插入左侧工程树（不重画整树、不改变其他任何文件夹展开/折叠状态）
static bool insert_pou_node_incremental(void* parentPouItm, void* newPouItm) {
    void* pMF = get_mainframe();
    if (!pMF || !parentPouItm || !newPouItm) return false;
    void* pPrjTree = reinterpret_cast<uint8_t*>(pMF) + 0xA5A0 + 0x350;
    HWND hTree = *reinterpret_cast<HWND*>(reinterpret_cast<uint8_t*>(pPrjTree) + 0x20);
    if (!hTree || !IsWindow(hTree)) return false;

    DWORD parentViewId = *reinterpret_cast<DWORD*>(reinterpret_cast<uint8_t*>(parentPouItm) + 0x18);
    HTREEITEM hRoot = TreeView_GetRoot(hTree);
    HTREEITEM hParent = find_tree_item_by_param(hTree, hRoot, (LPARAM)parentViewId);
    if (!hParent) return false;

    typedef HTREEITEM (__thiscall *FnFindInsertPos)(void* pTree, HTREEITEM hParent, void* pNewItem);
    typedef HTREEITEM (__thiscall *FnInsertPouTree)(void* pTree, HTREEITEM hParent, HTREEITEM hAfter, void* pNewItem);

    SendMessageW(hTree, WM_SETREDRAW, FALSE, 0);
    HTREEITEM hAfter = reinterpret_cast<FnFindInsertPos>(VA(0x0067D9A0))(pPrjTree, hParent, newPouItm);
    reinterpret_cast<FnInsertPouTree>(VA(0x0067D0A0))(pPrjTree, hParent, hAfter, newPouItm);
    SendMessageW(hTree, WM_SETREDRAW, TRUE, 0);
    InvalidateRect(hTree, NULL, FALSE);
    return true;
}

// 仅局部刷新左侧工程树的“数据类型”分支（绝不重画其他分支，不抢树选中项）
static bool refresh_dut_branch_incremental() {
    void* pMF = get_mainframe();
    if (!pMF) return false;
    void* pPrjTree = reinterpret_cast<uint8_t*>(pMF) + 0xA5A0 + 0x350;
    HWND hTree = *reinterpret_cast<HWND*>(reinterpret_cast<uint8_t*>(pPrjTree) + 0x20);
    if (!hTree || !IsWindow(hTree)) return false;

    HTREEITEM hDutRoot = *reinterpret_cast<HTREEITEM*>(reinterpret_cast<uint8_t*>(pPrjTree) + 0xB4);
    if (!hDutRoot) return false;
    HTREEITEM hPrev = TreeView_GetPrevSibling(hTree, hDutRoot);
    if (!hPrev) hPrev = TVI_FIRST;

    typedef void (__thiscall *FnRebuildDutBranch)(void* pTree, HTREEITEM hAfter, void* pSelObj);
    SendMessageW(hTree, WM_SETREDRAW, FALSE, 0);
    reinterpret_cast<FnRebuildDutBranch>(VA(0x0067BB10))(pPrjTree, hPrev, NULL);
    SendMessageW(hTree, WM_SETREDRAW, TRUE, 0);
    InvalidateRect(hTree, NULL, FALSE);
    return true;
}

// 仅局部刷新左侧工程树的“任务”分支（绝不重画程序/全局变量/硬件配置分支，且不跳走树选中项）
static bool refresh_task_branch_incremental() {
    void* pMF = get_mainframe();
    if (!pMF) return false;
    void* pPrjTree = reinterpret_cast<uint8_t*>(pMF) + 0xA5A0 + 0x350;
    HWND hTree = *reinterpret_cast<HWND*>(reinterpret_cast<uint8_t*>(pPrjTree) + 0x20);
    if (!hTree || !IsWindow(hTree)) return false;

    HTREEITEM hTaskRoot = *reinterpret_cast<HTREEITEM*>(reinterpret_cast<uint8_t*>(pPrjTree) + 0xD4);
    if (!hTaskRoot) return false;
    HTREEITEM hPrev = TreeView_GetPrevSibling(hTree, hTaskRoot);
    if (!hPrev) hPrev = TVI_FIRST;

    typedef void (__thiscall *FnRebuildTaskBranch)(void* pTree, HTREEITEM hAfter, void* pSelObj);
    SendMessageW(hTree, WM_SETREDRAW, FALSE, 0);
    // 传 NULL 作为 pSelObj，避免 0x67CDA4 调用 SelectItem 把用户当前左侧工程树焦点强行拉到任务节点
    reinterpret_cast<FnRebuildTaskBranch>(VA(0x0067C960))(pPrjTree, hPrev, NULL);
    SendMessageW(hTree, WM_SETREDRAW, TRUE, 0);
    InvalidateRect(hTree, NULL, FALSE);
    return true;
}

static std::string read_st_from_pou(void* pPou, bool& fromSci) {
    fromSci = false;
    void* pSt = *reinterpret_cast<void**>(reinterpret_cast<uint8_t*>(pPou) + 0x20);
    if (!pSt) return "";
    void* pEdit = *reinterpret_cast<void**>(reinterpret_cast<uint8_t*>(pSt) + 0x24);
    if (pEdit) {
        HWND hSci = *reinterpret_cast<HWND*>(reinterpret_cast<uint8_t*>(pEdit) + 0x20);
        if (hSci && IsWindow(hSci)) {
            LRESULT len = SendMessageW(hSci, SCI_GETLENGTH, 0, 0);
            std::string raw((size_t)len + 1, '\0');
            SendMessageW(hSci, SCI_GETTEXT, (WPARAM)(len + 1), (LPARAM)&raw[0]);
            raw.resize((size_t)len);
            UINT cp = (UINT)SendMessageW(hSci, SCI_GETCODEPAGE, 0, 0);
            fromSci = true;
            if (cp == CP_UTF8) return raw;
            int wlen = MultiByteToWideChar(CP_ACP, 0, raw.c_str(), (int)raw.size(), NULL, 0);
            std::wstring ws(wlen, L'\0');
            MultiByteToWideChar(CP_ACP, 0, raw.c_str(), (int)raw.size(), &ws[0], wlen);
            return w2u8(ws.c_str(), wlen);
        }
    }
    return read_cstr_u8(reinterpret_cast<uint8_t*>(pSt) + 0x04);
}

static void collect_all_st_json(void* node, const std::string& prefix, std::string& arr, bool& first) {
    if (!node) return;
    uint8_t* p = reinterpret_cast<uint8_t*>(node);
    void* pVec = p + 0x24;
    size_t n = vec_size(pVec);
    for (size_t i = 0; i < n; ++i) {
        void* ch = vec_at(pVec, i);
        if (!ch) continue;
        uint8_t* cp = reinterpret_cast<uint8_t*>(ch);
        std::string nm = read_cstr_u8(cp + 0x20);
        std::string full = prefix.empty() ? nm : (prefix + "/" + nm);
        void* pPou = *reinterpret_cast<void**>(cp + 0x1C);
        if (pPou) {
            DWORD lang = *reinterpret_cast<DWORD*>(reinterpret_cast<uint8_t*>(pPou) + 0x14);
            if (lang == 4) {
                bool fromSci = false;
                std::string code = read_st_from_pou(pPou, fromSci);
                if (!first) arr += ",";
                first = false;
                arr += "{\"path\":" + json_str(full)
                    + ",\"from_scintilla\":" + (fromSci ? "true" : "false")
                    + ",\"code\":" + json_str(code) + "}";
            }
        }
        collect_all_st_json(ch, full, arr, first);
    }
}

// ============================================================================
// 状态收集: 递归列出全部 POU
// ============================================================================
static void collect_pous_json(void* node, const std::string& prefix, std::string& arr, bool& first) {
    if (!node) return;
    uint8_t* p = reinterpret_cast<uint8_t*>(node);
    void* pVec = p + 0x24;
    size_t n = vec_size(pVec);
    for (size_t i = 0; i < n; ++i) {
        void* ch = vec_at(pVec, i);
        if (!ch) continue;
        uint8_t* cp = reinterpret_cast<uint8_t*>(ch);
        std::string nm = read_cstr_u8(cp + 0x20);
        std::string full = prefix.empty() ? nm : (prefix + "/" + nm);
        void* pPou = *reinterpret_cast<void**>(cp + 0x1C);
        if (pPou) {
            uint8_t* pp = reinterpret_cast<uint8_t*>(pPou);
            uint8_t ptype = pp[4];
            DWORD lang = *reinterpret_cast<DWORD*>(pp + 0x14);
            DWORD viewId = *reinterpret_cast<DWORD*>(cp + 0x18);
            bool open = is_view_open(viewId);
            bool hasSci = false;
            if (lang == 4) {
                void* pSt = *reinterpret_cast<void**>(pp + 0x20);
                if (pSt) {
                    void* pEdit = *reinterpret_cast<void**>(reinterpret_cast<uint8_t*>(pSt) + 0x24);
                    if (pEdit) {
                        HWND hSci = *reinterpret_cast<HWND*>(reinterpret_cast<uint8_t*>(pEdit) + 0x20);
                        if (hSci && IsWindow(hSci)) hasSci = true;
                    }
                }
            }
            const char* langName = (lang == 4) ? "ST" : (lang == 2) ? "LD" : (lang == 6) ? "CFC" : "OTHER";
            const char* ptName = (ptype == 0) ? "PRG" : (ptype == 1) ? "FB" : (ptype == 2) ? "FC" : "OTHER";
            if (!first) arr += ",";
            first = false;
            arr += "{\"path\":" + json_str(full)
                + ",\"name\":" + json_str(nm)
                + ",\"pou_type\":" + json_str(ptName)
                + ",\"lang\":" + json_str(langName)
                + ",\"open\":" + (open ? "true" : "false")
                + ",\"scintilla\":" + (hasSci ? "true" : "false")
                + "}";
        }
        collect_pous_json(ch, full, arr, first);
    }
}

static std::string collect_group_names_json(size_t projGroOffset, size_t itemNameOffset) {
    uint8_t* proj = reinterpret_cast<uint8_t*>(get_project());
    void* gro = *reinterpret_cast<void**>(proj + projGroOffset);
    std::string out = "[";
    if (gro) {
        void* pVec = reinterpret_cast<uint8_t*>(gro) + 0x20;
        size_t n = vec_size(pVec);
        for (size_t i = 0; i < n; ++i) {
            void* it = vec_at(pVec, i);
            if (!it) continue;
            if (i > 0) out += ",";
            out += json_str(read_cstr_u8(reinterpret_cast<uint8_t*>(it) + itemNameOffset));
        }
    }
    out += "]";
    return out;
}

// ============================================================================
// GUI 线程命令分派 (带 SEH 保护)
// ============================================================================
struct ProbeRequest {
    std::string reqJson;
    std::string respJson;
};

static std::string handle_gui_command_inner(const std::string& req) {
    std::string cmd;
    if (!json_get_string(req, "cmd", cmd)) {
        return "{\"ok\":false,\"error\":\"missing cmd\"}";
    }

    if (cmd == "PING") {
        char buf[420];
        bool onl = g_verOk && is_online();
        int task = g_verOk ? get_com_task() : 0;
        bool coming = g_verOk && is_com_coming();
        bool oedit = g_verOk && is_online_edit();
        sprintf(buf, "{\"ok\":true,\"pid\":%lu,\"main_hwnd\":%lu,\"ver_ok\":%s,\"project_open\":%s,\"online\":%s,\"com_task\":%d,\"com_coming\":%s,\"online_edit\":%s,\"compiling\":%s}",
            GetCurrentProcessId(),
            (unsigned long)(uintptr_t)g_hMainWnd,
            g_verOk ? "true" : "false",
            (g_verOk && is_project_open()) ? "true" : "false",
            onl ? "true" : "false",
            task,
            coming ? "true" : "false",
            oedit ? "true" : "false",
            (g_verOk && is_compiling()) ? "true" : "false");
        return buf;
    }

    if (!g_verOk) {
        return "{\"ok\":false,\"error\":\"unsupported CANopen Builder binary version\"}";
    }

    if (cmd == "STATUS") {
        uint8_t* proj = reinterpret_cast<uint8_t*>(get_project());
        bool opened = is_project_open();
        wchar_t titleBuf[512] = {0};
        if (g_hMainWnd) GetWindowTextW(g_hMainWnd, titleBuf, 511);
        std::string r = "{\"ok\":true,\"pid\":" + std::to_string(GetCurrentProcessId())
            + ",\"main_hwnd\":" + std::to_string((unsigned long)(uintptr_t)g_hMainWnd)
            + ",\"title\":" + json_str(w2u8(titleBuf))
            + ",\"project_open\":" + (opened ? "true" : "false")
            + ",\"modified\":" + ((opened && proj[5]) ? "true" : "false")
            + ",\"online\":" + (is_online() ? "true" : "false")
            + ",\"com_task\":" + std::to_string(get_com_task())
            + ",\"com_coming\":" + (is_com_coming() ? "true" : "false")
            + ",\"online_edit\":" + (is_online_edit() ? "true" : "false")
            + ",\"compiling\":" + (is_compiling() ? "true" : "false");
        if (opened) {
            std::string titleU8 = w2u8(titleBuf);
            std::string fullPath;
            size_t sep = titleU8.find(" - CANopen Builder - ");
            if (sep != std::string::npos) {
                fullPath = titleU8.substr(sep + 21);
            }
            r += ",\"project_name\":" + json_str(read_cstr_u8(proj + 0x18));
            r += ",\"project_path\":" + json_str(fullPath);
            r += ",\"project_guid\":" + json_str(read_cstr_u8(proj + 0x3C));
            std::string pous = "[";
            bool first = true;
            void* pouRoot = *reinterpret_cast<void**>(proj + 0x9C);
            collect_pous_json(pouRoot, "", pous, first);
            pous += "]";
            r += ",\"pous\":" + pous;
            r += ",\"gvl_tables\":" + collect_group_names_json(0x8C, 0x1C);
            r += ",\"tasks\":" + collect_group_names_json(0x98, 0x1C);
            r += ",\"dut_tables\":" + collect_group_names_json(0x78, 0x3C);
            r += ",\"cams\":" + collect_group_names_json(0x84, 0x20);
            r += ",\"cncs\":" + collect_group_names_json(0x88, 0x24);
        }
        r += "}";
        return r;
    }

    if (!is_project_open()) {
        return "{\"ok\":false,\"error\":\"no project currently open in CANopen Builder\"}";
    }

    // 批量一次读取全部 ST POU 源码（单次 GUI 消息 < 5ms，替代逐个管道往返）
    if (cmd == "READ_ALL_ST") {
        uint8_t* proj = reinterpret_cast<uint8_t*>(get_project());
        void* pouRoot = *reinterpret_cast<void**>(proj + 0x9C);
        std::string arr = "[";
        bool first = true;
        collect_all_st_json(pouRoot, "", arr, first);
        arr += "]";
        return "{\"ok\":true,\"items\":" + arr + "}";
    }

    // 读当前内存/编辑框中的 ST 实时代码
    if (cmd == "READ_ST") {
        std::string pouName;
        if (!json_get_string(req, "pou", pouName)) return "{\"ok\":false,\"error\":\"missing pou\"}";
        void* item = find_pou_item(u82w(pouName));
        if (!item) return "{\"ok\":false,\"error\":\"POU not found\"}";
        void* pPou = *reinterpret_cast<void**>(reinterpret_cast<uint8_t*>(item) + 0x1C);
        if (!pPou) return "{\"ok\":false,\"error\":\"target is folder\"}";
        DWORD lang = *reinterpret_cast<DWORD*>(reinterpret_cast<uint8_t*>(pPou) + 0x14);
        if (lang != 4) return "{\"ok\":false,\"error\":\"target POU is not ST\"}";
        bool fromSci = false;
        std::string code = read_st_from_pou(pPou, fromSci);
        return std::string("{\"ok\":true,\"from_scintilla\":") + (fromSci ? "true" : "false")
            + ",\"code\":" + json_str(code) + "}";
    }

    // 读编译输出列表 CBuildPane (id=615)
    if (cmd == "READ_BUILD_PANE") {
        HWND hList = find_child_ctrl(g_hMainWnd, 615);
        if (!hList) return "{\"ok\":false,\"error\":\"CBuildPane (id=615) not found\"}";
        int cnt = (int)SendMessageW(hList, LVM_GETITEMCOUNT, 0, 0);
        std::string arr = "[";
        wchar_t buf[1024];
        for (int i = 0; i < cnt; ++i) {
            if (i > 0) arr += ",";
            LVITEMW lvi;
            memset(&lvi, 0, sizeof(lvi));
            lvi.iSubItem = 0;
            lvi.pszText = buf;
            lvi.cchTextMax = 1020;
            buf[0] = 0;
            SendMessageW(hList, LVM_GETITEMTEXTW, (WPARAM)i, (LPARAM)&lvi);
            std::string col0 = w2u8(buf);

            lvi.iSubItem = 1;
            buf[0] = 0;
            SendMessageW(hList, LVM_GETITEMTEXTW, (WPARAM)i, (LPARAM)&lvi);
            std::string col1 = w2u8(buf);

            std::string line = col1.empty() ? col0 : (col0 + " " + col1);
            arr += json_str(line);
        }
        arr += "]";
        return "{\"ok\":true,\"count\":" + std::to_string(cnt) + ",\"lines\":" + arr + "}";
    }

    // 打开指定 POU 标签页
    if (cmd == "OPEN_POU") {
        std::string pouName;
        if (!json_get_string(req, "pou", pouName)) return "{\"ok\":false,\"error\":\"missing pou\"}";
        void* item = find_pou_item(u82w(pouName));
        if (!item) return "{\"ok\":false,\"error\":\"POU not found\"}";
        reinterpret_cast<FnActivateView>(VA(0x00679350))(item);
        return "{\"ok\":true}";
    }

    // 实机内存只读导出全局变量表 / POU局部变量表 / 任务 / LD梯形图（零闪烁、不丢失未保存手改）
    if (cmd == "READ_GLOBAL_VARS") {
        std::string tblName, outFile;
        if (!json_get_string(req, "table", tblName) || !json_get_string(req, "out_file", outFile)) {
            return "{\"ok\":false,\"error\":\"missing table or out_file\"}";
        }
        void* pVdt = find_group_item(0x8C, 0x1C, u82w(tblName));
        if (!pVdt) return "{\"ok\":false,\"error\":\"global variable table not found\"}";
        ScopedHostArchive ar;
        if (!ar.open_write(u82w(outFile))) return "{\"ok\":false,\"error\":\"failed to open out_file\"}";
        bool ok = reinterpret_cast<FnArchiveLoad>(VA(0x006A0CC0))(pVdt, ar.archBuf);
        ar.close();
        return ok ? "{\"ok\":true}" : "{\"ok\":false,\"error\":\"CVdt::Serialize(store) failed\"}";
    }

    if (cmd == "READ_LOCAL_VARS") {
        std::string pouName, outFile;
        if (!json_get_string(req, "pou", pouName) || !json_get_string(req, "out_file", outFile)) {
            return "{\"ok\":false,\"error\":\"missing pou or out_file\"}";
        }
        void* item = find_pou_item(u82w(pouName));
        if (!item) return "{\"ok\":false,\"error\":\"POU not found\"}";
        void* pPou = *reinterpret_cast<void**>(reinterpret_cast<uint8_t*>(item) + 0x1C);
        if (!pPou) return "{\"ok\":false,\"error\":\"target is folder\"}";
        void* pVdt = reinterpret_cast<uint8_t*>(pPou) + 0x24;
        ScopedHostArchive ar;
        if (!ar.open_write(u82w(outFile))) return "{\"ok\":false,\"error\":\"failed to open out_file\"}";
        bool ok = reinterpret_cast<FnArchiveLoad>(VA(0x006A0CC0))(pVdt, ar.archBuf);
        ar.close();
        return ok ? "{\"ok\":true}" : "{\"ok\":false,\"error\":\"CVdt::Serialize(store) failed\"}";
    }

    if (cmd == "READ_TASK") {
        std::string taskName, outFile;
        if (!json_get_string(req, "task", taskName) || !json_get_string(req, "out_file", outFile)) {
            return "{\"ok\":false,\"error\":\"missing task or out_file\"}";
        }
        void* pTask = find_group_item(0x98, 0x1C, u82w(taskName));
        if (!pTask) return "{\"ok\":false,\"error\":\"task not found\"}";
        ScopedHostArchive ar;
        if (!ar.open_write(u82w(outFile))) return "{\"ok\":false,\"error\":\"failed to open out_file\"}";
        bool ok = reinterpret_cast<FnArchiveLoad>(VA(0x00694740))(pTask, ar.archBuf);
        ar.close();
        return ok ? "{\"ok\":true}" : "{\"ok\":false,\"error\":\"CTask::Serialize(store) failed\"}";
    }

    if (cmd == "READ_LD") {
        std::string pouName, outFile;
        if (!json_get_string(req, "pou", pouName) || !json_get_string(req, "out_file", outFile)) {
            return "{\"ok\":false,\"error\":\"missing pou or out_file\"}";
        }
        void* item = find_pou_item(u82w(pouName));
        if (!item) return "{\"ok\":false,\"error\":\"POU not found\"}";
        void* pPou = *reinterpret_cast<void**>(reinterpret_cast<uint8_t*>(item) + 0x1C);
        if (!pPou) return "{\"ok\":false,\"error\":\"target is folder\"}";
        DWORD lang = *reinterpret_cast<DWORD*>(reinterpret_cast<uint8_t*>(pPou) + 0x14);
        if (lang != 2) return "{\"ok\":false,\"error\":\"target POU is not LD\"}";
        void* pLd = *reinterpret_cast<void**>(reinterpret_cast<uint8_t*>(pPou) + 0x20);
        if (!pLd) return "{\"ok\":false,\"error\":\"CLD body is null\"}";
        ScopedHostArchive ar;
        if (!ar.open_write(u82w(outFile))) return "{\"ok\":false,\"error\":\"failed to open out_file\"}";
        bool ok = reinterpret_cast<FnArchiveLoad>(VA(0x006272A0))(pLd, ar.archBuf);
        ar.close();
        return ok ? "{\"ok\":true}" : "{\"ok\":false,\"error\":\"CLD::Serialize(store) failed\"}";
    }

    if (cmd == "READ_DUT") {
        std::string tblName, outFile;
        if (!json_get_string(req, "table", tblName) || !json_get_string(req, "out_file", outFile)) {
            return "{\"ok\":false,\"error\":\"missing table or out_file\"}";
        }
        void* pDtt = find_group_item(0x78, 0x3C, u82w(tblName));
        if (!pDtt) return "{\"ok\":false,\"error\":\"DUT table not found\"}";
        ScopedHostArchive ar;
        if (!ar.open_write(u82w(outFile))) return "{\"ok\":false,\"error\":\"failed to open out_file\"}";
        bool ok = reinterpret_cast<FnArchiveLoad>(VA(0x005919B0))(pDtt, ar.archBuf);
        ar.close();
        return ok ? "{\"ok\":true}" : "{\"ok\":false,\"error\":\"CDtt::Serialize(store) failed\"}";
    }

    // 以下全部为写入/编译/保存命令：强制在线/监控保护 + 编译忙保护
    if (is_online()) {
        return "{\"ok\":false,\"error\":\"SAFETY BLOCK: CANopen Builder is currently ONLINE/MONITORING (com_task="
            + std::to_string(get_com_task()) + "); refusing live memory write or save\"}";
    }
    if (is_compiling()) {
        return "{\"ok\":false,\"error\":\"compiler is busy, retry shortly\"}";
    }

    // 0. 零抢焦静默启动原生编译器（绕开 WM_COMMAND 33087 的 SetFocus 与 ShowPane(bActivate=1)，标题栏零闪动！）
    if (cmd == "START_COMPILE_SILENT") {
        void* pMF = get_mainframe();
        if (!pMF) return "{\"ok\":false,\"error\":\"mainframe is null\"}";
        uint8_t* mf = reinterpret_cast<uint8_t*>(pMF);
        *reinterpret_cast<DWORD*>(mf + 0x2E40) = 0x813F;

        // 仅在输出窗隐藏时静默展开（bActivate=FALSE 绝不抢焦点！），并清空上次输出
        void* pBuildPane = mf + 0xAD64;
        HWND hPane = *reinterpret_cast<HWND*>(reinterpret_cast<uint8_t*>(pBuildPane) + 0x20);
        if (!hPane || !IsWindowVisible(hPane)) {
            void** vtbl = *reinterpret_cast<void***>(pBuildPane);
            reinterpret_cast<FnShowPane>(vtbl[0x228 / 4])(pBuildPane, TRUE, FALSE, FALSE);
        }
        reinterpret_cast<FnVoidThis>(VA(0x0046EE50))(pBuildPane);

        // 原生构建前清理临时文件与消息系统初始化
        reinterpret_cast<FnVoidThis>(VA(0x005F2EA0))(pMF);
        IAT_FN<FnVoidCdecl>(0x00726948)();
        IAT_FN<FnVoidCdecl>(0x0072693C)();

        void* proj = get_project();
        reinterpret_cast<FnVoidThis>(VA(0x00530080))(proj);
        reinterpret_cast<FnVoidCdecl>(VA(0x00531A50))();
        IAT_FN<FnRegFilter>(0x00726934)(reinterpret_cast<void*>(VA(0x007D25C0)));

        // 启动宿主原生后台编译器线程 (mode=1 全编译，不写多余 .tmp，不抢任何窗口焦点)
        reinterpret_cast<FnProjCompile>(VA(0x005304A0))(proj, 1, NULL);
        return "{\"ok\":true,\"silent_compile\":true}";
    }

    // 1. 零重载写 ST 源码（打开态直写 Scintilla 保留 Ctrl+Z，关闭态直写 CST+0x04）
    if (cmd == "WRITE_ST") {
        std::string pouName, textFile;
        if (!json_get_string(req, "pou", pouName) || !json_get_string(req, "text_file", textFile)) {
            return "{\"ok\":false,\"error\":\"missing pou or text_file\"}";
        }
        bool openTab = json_get_bool(req, "open_tab", false);
        std::string u8Code;
        if (!read_file_bytes(u82w(textFile), u8Code)) {
            return "{\"ok\":false,\"error\":\"failed to read text_file\"}";
        }
        void* item = find_pou_item(u82w(pouName));
        if (!item) return "{\"ok\":false,\"error\":\"POU not found\"}";
        void* pPou = *reinterpret_cast<void**>(reinterpret_cast<uint8_t*>(item) + 0x1C);
        if (!pPou) return "{\"ok\":false,\"error\":\"target is folder\"}";
        DWORD lang = *reinterpret_cast<DWORD*>(reinterpret_cast<uint8_t*>(pPou) + 0x14);
        if (lang != 4) return "{\"ok\":false,\"error\":\"target POU is not ST\"}";
        void* pSt = *reinterpret_cast<void**>(reinterpret_cast<uint8_t*>(pPou) + 0x20);
        if (!pSt) return "{\"ok\":false,\"error\":\"CST body is null\"}";

        bool usedSci = false;
        void* pEdit = *reinterpret_cast<void**>(reinterpret_cast<uint8_t*>(pSt) + 0x24);
        if (pEdit) {
            HWND hSci = *reinterpret_cast<HWND*>(reinterpret_cast<uint8_t*>(pEdit) + 0x20);
            if (hSci && IsWindow(hSci)) {
                UINT cp = (UINT)SendMessageW(hSci, SCI_GETCODEPAGE, 0, 0);
                std::string sciBytes;
                if (cp == CP_UTF8) {
                    sciBytes = u8Code;
                } else {
                    std::wstring ws = u82w(u8Code);
                    int alen = WideCharToMultiByte(CP_ACP, 0, ws.c_str(), (int)ws.size(), NULL, 0, NULL, NULL);
                    sciBytes.resize(alen);
                    WideCharToMultiByte(CP_ACP, 0, ws.c_str(), (int)ws.size(), &sciBytes[0], alen, NULL, NULL);
                }
                LRESULT firstLine = SendMessageW(hSci, SCI_GETFIRSTVISIBLELINE, 0, 0);
                LRESULT caretPos  = SendMessageW(hSci, SCI_GETCURRENTPOS, 0, 0);
                SendMessageW(hSci, SCI_BEGINUNDOACTION, 0, 0);
                SendMessageW(hSci, SCI_SETTEXT, 0, (LPARAM)sciBytes.c_str());
                SendMessageW(hSci, SCI_ENDUNDOACTION, 0, 0);
                LRESULT newLen = SendMessageW(hSci, SCI_GETLENGTH, 0, 0);
                if (caretPos < 0) caretPos = 0;
                if (caretPos > newLen) caretPos = newLen;
                LRESULT lineCount = SendMessageW(hSci, SCI_GETLINECOUNT, 0, 0);
                if (firstLine < 0) firstLine = 0;
                if (lineCount > 0 && firstLine >= lineCount) firstLine = lineCount - 1;
                SendMessageW(hSci, SCI_GOTOPOS, (WPARAM)caretPos, 0);
                SendMessageW(hSci, SCI_SETFIRSTVISIBLELINE, (WPARAM)firstLine, 0);
                // 同步回 CST+0x04
                reinterpret_cast<FnSyncFromView>(VA(0x0068AEC0))(pSt);
                usedSci = true;
            }
        }
        if (!usedSci) {
            std::wstring ws = u82w(u8Code);
            unsigned char tmpCStr[16] = {0};
            IAT_FN<FnCStrCtorW>(0x00727FD4)(tmpCStr, ws.c_str());
            IAT_FN<FnCStrAssign>(0x0072800C)(reinterpret_cast<uint8_t*>(pSt) + 0x04, tmpCStr);
            IAT_FN<FnCStrDtor>(0x00728094)(tmpCStr);
        }
        mark_modified_and_precompile();
        if (openTab && !usedSci) {
            reinterpret_cast<FnActivateView>(VA(0x00679350))(item);
        }
        return std::string("{\"ok\":true,\"mode\":") + (usedSci ? "\"scintilla_inplace\"" : "\"memory_direct\"") + "}";
    }

    // 2. 零重载写 LD 梯形图（打开态直接原地重算布局+重绘 CViewLD，绝不关闭/重开标签，标题栏零闪动！）
    if (cmd == "WRITE_LD") {
        std::string pouName, payloadFile;
        if (!json_get_string(req, "pou", pouName) || !json_get_string(req, "payload_file", payloadFile)) {
            return "{\"ok\":false,\"error\":\"missing pou or payload_file\"}";
        }
        bool openTab = json_get_bool(req, "open_tab", false);
        void* item = find_pou_item(u82w(pouName));
        if (!item) return "{\"ok\":false,\"error\":\"POU not found\"}";
        void* pPou = *reinterpret_cast<void**>(reinterpret_cast<uint8_t*>(item) + 0x1C);
        if (!pPou) return "{\"ok\":false,\"error\":\"target is folder\"}";
        DWORD lang = *reinterpret_cast<DWORD*>(reinterpret_cast<uint8_t*>(pPou) + 0x14);
        if (lang != 2) return "{\"ok\":false,\"error\":\"target POU is not LD\"}";
        void* pLd = *reinterpret_cast<void**>(reinterpret_cast<uint8_t*>(pPou) + 0x20);
        if (!pLd) return "{\"ok\":false,\"error\":\"CLD body is null\"}";

        ScopedHostArchive ar;
        if (!ar.open_read(u82w(payloadFile))) {
            return "{\"ok\":false,\"error\":\"failed to open LD payload_file\"}";
        }
        DWORD viewId = *reinterpret_cast<DWORD*>(reinterpret_cast<uint8_t*>(item) + 0x18);
        void* pChild = find_open_child(viewId);
        void* pViewLD = get_checked_pane(pChild, 1, 0, 0x00792658);
        bool wasOpen = (pChild != NULL);
        bool inplace = (pViewLD != NULL);

        if (inplace) {
            // 原地刷新前安全清空 CLD 内联编辑框与选中指针，杜绝悬空指针
            uint8_t* ldBytes = reinterpret_cast<uint8_t*>(pLd);
            void* pInEdit = *reinterpret_cast<void**>(ldBytes + 8);
            if (pInEdit) {
                HWND hEd = *reinterpret_cast<HWND*>(reinterpret_cast<uint8_t*>(pInEdit) + 0x20);
                if (hEd && IsWindow(hEd)) ShowWindow(hEd, SW_HIDE);
            }
            reinterpret_cast<FnVoidThis>(VA(0x00626460))(ldBytes + 0x44);
            *reinterpret_cast<void**>(ldBytes + 0x70) = NULL;
            reinterpret_cast<FnVoidThis>(VA(0x00421D10))(ldBytes + 0x74);
        } else if (wasOpen) {
            close_view_by_id(viewId);
        }

        bool loaded = false;
        {
            ScopedDwordRestore gLd(PTR<DWORD>(0x007D1794), 0);
            loaded = reinterpret_cast<FnArchiveLoad>(VA(0x00627350))(pLd, ar.archBuf);
        }
        ar.close();

        if (!loaded) return "{\"ok\":false,\"error\":\"CLD::Load returned false\"}";
        // 重算全部 CNetwork 的元件坐标 + 梯级高度 + 纵向堆叠坐标 (m_idx/m_topY/m_bottomY)，杜绝多梯级堆叠在 Y=0
        {
            typedef void (__thiscall *FnLdLayoutAll)(void* pLd, int startIdx, void* pWnd);
            void* pLayoutWnd = inplace ? pViewLD : get_mainframe();
            if (pLayoutWnd) {
                reinterpret_cast<FnLdLayoutAll>(VA(0x00628100))(pLd, 0, pLayoutWnd);
            }
        }
        mark_modified_and_precompile();
        if (inplace) {
            reinterpret_cast<FnUpdateViewArg>(VA(0x0062F6B0))(pLd, pViewLD);
            HWND hView = *reinterpret_cast<HWND*>(reinterpret_cast<uint8_t*>(pViewLD) + 0x20);
            if (hView && IsWindow(hView)) {
                InvalidateRect(hView, NULL, TRUE);
                UpdateWindow(hView);
            }
            return "{\"ok\":true,\"inplace_refresh\":true,\"reopened_tab\":false}";
        }
        if (wasOpen || openTab) {
            reinterpret_cast<FnActivateView>(VA(0x00679350))(item);
        }
        return std::string("{\"ok\":true,\"inplace_refresh\":false,\"reopened_tab\":") + ((wasOpen || openTab) ? "true" : "false") + "}";
    }

    // 3. 零重载写 POU 局部变量表（打开态直接原地刷新顶部 CViewVar，不关闭 ST/LD 标签、保留 Ctrl+Z、零闪动！）
    if (cmd == "WRITE_LOCAL_VARS") {
        std::string pouName, payloadFile;
        if (!json_get_string(req, "pou", pouName) || !json_get_string(req, "payload_file", payloadFile)) {
            return "{\"ok\":false,\"error\":\"missing pou or payload_file\"}";
        }
        void* item = find_pou_item(u82w(pouName));
        if (!item) return "{\"ok\":false,\"error\":\"POU not found\"}";
        void* pPou = *reinterpret_cast<void**>(reinterpret_cast<uint8_t*>(item) + 0x1C);
        if (!pPou) return "{\"ok\":false,\"error\":\"target is folder\"}";
        void* pVdt = reinterpret_cast<uint8_t*>(pPou) + 0x24;

        ScopedHostArchive ar;
        if (!ar.open_read(u82w(payloadFile))) return "{\"ok\":false,\"error\":\"failed to open payload_file\"}";

        DWORD viewId = *reinterpret_cast<DWORD*>(reinterpret_cast<uint8_t*>(item) + 0x18);
        void* pChild = find_open_child(viewId);
        void* pViewVar = get_checked_pane(pChild, 0, 0, 0x00794DA0);
        bool wasOpen = (pChild != NULL);
        bool inplace = (pViewVar != NULL);

        if (wasOpen && !inplace) {
            DWORD lang = *reinterpret_cast<DWORD*>(reinterpret_cast<uint8_t*>(pPou) + 0x14);
            if (lang == 4) {
                void* pSt = *reinterpret_cast<void**>(reinterpret_cast<uint8_t*>(pPou) + 0x20);
                if (pSt && *reinterpret_cast<void**>(reinterpret_cast<uint8_t*>(pSt) + 0x24)) {
                    reinterpret_cast<FnSyncFromView>(VA(0x0068AEC0))(pSt);
                }
            }
            close_view_by_id(viewId);
        }

        bool loaded = false;
        {
            ScopedDwordRestore gVar(PTR<DWORD>(0x007D180C), 2);
            ScopedDwordRestore gVdt(PTR<DWORD>(0x007D1810), 2);
            loaded = reinterpret_cast<FnArchiveLoad>(VA(0x006A10A0))(pVdt, ar.archBuf);
        }
        ar.close();

        if (!loaded) return "{\"ok\":false,\"error\":\"CVdt::LoadV2 returned false\"}";
        mark_modified_and_precompile();
        if (inplace) {
            reinterpret_cast<FnUpdateViewArg>(VA(0x006A15D0))(pVdt, pViewVar);
            return "{\"ok\":true,\"inplace_refresh\":true,\"reopened_tab\":false}";
        }
        if (wasOpen) {
            reinterpret_cast<FnActivateView>(VA(0x00679350))(item);
        }
        return std::string("{\"ok\":true,\"inplace_refresh\":false,\"reopened_tab\":") + (wasOpen ? "true" : "false") + "}";
    }

    // 4. 零重载写全局变量表（打开态直接原地刷新 CViewVar，不关闭标签、标题栏零闪动！）
    if (cmd == "WRITE_GLOBAL_VARS") {
        std::string tblName, payloadFile;
        if (!json_get_string(req, "table", tblName) || !json_get_string(req, "payload_file", payloadFile)) {
            return "{\"ok\":false,\"error\":\"missing table or payload_file\"}";
        }
        bool openTab = json_get_bool(req, "open_tab", false);
        void* pVdt = find_group_item(0x8C, 0x1C, u82w(tblName));
        if (!pVdt) return "{\"ok\":false,\"error\":\"global variable table not found\"}";

        ScopedHostArchive ar;
        if (!ar.open_read(u82w(payloadFile))) return "{\"ok\":false,\"error\":\"failed to open payload_file\"}";

        DWORD viewId = *reinterpret_cast<DWORD*>(reinterpret_cast<uint8_t*>(pVdt) + 0x14);
        void* pChild = find_open_child(viewId);
        void* pViewVar = get_checked_pane(pChild, 0, 0, 0x00794DA0);
        bool wasOpen = (pChild != NULL);
        bool inplace = (pViewVar != NULL);

        if (wasOpen && !inplace) close_view_by_id(viewId);

        bool loaded = false;
        {
            ScopedDwordRestore gVar(PTR<DWORD>(0x007D180C), 2);
            ScopedDwordRestore gVdt(PTR<DWORD>(0x007D1810), 2);
            loaded = reinterpret_cast<FnArchiveLoad>(VA(0x006A10A0))(pVdt, ar.archBuf);
        }
        ar.close();

        if (!loaded) return "{\"ok\":false,\"error\":\"CVdt::LoadV2 returned false\"}";
        mark_modified_and_precompile();
        if (inplace) {
            reinterpret_cast<FnUpdateViewArg>(VA(0x006A15D0))(pVdt, pViewVar);
            return "{\"ok\":true,\"inplace_refresh\":true,\"reopened_tab\":false}";
        }
        if (wasOpen || openTab) {
            reinterpret_cast<FnActivateView>(VA(0x006A14E0))(pVdt);
        }
        return std::string("{\"ok\":true,\"inplace_refresh\":false,\"reopened_tab\":") + ((wasOpen || openTab) ? "true" : "false") + "}";
    }

    // 4b. 零重载写数据类型表 DUT (CDttGro -> CDtt，支持更新已有表与增量新建 DUT 表，打开态原地重绘零闪动！)
    if (cmd == "WRITE_DUT") {
        std::string tblName, payloadFile;
        if (!json_get_string(req, "table", tblName) || !json_get_string(req, "payload_file", payloadFile)) {
            return "{\"ok\":false,\"error\":\"missing table or payload_file\"}";
        }
        bool openTab = json_get_bool(req, "open_tab", false);
        bool createTable = json_get_bool(req, "create_table", true);
        void* pDtt = find_group_item(0x78, 0x3C, u82w(tblName));
        bool created = false;

        ScopedHostArchive ar;
        if (!ar.open_read(u82w(payloadFile))) return "{\"ok\":false,\"error\":\"failed to open payload_file\"}";

        if (!pDtt) {
            if (!createTable) return "{\"ok\":false,\"error\":\"DUT table not found\"}";
            uint8_t* proj = reinterpret_cast<uint8_t*>(get_project());
            void* pDttGro = *reinterpret_cast<void**>(proj + 0x78);
            if (!pDttGro) return "{\"ok\":false,\"error\":\"CDttGro is null\"}";

            void* newDtt = IAT_FN<FnOpNew>(0x00727FF0)(0x3E0);
            if (!newDtt) return "{\"ok\":false,\"error\":\"host operator new(0x3E0) failed\"}";
            reinterpret_cast<FnVoidThis>(VA(0x00591380))(newDtt);
            void** vtbl = *reinterpret_cast<void***>(newDtt);
            typedef void (__thiscall *FnSetParent)(void* self, void* parent);
            reinterpret_cast<FnSetParent>(vtbl[2])(newDtt, pDttGro);

            bool loaded = false;
            {
                ScopedDwordRestore gItem(PTR<DWORD>(0x007D1748), 1);
                ScopedDwordRestore gDtt(PTR<DWORD>(0x007D174C), 1);
                loaded = reinterpret_cast<FnArchiveLoad>(VA(0x00591C40))(newDtt, ar.archBuf);
            }
            ar.close();
            if (!loaded) return "{\"ok\":false,\"error\":\"CDtt::LoadV1 returned false\"}";

            reinterpret_cast<FnVecPushPtr>(VA(0x004882A0))(reinterpret_cast<uint8_t*>(pDttGro) + 0x20, &newDtt);
            pDtt = newDtt;
            created = true;
            bool dutInc = refresh_dut_branch_incremental();
            if (!dutInc) {
                void* pMF = get_mainframe();
                if (pMF) reinterpret_cast<FnVoidThis>(VA(0x0067AD70))(reinterpret_cast<uint8_t*>(pMF) + 0xA5A0);
            }
            mark_modified_and_precompile();
            if (openTab) {
                reinterpret_cast<FnActivateView>(VA(0x0059B360))(pDtt);
            }
            return std::string("{\"ok\":true,\"created\":true,\"dut_incremental\":") + (dutInc ? "true" : "false") + "}";
        }

        DWORD viewId = *reinterpret_cast<DWORD*>(reinterpret_cast<uint8_t*>(pDtt) + 0x14);
        void* pChild = find_open_child(viewId);
        void* pDttView = get_checked_pane(pChild, 0, 0, 0x00783E64);
        bool wasOpen = (pChild != NULL);
        bool inplace = (pDttView != NULL);
        if (wasOpen && !inplace) close_view_by_id(viewId);

        bool loaded = false;
        {
            ScopedDwordRestore gItem(PTR<DWORD>(0x007D1748), 1);
            ScopedDwordRestore gDtt(PTR<DWORD>(0x007D174C), 1);
            loaded = reinterpret_cast<FnArchiveLoad>(VA(0x00591C40))(pDtt, ar.archBuf);
        }
        ar.close();
        if (!loaded) return "{\"ok\":false,\"error\":\"CDtt::LoadV1 returned false\"}";

        mark_modified_and_precompile();
        if (inplace) {
            HWND hView = *reinterpret_cast<HWND*>(reinterpret_cast<uint8_t*>(pDttView) + 0x20);
            if (hView && IsWindow(hView)) {
                InvalidateRect(hView, NULL, TRUE);
                UpdateWindow(hView);
            }
            return "{\"ok\":true,\"created\":false,\"inplace_refresh\":true,\"reopened_tab\":false}";
        }
        if (wasOpen || openTab) {
            reinterpret_cast<FnActivateView>(VA(0x0059B360))(pDtt);
        }
        return std::string("{\"ok\":true,\"created\":false,\"inplace_refresh\":false,\"reopened_tab\":") + ((wasOpen || openTab) ? "true" : "false") + "}";
    }

    // 5. 零重载写任务调度 (CTaskGro -> CTask)
    if (cmd == "WRITE_TASK") {
        std::string taskName, payloadFile;
        if (!json_get_string(req, "task", taskName) || !json_get_string(req, "payload_file", payloadFile)) {
            return "{\"ok\":false,\"error\":\"missing task or payload_file\"}";
        }
        void* pTask = find_group_item(0x98, 0x1C, u82w(taskName));
        if (!pTask) return "{\"ok\":false,\"error\":\"task not found\"}";

        ScopedHostArchive ar;
        if (!ar.open_read(u82w(payloadFile))) return "{\"ok\":false,\"error\":\"failed to open payload_file\"}";
        bool loaded = false;
        {
            ScopedDwordRestore gTask(PTR<DWORD>(0x007D17FC), 2);
            loaded = reinterpret_cast<FnArchiveLoad>(VA(0x00694B00))(pTask, ar.archBuf);
        }
        ar.close();

        if (!loaded) return "{\"ok\":false,\"error\":\"CTask::LoadV2 returned false\"}";
        // 仅局部刷新左侧工程树的“任务”分支（失败时才降级全树刷新）
        bool taskInc = refresh_task_branch_incremental();
        if (!taskInc) {
            void* pMF = get_mainframe();
            if (pMF) {
                reinterpret_cast<FnVoidThis>(VA(0x0067AD70))(reinterpret_cast<uint8_t*>(pMF) + 0xA5A0);
            }
        }
        mark_modified_and_precompile();
        return std::string("{\"ok\":true,\"task_incremental\":") + (taskInc ? "true" : "false") + "}";
    }

    // 6. 零重载新增 POU 节点（支持 ST / LD，挂入任意文件夹，即时刷新左侧工程树）
    if (cmd == "ADD_POU") {
        std::string folder, payloadFile, expectedName;
        json_get_string(req, "folder", folder);
        json_get_string(req, "name", expectedName);
        if (!json_get_string(req, "payload_file", payloadFile)) {
            return "{\"ok\":false,\"error\":\"missing payload_file\"}";
        }
        if (!expectedName.empty() && find_pou_item(u82w(expectedName)) != NULL) {
            return "{\"ok\":false,\"error\":\"POU already exists: " + json_esc(expectedName) + "\"}";
        }
        bool openTab = json_get_bool(req, "open_tab", false);
        void* parent = find_folder_item(u82w(folder));
        if (!parent) return "{\"ok\":false,\"error\":\"parent folder not found\"}";

        ScopedHostArchive ar;
        if (!ar.open_read(u82w(payloadFile))) return "{\"ok\":false,\"error\":\"failed to open payload_file\"}";

        // 使用宿主 operator new(0x48) + CPouItm::CPouItm + InitId + SetParent + LoadV1 + push_back
        void* newItem = IAT_FN<FnOpNew>(0x00727FF0)(0x48);
        if (!newItem) return "{\"ok\":false,\"error\":\"host operator new(0x48) failed\"}";
        reinterpret_cast<FnVoidThis>(VA(0x006776F0))(newItem);
        reinterpret_cast<FnVoidThis>(VA(0x006777C0))(newItem);
        void** vtbl = *reinterpret_cast<void***>(newItem);
        typedef void (__thiscall *FnSetParent)(void* self, void* parent);
        reinterpret_cast<FnSetParent>(vtbl[2])(newItem, parent);

        bool loaded = false;
        {
            ScopedDwordRestore g1(PTR<DWORD>(0x007D17A8), 1);
            ScopedDwordRestore g2(PTR<DWORD>(0x007D17AC), 1);
            ScopedDwordRestore g3(PTR<DWORD>(0x007D17BC), 0);
            ScopedDwordRestore g4(PTR<DWORD>(0x007D1794), 0);
            ScopedDwordRestore g5(PTR<DWORD>(0x007D180C), 2);
            ScopedDwordRestore g6(PTR<DWORD>(0x007D1810), 2);
            loaded = reinterpret_cast<FnArchiveLoad>(VA(0x00677CE0))(newItem, ar.archBuf);
        }
        ar.close();

        if (!loaded) return "{\"ok\":false,\"error\":\"CPouItm::LoadV1 returned false\"}";

        std::wstring loadedNameW = read_cstr_w(reinterpret_cast<uint8_t*>(newItem) + 0x20);
        if (loadedNameW.empty()) {
            return "{\"ok\":false,\"error\":\"loaded POU name is empty\"}";
        }
        if (find_pou_item(loadedNameW) != NULL) {
            return "{\"ok\":false,\"error\":\"POU already exists: " + json_esc(w2u8(loadedNameW.c_str())) + "\"}";
        }

        // 挂入父节点（使用宿主自身 CPouItm::AddChild @ 0x00678490，自动保持文件夹与POU排序）
        typedef void* (__thiscall *FnAddChild)(void* pParent, void* pChild);
        reinterpret_cast<FnAddChild>(VA(0x00678490))(parent, newItem);

        // 零闪烁单节点增量插入左侧工程树（不动其他节点展开/折叠状态，失败才降级 LoadTree）
        bool incOk = insert_pou_node_incremental(parent, newItem);
        if (!incOk) {
            void* pMF = get_mainframe();
            if (pMF) {
                reinterpret_cast<FnVoidThis>(VA(0x0067AD70))(reinterpret_cast<uint8_t*>(pMF) + 0xA5A0);
            }
        }
        // 新建 LD POU 时立即按宿主字体度量重算全梯级坐标，无论当前是否开标签均可像素精准显示
        {
            void* newPou = *reinterpret_cast<void**>(reinterpret_cast<uint8_t*>(newItem) + 0x1C);
            if (newPou && *reinterpret_cast<DWORD*>(reinterpret_cast<uint8_t*>(newPou) + 0x14) == 2) {
                void* pLd = *reinterpret_cast<void**>(reinterpret_cast<uint8_t*>(newPou) + 0x20);
                void* pMF = get_mainframe();
                if (pLd && pMF) {
                    typedef void (__thiscall *FnLdLayoutAll)(void* pLd, int startIdx, void* pWnd);
                    reinterpret_cast<FnLdLayoutAll>(VA(0x00628100))(pLd, 0, pMF);
                }
            }
        }
        mark_modified_and_precompile();
        if (openTab) {
            reinterpret_cast<FnActivateView>(VA(0x00679350))(newItem);
        }
        std::string nm = read_cstr_u8(reinterpret_cast<uint8_t*>(newItem) + 0x20);
        return std::string("{\"ok\":true,\"name\":") + json_str(nm) + ",\"tree_incremental\":" + (incOk ? "true" : "false") + "}";
    }

    // 7. 原生 Ctrl+S 保存当前工程
    if (cmd == "SAVE") {
        SendMessageW(g_hMainWnd, WM_COMMAND, 57603, 0);
        return "{\"ok\":true}";
    }

    return "{\"ok\":false,\"error\":\"unknown cmd: " + json_esc(cmd) + "\"}";
}

// SEH 保护壳（独立无 C++ 析构栈对象）
static void exec_gui_no_seh(ProbeRequest* pReq) {
    pReq->respJson = handle_gui_command_inner(pReq->reqJson);
}

static DWORD exec_with_seh(ProbeRequest* pReq) {
    __try {
        exec_gui_no_seh(pReq);
        return 0;
    } __except (EXCEPTION_EXECUTE_HANDLER) {
        return GetExceptionCode();
    }
}

static LRESULT CALLBACK probe_wndproc(HWND hwnd, UINT msg, WPARAM wp, LPARAM lp) {
    InterlockedIncrement(&g_inWndProc);
    WNDPROC orig = g_origProc;
    if (msg == WM_CB_PROBE_UNSUBCLASS) {
        if (orig && IsWindow(hwnd)) {
            SetWindowLongPtrW(hwnd, GWLP_WNDPROC, reinterpret_cast<LONG_PTR>(orig));
            g_origProc = NULL;
        }
        InterlockedDecrement(&g_inWndProc);
        return 1;
    }
    if (msg == WM_NCDESTROY) {
        if (orig && IsWindow(hwnd)) {
            SetWindowLongPtrW(hwnd, GWLP_WNDPROC, reinterpret_cast<LONG_PTR>(orig));
            g_origProc = NULL;
        }
        g_hMainWnd = NULL;
        LRESULT res = orig ? CallWindowProcW(orig, hwnd, msg, wp, lp) : DefWindowProcW(hwnd, msg, wp, lp);
        InterlockedDecrement(&g_inWndProc);
        return res;
    }
    if (msg == WM_CB_PROBE_EXEC && lp != 0) {
        ProbeRequest* pReq = reinterpret_cast<ProbeRequest*>(lp);
        DWORD code = exec_with_seh(pReq);
        if (code != 0) {
            if (code == EXCEPTION_STACK_OVERFLOW) {
                _resetstkoflw();
            }
            char buf[128];
            sprintf(buf, "{\"ok\":false,\"error\":\"SEH exception 0x%08lX on GUI thread\"}", code);
            pReq->respJson = buf;
        }
        InterlockedDecrement(&g_inWndProc);
        return 1;
    }
    LRESULT res = orig ? CallWindowProcW(orig, hwnd, msg, wp, lp) : DefWindowProcW(hwnd, msg, wp, lp);
    InterlockedDecrement(&g_inWndProc);
    return res;
}

// ============================================================================
// 查找主窗口与子类化
// ============================================================================
struct FindMainCtx { DWORD pid; HWND found; };
static BOOL CALLBACK enum_main_wnd(HWND h, LPARAM lp) {
    FindMainCtx* ctx = reinterpret_cast<FindMainCtx*>(lp);
    DWORD pid = 0;
    GetWindowThreadProcessId(h, &pid);
    if (pid != ctx->pid) return TRUE;
    if (!IsWindowVisible(h)) return TRUE;
    if (GetWindow(h, GW_OWNER) != NULL) return TRUE;
    wchar_t cls[128] = {0};
    GetClassNameW(h, cls, 127);
    if (wcsncmp(cls, L"Afx:", 4) == 0) {
        ctx->found = h;
        return FALSE;
    }
    return TRUE;
}

static bool init_host_bindings() {
    HMODULE hExe = GetModuleHandleW(NULL);
    g_exeBase = reinterpret_cast<uintptr_t>(hExe);
    g_delta = g_exeBase - LINK_BASE;

    // 校验 PE TimeDateStamp
    PIMAGE_DOS_HEADER dos = reinterpret_cast<PIMAGE_DOS_HEADER>(hExe);
    if (dos && dos->e_magic == IMAGE_DOS_SIGNATURE) {
        PIMAGE_NT_HEADERS nt = reinterpret_cast<PIMAGE_NT_HEADERS>(g_exeBase + dos->e_lfanew);
        if (nt && nt->Signature == IMAGE_NT_SIGNATURE && nt->FileHeader.TimeDateStamp == EXPECTED_TIMESTAMP) {
            g_verOk = true;
        }
    }

    // 查找 CMFrame 主窗口（优先直接从 g_pMainFrame+0x20 获取）
    if (g_verOk) {
        void* pMF = get_mainframe();
        if (pMF) {
            HWND h = *reinterpret_cast<HWND*>(reinterpret_cast<uint8_t*>(pMF) + 0x20);
            if (h && IsWindow(h)) g_hMainWnd = h;
        }
    }
    if (!g_hMainWnd) {
        FindMainCtx ctx = { GetCurrentProcessId(), NULL };
        EnumWindows(enum_main_wnd, (LPARAM)&ctx);
        g_hMainWnd = ctx.found;
    }
    if (!g_hMainWnd) return false;

    g_origProc = reinterpret_cast<WNDPROC>(
        SetWindowLongPtrW(g_hMainWnd, GWLP_WNDPROC, reinterpret_cast<LONG_PTR>(probe_wndproc))
    );
    return g_origProc != NULL;
}

static void unsubclass_main() {
    HWND h = g_hMainWnd;
    if (h && g_origProc && IsWindow(h)) {
        DWORD_PTR res = 0;
        // 优先在 GUI 线程同步解绑，避免卸载 DLL 瞬间与主线程 WndProc 并发竞态导致闪退
        if (!SendMessageTimeoutW(h, WM_CB_PROBE_UNSUBCLASS, 0, 0, SMTO_ABORTIFHUNG, 2000, &res)) {
            if (g_origProc && IsWindow(h)) {
                SetWindowLongPtrW(h, GWLP_WNDPROC, reinterpret_cast<LONG_PTR>(g_origProc));
                g_origProc = NULL;
            }
        }
    }
    // 等待任何在途 WndProc 调用全部退出后再允许 FreeLibrary
    for (int i = 0; i < 50 && InterlockedCompareExchange(&g_inWndProc, 0, 0) > 0; ++i) {
        Sleep(10);
    }
    Sleep(30);
}

// ============================================================================
// 后台 Named Pipe 服务线程 (协议: u32 len + UTF-8 JSON)
// ============================================================================
static bool read_exact(HANDLE h, void* buf, DWORD len) {
    BYTE* p = reinterpret_cast<BYTE*>(buf);
    DWORD got = 0;
    while (got < len) {
        DWORD n = 0;
        if (!ReadFile(h, p + got, len - got, &n, NULL) || n == 0) return false;
        got += n;
    }
    return true;
}

static bool write_exact(HANDLE h, const void* buf, DWORD len) {
    const BYTE* p = reinterpret_cast<const BYTE*>(buf);
    DWORD sent = 0;
    while (sent < len) {
        DWORD n = 0;
        if (!WriteFile(h, p + sent, len - sent, &n, NULL) || n == 0) return false;
        sent += n;
    }
    return true;
}

// 在后台工作线程安全等待宿主后台 PreCompile / F7 编译结束（不阻塞 GUI 消息泵！）
static bool wait_until_not_compiling(int maxWaitMs = 8000) {
    DWORD t0 = GetTickCount();
    while ((int)(GetTickCount() - t0) < maxWaitMs) {
        if (!g_hMainWnd || !IsWindow(g_hMainWnd)) return false;
        ProbeRequest chk;
        chk.reqJson = "{\"cmd\":\"PING\"}";
        SendMessageW(g_hMainWnd, WM_CB_PROBE_EXEC, 0, reinterpret_cast<LPARAM>(&chk));
        if (!json_get_bool(chk.respJson, "compiling", false)) {
            return true;
        }
        if (json_get_bool(chk.respJson, "online", false) || !json_get_bool(chk.respJson, "project_open", false)) {
            return true;
        }
        Sleep(25);
    }
    return false;
}

static bool is_mutating_cmd(const std::string& cmd) {
    return cmd == "WRITE_ST" || cmd == "WRITE_LD" || cmd == "WRITE_LOCAL_VARS"
        || cmd == "WRITE_GLOBAL_VARS" || cmd == "WRITE_DUT" || cmd == "WRITE_TASK"
        || cmd == "ADD_POU" || cmd == "SAVE" || cmd == "COMPILE";
}

static std::string run_compile_on_worker(const std::string& req) {
    if (!g_hMainWnd || !IsWindow(g_hMainWnd)) {
        return "{\"ok\":false,\"error\":\"main window gone\"}";
    }
    // 先在后台线程等待任何刚触发的异步 PreCompile 完成，避免误报 busy 或重入 F7
    wait_until_not_compiling(8000);

    // 严格通过 GUI 线程 + SEH 预检 + 零抢焦静默编译启动（绕开 SetFocus 与 ShowPane(bActivate=1)）
    ProbeRequest startReq;
    startReq.reqJson = "{\"cmd\":\"START_COMPILE_SILENT\"}";
    SendMessageW(g_hMainWnd, WM_CB_PROBE_EXEC, 0, reinterpret_cast<LPARAM>(&startReq));
    if (!json_get_bool(startReq.respJson, "ok", false)) {
        return startReq.respJson.empty() ? "{\"ok\":false,\"error\":\"silent compile start failed\"}" : startReq.respJson;
    }

    int timeoutMs = json_get_int(req, "timeout_ms", 25000);
    if (timeoutMs < 3000) timeoutMs = 3000;

    // 轮询等待编译真正结束（50ms 高响应轮询）：出现汇总行且 !compiling 立即返回
    DWORD t0 = GetTickCount();
    bool sawStart = false;
    std::string lastResp;
    while ((int)(GetTickCount() - t0) < timeoutMs) {
        Sleep(50);
        if (!g_hMainWnd || !IsWindow(g_hMainWnd)) {
            return "{\"ok\":false,\"error\":\"main window closed during compile\"}";
        }
        ProbeRequest pr;
        pr.reqJson = "{\"cmd\":\"READ_BUILD_PANE\"}";
        SendMessageW(g_hMainWnd, WM_CB_PROBE_EXEC, 0, reinterpret_cast<LPARAM>(&pr));
        lastResp = pr.respJson;

        bool hasSummary = (lastResp.find("========") != std::string::npos)
            || (lastResp.find("\xe7\xbc\x96\xe8\xaf\x91\xe5\xae\x8c\xe6\x88\x90") != std::string::npos)
            || (lastResp.find("error(s)") != std::string::npos)
            || (lastResp.find("Error(s)") != std::string::npos);

        if (!hasSummary) {
            sawStart = true;
        }
        if (hasSummary && (sawStart || (GetTickCount() - t0) >= 350)) {
            ProbeRequest chk;
            chk.reqJson = "{\"cmd\":\"PING\"}";
            SendMessageW(g_hMainWnd, WM_CB_PROBE_EXEC, 0, reinterpret_cast<LPARAM>(&chk));
            if (!json_get_bool(chk.respJson, "compiling", true)) {
                Sleep(40);
                ProbeRequest pr2;
                pr2.reqJson = "{\"cmd\":\"READ_BUILD_PANE\"}";
                SendMessageW(g_hMainWnd, WM_CB_PROBE_EXEC, 0, reinterpret_cast<LPARAM>(&pr2));
                return pr2.respJson;
            }
        }
    }
    return lastResp.empty() ? "{\"ok\":false,\"error\":\"compile timeout\"}" : lastResp;
}

static DWORD WINAPI pipe_server_thread(LPVOID) {
    if (!init_host_bindings()) {
        FreeLibraryAndExitThread(g_hSelf, 1);
        return 1;
    }

    wchar_t pipeName[128];
    swprintf(pipeName, 128, L"\\\\.\\pipe\\CB_MCP_PROBE_%lu", GetCurrentProcessId());

    // 持久持有单一 Named Pipe 实例（仅 Disconnect/Connect 循环复用），彻底消除 CloseHandle/CreateNamedPipe 竞态
    HANDLE hPipe = CreateNamedPipeW(
        pipeName,
        PIPE_ACCESS_DUPLEX,
        PIPE_TYPE_BYTE | PIPE_READMODE_BYTE | PIPE_WAIT,
        1, 65536, 65536, 0, NULL
    );
    if (hPipe == INVALID_HANDLE_VALUE) {
        unsubclass_main();
        FreeLibraryAndExitThread(g_hSelf, 2);
        return 2;
    }

    bool shouldEject = false;
    while (!InterlockedCompareExchange(&g_stopFlag, 0, 0) && !shouldEject) {
        BOOL connected = ConnectNamedPipe(hPipe, NULL) ? TRUE : (GetLastError() == ERROR_PIPE_CONNECTED);
        if (connected) {
            DWORD reqLen = 0;
            if (read_exact(hPipe, &reqLen, 4) && reqLen > 0 && reqLen < 4 * 1024 * 1024) {
                std::string req(reqLen, '\0');
                if (read_exact(hPipe, &req[0], reqLen)) {
                    std::string cmd;
                    json_get_string(req, "cmd", cmd);
                    std::string resp;
                    if (cmd == "EJECT") {
                        resp = "{\"ok\":true,\"ejected\":true}";
                        shouldEject = true;
                    } else if (cmd == "COMPILE") {
                        resp = run_compile_on_worker(req);
                    } else {
                        if (is_mutating_cmd(cmd)) {
                            wait_until_not_compiling(8000);
                        }
                        ProbeRequest pr;
                        pr.reqJson = req;
                        if (g_hMainWnd && IsWindow(g_hMainWnd)) {
                            SendMessageW(g_hMainWnd, WM_CB_PROBE_EXEC, 0, reinterpret_cast<LPARAM>(&pr));
                            resp = pr.respJson;
                        } else {
                            resp = "{\"ok\":false,\"error\":\"main window gone\"}";
                        }
                    }
                    DWORD rlen = (DWORD)resp.size();
                    write_exact(hPipe, &rlen, 4);
                    if (rlen > 0) write_exact(hPipe, resp.data(), rlen);
                    FlushFileBuffers(hPipe);
                }
            }
            DisconnectNamedPipe(hPipe);
        } else {
            Sleep(50);
        }
    }
    CloseHandle(hPipe);

    unsubclass_main();
    if (shouldEject) {
        FreeLibraryAndExitThread(g_hSelf, 0);
    }
    return 0;
}

BOOL WINAPI DllMain(HINSTANCE hinst, DWORD reason, LPVOID lpReserved) {
    if (reason == DLL_PROCESS_ATTACH) {
        g_hSelf = hinst;
        DisableThreadLibraryCalls(hinst);
        g_hThread = CreateThread(NULL, 0, pipe_server_thread, NULL, 0, NULL);
    } else if (reason == DLL_PROCESS_DETACH) {
        InterlockedExchange(&g_stopFlag, 1);
        // 仅在显式 FreeLibrary (lpReserved == NULL) 时清理；OS 进程退出时严禁在 loader lock 内调窗口 API
        if (lpReserved == NULL) {
            unsubclass_main();
        }
    }
    return TRUE;
}
