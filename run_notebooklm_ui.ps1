$ErrorActionPreference = "Stop"

$root = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $root

if (-not (Test-Path ".\.venv\Scripts\python.exe")) {
    Write-Error "No se encontro .venv. Ejecuta primero la instalacion del entorno."
}

& ".\.venv\Scripts\python.exe" -m streamlit run ".\notebooklm_ui.py"
