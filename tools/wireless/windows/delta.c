// The file list and hashes are compiled into the helper, never read from the installation.
#include <windows.h>
#include <wincrypt.h>
#include <shellapi.h>
#include <wchar.h>
#include <stdio.h>

typedef struct {
    const WCHAR *name;
    const char *before, *after;
} Entry;

static const Entry files[] = {
#include "entries.h"
    {L"Uninstall.exe", NULL, NULL}
};
static HCRYPTPROV provider;
static BYTE buffer[65536];

static BOOL matches(const WCHAR *path, const char *expected) {
    DWORD flags = GetFileAttributesW(path);
    if (flags == INVALID_FILE_ATTRIBUTES) {
        DWORD err = GetLastError();
        return expected && !*expected && (err == ERROR_FILE_NOT_FOUND || err == ERROR_PATH_NOT_FOUND);
    }
    if ((flags & (FILE_ATTRIBUTE_DIRECTORY | FILE_ATTRIBUTE_REPARSE_POINT)) || (expected && !*expected))
        return FALSE;
    if (!expected) return TRUE; // NSIS generates a new uninstaller for the target file list.
    HANDLE file = CreateFileW(path, GENERIC_READ, FILE_SHARE_READ, NULL, OPEN_EXISTING, 0, NULL);
    if (file == INVALID_HANDLE_VALUE) return FALSE;
    HCRYPTHASH hash = 0;
    BOOL ok = CryptCreateHash(provider, CALG_SHA_256, 0, 0, &hash);
    DWORD count;
    while (ok) {
        ok = ReadFile(file, buffer, sizeof(buffer), &count, NULL);
        if (!ok || !count) break;
        ok = CryptHashData(hash, buffer, count, 0);
    }
    BYTE bytes[32];
    DWORD size = sizeof(bytes);
    if (ok) ok = CryptGetHashParam(hash, HP_HASHVAL, bytes, &size, 0) && size == sizeof(bytes);
    for (DWORD i = 0; ok && i < size; ++i) {
        static const char digits[] = "0123456789abcdef";
        ok = expected[i * 2] == digits[bytes[i] >> 4] && expected[i * 2 + 1] == digits[bytes[i] & 15];
    }
    if (hash) CryptDestroyHash(hash);
    CloseHandle(file);
    return ok;
}

static BOOL path_for(WCHAR *path, const WCHAR *root, const WCHAR *name, BOOL create) {
    if (wcslen(root) + wcslen(name) + 2 > MAX_PATH) return FALSE;
    swprintf(path, MAX_PATH, L"%ls\\%ls", root, name);
    for (WCHAR *part = path + wcslen(root); *part; ++part) {
        if (*part != L'\\') continue;
        *part = 0;
        if (create) CreateDirectoryW(path, NULL);
        DWORD flags = GetFileAttributesW(path);
        DWORD error = GetLastError();
        *part = L'\\';
        if (flags == INVALID_FILE_ATTRIBUTES) {
            if (!create && (error == ERROR_FILE_NOT_FOUND || error == ERROR_PATH_NOT_FOUND)) return TRUE;
            return FALSE;
        }
        if (!(flags & FILE_ATTRIBUTE_DIRECTORY) || flags & FILE_ATTRIBUTE_REPARSE_POINT) return FALSE;
    }
    return TRUE;
}

static int apply(const WCHAR *root, const WCHAR *source) {
    WCHAR dest[MAX_PATH], input[MAX_PATH], backup[MAX_PATH], incoming[MAX_PATH], scratch[MAX_PATH];
    if (wcslen(root) + 40 >= MAX_PATH) return 1;
    swprintf(scratch, MAX_PATH, L"%ls\\.linkdesk-delta-%lu", root, GetCurrentProcessId());
    for (int i = 0; i < ARRAYSIZE(files); ++i) {
        const Entry *e = &files[i];
        if (!path_for(dest, root, e->name, FALSE) || !matches(dest, e->before)) return 1;
    }
    if (!CreateDirectoryW(scratch, NULL)) return 2;
    int status = 0;
    int i;
    for (i = 0; i < ARRAYSIZE(files); ++i) {
        const Entry *e = &files[i];
        if (e->before && !strcmp(e->before, e->after)) continue;
        swprintf(incoming, MAX_PATH, L"%ls\\%d.new", scratch, i);
        if (!path_for(dest, root, e->name, TRUE) ||
            ((!e->after || *e->after) && (!path_for(input, source, e->name, FALSE) ||
             !CopyFileW(input, incoming, TRUE) || !matches(incoming, e->after)))) {
            status = 2;
            break;
        }
    }
    if (!status) {
        for (i = 0; i < ARRAYSIZE(files); ++i) {
            const Entry *e = &files[i];
            if (e->before && !strcmp(e->before, e->after)) continue;
            swprintf(incoming, MAX_PATH, L"%ls\\%d.new", scratch, i);
            swprintf(backup, MAX_PATH, L"%ls\\%d.old", scratch, i);
            if (!path_for(dest, root, e->name, FALSE) ||
                ((!e->before || *e->before) && !MoveFileW(dest, backup))) {
                status = 2;
                break;
            }
            if ((!e->after || *e->after) && !MoveFileW(incoming, dest)) {
                status = 2;
                if ((!e->before || *e->before) && !MoveFileW(backup, dest)) status = 3;
                break;
            }
        }
        if (status) {
            while (--i >= 0) {
                const Entry *e = &files[i];
                if (e->before && !strcmp(e->before, e->after)) continue;
                swprintf(backup, MAX_PATH, L"%ls\\%d.old", scratch, i);
                if (!path_for(dest, root, e->name, FALSE) ||
                    ((!e->after || *e->after) && !DeleteFileW(dest)) ||
                    ((!e->before || *e->before) && !MoveFileW(backup, dest))) status = 3;
            }
        }
    }
    for (i = 0; i < ARRAYSIZE(files); ++i) {
        swprintf(incoming, MAX_PATH, L"%ls\\%d.new", scratch, i);
        DeleteFileW(incoming);
        if (!status) {
            swprintf(backup, MAX_PATH, L"%ls\\%d.old", scratch, i);
            DeleteFileW(backup);
        }
    }
    RemoveDirectoryW(scratch);
    return status;
}

int WINAPI WinMain(HINSTANCE h, HINSTANCE previous, LPSTR cmd, int show) {
    int argc;
    WCHAR **args = CommandLineToArgvW(GetCommandLineW(), &argc);
    if (!args || argc != 3 || !CryptAcquireContextW(&provider, NULL, NULL,
            PROV_RSA_AES, CRYPT_VERIFYCONTEXT)) return 2;
    HANDLE lock = CreateMutexW(NULL, TRUE, L"Local\\VRLinkDeskDeltaInstaller");
    if (!lock || GetLastError() == ERROR_ALREADY_EXISTS) return 2;
    int result = apply(args[1], args[2]);
    CloseHandle(lock);
    CryptReleaseContext(provider, 0);
    LocalFree(args);
    return result;
}
