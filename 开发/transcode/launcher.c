/* 视频转码工具.exe —— 轻量启动器：转发到同目录 ZerolFS.exe --transcode [文件/文件夹...]
 * 真正界面与转码都在 ZerolFS 桌面壳（Electron）与后端里，不再单独带 Python/Tk 界面。
 * SPDX-License-Identifier: GPL-3.0-or-later
 * Copyright (C) 2026 初柊
 */
#ifndef UNICODE
#define UNICODE
#endif
#ifndef _UNICODE
#define _UNICODE
#endif
#include <windows.h>
#include <shellapi.h>

static void append_quoted(wchar_t *dst, size_t cap, size_t *len, const wchar_t *arg) {
    size_t n = wcslen(arg);
    int quote = (n == 0);
    for (const wchar_t *p = arg; *p; p++) {
        if (*p == L' ' || *p == L'\t' || *p == L'"') { quote = 1; break; }
    }
    if (!quote) {
        if (*len + n + 2 >= cap) return;
        if (*len > 0) dst[(*len)++] = L' ';
        for (const wchar_t *p = arg; *p; p++) dst[(*len)++] = *p;
        dst[*len] = 0;
        return;
    }
    size_t need = 2; /* quotes */
    for (const wchar_t *p = arg; *p; p++) {
        if (*p == L'\\' || *p == L'"') need += 2;
        else need += 1;
    }
    if (*len + need + 3 >= cap) return;
    if (*len > 0) dst[(*len)++] = L' ';
    dst[(*len)++] = L'"';
    int bs = 0;
    for (const wchar_t *p = arg; *p; p++) {
        if (*p == L'\\') {
            bs++;
        } else if (*p == L'"') {
            for (int i = 0; i <= bs; i++) dst[(*len)++] = L'\\';
            bs = 0;
            dst[(*len)++] = L'"';
        } else {
            for (int i = 0; i < bs; i++) dst[(*len)++] = L'\\';
            bs = 0;
            dst[(*len)++] = *p;
        }
    }
    for (int i = 0; i < bs * 2; i++) dst[(*len)++] = L'\\';
    dst[(*len)++] = L'"';
    dst[*len] = 0;
}

int WINAPI wWinMain(HINSTANCE hInst, HINSTANCE hPrev, PWSTR pCmdLine, int nCmdShow) {
    (void)hInst; (void)hPrev; (void)pCmdLine; (void)nCmdShow;
    wchar_t exe[MAX_PATH * 4];
    DWORD n = GetModuleFileNameW(NULL, exe, (DWORD)(sizeof(exe) / sizeof(exe[0])));
    if (n == 0 || n >= sizeof(exe) / sizeof(exe[0])) {
        MessageBoxW(NULL, L"无法确定程序所在目录。", L"视频转码工具", MB_OK | MB_ICONERROR);
        return 1;
    }
    wchar_t *slash = wcsrchr(exe, L'\\');
    if (!slash) {
        MessageBoxW(NULL, L"无法确定程序所在目录。", L"视频转码工具", MB_OK | MB_ICONERROR);
        return 1;
    }
    *slash = 0;
    wchar_t target[MAX_PATH * 4];
    wcsncpy(target, exe, (sizeof(target) / sizeof(target[0])) - 16);
    target[(sizeof(target) / sizeof(target[0])) - 16] = 0;
    wcscat(target, L"\\ZerolFS.exe");
    if (GetFileAttributesW(target) == INVALID_FILE_ATTRIBUTES) {
        MessageBoxW(NULL, L"找不到 ZerolFS.exe。\n请把 视频转码工具.exe 和 ZerolFS.exe 放在同一个文件夹里。",
                    L"视频转码工具", MB_OK | MB_ICONERROR);
        return 1;
    }

    int argc = 0;
    LPWSTR *argv = CommandLineToArgvW(GetCommandLineW(), &argc);
    size_t cap = 32768;
    wchar_t *cmd = (wchar_t *)HeapAlloc(GetProcessHeap(), HEAP_ZERO_MEMORY, cap * sizeof(wchar_t));
    if (!cmd) {
        if (argv) LocalFree(argv);
        return 1;
    }
    size_t len = 0;
    append_quoted(cmd, cap, &len, target);
    append_quoted(cmd, cap, &len, L"--transcode");
    if (argv) {
        for (int i = 1; i < argc; i++) append_quoted(cmd, cap, &len, argv[i]);
        LocalFree(argv);
    }

    STARTUPINFOW si;
    PROCESS_INFORMATION pi;
    ZeroMemory(&si, sizeof(si));
    ZeroMemory(&pi, sizeof(pi));
    si.cb = sizeof(si);
    BOOL ok = CreateProcessW(target, cmd, NULL, NULL, FALSE, 0, NULL, NULL, &si, &pi);
    if (ok) {
        CloseHandle(pi.hThread);
        CloseHandle(pi.hProcess);
    } else {
        MessageBoxW(NULL, L"启动 ZerolFS.exe 失败。", L"视频转码工具", MB_OK | MB_ICONERROR);
    }
    HeapFree(GetProcessHeap(), 0, cmd);
    return ok ? 0 : 1;
}
