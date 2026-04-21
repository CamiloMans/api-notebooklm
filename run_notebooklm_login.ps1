param(
    [string]$Browser = "",
    [string]$Storage = ""
)

$ErrorActionPreference = "Stop"

$root = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $root

if (-not (Test-Path ".\.venv\Scripts\notebooklm.exe")) {
    Write-Error "No se encontro notebooklm en .venv. Instala dependencias primero."
}

if ($Browser) {
    Write-Warning "La version actual de notebooklm no soporta '--browser'; se ignorara '-Browser $Browser'."
}

if ($env:NOTEBOOKLM_AUTH_JSON) {
    Write-Warning "NOTEBOOKLM_AUTH_JSON esta definido. 'notebooklm login' puede fallar si usas auth por variable de entorno."
}

$args = @("login")
if ($Storage) {
    $args += @("--storage", $Storage)
}

& ".\.venv\Scripts\notebooklm.exe" @args
