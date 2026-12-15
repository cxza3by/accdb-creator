# Builds a self-contained portable folder in .\pack using uv-pack.
# Requirements: `uv` available on PATH, dev dependencies installed (uv sync).
[CmdletBinding()]
param(
  [switch]$SkipUnpack
)

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
$UvPack = Join-Path $Root ".venv\Scripts\uv-pack.exe"

if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
  throw "uv is not on PATH. Install uv or add its Scripts directory to PATH."
}
if (-not (Test-Path $UvPack)) {
  throw "uv-pack is not installed in .venv. Run: uv sync"
}

Push-Location $Root
try {
  & $UvPack
  if ($LASTEXITCODE -ne 0) { throw "uv-pack exited with code $LASTEXITCODE" }

  $startBat = Join-Path $Root "pack\start.bat"
  $content = @'
@echo off
setlocal
set "HERE=%~dp0"

rem Reuse the local environment if it is functional; otherwise unpack offline.
if exist "%HERE%.venv\Scripts\python.exe" (
  "%HERE%.venv\Scripts\python.exe" -c "import accdb_creator, slint, adbutils, gpsoauth" >nul 2>&1
  if not errorlevel 1 goto :run
)

echo Preparing portable environment (offline)...
powershell -NoProfile -ExecutionPolicy Bypass -File "%HERE%unpack.ps1"
if errorlevel 1 (
  echo Failed to prepare environment.
  pause
  exit /b 1
)

:run
start "" "%HERE%.venv\Scripts\accdb-creator.exe"
'@
  $content = $content -replace "`r?`n", "`r`n"
  [System.IO.File]::WriteAllText($startBat, $content + "`r`n", [System.Text.Encoding]::ASCII)

  if (-not $SkipUnpack) {
    & powershell -NoProfile -ExecutionPolicy Bypass -File (Join-Path $Root "pack\unpack.ps1")
    if ($LASTEXITCODE -ne 0) { throw "unpack.ps1 failed" }
    $packPython = Join-Path $Root "pack\.venv\Scripts\python.exe"
    & $packPython -c "import accdb_creator, slint, adbutils, gpsoauth"
    if ($LASTEXITCODE -ne 0) { throw "Portable environment verification failed" }
  }
  Write-Host ""
  Write-Host "Portable build ready: $Root\pack"
  Write-Host "Run: $startBat"
} finally {
  Pop-Location
}
