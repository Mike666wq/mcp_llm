import asyncio
import json
from pathlib import Path
import sys

from mcp import ClientSession
from mcp.client.stdio import stdio_client
import pytest

import check

ROOT = Path(__file__).resolve().parent.parent


def test_config_examples():
    local = json.loads((ROOT / 'examples' / 'local.json').read_text())['mcpServers']['golden']
    ssh = json.loads((ROOT / 'examples' / 'ssh.json').read_text())['mcpServers']['golden']
    assert local['args'][-1].endswith('ssh_stdio.py')
    assert ssh['command'] == 'ssh'
    assert ssh['args'][-2:] == check.transport('golden-pc').args[-2:]
    assert '-T' in ssh['args'] and 'StrictHostKeyChecking=yes' in ssh['args']
    assert 'BatchMode=yes' in ssh['args']
    for name in ('-V', 'bad host'):
        with pytest.raises(ValueError):
            check.transport(name)


def test_stdio_to_loopback_manager(tmp_path):
    # A separate manager and fake engine exercise the real SDK, with no model or SSH account.
    import socket
    import subprocess
    import time
    import os
    from mcp import StdioServerParameters
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]
    manager = '''
from pathlib import Path
from controller import Controller
from mcp_server import create_app, get_token
import sys, uvicorn
class Engine:
    async def status(self):
        return dict(state='offline', loaded=False, requests=0, active=0)
    async def close(self): pass
p = Path(sys.argv[1])
app = create_app(Controller(Engine(), 'test', p/'settings.json'),get_token(p),['127.0.0.1:'+sys.argv[2]])
uvicorn.run(app,host='127.0.0.1',port=int(sys.argv[2]),proxy_headers=False,log_level='warning')
'''
    bridge = '''
import asyncio,sys,ssh_stdio as b
from pathlib import Path
b.RUNTIME=Path(sys.argv[1]); b.ADDRESS=('127.0.0.1',int(sys.argv[2]))
assert b.listening()
asyncio.run(b.relay())
'''
    async def run():
        params = StdioServerParameters(command=sys.executable, args=['-c', bridge, str(tmp_path), str(port)], cwd=ROOT)
        async with stdio_client(params) as (r, w):
            async with ClientSession(r, w) as client:
                await client.initialize()
                result = await client.call_tool('model_status', {})
                assert not result.isError
                assert result.structuredContent['state'] == 'offline'
                assert result.structuredContent == json.loads(result.content[0].text)
    proc = subprocess.Popen([sys.executable, '-c', manager, str(tmp_path), str(port)], cwd=ROOT)
    try:
        deadline = time.monotonic() + 15
        while True:
            assert proc.poll() is None and time.monotonic() < deadline
            with socket.socket() as probe:
                probe.settimeout(0.2)
                if not probe.connect_ex(('127.0.0.1', port)):
                    break
            time.sleep(0.1)
        asyncio.run(asyncio.wait_for(run(), timeout=25))
    finally:
        proc.terminate()
        proc.wait(10)
