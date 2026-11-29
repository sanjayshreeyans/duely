/* Duely.exe: the Windows launcher. A GUI-subsystem program (no console window) that starts
 * Duely.cmd, which sits next to it, hidden, and exits at once. All the real logic stays in
 * Duely.cmd (one place to read and fix); this file only exists so Windows sees a normal app:
 * a proper .exe with an icon and version info, instead of wscript running a .vbs script.
 *
 * Build (cross-compiles from macOS or Linux): tools/packaging/windows/build_exe.sh
 */
#define WIN32_LEAN_AND_MEAN
#include <windows.h>
#include <wchar.h>

int WINAPI wWinMain(HINSTANCE inst, HINSTANCE prev, PWSTR args, int show) {
    (void)inst; (void)prev; (void)args; (void)show;
    wchar_t dir[MAX_PATH], cmd[MAX_PATH * 2 + 64], comspec[MAX_PATH];
    DWORD n = GetModuleFileNameW(NULL, dir, MAX_PATH);
    if (n == 0 || n >= MAX_PATH) return 1;
    wchar_t *slash = wcsrchr(dir, L'\\');
    if (!slash) return 1;
    *slash = L'\0';                                   /* the folder Duely.exe is in */

    if (!GetEnvironmentVariableW(L"ComSpec", comspec, MAX_PATH))
        wcscpy(comspec, L"C:\\Windows\\System32\\cmd.exe");
    /* cmd /c ""<dir>\Duely.cmd"": cmd strips the outer quotes, so spaces in the path survive */
    if (_snwprintf(cmd, sizeof cmd / sizeof cmd[0], L"\"%ls\" /c \"\"%ls\\Duely.cmd\"\"", comspec, dir) < 0)
        return 1;

    STARTUPINFOW si; PROCESS_INFORMATION pi;
    ZeroMemory(&si, sizeof si); si.cb = sizeof si;
    si.dwFlags = STARTF_USESHOWWINDOW; si.wShowWindow = SW_HIDE;
    if (!CreateProcessW(NULL, cmd, NULL, NULL, FALSE, CREATE_NO_WINDOW, NULL, dir, &si, &pi)) {
        MessageBoxW(NULL, L"Duely could not start. Run install.ps1 again.", L"Duely", MB_ICONERROR);
        return 1;
    }
    CloseHandle(pi.hThread); CloseHandle(pi.hProcess);
    return 0;
}
