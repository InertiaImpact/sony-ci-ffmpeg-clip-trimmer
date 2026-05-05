$ErrorActionPreference = 'Stop'

function Invoke-Step {
    param(
        [Parameter(Mandatory=$true)]
        [string]$Message,
        [Parameter(Mandatory=$true)]
        [scriptblock]$Action
    )

    Write-Host "==> $Message"
    & $Action
    if ($LASTEXITCODE -ne 0) {
        throw "$Message failed with exit code $LASTEXITCODE"
    }
}

function Invoke-PipStep {
    param(
        [Parameter(Mandatory=$true)]
        [string]$Message,
        [Parameter(Mandatory=$true)]
        [scriptblock]$PrimaryAction,
        [Parameter(Mandatory=$true)]
        [scriptblock]$FallbackAction
    )

    Write-Host "==> $Message"
    & $PrimaryAction
    if ($LASTEXITCODE -eq 0) {
        return
    }

    Write-Warning "$Message failed; retrying with trusted-host pip options."
    & $FallbackAction
    if ($LASTEXITCODE -ne 0) {
        throw "$Message failed with exit code $LASTEXITCODE"
    }
}

$root = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $root

$versionFile = Join-Path $root "version.py"
if (-not (Test-Path $versionFile)) {
    throw "Missing version.py. Cannot determine app version for build output."
}

$versionText = Get-Content -Raw -LiteralPath $versionFile
if ($versionText -notmatch 'APP_NAME\s*=\s*["'']([^"'']+)["'']') {
    throw "Could not find APP_NAME in version.py."
}
$appName = $Matches[1]

if ($versionText -notmatch 'APP_VERSION\s*=\s*["'']([^"'']+)["'']') {
    throw "Could not find APP_VERSION in version.py."
}
$appVersion = $Matches[1]
$versionedAppName = "$appName-$appVersion"
$logoFile = Join-Path $root "assets\logo.png"
if (-not (Test-Path $logoFile)) {
    throw "Missing assets\\logo.png. Cannot bundle app logo."
}

if (-not (Get-Command python -ErrorAction SilentlyContinue)) {
    throw "Python was not found in PATH. Install Python on the build machine first."
}

$safeBuildRoot = Join-Path $env:TEMP "ClipTrimmerBuilder"
$safeVenv = Join-Path $safeBuildRoot ".venv"
$safeProject = Join-Path $safeBuildRoot "project"

if (-not (Test-Path $safeBuildRoot)) {
    New-Item -ItemType Directory -Path $safeBuildRoot | Out-Null
}

$safeVenvPython = Join-Path $safeVenv "Scripts\python.exe"
$safeVenvConfig = Join-Path $safeVenv "pyvenv.cfg"

if ((Test-Path $safeVenvPython) -and -not (Test-Path $safeVenvConfig)) {
    Remove-Item $safeVenv -Recurse -Force
}

if (-not (Test-Path $safeVenvPython)) {
    Invoke-Step "Creating safe-path build virtual environment" { python -m venv "$safeVenv" }
}

$python = $safeVenvPython
$wheelDir = Join-Path $root "vendor\wheels"

Invoke-PipStep "Installing Python dependencies" {
    if (Test-Path $wheelDir) {
        & $python -m pip install --disable-pip-version-check --no-index --find-links "$wheelDir" -r requirements.txt
    }
    else {
        & $python -m pip install --disable-pip-version-check -r requirements.txt
    }
} {
    & $python -m pip install --disable-pip-version-check --trusted-host pypi.org --trusted-host files.pythonhosted.org -r requirements.txt
}

if (-not (Test-Path "ffmpeg\ffmpeg.exe")) {
    throw "Missing ffmpeg\\ffmpeg.exe. Put ffmpeg.exe in .\\ffmpeg\\ before building."
}

if (-not (Test-Path "ffmpeg\ffprobe.exe")) {
    throw "Missing ffmpeg\\ffprobe.exe. Put ffprobe.exe in .\\ffmpeg\\ before building."
}

Invoke-Step "Preparing safe-path staging project" {
    if (Test-Path $safeProject) {
        Remove-Item $safeProject -Recurse -Force
    }

    New-Item -ItemType Directory -Path $safeProject | Out-Null
    Copy-Item (Join-Path $root "main.py") (Join-Path $safeProject "main.py") -Force
    Copy-Item $versionFile (Join-Path $safeProject "version.py") -Force
    Copy-Item (Join-Path $root "assets") (Join-Path $safeProject "assets") -Recurse -Force
    Copy-Item (Join-Path $root "ffmpeg") (Join-Path $safeProject "ffmpeg") -Recurse -Force
}

Invoke-Step "Building executable with PyInstaller" {
    $env:QT_PLUGIN_PATH = $null
    $env:QML2_IMPORT_PATH = $null

    Set-Location $safeProject

    & $python -m PyInstaller `
        --noconfirm `
        --clean `
        --onefile `
        --windowed `
        --name $versionedAppName `
        --add-binary "ffmpeg\\ffmpeg.exe;ffmpeg" `
        --add-binary "ffmpeg\\ffprobe.exe;ffmpeg" `
        --add-data "assets\\logo.png;assets" `
        main.py

    Set-Location $root
}

$portableRoot = Join-Path $root "portable"
$portableExe = Join-Path $portableRoot "$versionedAppName.exe"

if (-not (Test-Path $portableRoot)) {
    New-Item -ItemType Directory -Path $portableRoot | Out-Null
}

try {
    Copy-Item (Join-Path $safeProject "dist\$versionedAppName.exe") $portableExe -Force
}
catch {
    throw "Could not overwrite $portableExe. Close any running ClipTrimmer.exe and retry."
}

Write-Host "Executable build ready:" -ForegroundColor Green
Write-Host "  EXE:    $portableExe"
