// -*- coding: utf-8 -*-
// 轻量 32 位标准 Win32 LoadLibraryW 注入辅助工具（解决 64 位 Python 向 32 位 CANopen Builder.exe 挂载探针的 Wow64 指针匹配问题）
// 用法: cb_inject_x86.exe <pid> <full_path_to_cb_probe_x86.dll>

#define WIN32_LEAN_AND_MEAN
#include <windows.h>
#include <stdio.h>
#include <stdlib.h>

int wmain(int argc, wchar_t** argv) {
    if (argc < 3) {
        fwprintf(stderr, L"Usage: cb_inject_x86.exe <pid> <dll_path>\n");
        return 2;
    }
    DWORD pid = (DWORD)_wtoi(argv[1]);
    const wchar_t* dllPath = argv[2];
    size_t byteLen = (wcslen(dllPath) + 1) * sizeof(wchar_t);

    HANDLE hProc = OpenProcess(
        PROCESS_CREATE_THREAD | PROCESS_QUERY_INFORMATION | PROCESS_VM_OPERATION | PROCESS_VM_WRITE | PROCESS_VM_READ,
        FALSE, pid
    );
    if (!hProc) {
        fwprintf(stderr, L"OpenProcess(%lu) failed: err=%lu\n", pid, GetLastError());
        return 3;
    }

    void* remoteMem = VirtualAllocEx(hProc, NULL, byteLen, MEM_COMMIT | MEM_RESERVE, PAGE_READWRITE);
    if (!remoteMem) {
        fwprintf(stderr, L"VirtualAllocEx failed: err=%lu\n", GetLastError());
        CloseHandle(hProc);
        return 4;
    }

    SIZE_T written = 0;
    if (!WriteProcessMemory(hProc, remoteMem, dllPath, byteLen, &written)) {
        fwprintf(stderr, L"WriteProcessMemory failed: err=%lu\n", GetLastError());
        VirtualFreeEx(hProc, remoteMem, 0, MEM_RELEASE);
        CloseHandle(hProc);
        return 5;
    }

    HMODULE hK32 = GetModuleHandleW(L"kernel32.dll");
    LPTHREAD_START_ROUTINE pLoadLib = (LPTHREAD_START_ROUTINE)GetProcAddress(hK32, "LoadLibraryW");
    HANDLE hThread = CreateRemoteThread(hProc, NULL, 0, pLoadLib, remoteMem, 0, NULL);
    if (!hThread) {
        fwprintf(stderr, L"CreateRemoteThread failed: err=%lu\n", GetLastError());
        VirtualFreeEx(hProc, remoteMem, 0, MEM_RELEASE);
        CloseHandle(hProc);
        return 6;
    }

    WaitForSingleObject(hThread, 5000);
    DWORD exitCode = 0;
    GetExitCodeThread(hThread, &exitCode);
    CloseHandle(hThread);
    VirtualFreeEx(hProc, remoteMem, 0, MEM_RELEASE);
    CloseHandle(hProc);

    if (exitCode == 0) {
        fwprintf(stderr, L"Remote LoadLibraryW returned NULL\n");
        return 7;
    }
    wprintf(L"OK hModule=0x%08lX\n", exitCode);
    return 0;
}
