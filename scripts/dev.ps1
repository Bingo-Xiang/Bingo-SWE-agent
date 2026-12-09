$ErrorActionPreference = "Stop"
$utf8 = [System.Text.UTF8Encoding]::new()
[Console]::OutputEncoding = $utf8
$OutputEncoding = $utf8

$projectRoot = Split-Path -Parent $PSScriptRoot
$venvScripts = Join-Path $projectRoot ".venv\Scripts"
$configDir = Join-Path $projectRoot ".mini-config"

Set-Location $projectRoot
$env:MSWEA_GLOBAL_CONFIG_DIR = $configDir
$env:Path = "$venvScripts;$env:Path"

$activateScript = Join-Path $venvScripts "Activate.ps1"
if (Test-Path -LiteralPath $activateScript) {
    . $activateScript
}

Write-Host "mini-swe-agent development environment is ready" -ForegroundColor Green
Write-Host "Project: $projectRoot"
Write-Host "Config:  $configDir"
Write-Host "Python: $(python --version)"
Write-Host ""
Write-Host "Common commands:"
Write-Host "  mini --help"
Write-Host "  mini-extra --help"
Write-Host "  mini-extra config setup"
Write-Host "  pytest -n auto"
