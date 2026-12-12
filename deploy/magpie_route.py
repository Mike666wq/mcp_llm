"""Run on Mint as root from /opt/mcp_llm. Touch only the specified Magpie provider and Library entry."""
import json
import os
from pathlib import Path
import subprocess
import sys

DATA = Path('/opt/magpie/data/magpie')
PRIVATE = Path('/opt/mcp_llm/private')
BEFORE = PRIVATE / 'provider.before.json'
UPSTREAM = 'http://172.24.0.1:18765'
NAME = 'asus-qwen4'


def magpie(*args):
    result = subprocess.run(['docker', 'exec', 'magpie', '/magpie', *args], capture_output=True, timeout=60)
    if result.returncode:
        raise RuntimeError(f'Magpie {args[0]} failed ({result.returncode})')


def target():
    data = json.loads((DATA / 'providers.json').read_bytes())
    group, = [g for g in data['groups'] if g['id'] == 'locl-qwen4']
    if group['members'] != ['asus-qwen4/Qwen4-35B-A3B']:
        raise RuntimeError('Unexpected local model group')
    current, = [p for p in data['providers'] if p['id'] == NAME]
    return current


def entries():
    return [s for s in json.loads((DATA / 'library.json').read_bytes())['mcp'] if s['name'] == 'golden']


def route(command):
    os.umask(0o077)
    token = (PRIVATE / 'internal').read_text().strip()
    if len(token) < 32:
        raise RuntimeError('Missing internal credential')
    current = target()
    if command == 'enable':
        if not BEFORE.exists():
            if current['chat'] != 'http://192.168.31.200:8090':
                raise RuntimeError('Check original upstream first')
            BEFORE.write_text(json.dumps(current))
        previous = json.loads(BEFORE.read_bytes())
        if current['chat'] not in (previous['chat'], UPSTREAM):
            raise RuntimeError('Another upstream is already configured')
        magpie('provider', 'set', NAME, 'url=' + UPSTREAM, 'key=' + token)
        after = target()
        if after['chat'].rstrip('/') != UPSTREAM or after.get('key') != token:
            raise RuntimeError('Provider update did not take effect')
        print('Updated provider. Changed fields:', sorted(k for k in set(after) | set(previous) if after.get(k) != previous.get(k)))
    elif command == 'restore':
        previous = json.loads(BEFORE.read_bytes())
        if current['chat'].rstrip('/') != UPSTREAM:
            raise RuntimeError('No matching bridge upstream to restore')
        magpie('provider', 'set', NAME, 'url=' + previous['chat'], 'key=' + previous.get('key', ''))
        if target().get('key', '') != previous.get('key', '') or target()['chat'] != previous['chat']:
            raise RuntimeError('Check restored provider')
    elif command == 'register':
        if entries():
            raise RuntimeError('A golden entry already exists')
        magpie('library', 'mcp', 'add', 'golden', UPSTREAM + '/mcp', 'agents=none',
               'header=Authorization=Bearer ' + token, 'timeout=30', 'call-timeout=950', '--local')
        item, = entries()
        if item.get('url') != UPSTREAM + '/mcp' or not item.get('local'):
            raise RuntimeError('Check library registration')
        print('Registered Golden in the local Magpie Library')
    elif command == 'unregister':
        item, = entries()
        if item.get('url') != UPSTREAM + '/mcp':
            raise RuntimeError('Unexpected MCP address')
        magpie('library', 'mcp', 'rm', 'golden')
    else:
        raise SystemExit('Use enable, register, unregister or restore')


if __name__ == '__main__':
    route(sys.argv[1])
