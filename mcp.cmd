@echo off
setlocal
cd /d "%~dp0"
"%~dp0.venv\Scripts\python.exe" -X utf8 "%~dp0ssh_stdio.py"
