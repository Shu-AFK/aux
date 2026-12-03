@echo off
rem Launch aux, creating the venv on first run (Windows counterpart of ./aux).
rem Not called aux.bat: AUX is a reserved device name on Windows, with any extension.
setlocal
cd /d "%~dp0"
if not exist .venv\Scripts\python.exe (
  call setup.bat || exit /b 1
)
.venv\Scripts\python -m auxvj %*
