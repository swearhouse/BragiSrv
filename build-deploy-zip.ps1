# Packages just the files needed to build BragiSrv in Docker on a server (e.g. CasaOS).
# Excludes .venv, Windows tools/ffmpeg binaries, caches, and test output.
param(
    [string]$OutputPath = (Join-Path (Split-Path -Parent $MyInvocation.MyCommand.Path) "BragiSrv-casaos.zip")
)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $MyInvocation.MyCommand.Path
$staging = Join-Path $env:TEMP ("bragi_deploy_" + [guid]::NewGuid().ToString("N").Substring(0, 8))

try {
    New-Item -ItemType Directory -Path $staging | Out-Null

    $files = @(
        "app.py",
        "downloader.py",
        "metadata.py",
        "tags_io.py",
        "library.py",
        "enrich.py",
        "title_parser.py",
        "options_store.py",
        "auth_store.py",
        "requirements.txt",
        "Dockerfile",
        "docker-compose.yml",
        ".dockerignore",
        "README.md",
        "METADATA_FORMAT.md",
        "CASAOS_SETUP.md"
    )
    foreach ($f in $files) {
        $src = Join-Path $root $f
        if (Test-Path $src) { Copy-Item $src $staging -Force }
    }

    foreach ($dir in @("templates", "static", "schemas", "casaos")) {
        $srcDir = Join-Path $root $dir
        if (Test-Path $srcDir) { Copy-Item $srcDir $staging -Recurse -Force }
    }

    if (Test-Path $OutputPath) { Remove-Item $OutputPath -Force }
    Compress-Archive -Path (Join-Path $staging "*") -DestinationPath $OutputPath -Force

    $sizeKb = [math]::Round((Get-Item $OutputPath).Length / 1KB, 1)
    Write-Host "Created $OutputPath ($sizeKb KB)" -ForegroundColor Green
} finally {
    if (Test-Path $staging) { Remove-Item $staging -Recurse -Force -ErrorAction SilentlyContinue }
}
