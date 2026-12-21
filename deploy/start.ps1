$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
if (-not $env:OFFICE_CONFIG) { $env:OFFICE_CONFIG = Join-Path $Root "config.json" }
if (-not $env:OFFICE_DATA_DIR) { $env:OFFICE_DATA_DIR = Join-Path $Root "data" }
if (-not (Test-Path $env:OFFICE_CONFIG)) {
    Copy-Item (Join-Path $Root "config.example.json") $env:OFFICE_CONFIG
    Write-Host "[INFO] Created $($env:OFFICE_CONFIG) from config.example.json."
}
New-Item -ItemType Directory -Force -Path $env:OFFICE_DATA_DIR | Out-Null
python (Join-Path $Root "hub\office_hub.py")
