@echo off
setlocal
cd /d "%~dp0"
if not exist .venv\Scripts\python.exe (
  echo Run start.cmd once to create the virtual environment first.
  pause
  exit /b 1
)
start "" ".venv\Scripts\pythonw.exe" -X utf8 "console.py"
