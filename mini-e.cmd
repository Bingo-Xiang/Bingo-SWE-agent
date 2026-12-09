@echo off
setlocal
set "MSWEA_GLOBAL_CONFIG_DIR=%~dp0.mini-config"
"%~dp0.venv\Scripts\mini-e.exe" %*
exit /b %errorlevel%
