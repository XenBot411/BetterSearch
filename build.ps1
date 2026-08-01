# BetterSearch — Windows build.
#
#   Right-click → Run with PowerShell, or from a terminal:
#       .\build.ps1
#
# Options:
#       .\build.ps1 -OneDir      folder build instead of a single .exe
#       .\build.ps1 -SkipTests   skip the test run (not recommended)
#       .\build.ps1 -Clean       delete build/ and dist/ first
#
# PyInstaller does not cross-compile: a Windows .exe can only be built on
# Windows. That is why this script exists rather than a prebuilt binary.

[CmdletBinding()]
param(
    [switch]$OneDir,
    [switch]$SkipTests,
    [switch]$Clean
)

$ErrorActionPreference = 'Stop'
Set-Location -Path $PSScriptRoot

function Step($text)  { Write-Host "`n=== $text" -ForegroundColor Cyan }
function Ok($text)    { Write-Host "  OK    $text" -ForegroundColor Green }
function Warn($text)  { Write-Host "  WARN  $text" -ForegroundColor Yellow }
function Die($text)   { Write-Host "  FAIL  $text" -ForegroundColor Red; exit 1 }

# --------------------------------------------------------------- python
Step "Checking Python"
$python = $null
foreach ($candidate in @('py -3.12', 'py -3.11', 'py -3', 'python')) {
    $parts = $candidate.Split(' ')
    $exe = $parts[0]
    if (Get-Command $exe -ErrorAction SilentlyContinue) {
        try {
            $version = & $exe $parts[1..($parts.Length-1)] --version 2>&1
            if ($version -match 'Python (\d+)\.(\d+)') {
                $major = [int]$Matches[1]; $minor = [int]$Matches[2]
                if ($major -eq 3 -and $minor -ge 10) { $python = $candidate; break }
            }
        } catch { }
    }
}
if (-not $python) { Die "Python 3.10+ not found. Install it from python.org, then re-run." }
Ok "$python"

# --------------------------------------------------------------- venv
Step "Preparing virtual environment"
if (-not (Test-Path '.venv')) {
    Invoke-Expression "$python -m venv .venv"
    Ok "created .venv"
} else {
    Ok "reusing .venv"
}
$venvPython = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'
if (-not (Test-Path $venvPython)) { Die "Virtual environment is broken. Delete .venv and re-run." }

Step "Installing dependencies"
& $venvPython -m pip install --upgrade pip --quiet
& $venvPython -m pip install -r requirements.txt --quiet
if ($LASTEXITCODE -ne 0) { Die "Dependency install failed." }
Ok "dependencies installed"

# --------------------------------------------------------------- preflight
Step "Pre-flight checks"
foreach ($file in @('run_bettersearch.py', 'BetterSearch.spec', 'icon2.ico')) {
    if (-not (Test-Path $file)) { Die "$file is missing." }
    Ok $file
}
if (-not (Test-Path 'bettersearch.toml')) {
    Warn "bettersearch.toml not found. The app will not start without it."
    Warn "Copy config.example.toml to bettersearch.toml and fill in the endpoints."
} else {
    Ok "bettersearch.toml"
}

# --------------------------------------------------------------- tests
if (-not $SkipTests) {
    Step "Running tests"
    & $venvPython -m pytest tests -q
    if ($LASTEXITCODE -ne 0) { Die "Tests failed. Fix before shipping to a counter." }
    Ok "all tests passed"
} else {
    Warn "Tests skipped."
}

# --------------------------------------------------------------- build
if ($Clean) {
    Step "Cleaning"
    Remove-Item -Recurse -Force build, dist -ErrorAction SilentlyContinue
    Ok "removed build/ and dist/"
}

Step "Building"
$specArgs = @('--noconfirm', 'BetterSearch.spec')
if ($OneDir) {
    # A folder build starts faster and can be patched in place, which is
    # usually what you want for a first field test.
    $env:BETTERSEARCH_ONEDIR = '1'
    Write-Host "  (folder build)" -ForegroundColor DarkGray
}
& $venvPython -m PyInstaller @specArgs
if ($LASTEXITCODE -ne 0) { Die "PyInstaller failed. See the output above." }

# --------------------------------------------------------------- package
Step "Packaging"
$exe = if ($OneDir) { 'dist\BetterSearch\BetterSearch.exe' } else { 'dist\BetterSearch.exe' }
if (-not (Test-Path $exe)) { Die "Expected $exe but it was not produced." }

# The config is deliberately NOT bundled: it stays editable next to the exe so
# weights and endpoints can be retuned without a rebuild.
$target = Split-Path $exe -Parent
if (Test-Path 'bettersearch.toml') {
    Copy-Item 'bettersearch.toml' $target -Force
    Ok "copied bettersearch.toml next to the exe"
}

$size = [math]::Round((Get-Item $exe).Length / 1MB, 1)
Ok "$exe  ($size MB)"

Write-Host "`nBuilt successfully." -ForegroundColor Green
Write-Host "Take this to the counter machine:" -ForegroundColor Green
if ($OneDir) {
    Write-Host "    the whole dist\BetterSearch\ folder" -ForegroundColor White
} else {
    Write-Host "    dist\BetterSearch.exe  AND  bettersearch.toml (same folder)" -ForegroundColor White
}
Write-Host "`nFirst launch will ask for the supplier logins. See BUILD.md." -ForegroundColor DarkGray
