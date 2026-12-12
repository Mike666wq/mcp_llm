"""MCP over stdin/stdout, invoked locally or as one non-interactive SSH command."""
import asyncio
import logging
import os
from pathlib import Path
import socket
import subprocess
import sys

import anyio
import httpx
from mcp.client.streamable_http import streamable_http_client
from mcp.server.stdio import stdio_server

ROOT = Path(__file__).resolve().parent
RUNTIME = ROOT / '.runtime'
ADDRESS = ('127.0.0.1', 8765)


def listening():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.25)
        return sock.connect_ex(ADDRESS) == 0


def ensure_manager():
    # Simultaneous first logins race only to bind one exclusive loopback socket.
    if not listening():
        RUNTIME.mkdir(mode=0o700, exist_ok=True)
        if os.name == 'nt':
            # Start a separate per-user manager, not a child of the short-lived SSH job.
            # Only fixed local paths are used. Never interpolate MCP arguments into a shell.
            command = subprocess.list2cmdline([str(Path(sys.executable).with_name('pythonw.exe')),
                                               '-X', 'utf8', str(ROOT / 'mcp_server.py')])
            ps = ("$ErrorActionPreference='Stop'; "
                  "$result=Invoke-CimMethod -ClassName Win32_Process -MethodName Create "
                  "-Arguments @{CommandLine=$env:MCP_LOCAL_COMMAND;CurrentDirectory=$env:MCP_LOCAL_ROOT}; "
                  "if ($result.ReturnValue -ne 0) {exit 1}")
            subprocess.run(['powershell.exe', '-NoProfile', '-NonInteractive', '-Command', ps],
                           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, check=True, timeout=15,
                           env={**os.environ, 'MCP_LOCAL_COMMAND': command, 'MCP_LOCAL_ROOT': str(ROOT)})
        else:
            with (RUNTIME / 'manager.log').open('ab') as log:
                subprocess.Popen([sys.executable, '-X', 'utf8', str(ROOT / 'mcp_server.py')],
                                 cwd=ROOT, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                                 close_fds=True, start_new_session=True)
        import time
        deadline = time.monotonic() + 25
        while not listening():
            if time.monotonic() >= deadline:
                raise RuntimeError('MCP manager unavailable. Check .runtime/manager.log')
            time.sleep(0.15)
    return (RUNTIME / 'token').read_text(encoding='ascii').strip()


async def relay():
    logging.basicConfig(level=logging.WARNING, stream=sys.stderr)
    token = await asyncio.to_thread(ensure_manager)
    async with httpx.AsyncClient(headers={'Authorization': 'Bearer ' + token},
                                 timeout=960, trust_env=False) as client:
        url = f'http://{ADDRESS[0]}:{ADDRESS[1]}/mcp'
        async with streamable_http_client(url, http_client=client) as (rx, tx, _):
            async with stdio_server() as (stdin, stdout):
                async with anyio.create_task_group() as tasks:
                    async def replies():
                        async for message in rx:
                            if isinstance(message, Exception):
                                raise message
                            await stdout.send(message)
                    tasks.start_soon(replies)
                    async for message in stdin:
                        if isinstance(message, Exception):
                            raise message
                        await tx.send(message)
                    tasks.cancel_scope.cancel()


if __name__ == '__main__':
    asyncio.run(relay())
