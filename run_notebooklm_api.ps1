param(
    [ValidateRange(1, 65535)]
    [int]$Port = 8001
)

$ErrorActionPreference = "Stop"

$root = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $root

if (-not (Test-Path ".\.venv\Scripts\python.exe")) {
    Write-Error "No se encontro .venv. Ejecuta primero la instalacion del entorno."
}

& ".\.venv\Scripts\python.exe" -m uvicorn notebooklm_api:app --host 0.0.0.0 --port $Port --reload
