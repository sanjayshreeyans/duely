# Packaging Duely for macOS and Windows

These launchers are written but have not been run as packaged apps yet. Nothing here
downloads anything: every binary is supplied by the person building or installing.

## What every launcher does

1. Finds `<home>`: `GRADEBOOK_HOME`, else `~/Library/Application Support/Duely` (macOS)
   or `%LOCALAPPDATA%\Duely` (Windows). Same rule as `scripts/platform_utils.app_home()`.
2. If a dashboard already answers on `127.0.0.1:8787`, it only opens the page.
3. Otherwise it runs `uv run --python <pinned> <home>/run.py --port 8787 --open` with
   `APP_AUTOQUIT=1`. `--open` opens the default browser. The server stops itself a few
   seconds after the last dashboard tab closes.
4. If `<home>/weights.txt` exists, its first line is passed as `--weights` (the path to
   `uark_weights.json`). Otherwise the server searches from `<home>`.
5. Output goes to `<home>/logs/launcher.log`.

The pinned Python is `3.13.13`, set in `build_macos_app.sh` and `windows/Duely.cmd`.
Change it in both places at once. uv installs that Python the first time if it is missing.

## On-disk layout (written by `scripts/updater.py`)

```
<home>/versions/<v>/   unpacked releases: VERSION, scripts/, assets/
<home>/current.txt     one line, "<v>": the version run.py starts
<home>/previous.txt    one line: the version `updater.py rollback` goes back to
<home>/run.py          stable entry point, copied from the release's scripts/run.py
<home>/bin/            Windows only: uv.exe, Duely.cmd, Duely.exe
<home>/weights.txt     optional: path to uark_weights.json
```

Pointer files are used, not symlinks, because Windows lets only admins (or Developer Mode)
create symlinks. The grade data does not live here on macOS: it stays in
`~/.local/share/uark-grades` and `~/.cache/uark-grades` unless `GRADEBOOK_HOME` is set.

## macOS: `build_macos_app.sh`

```
tools/packaging/build_macos_app.sh --uv "$(command -v uv)" --release /path/to/unpacked-release --out dist
```

The script copies the given `uv` binary into `Duely.app/Contents/Resources/uv`. On the
first launch it copies the bundled release into `<home>` if `<home>/current.txt` does not
exist yet. After that, only the signed updater changes `<home>`. The bundle gets an ad-hoc
signature. To give it to someone else, sign and notarize it with a Developer ID.

## Windows: `windows/`

- `Duely.cmd`: the launcher (steps 1 to 5 above).
- `Duely.exe`: a native Windows app (GUI, so no console window, with the Duely icon) that
  starts `Duely.cmd` hidden and exits. Source `duely_launcher.c`; built for x64 and arm64 by
  `build_exe.sh VERSION [OUT]`, which cross-compiles with Zig 0.14 through uvx (works on a
  Mac). The icon goes in through a `.res` written by `make_res.py`, because Zig's resource
  compiler does not link on recent macOS. The Start Menu and Desktop shortcuts point at it.
- `install.ps1`: checks uv.exe against its checksum, installs the release on the first
  run, copies the launchers to `<home>\bin`, and creates the Start Menu shortcut. It needs
  no admin rights.

```
powershell -ExecutionPolicy Bypass -File install.ps1 -UvExe C:\dl\uv.exe -UvSha256 <hex> -Release C:\dl\duely-1.0 [-Weights C:\path\uark_weights.json]
```

### Getting uv.exe (pinned version and published checksum)

Pin the same uv version the Mac build uses: **uv 0.11.16**. The person who packages the
app does these steps by hand. The tools here never fetch anything.

1. From the uv GitHub releases page for tag `0.11.16` (publisher: astral-sh), download
   `uv-x86_64-pc-windows-msvc.zip` and the matching
   `uv-x86_64-pc-windows-msvc.zip.sha256`. For ARM PCs, use the `aarch64-pc-windows-msvc`
   files instead.
2. Check the zip: `Get-FileHash -Algorithm SHA256 uv-x86_64-pc-windows-msvc.zip`. It must
   equal the hex value in the `.sha256` file. If it does not, stop.
3. Unzip it. Record `Get-FileHash -Algorithm SHA256 uv.exe` in the release notes, and pass
   that value to `install.ps1 -UvSha256`. `install.ps1` refuses a uv.exe whose hash does
   not match.

To move to a newer uv, repeat these steps and update this section.

## What a release zip must contain

`updater.py` refuses a zip that is missing any of these:

- `VERSION`: one line, digits and dots only (for example `1.4` or `2026.11.28`). It must
  equal the manifest's `version`.
- `scripts/dashboard_server.py`: the update is test-started from this file on a spare port.
  It must serve a page that contains "Duely".
- `scripts/run.py`: copied to `<home>/run.py` on install. Its PEP 723 dependency list must
  cover everything the server imports, because `uv run` reads the list from `run.py`.
- `scripts/platform_utils.py`, plus the other `scripts/*.py` and `dashboard.html`.
- `assets/`.

The zip must not contain symlinks, absolute paths, `..`, backslashes or `:` in entry names.
`updater.py` rejects all of these.

## Not tested

None of this has run on Windows. The untested parts are `Duely.exe`, `Duely.cmd`,
`install.ps1`, the shortcut, the `msvcrt` lock, the `GetProcessMemoryInfo` call,
`tasklist`, the `os.replace` retry loop, and `/api/restart` through `os.execv` (Windows
emulates `execv`: it starts a new process and the old one exits). The macOS `.app` has
been built and runs daily on the publisher's Mac. Only the Python parts are covered by `tests/test_portable.py`.
