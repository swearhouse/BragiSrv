param(
    [string]$MusicDir = "",
    [int]$Port = 8080,
    [switch]$NoBrowser
)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $root

# 1. Find or create the virtual environment.
$venvPython = Join-Path $root ".venv\Scripts\python.exe"
if (-not (Test-Path $venvPython)) {
    Write-Host "Creating virtual environment (.venv)..." -ForegroundColor Cyan
    $pyCandidates = @(
        (Get-Command python -ErrorAction SilentlyContinue | Select-Object -ExpandProperty Source),
        (Join-Path $env:LOCALAPPDATA "Programs\Python\Python312\python.exe"),
        (Join-Path $env:LOCALAPPDATA "Programs\Python\Python313\python.exe")
    ) | Where-Object { $_ -and (Test-Path $_) }

    if (-not $pyCandidates) {
        Write-Host "Python 3.10+ was not found. Install it from https://www.python.org/downloads/ (enable 'Add python.exe to PATH')." -ForegroundColor Red
        exit 1
    }
    & $pyCandidates[0] -m venv (Join-Path $root ".venv")
    & $venvPython -m pip install -r (Join-Path $root "requirements.txt")
}

# 2. Pick music folder (defaults to local-music\ inside this project).
if ([string]::IsNullOrWhiteSpace($MusicDir)) {
    $musicFull = Join-Path $root "local-music"
} else {
    $musicFull = [System.IO.Path]::GetFullPath($MusicDir)
}
New-Item -ItemType Directory -Force -Path $musicFull | Out-Null
$env:MUSIC_DIR = $musicFull

# 3. Locate ffmpeg (project-local tools\ffmpeg first, then PATH).
$localFfmpegBin = Join-Path $root "tools\ffmpeg\bin"
if (Test-Path (Join-Path $localFfmpegBin "ffmpeg.exe")) {
    $ffmpegBinFull = (Resolve-Path $localFfmpegBin).Path
    $env:FFMPEG_LOCATION = $ffmpegBinFull
    if ($env:Path -notlike "*$ffmpegBinFull*") {
        $env:Path = "$ffmpegBinFull;$env:Path"
    }
} elseif (Get-Command ffmpeg -ErrorAction SilentlyContinue) {
    Remove-Item Env:\FFMPEG_LOCATION -ErrorAction SilentlyContinue
} else {
    Write-Host "WARNING: ffmpeg not found! MP3 conversion will fail. Install with: winget install --id Gyan.FFmpeg -e" -ForegroundColor Yellow
}

# 4. Local-only host by default.
$env:HOST = "127.0.0.1"
$env:PORT = "$Port"
$url = "http://127.0.0.1:$Port"

Write-Host ""
Write-Host "===============================================================" -ForegroundColor Green
Write-Host " BragiSrv local test server" -ForegroundColor Green
Write-Host "   Open:        $url" -ForegroundColor Green
Write-Host "   Saving to:   $musicFull" -ForegroundColor Green
Write-Host "   Metadata API: $url/api/v1/songs  |  $url/api/v1/catalog" -ForegroundColor Green
Write-Host "   Press Ctrl+C to stop." -ForegroundColor Green
Write-Host "===============================================================" -ForegroundColor Green
Write-Host ""

if (-not $NoBrowser) {
    $null = Start-Job -ScriptBlock {
        param($u)
        Start-Sleep -Seconds 2
        Start-Process $u
    } -ArgumentList $url
}

try {
    & $venvPython (Join-Path $root "app.py")
} finally {
    Get-Job -ErrorAction SilentlyContinue | Remove-Job -Force -ErrorAction SilentlyContinue
}
