@echo off
setlocal
set "MSWEA_GLOBAL_CONFIG_DIR=%~dp0.mini-config"
"%~dp0.venv\Scripts\mini-extra.exe" %*
exit /b %errorlevel%
