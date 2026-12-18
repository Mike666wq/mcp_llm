import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest

import auxiliary as aux


@pytest.fixture(autouse=True)
def isolate_rerank_access(monkeypatch, tmp_path):
    monkeypatch.delenv('RERANK_API_KEY', raising=False)
    monkeypatch.delenv('RERANK_ALLOWED_CLIENTS', raising=False)
    monkeypatch.setattr(aux, 'RERANK_KEY_FILE', tmp_path / 'missing-key')
    monkeypatch.setattr(aux, 'RERANK_CLIENTS_FILE', tmp_path / 'missing-clients')


@pytest.mark.parametrize('name', aux.PORT)
def test_spawn_arguments(monkeypatch, name):
    popen = Mock()
    monkeypatch.setattr(aux.subprocess, 'Popen', popen)
    monkeypatch.setattr(aux.subprocess, 'CREATE_NO_WINDOW', 0x08000000, raising=False)
    monkeypatch.setattr(aux.Path, 'mkdir', Mock())
    log = Mock()
    from contextlib import nullcontext
    opened = Mock(return_value=nullcontext(log))
    monkeypatch.setattr(aux.Path, 'open', opened)
    aux._spawn(name)
    args, options = popen.call_args.args[0], popen.call_args.kwargs
    assert options['stdout'] is log and options['stderr'] == aux.subprocess.STDOUT
    if name == 'asr':
        assert options['env']['ASR_PORT'] == '19081' and options['env']['ASR_BIND'] == '127.0.0.1'
        assert options['env']['ASR_DEVICE'] == 'cuda'
        assert args == [str(aux.ASR / 'runtime-gpu/Scripts/python.exe'), str(aux.SERVER)]
        assert options['cwd'] == aux.ASR
    elif name == 'rerank':
        assert options['env']['RERANK_PORT'] == '19083' and options['env']['RERANK_HOST'] == '127.0.0.1'
        assert options['env']['RERANK_IDLE_SECONDS'] == '0' and 'RERANK_API_KEY' not in options['env']
        assert args == [str(aux.RERANK / 'runtime/Scripts/python.exe'), str(aux.RERANK_SERVER)]
        assert options['cwd'] == aux.RERANK
    else:
        assert args[1:5] == ['--host', '127.0.0.1', '--port', '19082']
        assert args[6] == str(aux.EMBED / 'weights/Qwen3-Embedding-0.6B-Q8_0.gguf')
        assert '--embedding' in args and '--slots' in args and options['cwd'] == aux.EMBED


def test_venv_child_requires_matching_launcher(monkeypatch):
    child, launcher = Mock(), Mock()
    child.parent.return_value = launcher
    child.cmdline.return_value = launcher.cmdline.return_value = aux._command('asr')
    launcher.exe.return_value = aux._command('asr')[0]
    child.exe.return_value = 'D:/python/python.exe'
    monkeypatch.setattr(aux.Path, 'read_text', Mock(return_value='home = D:/python'))
    assert aux._matches(child, 'asr')
    launcher.exe.return_value = 'D:/other/python.exe'
    assert not aux._matches(child, 'asr')


class Scheduler:
    def __init__(self):
        self.active = False
        self.calls = []
        self.error = None

    async def status(self, name):
        self.calls.append(('status', name))
        return dict(state='offline', loaded=False, active=0, model=aux.MODEL[name], pid=123, error='private')

    @asynccontextmanager
    async def use(self, name):
        self.calls.append(('use', name))
        if self.error:
            raise self.error
        self.active = True
        try:
            yield
        finally:
            self.active = False


@pytest.mark.parametrize('name', aux.PORT)
def test_discovery_and_admission(name):
    async def run():
        scheduler = Scheduler()
        app = aux.make_app(name, scheduler)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
            health = (await client.get('/health')).json()
            assert health['status'] == 'ok' and health['state'] == 'offline' and health['loaded'] is False
            model = (await client.get('/v1/models')).json()['data'][0]
            assert {'pid', 'error'}.isdisjoint(health.keys() | model.keys())
            if name == 'asr':
                assert model['id'] == 'qwen3-asr-1.7b'
                assert health['max_seconds'] == 7200 and health['max_bytes'] == 536870912
                assert health['device'] == 'cuda' and health['dtype'] == 'bfloat16'
            elif name == 'rerank':
                assert model['id'] == 'bge-reranker-base'
                assert health['device'] == 'cuda' and health['dtype'] == 'float16'
            else:
                assert model['id'] == 'text-embedding-qwen3-embedding-0.6b'
                assert model['meta']['ftype'] == 'Q8_0'
            assert (await client.post('/slots')).status_code == 404
            assert (await client.get(aux.PATH[name])).status_code == 405
            assert scheduler.calls == [('status', name)] * 2
            for error, status in [(asyncio.QueueFull(), 429), (RuntimeError(), 503), (aux.HTTPException(429), 429)]:
                scheduler.error = error
                assert (await client.post(aux.PATH[name])).status_code == status
    asyncio.run(run())


@pytest.mark.parametrize('name,content_type,code', [
    ('asr', 'multipart/form-data; boundary=abc', 200), ('embedding', 'application/json', 429),
    ('embedding', 'application/json', 503), ('rerank', 'application/json', 200)])
def test_streams_both_ways(monkeypatch, name, content_type, code):
    scheduler = Scheduler()
    events = []

    class Body(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'one'
            assert events[-1]['body'] == b'one' and scheduler.active
            yield b'two'

    class Backend(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request):
            assert request.headers['content-type'] == content_type
            assert str(request.url) == aux._url(name) + aux.PATH[name] + '?a=1'
            assert request.extensions['timeout']['read'] == (14400 if name == 'asr' else 3600)
            assert not events
            async for chunk in request.stream:
                if chunk:
                    events.append(chunk)
            assert events == [b'first', b'last']
            return httpx.Response(code, stream=Body(), headers={'Retry-After': '3'})

    async def receive():
        assert scheduler.active
        return {'type': 'http.request', 'body': b'last' if events else b'first', 'more_body': not events}

    async def send(message):
        assert scheduler.active
        events.append(message)

    monkeypatch.setattr(httpx.AsyncClient, '_init_transport', lambda *a, **kw: Backend())
    scope = dict(type='http', method='POST', path=aux.PATH[name], query_string=b'a=1',
                 headers=[(b'content-type', content_type.encode())], client=('127.0.0.1', 1234))
    asyncio.run(aux.make_app(name, scheduler)(scope, receive, send))
    assert events[2]['status'] == code and (b'retry-after', b'3') in events[2]['headers']
    assert events[-2]['body'] == b'two' and not scheduler.active
    assert scheduler.calls == [('use', name)]


def test_disconnect_drains_under_lease(monkeypatch):
    scheduler = Scheduler()
    waiting, finish = asyncio.Event(), asyncio.Event()

    class Body(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'first'
            waiting.set()
            await finish.wait()
            assert scheduler.active
            yield b'last'

    async def send(message):
        if message['type'] == 'http.response.body':
            raise BrokenPipeError

    async def receive():
        return {'type': 'http.request', 'body': b'{}'}

    async def run():
        app = aux.make_app('embedding', scheduler)
        scope = dict(type='http', method='POST', path='/v1/embeddings', headers=[], query_string=b'')
        task = asyncio.create_task(app(scope, receive, send))
        await asyncio.wait_for(waiting.wait(), 2)
        task.cancel()
        await asyncio.sleep(0)
        assert scheduler.active
        finish.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not scheduler.active

    backend = httpx.MockTransport(lambda request: httpx.Response(200, stream=Body()))
    monkeypatch.setattr(httpx.AsyncClient, '_init_transport', lambda *a, **kw: backend)
    asyncio.run(run())


@pytest.mark.parametrize('name', aux.PORT)
def test_adoption_busy_and_stop(monkeypatch, name):
    proc = Mock(pid=123)
    proc.exe.return_value = aux._command(name)[0]
    proc.cmdline.return_value = aux._command(name)
    proc.memory_info.return_value.rss = 128 * 2**20
    listener = SimpleNamespace(pid=123, status='LISTEN', laddr=SimpleNamespace(ip=aux.HOST, port=aux.PORT[name]))
    listeners = [listener]
    monkeypatch.setattr(aux.psutil, 'Process', lambda pid: proc)
    monkeypatch.setattr(aux.psutil, 'net_connections', lambda kind: listeners)
    monkeypatch.setattr(aux.psutil, 'process_iter', lambda attrs: [])
    monkeypatch.setattr(aux, '_spawn', Mock(side_effect=AssertionError))
    proc.terminate.side_effect = listeners.clear
    busy = True
    loaded = True

    def backend(request):
        nonlocal loaded
        assert request.url.port == aux.PORT[name]
        if request.url.path == '/load' and name == 'rerank':
            loaded = True
            return httpx.Response(200, json=dict(status='ok', loaded=loaded))
        if request.url.path == '/unload' and name == 'rerank':
            loaded = False
            return httpx.Response(200, json=dict(status='ok', loaded=loaded))
        if request.url.path == '/health':
            body = dict(status='ok', busy=busy, model=aux.MODEL[name])
            if name in ('asr', 'rerank'):
                body.update(device='cuda', dtype='bfloat16' if name == 'asr' else 'float16')
            if name == 'rerank':
                body.update(loaded=loaded, control_api=1)
            return httpx.Response(200, json=body)
        assert request.url.path == '/slots'
        return httpx.Response(200, json=[dict(is_processing=busy)])

    async def run():
        nonlocal busy, loaded
        workers = aux.Workers()
        expected = dict(state='ready', loaded=True, active=1, pid=123,
                        ram_mib=128, model=aux.MODEL[name], device=None, dtype=None)
        if name in ('asr', 'rerank'):
            expected.update(device='cuda', dtype='bfloat16' if name == 'asr' else 'float16')
        assert await workers.start(name) == expected
        assert (await workers.stop(name))['active'] == 1
        busy = None
        assert (await workers.stop(name))['state'] == 'error'
        busy = False
        listener.laddr.ip = '0.0.0.0'
        assert (await workers.stop(name))['state'] == 'error'
        listener.laddr.ip = aux.HOST
        proc.cmdline.return_value.append('--wrong')
        assert (await workers.start(name))['state'] == 'error'
        assert (await workers.stop(name))['state'] == 'error'
        proc.cmdline.return_value.pop()
        proc.terminate.assert_not_called()
        if name == 'rerank':
            result = await workers.stop(name)
            assert result['state'] == 'unloaded' and result['loaded'] is False
            assert not proc.terminate.called
            terminated = await workers.stop(name, terminate=True)
            assert terminated['state'] == 'offline'
            proc.terminate.assert_called_once()
        else:
            assert (await workers.stop(name))['state'] == 'offline'
            proc.terminate.assert_called_once()
        await workers.close()

    monkeypatch.setattr(httpx.AsyncClient, '_init_transport', lambda *a, **kw: httpx.MockTransport(backend))
    asyncio.run(run())


def test_old_rerank_worker_not_adopted(monkeypatch):
    proc = Mock(pid=654)
    proc.exe.return_value = aux._command('rerank')[0]
    proc.cmdline.return_value = aux._command('rerank')
    proc.memory_info.return_value.rss = 128 * 2**20
    listener = SimpleNamespace(pid=654, status='LISTEN', laddr=SimpleNamespace(ip=aux.HOST, port=aux.PORT['rerank']))
    monkeypatch.setattr(aux.psutil, 'Process', lambda pid: proc)
    monkeypatch.setattr(aux.psutil, 'net_connections', lambda kind: [listener])
    monkeypatch.setattr(aux.psutil, 'process_iter', lambda attrs: [])
    spawn = Mock(side_effect=AssertionError('old worker must not be replaced by spawn'))
    monkeypatch.setattr(aux, '_spawn', spawn)

    def backend(request):
        assert request.url.path == '/health'
        return httpx.Response(200, json=dict(status='ok', busy=False, model=aux.MODEL['rerank'],
                                             loaded=True, device='cuda', dtype='float16'))

    async def run():
        workers = aux.Workers()
        info = await workers.status('rerank')
        assert info['state'] == 'error' and info['loaded'] is False
        info = await workers.start('rerank')
        assert info['state'] == 'error' and not spawn.called
        await workers.close()

    monkeypatch.setattr(httpx.AsyncClient, '_init_transport', lambda *a, **kw: httpx.MockTransport(backend))
    asyncio.run(run())


def test_rerank_access_controls(monkeypatch, tmp_path):
    key_file = tmp_path / 'key'
    key_file.write_text('test-secret\n', encoding='ascii')
    clients = tmp_path / 'clients'
    clients.write_text('10.0.0.5\n', encoding='utf-8')
    monkeypatch.setattr(aux, 'RERANK_KEY_FILE', key_file)
    monkeypatch.setattr(aux, 'RERANK_CLIENTS_FILE', clients)
    scheduler = Scheduler()
    app = aux.make_app('rerank', scheduler)

    async def call(peer, headers=None, path='/health', method='GET'):
        sent = []

        async def receive():
            return {'type': 'http.request', 'body': b''}

        async def send(message):
            sent.append(message)

        scope = {'type': 'http', 'method': method, 'path': path, 'query_string': b'',
                 'headers': headers or [], 'client': (peer, 1234) if peer else None}
        await app(scope, receive, send)
        return next(m['status'] for m in sent if m['type'] == 'http.response.start')

    async def run():
        good = [(b'authorization', b'Bearer test-secret')]
        assert await call('10.0.0.5', good) == 200
        assert await call('10.0.0.5', []) == 401
        assert await call('10.0.0.5', [(b'authorization', b'Bearer wrong')]) == 401
        assert await call('10.0.0.6', good) == 403
        assert await call('8.8.8.8', good) == 403
        assert await call('', good) == 403
        assert await call('127.0.0.1', good) == 200
        assert await call('10.0.0.5', good, '/load', 'POST') == 404
        assert await call('10.0.0.5', good, '/unload', 'POST') == 404
        assert await call('10.0.0.5', [], '/load', 'POST') == 401
        assert await call('127.0.0.1', good, '/load', 'POST') == 404

    asyncio.run(run())


def test_rerank_warm_worker_reloads_without_spawn(monkeypatch):
    proc = Mock(pid=321)
    proc.exe.return_value = aux._command('rerank')[0]
    proc.cmdline.return_value = aux._command('rerank')
    proc.memory_info.return_value.rss = 256 * 2**20
    listener = SimpleNamespace(pid=321, status='LISTEN', laddr=SimpleNamespace(ip=aux.HOST, port=aux.PORT['rerank']))
    listeners = [listener]
    proc.terminate.side_effect = listeners.clear
    monkeypatch.setattr(aux.psutil, 'Process', lambda pid: proc)
    monkeypatch.setattr(aux.psutil, 'net_connections', lambda kind: listeners)
    monkeypatch.setattr(aux.psutil, 'process_iter', lambda attrs: [])
    spawn = Mock(side_effect=AssertionError('warm worker must not spawn'))
    monkeypatch.setattr(aux, '_spawn', spawn)
    loaded = False
    paths = []

    def backend(request):
        nonlocal loaded
        paths.append(request.url.path)
        if request.url.path == '/load':
            loaded = True
            return httpx.Response(200, json=dict(status='ok', loaded=True))
        if request.url.path == '/unload':
            loaded = False
            return httpx.Response(200, json=dict(status='ok', loaded=False))
        assert request.url.path == '/health'
        return httpx.Response(200, json=dict(status='ok', busy=False, model=aux.MODEL['rerank'],
                                             loaded=loaded, control_api=1, device='cuda', dtype='float16'))

    async def run():
        workers = aux.Workers()
        status = await workers.status('rerank')
        assert status['state'] == 'unloaded' and status['loaded'] is False
        started = await workers.start('rerank')
        assert started['state'] == 'ready' and started['loaded'] is True and started['active'] == 0
        assert not spawn.called
        assert '/load' in paths
        unloaded = await workers.stop('rerank')
        assert unloaded['state'] == 'unloaded' and unloaded['loaded'] is False
        assert '/unload' in paths
        assert not proc.terminate.called
        again = await workers.start('rerank')
        assert again['state'] == 'ready' and again['loaded'] is True
        terminated = await workers.stop('rerank', terminate=True)
        assert terminated['state'] == 'offline'
        assert proc.terminate.called
        await workers.close()

    monkeypatch.setattr(httpx.AsyncClient, '_init_transport', lambda *a, **kw: httpx.MockTransport(backend))
    asyncio.run(run())
