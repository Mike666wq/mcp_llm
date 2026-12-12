import asyncio
import json
import os
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

import golden_engine as ge


@pytest.fixture
def rig(monkeypatch):
    for key in list(os.environ):
        if key.startswith('GOLDEN_'):
            monkeypatch.delenv(key)
    posts = []
    state = dict(state='ready', active=0, requests=37, posts=posts)
    popen = Mock(return_value=Mock(poll=Mock(return_value=None)))
    monkeypatch.setattr(ge.subprocess, 'Popen', popen)
    monkeypatch.setattr(ge, '_CHILDREN', {})
    monkeypatch.setattr(ge, '_listening', lambda port: state.get('listener', False))
    monkeypatch.setattr(ge, '_starting', lambda port: state.get('starting', False))
    monkeypatch.setattr(asyncio, 'sleep', AsyncMock())

    def respond(req):
        assert req.url.host == '127.0.0.1' and req.url.port == 8090
        path = req.url.path
        if req.method == 'POST':
            posts.append(req)
            if path == '/v1/engine/unload':
                state['state'] = state.get('after', 'unloaded')
            elif path == f'/v1/presets/{ge.PRESET}/activate':
                state['state'] = 'ready'
            else:
                assert path == '/v1/chat/completions'
                return httpx.Response(200, json={'choices': [], 'usage': {'total_tokens': 12}})
        if path == '/v1/status':
            if state.get('sequence'):
                state.update(state['sequence'].pop(0))
            if state['state'] == 'offline':
                raise httpx.ConnectError('hidden') from ConnectionRefusedError()
            if state.get('fail'):
                raise httpx.ReadTimeout('hidden')
        loaded = state['state'] == 'ready'
        if path == '/metrics':
            text = (f'slenderengine_loaded {int(loaded)}\n'
                    f"slenderengine_requests_total {state['requests']}\n"
                    f"slenderengine_active_requests {state['active']}\n")
            return httpx.Response(200, text=state.get('metrics', text))
        if path == '/v1/presets':
            return httpx.Response(200, json=state['presets'])
        assert path == '/v1/status' or req.method == 'POST'
        return httpx.Response(200, json=dict(
            state=state['state'], loaded=loaded, model=state.get('model', ge.MODEL if loaded else None),
            active_preset=state.get('preset', ge.PRESET), resident_mib=7100 if loaded else None,
            launch_config={'model': state.get('file', str(engine.gguf))}, max_context=262144))

    client = httpx.AsyncClient
    monkeypatch.setattr(httpx, 'AsyncClient', lambda **kw: client(transport=httpx.MockTransport(respond), **kw))
    engine = ge.Engine()
    state['presets'] = {'active_preset': ge.PRESET, 'presets': [
        {'id': ge.PRESET, 'engine': {'model': str(engine.gguf)}}]}
    yield engine, state, popen
    asyncio.run(engine.close())
    assert engine._client.is_closed


def test_ready_and_chat(rig):
    engine, state, popen = rig
    info = asyncio.run(engine.start())
    assert info == dict(state='ready', loaded=True, model='Qwen4-35B-A3B', active_preset='golden_qwen4_8gb',
                        resident_mib=7100, max_context=262144, active=0, requests=37,
                        load_percent=None)
    payload = {'messages': [], 'stream': True}
    assert asyncio.run(engine.chat(payload)) == {'choices': [], 'usage': {'total_tokens': 12}}
    assert json.loads(state['posts'][0].content) == dict(payload, stream=False, model=ge.MODEL)
    assert payload['stream'] is True
    popen.assert_not_called()


@pytest.mark.parametrize('change', [
    {'preset': None}, {'preset': 'hidden'}, {'model': 'hidden'}, {'file': 'hidden'},
    {'metrics': ''}, {'requests': -1}, {'active': 'nan'}, {'active': '0\nslenderengine_active_requests 0'},
    {'metrics': 'slenderengine_loaded 0\nslenderengine_requests_total 1\nslenderengine_active_requests 0'},
    {'state': 'offline', 'listener': True}, {'fail': True},
])
def test_fail_closed(rig, change):
    engine, state, popen = rig
    state.update(change)
    for call in (engine.status, engine.start, engine.stop, lambda: engine.chat({})):
        with pytest.raises(RuntimeError) as exc:
            asyncio.run(call())
        assert 'hidden' not in str(exc.value)
    assert not state['posts']
    popen.assert_not_called()


def test_timeout_retry_reuses_child(rig, monkeypatch):
    engine, state, popen = rig
    state['state'] = 'offline'
    monkeypatch.setattr(Path, 'is_file', lambda self: True)
    monkeypatch.setattr(engine, '_launch_presets', lambda: engine.presets)
    monkeypatch.setattr(asyncio, 'sleep', AsyncMock(side_effect=TimeoutError))
    for _ in range(2):
        with pytest.raises(RuntimeError, match='超时'):
            asyncio.run(engine.start())
    popen.assert_called_once()
    popen.return_value.kill.assert_not_called()
    popen.return_value.terminate.assert_not_called()


def test_reject_repo_venv(rig, monkeypatch):
    engine, state, popen = rig
    engine.python = Path(ge.__file__).parent / '.venv' / 'Scripts' / 'python.exe'
    monkeypatch.setattr(Path, 'is_file', lambda self: True)
    state['state'] = 'offline'
    with pytest.raises(RuntimeError, match='独立'):
        asyncio.run(engine.start())
    popen.assert_not_called()


@pytest.mark.parametrize('change', [{'active': 1}, {'requests': 38}, {'model': 'other'},
                                    {'preset': 'other'}, {'metrics': ''}])
def test_stop_rechecks(rig, change):
    engine, state, _ = rig
    state['sequence'] = [{}, change]
    with pytest.raises(RuntimeError):
        asyncio.run(engine.stop())
    assert not state['posts']


def test_stop_verifies(rig):
    engine, state, _ = rig
    state['after'] = 'ready'
    with pytest.raises(RuntimeError):
        asyncio.run(engine.stop())
    assert len(state['posts']) == 1


def test_stop_then_activate(rig):
    engine, state, popen = rig
    for _ in range(2):
        assert asyncio.run(engine.stop())['state'] == 'unloaded'
    assert asyncio.run(engine.start())['loaded']
    assert [r.url.path for r in state['posts']] == ['/v1/engine/unload', f'/v1/presets/{ge.PRESET}/activate']
    popen.assert_not_called()


def test_replaced_preset(rig):
    engine, state, _ = rig
    state['state'] = 'unloaded'
    state['presets']['presets'][0]['engine']['model'] = 'other.gguf'
    with pytest.raises(RuntimeError):
        asyncio.run(engine.start())
    assert not state['posts']


def test_cold_start(rig, monkeypatch):
    engine, state, popen = rig
    state['state'] = 'offline'
    assert asyncio.run(engine.stop())['state'] == 'offline'
    state['sequence'] = [{}, {}, {'state': 'loading'}, {'state': 'ready'}]
    monkeypatch.setattr(Path, 'is_file', lambda self: True)
    monkeypatch.setattr(Path, 'read_bytes', lambda self: json.dumps(state['presets']).encode())
    monkeypatch.setenv('VIRTUAL_ENV', 'hidden')

    async def both():
        return await asyncio.gather(engine.start(), engine.start())

    assert all(s['loaded'] for s in asyncio.run(both()))
    popen.assert_called_once()
    args, kw = popen.call_args
    argv = args[0]
    assert argv[1].endswith('engine_log.py') and argv[2:5] == ['--port', '8090', '--']
    assert argv[5:] == [str(engine.python.resolve()), '-m', 'server', '--host', '127.0.0.1', '--port', '8090',
                        '--bin-dir', str(engine.home / 'build'), '--park', 'ram',
                        '--presets-file', str(engine.presets), '--preset', ge.PRESET]
    assert kw['creationflags'] == 0x08000000 and kw['shell'] is False
    assert kw['cwd'] == engine.home and 'VIRTUAL_ENV' not in kw['env']
    assert not state['posts']


def test_existing_boot(rig):
    engine, state, popen = rig
    state.update(starting=True, sequence=[{'state': 'offline'}, {'state': 'ready'}])
    assert asyncio.run(engine.start())['loaded']
    popen.assert_not_called()


def test_legacy_presets(rig, monkeypatch):
    engine, state, _ = rig
    text = json.dumps(dict(state['presets'], description='中文'), ensure_ascii=False)
    monkeypatch.setattr(Path, 'read_bytes', lambda self: text.encode('gbk'))
    out = Mock()
    opened = Mock(__enter__=Mock(return_value=out), __exit__=Mock(return_value=False))
    monkeypatch.setattr(Path, 'open', lambda self, mode: opened if mode == 'xb' else pytest.fail())
    copy = engine._launch_presets()
    assert copy.parent == Path(ge.__file__).resolve().parent / '.runtime'
    assert copy.name.startswith('presets-') and copy.name.endswith('.utf8.json')
    out.write.assert_called_once_with(text.encode())


def test_log_rotates_at_fixed_size(tmp_path, monkeypatch):
    monkeypatch.setenv('GOLDEN_LOG_DIR', str(tmp_path))
    writer = ge.capped_log(8090)
    writer.limit = 1000
    for _ in range(150):
        writer.write(b'x' * 100)
    writer.close()
    main = tmp_path / 'slender-8090.log'
    assert main.stat().st_size <= 1000
    assert (tmp_path / 'slender-8090.1.log').exists()
    remaining = ge.read_log(tail=5)
    assert remaining and all(line and set(line) == {'x'} for line in remaining.splitlines())
    assert not list(tmp_path.glob('*.2.log'))


def test_launch_goes_through_log_shim(rig, monkeypatch):
    engine, state, popen = rig
    state['state'] = 'offline'
    monkeypatch.setattr(Path, 'is_file', lambda self: True)
    monkeypatch.setattr(Path, 'exists', lambda self: True)
    monkeypatch.setattr(engine, '_launch_presets', lambda: engine.presets)
    import asyncio
    monkeypatch.setattr(asyncio, 'sleep', AsyncMock(side_effect=TimeoutError))
    with pytest.raises(RuntimeError):
        asyncio.run(engine.start())
    argv = popen.call_args.args[0]
    assert argv[1].endswith('engine_log.py') and argv[2:5] == ['--port', '8090', '--']
    assert argv[argv.index('--') + 1].endswith('python.exe')
    assert popen.call_args.kwargs['stdout'] is ge.subprocess.DEVNULL
