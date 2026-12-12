@echo off
setlocal
cd /d "%~dp0"
if not exist .venv\Scripts\python.exe (
  python -m venv .venv || goto failed
  .venv\Scripts\python.exe -m pip install -r requirements.txt || goto failed
)
.venv\Scripts\python.exe mcp_server.py %*
if errorlevel 1 goto failed
exit /b 0
:failed
echo MCP startup failed. Check Python, requirements, network address and port.
pause
exit /b 1
