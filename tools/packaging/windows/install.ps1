<#
.SYNOPSIS
  Install Gradebook for the current Windows user (no admin rights needed).

.DESCRIPTION
  Copies a uv.exe you already have (checked against its published SHA-256), installs an
  unpacked release into %LOCALAPPDATA%\Gradebook the same way updater.py lays it out
  (versions\<v>\, current.txt, run.py), copies the launchers and makes a Start Menu shortcut.
  Nothing is downloaded. Re-running it updates uv and the launchers; it never replaces an
  installed version (the signed updater does that).

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File install.ps1 -UvExe C:\dl\uv.exe -UvSha256 <hex> -Release C:\dl\gradebook-1.0
#>
param(
  [Parameter(Mandatory = $true)] [string] $UvExe,
  [Parameter(Mandatory = $true)] [string] $UvSha256,
  [Parameter(Mandatory = $true)] [string] $Release,
  [string] $Weights = ""
)
$ErrorActionPreference = "Stop"

$GbHome = if ($env:GRADEBOOK_HOME) { $env:GRADEBOOK_HOME } else { Join-Path $env:LOCALAPPDATA "Gradebook" }
$Bin = Join-Path $GbHome "bin"
$Here = Split-Path -Parent $MyInvocation.MyCommand.Path

# 1. uv.exe: must match the checksum published with that uv release.
$actual = (Get-FileHash -Algorithm SHA256 -LiteralPath $UvExe).Hash.ToLowerInvariant()
if ($actual -ne $UvSha256.Trim().ToLowerInvariant()) {
  throw "uv.exe checksum mismatch: expected $UvSha256, got $actual. Not installing."
}

# 2. The release folder must look like a release.
foreach ($f in @("VERSION", "scripts\run.py", "scripts\dashboard_server.py")) {
  if (-not (Test-Path -LiteralPath (Join-Path $Release $f) -PathType Leaf)) { throw "Release folder is missing $f" }
}
$Version = (Get-Content -LiteralPath (Join-Path $Release "VERSION") -Raw).Trim()
if ($Version -notmatch '^\d{1,9}(\.\d{1,9}){0,3}$') { throw "Bad VERSION: $Version" }

New-Item -ItemType Directory -Force -Path $Bin, (Join-Path $GbHome "versions"), (Join-Path $GbHome "logs") | Out-Null

function Write-Atomic([string] $Path, [string] $Text) {
  $tmp = "$Path.$PID.tmp"
  [System.IO.File]::WriteAllText($tmp, $Text, (New-Object System.Text.UTF8Encoding($false)))
  Move-Item -LiteralPath $tmp -Destination $Path -Force
}

Copy-Item -LiteralPath $UvExe -Destination (Join-Path $Bin "uv.exe") -Force
Copy-Item -LiteralPath (Join-Path $Here "Gradebook.cmd"), (Join-Path $Here "Gradebook.vbs") -Destination $Bin -Force

# 3. First install only: lay the release out like updater.py does.
if (-not (Test-Path -LiteralPath (Join-Path $GbHome "current.txt"))) {
  $final = Join-Path $GbHome "versions\$Version"
  $staging = Join-Path $GbHome "versions\.$Version.staging"
  if (Test-Path -LiteralPath $staging) { Remove-Item -LiteralPath $staging -Recurse -Force }
  New-Item -ItemType Directory -Path $staging | Out-Null
  foreach ($item in @("VERSION", "scripts", "assets")) {
    $src = Join-Path $Release $item
    if (Test-Path -LiteralPath $src) { Copy-Item -LiteralPath $src -Destination $staging -Recurse -Force }
  }
  if (Test-Path -LiteralPath $final) { Remove-Item -LiteralPath $final -Recurse -Force }
  Move-Item -LiteralPath $staging -Destination $final
  Copy-Item -LiteralPath (Join-Path $final "scripts\run.py") -Destination (Join-Path $GbHome "run.py.$PID.tmp") -Force
  Move-Item -LiteralPath (Join-Path $GbHome "run.py.$PID.tmp") -Destination (Join-Path $GbHome "run.py") -Force
  Write-Atomic (Join-Path $GbHome "current.txt") "$Version`n"
  Write-Host "Installed Gradebook $Version in $GbHome"
} else {
  Write-Host "Gradebook is already installed in $GbHome; left the installed version alone."
}

if ($Weights) {
  if (-not (Test-Path -LiteralPath $Weights -PathType Leaf)) { throw "No weights file at $Weights" }
  Write-Atomic (Join-Path $GbHome "weights.txt") ((Resolve-Path -LiteralPath $Weights).Path + "`n")
}

# 4. Start Menu shortcut: wscript runs the .vbs, which starts Gradebook.cmd with no console.
$programs = [Environment]::GetFolderPath("Programs")
$lnk = (New-Object -ComObject WScript.Shell).CreateShortcut((Join-Path $programs "Gradebook.lnk"))
$lnk.TargetPath = Join-Path $env:WINDIR "System32\wscript.exe"
$lnk.Arguments = '"' + (Join-Path $Bin "Gradebook.vbs") + '"'
$lnk.WorkingDirectory = $GbHome
$icon = Join-Path $GbHome "versions\$Version\assets\app_icon.ico"
if (Test-Path -LiteralPath $icon) { $lnk.IconLocation = $icon }
$lnk.Description = "Gradebook: your grades, weighted by the syllabus"
$lnk.Save()
Write-Host "Start Menu shortcut: $(Join-Path $programs 'Gradebook.lnk')"
