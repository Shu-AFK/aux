@echo off
rem Create the virtualenv and install dependencies (Windows counterpart of setup.sh).
setlocal
cd /d "%~dp0"
set "PY="
where py >nul 2>nul && py -3.12 -c "" >nul 2>nul && set "PY=py -3.12"
if not defined PY where python >nul 2>nul && set "PY=python"
if not defined PY (
  echo Python 3.12 not found. Install it from python.org or with:  winget install Python.Python.3.12
  exit /b 1
)
%PY% -m venv .venv || exit /b 1
.venv\Scripts\python -m pip install --upgrade pip || exit /b 1
.venv\Scripts\pip install -r requirements.txt || exit /b 1
echo.
echo Done. Start it with:  run-aux.bat
echo Audio sources:        run-aux.bat --list-audio
echo Displays:             run-aux.bat --list-displays
where ffmpeg >nul 2>nul || echo Recording needs ffmpeg:  winget install ffmpeg
