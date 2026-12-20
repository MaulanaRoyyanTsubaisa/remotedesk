/*
 * RemoteDesk.exe - klien portable untuk Windows (tanpa install, tanpa admin).
 *
 * 1. Baca RemoteDesk.ini di folder yang sama.
 * 2. Cari alamat host terbaru (dititipkan host ke ntfy.sh) atau pakai url= yang tetap.
 * 3. Buka Edge/Chrome dalam mode aplikasi (jendela sendiri, tanpa address bar),
 *    dengan profil terpisah di %LOCALAPPDATA%\RemoteDesk supaya tidak mengganggu browser kantor.
 *
 * 4. Selama jendela RemoteDesk aktif, tombol yang biasanya dimakan Windows/browser
 *    (Windows, Alt+Tab, Alt+F4, Ctrl+W/T/N, Ctrl+Esc, Alt+Space) dicegat dengan hook
 *    keyboard biasa (tanpa admin) lalu diganti F13..F21; halaman web menerjemahkannya
 *    kembali dan mengirim tombol aslinya ke PC rumah. Jadi tidak perlu layar penuh.
 *
 * Decode video H.264 dikerjakan GPU lewat WebCodecs milik Edge, jadi exe ini sangat kecil.
 */
#define WIN32_LEAN_AND_MEAN
#ifndef UNICODE
#define UNICODE
#endif
#define _UNICODE
#include <windows.h>
#include <winhttp.h>
#include <shlobj.h>
#include <stdio.h>
#include <wchar.h>

#define APP L"RemoteDesk"

static wchar_t g_ini[MAX_PATH];

static void fail(const wchar_t *msg) {
    MessageBoxW(NULL, msg, APP, MB_ICONERROR | MB_OK);
    ExitProcess(1);
}

static void ini_get(const wchar_t *key, wchar_t *out, DWORD n) {
    GetPrivateProfileStringW(L"remotedesk", key, L"", out, n, g_ini);
    /* buang spasi di ujung */
    size_t len = wcslen(out);
    while (len && (out[len - 1] == L' ' || out[len - 1] == L'\t' || out[len - 1] == L'/')) out[--len] = 0;
}

static int file_exists(const wchar_t *p) {
    DWORD a = GetFileAttributesW(p);
    return a != INVALID_FILE_ATTRIBUTES && !(a & FILE_ATTRIBUTE_DIRECTORY);
}

/* Ambil pesan terakhir dari https://ntfy.sh/<topic>/raw?poll=1&since=latest */
static int fetch_url_from_ntfy(const wchar_t *server, const wchar_t *topic, wchar_t *out, DWORD n) {
    int ok = 0;
    wchar_t path[512];
    swprintf(path, 512, L"/%ls/raw?poll=1&since=latest", topic);
    HINTERNET s = WinHttpOpen(L"RemoteDesk/1.0", WINHTTP_ACCESS_TYPE_AUTOMATIC_PROXY,
                              WINHTTP_NO_PROXY_NAME, WINHTTP_NO_PROXY_BYPASS, 0);
    if (!s) /* Windows lama: pakai proxy default sistem */
        s = WinHttpOpen(L"RemoteDesk/1.0", WINHTTP_ACCESS_TYPE_DEFAULT_PROXY,
                        WINHTTP_NO_PROXY_NAME, WINHTTP_NO_PROXY_BYPASS, 0);
    if (!s) return 0;
    WinHttpSetTimeouts(s, 8000, 8000, 8000, 8000);
    HINTERNET c = WinHttpConnect(s, server, INTERNET_DEFAULT_HTTPS_PORT, 0);
    HINTERNET r = c ? WinHttpOpenRequest(c, L"GET", path, NULL, WINHTTP_NO_REFERER,
                                         WINHTTP_DEFAULT_ACCEPT_TYPES, WINHTTP_FLAG_SECURE) : NULL;
    if (r && WinHttpSendRequest(r, WINHTTP_NO_ADDITIONAL_HEADERS, 0, WINHTTP_NO_REQUEST_DATA, 0, 0, 0) &&
        WinHttpReceiveResponse(r, NULL)) {
        char buf[8192];
        DWORD total = 0, got = 0;
        while (total < sizeof(buf) - 1 &&
               WinHttpReadData(r, buf + total, (DWORD)(sizeof(buf) - 1 - total), &got) && got)
            total += got;
        buf[total] = 0;
        /* ambil baris terakhir yang berisi https:// */
        char *last = NULL, *p = buf;
        while ((p = strstr(p, "https://")) != NULL) { last = p; p += 8; }
        if (last) {
            char *e = last;
            while (*e && *e != '\r' && *e != '\n' && *e != ' ') e++;
            *e = 0;
            MultiByteToWideChar(CP_UTF8, 0, last, -1, out, (int)n);
            ok = 1;
        }
    }
    if (r) WinHttpCloseHandle(r);
    if (c) WinHttpCloseHandle(c);
    WinHttpCloseHandle(s);
    return ok;
}

static int find_browser(wchar_t *out, DWORD n) {
    const wchar_t *rel[] = {
        L"Microsoft\\Edge\\Application\\msedge.exe",
        L"Google\\Chrome\\Application\\chrome.exe",
        L"BraveSoftware\\Brave-Browser\\Application\\brave.exe",
    };
    const wchar_t *envs[] = { L"ProgramFiles(x86)", L"ProgramFiles", L"LOCALAPPDATA" };
    wchar_t base[MAX_PATH], cand[MAX_PATH];
    for (int i = 0; i < 3; i++)
        for (int j = 0; j < 3; j++) {
            if (!GetEnvironmentVariableW(envs[j], base, MAX_PATH)) continue;
            swprintf(cand, MAX_PATH, L"%ls\\%ls", base, rel[i]);
            if (file_exists(cand)) { wcsncpy(out, cand, n); return 1; }
        }
    return 0;
}

/* ---------------- pencegat keyboard ---------------- */
static BYTE g_sub[256];        /* tombol asli yang sedang ditahan -> tombol pengganti */

static int remote_focused(void) {
    HWND h = GetForegroundWindow();
    wchar_t t[64];
    if (!h || !GetWindowTextW(h, t, 64)) return 0;
    return wcsncmp(t, L"RemoteDesk - ", 13) == 0;   /* judul saat sudah tersambung */
}

static void inject(BYTE vk, int up) {
    INPUT in;
    ZeroMemory(&in, sizeof(in));
    in.type = INPUT_KEYBOARD;
    in.ki.wVk = vk;
    in.ki.wScan = (WORD)MapVirtualKeyW(vk, MAPVK_VK_TO_VSC);
    in.ki.dwFlags = up ? KEYEVENTF_KEYUP : 0;
    SendInput(1, &in, sizeof(in));
}

static BYTE substitute(DWORD vk) {
    int ctrl = (GetAsyncKeyState(VK_CONTROL) & 0x8000) != 0;
    int alt = (GetAsyncKeyState(VK_MENU) & 0x8000) != 0;
    switch (vk) {
    case VK_LWIN: return VK_F13;
    case VK_RWIN: return VK_F14;
    case VK_TAB: return (alt || ctrl) ? VK_F15 : 0;
    case VK_ESCAPE: return (alt || ctrl) ? VK_F16 : 0;
    case VK_F4: return alt ? VK_F17 : 0;
    case 'W': return ctrl ? VK_F18 : 0;
    case 'T': return ctrl ? VK_F19 : 0;
    case 'N': return ctrl ? VK_F20 : 0;
    case VK_SPACE: return alt ? VK_F21 : 0;
    }
    return 0;
}

static LRESULT CALLBACK kb_proc(int code, WPARAM wp, LPARAM lp) {
    if (code == HC_ACTION) {
        KBDLLHOOKSTRUCT *k = (KBDLLHOOKSTRUCT *)lp;
        if (!(k->flags & LLKHF_INJECTED) && k->vkCode < 256) {
            DWORD vk = k->vkCode;
            int up = (wp == WM_KEYUP || wp == WM_SYSKEYUP);
            if (g_sub[vk]) {                       /* tombol ini sedang diganti */
                BYTE s = g_sub[vk];
                if (up) g_sub[vk] = 0;
                inject(s, up);
                return 1;
            }
            if (!up && remote_focused()) {
                BYTE s = substitute(vk);
                if (s) { g_sub[vk] = s; inject(s, 0); return 1; }
            }
        }
    }
    return CallNextHookEx(NULL, code, wp, lp);
}

static BOOL CALLBACK find_win(HWND h, LPARAM lp) {
    wchar_t t[64];
    if (IsWindowVisible(h) && GetWindowTextW(h, t, 64) && wcsncmp(t, APP, 10) == 0) {
        *(int *)lp = 1;
        return FALSE;
    }
    return TRUE;
}

/* Tetap jalan (tanpa jendela) selama jendela RemoteDesk masih ada. */
static void run_key_hook(HINSTANCE hi) {
    HHOOK hook = SetWindowsHookExW(WH_KEYBOARD_LL, kb_proc, hi, 0);
    if (!hook) return;
    SetTimer(NULL, 0, 2000, NULL);
    DWORD start = GetTickCount();
    int misses = 0;
    MSG m;
    while (GetMessageW(&m, NULL, 0, 0) > 0) {
        if (m.message == WM_TIMER) {
            int found = 0;
            EnumWindows(find_win, (LPARAM)&found);
            if (found) misses = 0;
            else if (GetTickCount() - start > 30000 && ++misses >= 3) break;
        }
        DispatchMessageW(&m);
    }
    UnhookWindowsHookEx(hook);
}

int WINAPI wWinMain(HINSTANCE hi, HINSTANCE hp, PWSTR cmd, int show) {
    (void)hi; (void)hp; (void)cmd; (void)show;
    wchar_t exe[MAX_PATH], dir[MAX_PATH];
    GetModuleFileNameW(NULL, exe, MAX_PATH);
    wcscpy(dir, exe);
    wchar_t *slash = wcsrchr(dir, L'\\');
    if (slash) *slash = 0;
    swprintf(g_ini, MAX_PATH, L"%ls\\RemoteDesk.ini", dir);
    if (!file_exists(g_ini))
        fail(L"RemoteDesk.ini tidak ditemukan di folder yang sama dengan RemoteDesk.exe.");

    wchar_t url[1024] = L"", topic[256] = L"", ntfy[256] = L"", browser[MAX_PATH] = L"";
    ini_get(L"url", url, 1024);
    ini_get(L"topic", topic, 256);
    ini_get(L"ntfy_server", ntfy, 256);
    ini_get(L"browser", browser, MAX_PATH);
    if (!ntfy[0]) wcscpy(ntfy, L"ntfy.sh");

    if (!url[0]) {
        if (!topic[0])
            fail(L"Isi 'topic=' (dari host) atau 'url=' di RemoteDesk.ini.");
        if (!fetch_url_from_ntfy(ntfy, topic, url, 1024))
            fail(L"Tidak bisa mengambil alamat host dari ntfy.sh.\n\n"
                 L"Pastikan PC rumah menyala dan RemoteDesk host berjalan,\n"
                 L"atau isi 'url=' langsung di RemoteDesk.ini.");
    }

    if (!browser[0] && !find_browser(browser, MAX_PATH))
        fail(L"Edge/Chrome tidak ditemukan. Isi 'browser=' di RemoteDesk.ini dengan path msedge.exe/chrome.exe.");

    wchar_t profile[MAX_PATH], la[MAX_PATH];
    if (GetEnvironmentVariableW(L"LOCALAPPDATA", la, MAX_PATH))
        swprintf(profile, MAX_PATH, L"%ls\\RemoteDesk\\profile", la);
    else
        swprintf(profile, MAX_PATH, L"%ls\\profile", dir);

    wchar_t extra[1200] = L"";
    if (wcsncmp(url, L"http://", 7) == 0) /* koneksi LAN tanpa https: izinkan WebCodecs */
        swprintf(extra, 1200, L" --unsafely-treat-insecure-origin-as-secure=%ls", url);

    wchar_t cl[4096];
    swprintf(cl, 4096,
             L"\"%ls\" --app=%ls --user-data-dir=\"%ls\" --no-first-run --no-default-browser-check "
             L"--disable-background-timer-throttling --disable-renderer-backgrounding "
             L"--disable-backgrounding-occluded-windows --autoplay-policy=no-user-gesture-required "
             L"--disable-features=CalculateNativeWinOcclusion%ls",
             browser, url, profile, extra);

    /* satu pencegat saja walau exe dibuka berkali-kali */
    HANDLE mtx = CreateMutexW(NULL, TRUE, L"Local\\RemoteDeskKeyHook");
    int first = mtx && GetLastError() != ERROR_ALREADY_EXISTS;
    wchar_t hookopt[16] = L"";
    ini_get(L"keyhook", hookopt, 16);

    STARTUPINFOW si = { sizeof(si) };
    PROCESS_INFORMATION pi;
    if (!CreateProcessW(NULL, cl, NULL, NULL, FALSE, 0, NULL, NULL, &si, &pi))
        fail(L"Gagal membuka browser.");
    CloseHandle(pi.hThread);
    CloseHandle(pi.hProcess);
    if (first && hookopt[0] != L'0') run_key_hook(hi);
    return 0;
}
