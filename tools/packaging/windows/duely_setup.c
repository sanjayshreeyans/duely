/* DuelySetup.exe: the one-click Windows installer. Double-click, wait, Duely opens.
 *
 * Everything it installs travels inside this one file: build_setup.py appends a zip to the
 * compiled program, followed by a 16-byte trailer (8-byte little-endian zip size, then
 * "DUELYPK1"). Nothing is downloaded while installing except Python itself (uv fetches it
 * once, the same as the Mac app). No admin rights: it installs for the current user only.
 *
 * What it does, the same layout updater.py and install.ps1 use (%LOCALAPPDATA%\Duely):
 *   bin\uv.exe, bin\Duely.exe, bin\Duely.cmd   (x64 or ARM64 build, chosen for this PC)
 *   versions\<v>\, run.py, current.txt          (only when this version is newer than what
 *                                                is installed: auto-updates are never undone)
 *   bin\uninstall.exe                           (this program without the zip)
 *   Start Menu + Desktop shortcuts, an "Installed apps" entry, then it gets Python ready
 *   and opens Duely.
 * "uninstall.exe /uninstall" (what Windows' Installed apps runs) removes it again.
 *
 * Build (cross-compiles on a Mac): tools/packaging/windows/build_setup.py
 */
#define WIN32_LEAN_AND_MEAN
#define COBJMACROS
#include <winsock2.h>
#include <windows.h>
#include <commctrl.h>
#include <shlobj.h>
#include <shobjidl.h>
#include <shellapi.h>
#include <objbase.h>
#include <wchar.h>
#include <stdio.h>

#define MAGIC "DUELYPK1"
#define PY_VERSION L"3.13.13"
#define PORT 8787
#define UNINSTALL_KEY L"Software\\Microsoft\\Windows\\CurrentVersion\\Uninstall\\Duely"

static HWND g_win, g_text, g_bar;
static wchar_t g_self[MAX_PATH], g_home[MAX_PATH], g_tmp[MAX_PATH];
static wchar_t g_error[512];
static int g_scale = 1;

/* ------------------------------------------------------------------ small helpers */

static void status(const wchar_t *text) { if (g_text) SendMessageW(g_text, WM_SETTEXT, 0, (LPARAM)text); }

static int fail(const wchar_t *what) {
    DWORD e = GetLastError();
    _snwprintf(g_error, 512, L"%ls (error %lu)", what, (unsigned long)e);
    return 0;
}

static int exists(const wchar_t *p) { return GetFileAttributesW(p) != INVALID_FILE_ATTRIBUTES; }

static void join(wchar_t *out, const wchar_t *a, const wchar_t *b) { _snwprintf(out, MAX_PATH, L"%ls\\%ls", a, b); out[MAX_PATH - 1] = 0; }

/* Run a program hidden, wait up to `ms`, return its exit code (or -1). */
static int run_hidden(wchar_t *cmdline, const wchar_t *cwd, DWORD ms) {
    STARTUPINFOW si; PROCESS_INFORMATION pi; DWORD code = (DWORD)-1;
    ZeroMemory(&si, sizeof si); si.cb = sizeof si;
    si.dwFlags = STARTF_USESHOWWINDOW; si.wShowWindow = SW_HIDE;
    if (!CreateProcessW(NULL, cmdline, NULL, NULL, FALSE, CREATE_NO_WINDOW, NULL, cwd, &si, &pi)) return -1;
    if (WaitForSingleObject(pi.hProcess, ms) == WAIT_TIMEOUT) { TerminateProcess(pi.hProcess, 1); }
    GetExitCodeProcess(pi.hProcess, &code);
    CloseHandle(pi.hThread); CloseHandle(pi.hProcess);
    return (int)code;
}

/* Recursive delete / copy through the shell (handles folders; no UI). Paths need "\0\0". */
static int shell_op(UINT op, const wchar_t *from, const wchar_t *to) {
    static wchar_t f[MAX_PATH + 2], t[MAX_PATH + 2];
    ZeroMemory(f, sizeof f); ZeroMemory(t, sizeof t);
    wcsncpy(f, from, MAX_PATH); if (to) wcsncpy(t, to, MAX_PATH);
    SHFILEOPSTRUCTW s; ZeroMemory(&s, sizeof s);
    s.wFunc = op; s.pFrom = f; s.pTo = to ? t : NULL;
    s.fFlags = FOF_NO_UI | FOF_NOCONFIRMMKDIR;
    return SHFileOperationW(&s) == 0 && !s.fAnyOperationsAborted;
}
static void remove_tree(const wchar_t *p) { if (exists(p)) shell_op(FO_DELETE, p, NULL); }

static int write_text(const wchar_t *path, const char *text) {   /* write, then rename over */
    wchar_t tmp[MAX_PATH]; _snwprintf(tmp, MAX_PATH, L"%ls.%lu.tmp", path, (unsigned long)GetCurrentProcessId());
    HANDLE h = CreateFileW(tmp, GENERIC_WRITE, 0, NULL, CREATE_ALWAYS, FILE_ATTRIBUTE_NORMAL, NULL);
    if (h == INVALID_HANDLE_VALUE) return 0;
    DWORD n; BOOL ok = WriteFile(h, text, (DWORD)strlen(text), &n, NULL); CloseHandle(h);
    return ok && MoveFileExW(tmp, path, MOVEFILE_REPLACE_EXISTING);
}

static int read_line(const wchar_t *path, char *out, int size) {
    out[0] = 0;
    HANDLE h = CreateFileW(path, GENERIC_READ, FILE_SHARE_READ, NULL, OPEN_EXISTING, 0, NULL);
    if (h == INVALID_HANDLE_VALUE) return 0;
    DWORD n = 0; ReadFile(h, out, size - 1, &n, NULL); CloseHandle(h);
    out[n] = 0;
    for (char *c = out; *c; c++) if (*c == '\r' || *c == '\n' || *c == ' ') { *c = 0; break; }
    return out[0] != 0;
}

/* Same rule as updater._valid_name: 1-4 dot-separated numbers. Compares a with b. */
static int valid_version(const char *v) {
    int parts = 0, digits = 0;
    for (const char *c = v; ; c++) {
        if (*c >= '0' && *c <= '9') { if (++digits > 9) return 0; continue; }
        if ((*c == '.' || *c == 0) && digits) { parts++; digits = 0; if (!*c) break; continue; }
        return 0;
    }
    return parts >= 1 && parts <= 4;
}
static int vercmp(const char *a, const char *b) {
    while (*a || *b) {
        long x = strtol(a, (char **)&a, 10), y = strtol(b, (char **)&b, 10);
        if (x != y) return x < y ? -1 : 1;
        if (*a == '.') a++;
        if (*b == '.') b++;
    }
    return 0;
}

/* Is a Duely server answering on its port? (It quits by itself after its last tab closes.) */
static int duely_running(void) {
    WSADATA w; if (WSAStartup(MAKEWORD(2, 2), &w)) return 0;
    SOCKET s = socket(AF_INET, SOCK_STREAM, IPPROTO_TCP); int up = 0;
    if (s != INVALID_SOCKET) {
        struct sockaddr_in a; ZeroMemory(&a, sizeof a);
        a.sin_family = AF_INET; a.sin_port = htons(PORT); a.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
        up = connect(s, (struct sockaddr *)&a, sizeof a) == 0;
        closesocket(s);
    }
    WSACleanup();
    return up;
}
static int wait_until_closed(HWND owner) {
    while (duely_running()) {
        if (MessageBoxW(owner, L"Duely is open. Close its browser tab, wait a few seconds, then click Retry.",
                        L"Duely", MB_RETRYCANCEL | MB_ICONINFORMATION) != IDRETRY) return 0;
        for (int i = 0; i < 20 && duely_running(); i++) Sleep(500);
    }
    return 1;
}

static int is_arm64(void) {
    typedef BOOL (WINAPI *fn)(HANDLE, USHORT *, USHORT *);
    fn f = (fn)(void *)GetProcAddress(GetModuleHandleW(L"kernel32.dll"), "IsWow64Process2");
    USHORT proc = 0, native = 0;
    return f && f(GetCurrentProcess(), &proc, &native) && native == 0xAA64;   /* IMAGE_FILE_MACHINE_ARM64 */
}

static int known_folder(REFKNOWNFOLDERID id, wchar_t *out) {
    PWSTR p = NULL;
    if (FAILED(SHGetKnownFolderPath(id, 0, NULL, &p))) return 0;
    wcsncpy(out, p, MAX_PATH - 1); out[MAX_PATH - 1] = 0; CoTaskMemFree(p);
    return 1;
}

static void shortcut(REFKNOWNFOLDERID where, const wchar_t *exe) {
    wchar_t dir[MAX_PATH], lnk[MAX_PATH], bin[MAX_PATH];
    if (!known_folder(where, dir)) return;
    join(lnk, dir, L"Duely.lnk"); join(bin, g_home, L"bin");
    IShellLinkW *sl = NULL; IPersistFile *pf = NULL;
    if (FAILED(CoCreateInstance(&CLSID_ShellLink, NULL, CLSCTX_INPROC_SERVER, &IID_IShellLinkW, (void **)&sl))) return;
    IShellLinkW_SetPath(sl, exe);
    IShellLinkW_SetWorkingDirectory(sl, g_home);
    IShellLinkW_SetIconLocation(sl, exe, 0);
    IShellLinkW_SetDescription(sl, L"Duely: your real grades and everything due");
    if (SUCCEEDED(IShellLinkW_QueryInterface(sl, &IID_IPersistFile, (void **)&pf))) {
        IPersistFile_Save(pf, lnk, TRUE); IPersistFile_Release(pf);
    }
    IShellLinkW_Release(sl);
}
static void remove_shortcuts(void) {
    wchar_t dir[MAX_PATH], lnk[MAX_PATH];
    if (known_folder(&FOLDERID_Programs, dir)) { join(lnk, dir, L"Duely.lnk"); DeleteFileW(lnk); }
    if (known_folder(&FOLDERID_Desktop, dir)) { join(lnk, dir, L"Duely.lnk"); DeleteFileW(lnk); }
}

/* ------------------------------------------------------------------ the payload */

/* Size of this program without the appended zip (0 if there is none), and the zip's size. */
static int payload_info(HANDLE h, LONGLONG *stub, LONGLONG *zip) {
    LARGE_INTEGER size; char tail[16]; DWORD n;
    if (!GetFileSizeEx(h, &size) || size.QuadPart < 16) return 0;
    LARGE_INTEGER at; at.QuadPart = size.QuadPart - 16;
    if (!SetFilePointerEx(h, at, NULL, FILE_BEGIN) || !ReadFile(h, tail, 16, &n, NULL) || n != 16) return 0;
    if (memcmp(tail + 8, MAGIC, 8) != 0) return 0;
    LONGLONG len; memcpy(&len, tail, 8);
    if (len <= 0 || len > size.QuadPart - 16) return 0;
    *zip = len; *stub = size.QuadPart - 16 - len;
    return 1;
}

/* Copy `len` bytes from `h` at `from` into a new file. */
static int copy_range(HANDLE h, LONGLONG from, LONGLONG len, const wchar_t *to) {
    HANDLE o = CreateFileW(to, GENERIC_WRITE, 0, NULL, CREATE_ALWAYS, FILE_ATTRIBUTE_NORMAL, NULL);
    if (o == INVALID_HANDLE_VALUE) return 0;
    static char buf[1 << 20]; LARGE_INTEGER at; at.QuadPart = from; int ok = SetFilePointerEx(h, at, NULL, FILE_BEGIN);
    while (ok && len > 0) {
        DWORD want = len > (LONGLONG)sizeof buf ? (DWORD)sizeof buf : (DWORD)len, got = 0, put = 0;
        ok = ReadFile(h, buf, want, &got, NULL) && got == want && WriteFile(o, buf, got, &put, NULL) && put == got;
        len -= got;
    }
    CloseHandle(o);
    return ok;
}

/* ------------------------------------------------------------------ install */

static int install(void) {
    wchar_t p[MAX_PATH], q[MAX_PATH], bin[MAX_PATH], zip[MAX_PATH], x[MAX_PATH], cmd[MAX_PATH * 3];
    char version[32], current[32];
    const wchar_t *arch = is_arm64() ? L"arm64" : L"x64";

    status(L"Unpacking Duely…");
    HANDLE self = CreateFileW(g_self, GENERIC_READ, FILE_SHARE_READ, NULL, OPEN_EXISTING, 0, NULL);
    if (self == INVALID_HANDLE_VALUE) return fail(L"Couldn't read the installer file");
    LONGLONG stub = 0, len = 0;
    if (!payload_info(self, &stub, &len)) { CloseHandle(self); return fail(L"This installer is incomplete. Download it again"); }
    join(zip, g_tmp, L"payload.zip"); join(x, g_tmp, L"x");
    CreateDirectoryW(g_tmp, NULL); CreateDirectoryW(x, NULL);
    int ok = copy_range(self, stub + 0, len, zip);
    if (!ok) { CloseHandle(self); return fail(L"Couldn't unpack (is the disk full?)"); }

    /* tar.exe ships with Windows 10 (1803) and later and reads zip files */
    wchar_t sys[MAX_PATH]; GetSystemDirectoryW(sys, MAX_PATH);
    _snwprintf(cmd, sizeof cmd / sizeof cmd[0], L"\"%ls\\tar.exe\" -xf \"%ls\" -C \"%ls\"", sys, zip, x);
    if (run_hidden(cmd, g_tmp, 5 * 60 * 1000) != 0) { CloseHandle(self); return fail(L"Couldn't unpack. Duely needs Windows 10 (version 1803) or later"); }

    _snwprintf(p, MAX_PATH, L"%ls\\common\\release\\VERSION", x);
    if (!read_line(p, version, sizeof version) || !valid_version(version)) { CloseHandle(self); return fail(L"The installer's version file is damaged"); }

    status(L"Installing Duely…");
    /* Renamed from Gradebook: move an old install once, before anything is created here. */
    wchar_t local[MAX_PATH], legacy[MAX_PATH];
    known_folder(&FOLDERID_LocalAppData, local);
    join(legacy, local, L"Gradebook"); join(q, legacy, L"current.txt");
    if (!exists(g_home) && exists(q)) MoveFileW(legacy, g_home);
    join(bin, g_home, L"bin");
    CreateDirectoryW(g_home, NULL); CreateDirectoryW(bin, NULL);
    join(p, g_home, L"versions"); CreateDirectoryW(p, NULL);
    join(p, g_home, L"logs"); CreateDirectoryW(p, NULL);

    /* bin: uv and the launcher for this PC's processor, Duely.cmd, and the uninstaller */
    static const wchar_t *files[][2] = { {L"uv.exe", L"uv.exe"}, {L"Duely.exe", L"Duely.exe"} };
    for (int i = 0; i < 2; i++) {
        _snwprintf(p, MAX_PATH, L"%ls\\%ls\\%ls", x, arch, files[i][0]); join(q, bin, files[i][1]);
        if (!CopyFileW(p, q, FALSE)) { CloseHandle(self); return fail(L"Couldn't copy Duely's files (is Duely still open?)"); }
    }
    _snwprintf(p, MAX_PATH, L"%ls\\common\\Duely.cmd", x); join(q, bin, L"Duely.cmd");
    if (!CopyFileW(p, q, FALSE)) { CloseHandle(self); return fail(L"Couldn't copy Duely.cmd"); }
    join(q, bin, L"uninstall.exe");
    ok = copy_range(self, 0, stub, q);
    CloseHandle(self);
    if (!ok) return fail(L"Couldn't write the uninstaller");

    /* the app itself: only if this version is newer than the installed one */
    join(p, g_home, L"current.txt");
    int have = read_line(p, current, sizeof current) && valid_version(current);
    if (!have || vercmp(version, current) > 0) {
        wchar_t wv[32], dest[MAX_PATH], src[MAX_PATH], run[MAX_PATH];
        MultiByteToWideChar(CP_UTF8, 0, version, -1, wv, 32);
        _snwprintf(dest, MAX_PATH, L"%ls\\versions\\%ls", g_home, wv);
        _snwprintf(src, MAX_PATH, L"%ls\\common\\release", x);
        remove_tree(dest);
        if (!MoveFileW(src, dest) && !shell_op(FO_COPY, src, dest)) return fail(L"Couldn't install this version");
        _snwprintf(src, MAX_PATH, L"%ls\\scripts\\run.py", dest); join(run, g_home, L"run.py.new");
        join(q, g_home, L"run.py");
        if (!CopyFileW(src, run, FALSE) || !MoveFileExW(run, q, MOVEFILE_REPLACE_EXISTING)) return fail(L"Couldn't install run.py");
        char line[40];
        if (have) { snprintf(line, sizeof line, "%s\n", current); join(q, g_home, L"previous.txt"); write_text(q, line); }
        snprintf(line, sizeof line, "%s\n", version);
        if (!write_text(p, line)) return fail(L"Couldn't write current.txt");
    }

    /* shortcuts and the "Installed apps" entry (current user only: no admin rights) */
    wchar_t exe[MAX_PATH], unin[MAX_PATH], wv[32];
    join(exe, bin, L"Duely.exe");
    shortcut(&FOLDERID_Programs, exe);
    shortcut(&FOLDERID_Desktop, exe);
    MultiByteToWideChar(CP_UTF8, 0, have && vercmp(version, current) < 0 ? current : version, -1, wv, 32);
    _snwprintf(unin, MAX_PATH, L"\"%ls\\uninstall.exe\" /uninstall", bin);
    HKEY k;
    if (RegCreateKeyExW(HKEY_CURRENT_USER, UNINSTALL_KEY, 0, NULL, 0, KEY_WRITE, NULL, &k, NULL) == ERROR_SUCCESS) {
        DWORD one = 1, size_kb = 160 * 1024;
        RegSetValueExW(k, L"DisplayName", 0, REG_SZ, (const BYTE *)L"Duely", 12);
        RegSetValueExW(k, L"DisplayVersion", 0, REG_SZ, (const BYTE *)wv, (DWORD)((wcslen(wv) + 1) * 2));
        RegSetValueExW(k, L"Publisher", 0, REG_SZ, (const BYTE *)L"Duely (open source)", 40);
        RegSetValueExW(k, L"DisplayIcon", 0, REG_SZ, (const BYTE *)exe, (DWORD)((wcslen(exe) + 1) * 2));
        RegSetValueExW(k, L"InstallLocation", 0, REG_SZ, (const BYTE *)g_home, (DWORD)((wcslen(g_home) + 1) * 2));
        RegSetValueExW(k, L"UninstallString", 0, REG_SZ, (const BYTE *)unin, (DWORD)((wcslen(unin) + 1) * 2));
        RegSetValueExW(k, L"NoModify", 0, REG_DWORD, (const BYTE *)&one, 4);
        RegSetValueExW(k, L"NoRepair", 0, REG_DWORD, (const BYTE *)&one, 4);
        RegSetValueExW(k, L"EstimatedSize", 0, REG_DWORD, (const BYTE *)&size_kb, 4);
        RegCloseKey(k);
    }

    /* Python and Duely's two packages, once, now instead of on the first click. If this
       fails (offline), Duely's first start does it instead. */
    status(L"Getting Python ready (one time, about a minute)…");
    join(q, bin, L"uv.exe");
    _snwprintf(cmd, sizeof cmd / sizeof cmd[0], L"\"%ls\" python install %ls", q, PY_VERSION);
    run_hidden(cmd, g_home, 5 * 60 * 1000);
    status(L"Almost done…");
    _snwprintf(cmd, sizeof cmd / sizeof cmd[0], L"\"%ls\" sync --quiet --script \"%ls\\run.py\" --python %ls", q, g_home, PY_VERSION);
    run_hidden(cmd, g_home, 5 * 60 * 1000);

    status(L"Opening Duely…");
    remove_tree(g_tmp);
    ShellExecuteW(NULL, L"open", exe, NULL, bin, SW_SHOWNORMAL);
    return 1;
}

/* ------------------------------------------------------------------ uninstall */

static int uninstall(void) {
    if (MessageBoxW(NULL, L"Remove Duely from this PC?", L"Uninstall Duely", MB_YESNO | MB_ICONQUESTION) != IDYES) return 0;
    if (!wait_until_closed(NULL)) return 0;
    int all = MessageBoxW(NULL,
        L"Also delete your Duely data?\n\nYes: delete everything, including your Blackboard sign-in and grade history.\n"
        L"No: keep them, so they are still there if you install Duely again.",
        L"Uninstall Duely", MB_YESNO | MB_ICONQUESTION | MB_DEFBUTTON2) == IDYES;
    remove_shortcuts();
    RegDeleteKeyW(HKEY_CURRENT_USER, UNINSTALL_KEY);
    wchar_t p[MAX_PATH], cmd[MAX_PATH * 3], comspec[MAX_PATH];
    static const wchar_t *app[] = { L"versions", L"run.py", L"current.txt", L"previous.txt", L"logs" };
    for (int i = 0; i < 5; i++) { join(p, g_home, app[i]); remove_tree(p); }
    if (!GetEnvironmentVariableW(L"ComSpec", comspec, MAX_PATH)) wcscpy(comspec, L"cmd.exe");
    /* This program runs from bin, so a hidden cmd removes bin (or everything) once it exits. */
    _snwprintf(cmd, sizeof cmd / sizeof cmd[0], L"\"%ls\" /c ping -n 3 127.0.0.1 >nul & rmdir /s /q \"%ls%ls\"",
               comspec, g_home, all ? L"" : L"\\bin");
    STARTUPINFOW si; PROCESS_INFORMATION pi; ZeroMemory(&si, sizeof si); si.cb = sizeof si;
    si.dwFlags = STARTF_USESHOWWINDOW; si.wShowWindow = SW_HIDE;
    wchar_t tmp[MAX_PATH]; GetTempPathW(MAX_PATH, tmp);
    if (CreateProcessW(NULL, cmd, NULL, NULL, FALSE, CREATE_NO_WINDOW, NULL, tmp, &si, &pi)) { CloseHandle(pi.hThread); CloseHandle(pi.hProcess); }
    MessageBoxW(NULL, all ? L"Duely has been removed." : L"Duely has been removed. Your data was kept.", L"Duely", MB_ICONINFORMATION);
    return 1;
}

/* ------------------------------------------------------------------ the window */

static DWORD WINAPI worker(LPVOID arg) {
    (void)arg;
    CoInitializeEx(NULL, COINIT_APARTMENTTHREADED);
    int ok = install();
    CoUninitialize();
    PostMessageW(g_win, WM_APP, ok, 0);
    return 0;
}

static LRESULT CALLBACK wndproc(HWND h, UINT m, WPARAM w, LPARAM l) {
    switch (m) {
    case WM_APP:
        if (!w) {
            wchar_t msg[700];
            _snwprintf(msg, 700, L"Duely couldn't be installed.\n\n%ls", g_error[0] ? g_error : L"Unknown error");
            ShowWindow(h, SW_HIDE);
            MessageBoxW(NULL, msg, L"Duely", MB_ICONERROR);
            remove_tree(g_tmp);
        }
        DestroyWindow(h);
        return 0;
    case WM_CLOSE:
        return 0;                              /* no closing halfway through an install */
    case WM_DESTROY:
        PostQuitMessage(0);
        return 0;
    }
    return DefWindowProcW(h, m, w, l);
}

int WINAPI wWinMain(HINSTANCE inst, HINSTANCE prev, PWSTR args, int show) {
    (void)prev; (void)show;
    wchar_t local[MAX_PATH];
    CoInitializeEx(NULL, COINIT_APARTMENTTHREADED);
    if (!GetModuleFileNameW(NULL, g_self, MAX_PATH) || !known_folder(&FOLDERID_LocalAppData, local)) return 1;
    wchar_t env[MAX_PATH];
    if (GetEnvironmentVariableW(L"GRADEBOOK_HOME", env, MAX_PATH)) wcscpy(g_home, env);   /* tests */
    else join(g_home, local, L"Duely");
    if (args && wcsstr(args, L"/uninstall")) return uninstall() ? 0 : 1;

    wchar_t tmp[MAX_PATH]; GetTempPathW(MAX_PATH, tmp);
    _snwprintf(g_tmp, MAX_PATH, L"%lsDuelySetup-%lu", tmp, (unsigned long)GetCurrentProcessId());
    if (!wait_until_closed(NULL)) return 1;

    INITCOMMONCONTROLSEX icc = { sizeof icc, ICC_PROGRESS_CLASS };
    InitCommonControlsEx(&icc);
    HDC dc = GetDC(NULL); g_scale = GetDeviceCaps(dc, LOGPIXELSX); ReleaseDC(NULL, dc);
#define S(v) MulDiv((v), g_scale, 96)
    WNDCLASSW wc; ZeroMemory(&wc, sizeof wc);
    wc.lpfnWndProc = wndproc; wc.hInstance = inst; wc.lpszClassName = L"DuelySetup";
    wc.hIcon = LoadIconW(inst, MAKEINTRESOURCEW(1)); wc.hCursor = LoadCursor(NULL, IDC_ARROW);
    wc.hbrBackground = (HBRUSH)(COLOR_WINDOW + 1);
    RegisterClassW(&wc);
    DWORD style = WS_CAPTION | WS_SYSMENU | WS_MINIMIZEBOX;
    RECT r = { 0, 0, S(420), S(120) }; AdjustWindowRect(&r, style, FALSE);
    int ww = r.right - r.left, wh = r.bottom - r.top;
    g_win = CreateWindowW(L"DuelySetup", L"Installing Duely", style,
                          (GetSystemMetrics(SM_CXSCREEN) - ww) / 2, (GetSystemMetrics(SM_CYSCREEN) - wh) / 2,
                          ww, wh, NULL, NULL, inst, NULL);
    NONCLIENTMETRICSW ncm; ncm.cbSize = sizeof ncm;
    SystemParametersInfoW(SPI_GETNONCLIENTMETRICS, sizeof ncm, &ncm, 0);
    HFONT font = CreateFontIndirectW(&ncm.lfMessageFont);
    g_text = CreateWindowW(L"STATIC", L"Starting…", WS_CHILD | WS_VISIBLE, S(24), S(28), S(372), S(24), g_win, NULL, inst, NULL);
    SendMessageW(g_text, WM_SETFONT, (WPARAM)font, TRUE);
    g_bar = CreateWindowW(PROGRESS_CLASSW, NULL, WS_CHILD | WS_VISIBLE | PBS_MARQUEE, S(24), S(62), S(372), S(16), g_win, NULL, inst, NULL);
    SendMessageW(g_bar, PBM_SETMARQUEE, TRUE, 30);
    ShowWindow(g_win, SW_SHOWNORMAL); UpdateWindow(g_win);

    HANDLE t = CreateThread(NULL, 0, worker, NULL, 0, NULL);
    if (t) CloseHandle(t);
    MSG msg;
    while (GetMessageW(&msg, NULL, 0, 0) > 0) { TranslateMessage(&msg); DispatchMessageW(&msg); }
    return 0;
}
