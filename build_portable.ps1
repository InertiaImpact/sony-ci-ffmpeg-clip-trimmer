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

if (-not (Get-Command python -ErrorAction SilentlyContinue)) {
    throw "Python was not found in PATH. Install Python on the build machine first."
}

$safeBuildRoot = Join-Path $env:TEMP "ClipTrimmerBuilder"
$safeVenv = Join-Path $safeBuildRoot ".venv"
$safeProject = Join-Path $safeBuildRoot "project"

if (-not (Test-Path $safeBuildRoot)) {
    New-Item -ItemType Directory -Path $safeBuildRoot | Out-Null
}

if (-not (Test-Path (Join-Path $safeVenv "Scripts\python.exe"))) {
    Invoke-Step "Creating safe-path build virtual environment" { python -m venv "$safeVenv" }
}

$python = Join-Path $safeVenv "Scripts\python.exe"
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
    Copy-Item (Join-Path $root "ffmpeg") (Join-Path $safeProject "ffmpeg") -Recurse -Force
}

Invoke-Step "Building executable with PyInstaller" {
    $env:QT_PLUGIN_PATH = $null
    $env:QML2_IMPORT_PATH = $null

    Set-Location $safeProject

    & $python -m PyInstaller `
        --noconfirm `
        --clean `
        --windowed `
        --name ClipTrimmer `
        --add-binary "ffmpeg\\ffmpeg.exe;ffmpeg" `
        --add-binary "ffmpeg\\ffprobe.exe;ffmpeg" `
        main.py

    Set-Location $root
}

$portableRoot = Join-Path $root "portable"
$portableApp = Join-Path $portableRoot "ClipTrimmer"

if (-not (Test-Path $portableRoot)) {
    New-Item -ItemType Directory -Path $portableRoot | Out-Null
}

if (Test-Path $portableApp) {
    try {
        Remove-Item $portableApp -Recurse -Force
    }
    catch {
        throw "Could not overwrite $portableApp. Close any running ClipTrimmer.exe and retry."
    }
}

New-Item -ItemType Directory -Path $portableApp | Out-Null
Copy-Item (Join-Path $safeProject "dist\ClipTrimmer\*") $portableApp -Recurse -Force

$zipPath = Join-Path $portableRoot "ClipTrimmer-portable.zip"
if (Test-Path $zipPath) {
    try {
        Remove-Item $zipPath -Force
    }
    catch {
        Write-Warning "Could not overwrite $zipPath because it is locked. Close it and retry to refresh the zip."
    }
}

try {
    Compress-Archive -Path "$portableApp\*" -DestinationPath $zipPath -Force
}
catch {
    Write-Warning "Zip creation failed due to a file lock. The portable folder build is still valid: $portableApp"
}

Write-Host "Portable build ready:" -ForegroundColor Green
Write-Host "  Folder: $portableApp"
Write-Host "  Zip:    $zipPath"
