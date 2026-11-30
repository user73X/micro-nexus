$ErrorActionPreference = "Stop"
if (-not (Test-Path ".venv")) {
    py -3.12 -m venv .venv
}
.\.venv\Scripts\python.exe -m pip install -e ".[dev]"
if (-not $env:NEXUS_ADMIN_PASSWORD) {
    $env:NEXUS_ADMIN_PASSWORD = "change-me-please-123"
    Write-Host "Using development admin password: $env:NEXUS_ADMIN_PASSWORD"
}
$env:NEXUS_DATA_DIR = (Join-Path (Get-Location) "data")
$env:NEXUS_MODULES_DIR = (Join-Path (Get-Location) "modules")
.\.venv\Scripts\python.exe -m nexus serve --host 127.0.0.1 --port 8080
