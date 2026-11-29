@echo off
rem Duely launcher for Windows. Normally started hidden by Duely.exe (Start Menu).
rem Runs <home>\run.py with the bundled uv on a pinned Python, opens the default browser;
rem the server stops itself a few seconds after the last dashboard tab closes (APP_AUTOQUIT=1).
setlocal EnableExtensions
set "PY_VERSION=3.13.13"
set "PORT=8787"
if defined GRADEBOOK_HOME (set "GB_HOME=%GRADEBOOK_HOME%") else (set "GB_HOME=%LOCALAPPDATA%\Duely")
set "UV=%GB_HOME%\bin\uv.exe"
set "URL=http://127.0.0.1:%PORT%"
rem Renamed from Gradebook: move the old folder once, before anything is created here and
rem never while a server started from the old folder is still running.
if not defined GRADEBOOK_HOME if not exist "%GB_HOME%" if exist "%LOCALAPPDATA%\Gradebook\current.txt" (
  curl.exe -fsS -m 2 "%URL%/api/hello" >nul 2>&1
  if errorlevel 1 move "%LOCALAPPDATA%\Gradebook" "%GB_HOME%" >nul
)
if not exist "%GB_HOME%\logs" mkdir "%GB_HOME%\logs"
set "LOG=%GB_HOME%\logs\launcher.log"

if not exist "%UV%" (
  echo %DATE% %TIME% uv.exe missing at %UV%: run install.ps1 again>>"%LOG%"
  exit /b 1
)
if not exist "%GB_HOME%\current.txt" (
  echo %DATE% %TIME% Duely is not installed in %GB_HOME%: run install.ps1>>"%LOG%"
  exit /b 1
)

rem Already running: just show it. (curl.exe ships with Windows 10 1803 and later.)
curl.exe -fsS -m 2 "%URL%/api/hello" >nul 2>&1
if not errorlevel 1 (
  start "" "%URL%"
  exit /b 0
)

rem Which uark_weights.json: <home>\weights.txt holds its path (one line).
set "WEIGHTS="
if exist "%GB_HOME%\weights.txt" set /p WEIGHTS=<"%GB_HOME%\weights.txt"
cd /d "%GB_HOME%"
set "APP_AUTOQUIT=1"
set "PYTHONUTF8=1"
echo --- %DATE% %TIME% start>>"%LOG%"
if defined WEIGHTS (
  "%UV%" run --quiet --python %PY_VERSION% "%GB_HOME%\run.py" --port %PORT% --open --weights "%WEIGHTS%" >>"%LOG%" 2>&1
) else (
  "%UV%" run --quiet --python %PY_VERSION% "%GB_HOME%\run.py" --port %PORT% --open >>"%LOG%" 2>&1
)
endlocal
