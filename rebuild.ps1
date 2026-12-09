# Rebuild OpenNVR images from local source and restart the stack.
#
#   .\rebuild.ps1            build core (app/ + server/) and restart
#   .\rebuild.ps1 detect     build detect-pipeline and restart
#   .\rebuild.ps1 all        build both and restart
#   .\rebuild.ps1 nginx      no build; restart nginx (after editing nginx/opennvr.conf)
#   .\rebuild.ps1 official   go back to the official release images
param([string]$Target = "core")

$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

$OfficialTag  = "0.1.12"
$LocalTag     = "$OfficialTag-local"
$CoreImage    = "ghcr.io/open-nvr/core:$LocalTag"
$DetectLocal  = "opennvr/detect-pipeline:local"
$DetectOfficial = "ghcr.io/open-nvr/detect-pipeline:$OfficialTag"

function Set-EnvValue([string]$Key, [string]$Value) {
    $lines = Get-Content .env
    $found = $false
    $lines = $lines | ForEach-Object {
        if ($_ -match "^\s*$Key=") { $found = $true; "$Key=$Value" } else { $_ }
    }
    if (-not $found) { $lines += "$Key=$Value" }
    [IO.File]::WriteAllLines((Join-Path $PSScriptRoot ".env"), $lines)
    Write-Host "  .env: $Key=$Value" -ForegroundColor DarkGray
}

function Remove-EnvValue([string]$Key) {
    $lines = Get-Content .env | Where-Object { $_ -notmatch "^\s*$Key=" }
    [IO.File]::WriteAllLines((Join-Path $PSScriptRoot ".env"), $lines)
    Write-Host "  .env: removed $Key" -ForegroundColor DarkGray
}

function Get-EnvValue([string]$Key) {
    $line = Get-Content .env | Where-Object { $_ -match "^\s*$Key=" } | Select-Object -Last 1
    if ($line) { return ($line -split "=", 2)[1].Trim() }
    return ""
}

function Invoke-Docker {
    & docker @args
    if ($LASTEXITCODE -ne 0) { Write-Host "  FAILED: docker $args" -ForegroundColor Red; exit 1 }
}

function Build-Core {
    Write-Host "`n== Building core image ($CoreImage) ==" -ForegroundColor Cyan
    Invoke-Docker build -t $CoreImage .
    Set-EnvValue "CORE_TAG" $LocalTag
    # CORE_TAG also names the detect-pipeline image; keep it on a real image.
    if ((Get-EnvValue "DETECT_PIPELINE_IMAGE") -eq "") {
        Set-EnvValue "DETECT_PIPELINE_IMAGE" $DetectOfficial
    }
}

function Build-Detect {
    Write-Host "`n== Building detect-pipeline image ($DetectLocal) ==" -ForegroundColor Cyan
    Invoke-Docker build -t $DetectLocal detect-pipeline
    Set-EnvValue "DETECT_PIPELINE_IMAGE" $DetectLocal
}

function Start-Stack {
    Write-Host "`n== Restarting OpenNVR ==" -ForegroundColor Cyan
    & powershell -NoProfile -ExecutionPolicy Bypass -File .\start.ps1 up
    exit $LASTEXITCODE
}

switch ($Target.ToLower()) {
    "core"     { Build-Core; Start-Stack }
    "detect"   { Build-Detect; Start-Stack }
    "all"      { Build-Core; Build-Detect; Start-Stack }
    "nginx"    { Invoke-Docker compose restart nginx; Write-Host "  nginx restarted." -ForegroundColor Green }
    "official" {
        Set-EnvValue "CORE_TAG" $OfficialTag
        Remove-EnvValue "DETECT_PIPELINE_IMAGE"
        Start-Stack
    }
    default {
        Write-Host "Unknown target '$Target'. Use: core | detect | all | nginx | official" -ForegroundColor Red
        exit 1
    }
}
