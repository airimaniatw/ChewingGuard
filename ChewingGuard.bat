@echo off
rem Launch ChewingGuard without a lingering console window.
setlocal
cd /d "%~dp0"

set "PY=%~dp0.venv\Scripts\pythonw.exe"
if not exist "%PY%" set "PY=%~dp0.venv\Scripts\python.exe"
if not exist "%PY%" set "PY=python"

set "PYTHONPATH=%~dp0src"

start "" "%PY%" -m guard %*

endlocal
