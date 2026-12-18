"""Local auxiliary workers and their independently mounted HTTP gateways."""
import asyncio
import ipaddress
import os
from pathlib import Path
import secrets
import ssl
import subprocess
import time

import httpx
import psutil
from starlette.applications import Starlette
from starlette.exceptions import HTTPException
from starlette.requests import ClientDisconnect, Request
from starlette.responses import JSONResponse
from starlette.routing import Route


# Avoid reloading the Windows certificate store per forwarded request.
_TLS = ssl.create_default_context()
ROOT = Path(__file__).resolve().parents[1]
RUNTIME = Path(__file__).resolve().parent / '.runtime'
ASR = ROOT / 'Qwen3-ASR-1.7B'
SERVER = ROOT / 'local-llm-lab/models/qwen3-asr-1.7b/server.py'
EMBED = ROOT / 'Qwen3-Embedding-0.6B'
RERANK = ROOT / 'bge-reranker-base'
RERANK_SERVER = RERANK / 'server.py'
RERANK_KEY_FILE = RUNTIME / 'rerank-key'
RERANK_CLIENTS_FILE = RUNTIME / 'rerank-clients'
HOST = '127.0.0.1'
PORT = {'asr': 19081, 'embedding': 19082, 'rerank': 19083}
MODEL = {'asr': 'qwen3-asr-1.7b', 'embedding': 'text-embedding-qwen3-embedding-0.6b', 'rerank': 'bge-reranker-base'}
PATH = {'asr': '/v1/audio/transcriptions', 'embedding': '/v1/embeddings', 'rerank': '/v1/rerank'}


def _url(name):
    return f'http://{HOST}:{PORT[name]}'


def _command(name):
    if name == 'asr':
        return [str(ASR / 'runtime-gpu/Scripts/python.exe'), str(SERVER)]
    if name == 'rerank':
        return [str(RERANK / 'runtime/Scripts/python.exe'), str(RERANK_SERVER)]
    return [str(EMBED / 'runtime/b13267/llama-server.exe'), '--host', HOST,
            '--port', str(PORT[name]), '-m', str(EMBED / 'weights/Qwen3-Embedding-0.6B-Q8_0.gguf'),
            '-a', MODEL[name], '--embedding', '--pooling', 'last', '-ngl', '0', '-t', '4',
            '-tb', '4', '-np', '1', '-c', '2048', '-b', '2048', '-ub', '2048', '--slots']


def _spawn(name):
    data = {'asr': ASR, 'rerank': RERANK}.get(name, EMBED)
    env = os.environ.copy()
    if name == 'asr':
        env.update(ASR_BIND=HOST, ASR_PORT=str(PORT[name]), PYTHONUTF8='1', ASR_DEVICE='cuda')
    elif name == 'rerank':
        env.update(RERANK_HOST=HOST, RERANK_PORT=str(PORT[name]), PYTHONUTF8='1', RERANK_IDLE_SECONDS='0')
        env.pop('RERANK_API_KEY', None)
        env.pop('RERANK_ALLOW_NON_LOOPBACK', None)
    logs = data / 'logs'
    logs.mkdir(exist_ok=True)
    with (logs / f'worker-{time.time_ns()}.log').open('ab') as log:
        return subprocess.Popen(_command(name), cwd=data, env=env, stdin=subprocess.DEVNULL,
                                stdout=log, stderr=subprocess.STDOUT,
                                creationflags=subprocess.CREATE_NO_WINDOW)


def _matches(proc, name):
    args = proc.cmdline()
    expected = _command(name)
    exe = Path(expected[0])
    if not args or Path(args[0]) != exe:
        return False
    if name == 'embedding':
        # Accept the original start.ps1 arguments and our explicit --slots.
        return Path(proc.exe()) == exe and args[1:] in (expected[1:], expected[1:-1])
    server = SERVER if name == 'asr' else RERANK_SERVER
    if len(args) != 2 or Path(args[1]) != server:
        return False
    if Path(proc.exe()) == exe:
        return True
    # Windows venv launchers wait for a base interpreter which owns the socket.
    parent = proc.parent()
    if not parent or Path(parent.exe()) != exe or parent.cmdline() != args:
        return False
    for line in (Path(expected[0]).parents[1] / 'pyvenv.cfg').read_text('utf-8').splitlines():
        key, _, value = line.partition('=')
        if key.strip() == 'home':
            return Path(proc.exe()) == Path(value.strip()) / 'python.exe'
    return False


def _owner(name):
    listeners = [c for c in psutil.net_connections(kind='tcp')
                 if c.status == psutil.CONN_LISTEN and c.laddr.port == PORT[name]]
    if not listeners:
        return None
    if len(listeners) != 1 or listeners[0].laddr.ip != HOST or not listeners[0].pid:
        raise RuntimeError('Unexpected listener')
    proc = psutil.Process(listeners[0].pid)
    if not _matches(proc, name):
        raise RuntimeError('Unexpected port owner')
    return proc


def _starting(name):
    # Also recognize a previous manager's worker while weights are loading.
    for proc in psutil.process_iter(['name']):
        if (proc.info['name'] or '').lower() != Path(_command(name)[0]).name.lower():
            continue
        try:
            if not _matches(proc, name):
                continue
            if name == 'asr' and proc.environ().get('ASR_PORT') != str(PORT[name]):
                continue
            if name == 'rerank' and proc.environ().get('RERANK_PORT') != str(PORT[name]):
                continue
            return proc
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    return None


def _terminate(name, proc):
    if _owner(name) != proc or not proc.is_running():
        raise RuntimeError('Worker changed')
    proc.terminate()
    proc.wait(timeout=10)


async def _activity(client, name):
    health = await client.get(_url(name) + '/health', timeout=5)
    if health.status_code == 503:
        return None
    data = health.raise_for_status().json()
    if not isinstance(data, dict) or data.get('status') != 'ok':
        raise RuntimeError('Invalid health response')
    if name in ('asr', 'rerank'):
        label = 'ASR' if name == 'asr' else 'Reranker'
        if data.get('model') != MODEL[name] or type(data.get('busy')) is not bool:
            raise RuntimeError(f'Invalid {label} status')
        device, dtype = data.get('device'), data.get('dtype')
        if not isinstance(device, str) or not isinstance(dtype, str):
            raise RuntimeError(f'Invalid {label} device status')
        loaded = True
        if name == 'rerank':
            if data.get('control_api') != 1:
                raise RuntimeError('Incompatible Reranker worker control API')
            if type(data.get('loaded')) is not bool:
                raise RuntimeError('Invalid Reranker load status')
            loaded = data['loaded']
        return int(data['busy']), device, dtype, loaded
    response = await client.get(_url(name) + '/slots', timeout=5)
    slots = response.raise_for_status().json()
    if not isinstance(slots, list) or not slots or any(
            not isinstance(s, dict) or type(s.get('is_processing')) is not bool for s in slots):
        raise RuntimeError('Invalid slot status')
    return sum(s['is_processing'] for s in slots), None, None, True


_ERRORS = (OSError, psutil.Error, httpx.HTTPError, RuntimeError, ValueError, subprocess.SubprocessError)


class Workers:
    def __init__(self):
        self._locks = {name: asyncio.Lock() for name in PORT}
        self._client = httpx.AsyncClient(trust_env=False, limits=httpx.Limits(max_keepalive_connections=0))
        self._children = {}

    async def close(self):
        """Leave loaded workers available for adoption by the next manager."""
        await self._client.aclose()

    async def _inspect(self, name):
        info = dict(state='offline', loaded=False, active=0, pid=None, ram_mib=0, model=MODEL[name], device=None, dtype=None)
        try:
            proc = await asyncio.to_thread(_owner, name)
            listening = proc is not None
            if not listening:
                child = self._children.get(name)
                if child and child.poll() is None:
                    proc = psutil.Process(child.pid)
                else:
                    proc = await asyncio.to_thread(_starting, name)
                if not proc:
                    return info, None
            info.update(pid=proc.pid, ram_mib=round(proc.memory_info().rss / 2**20, 1), state='starting')
            if listening:
                activity = await _activity(self._client, name)
                if activity is not None:
                    active, device, dtype, loaded = activity
                    state = 'unloaded' if name == 'rerank' and not loaded else 'ready'
                    info.update(state=state, loaded=loaded, active=active)
                    if device is not None:
                        info.update(device=device, dtype=dtype)
            return info, proc
        except _ERRORS as exc:
            info.update(state='error', error=str(exc))
            return info, None

    async def status(self, name):
        return (await self._inspect(name))[0]

    async def start(self, name):
        async with self._locks[name]:
            info = await self.status(name)
            if info['state'] == 'offline':
                try:
                    self._children[name] = await asyncio.to_thread(_spawn, name)
                except _ERRORS as exc:
                    return dict(info, state='error', error=str(exc))
            elif name == 'rerank':
                if info['state'] == 'ready' and info['loaded']:
                    return info
                if info['state'] not in ('starting', 'unloaded', 'ready'):
                    return info
            elif info['state'] != 'starting':
                return info
            deadline = time.monotonic() + 180
            load_requested = False
            while time.monotonic() < deadline:
                if name == 'rerank' and info['state'] == 'unloaded' and not load_requested:
                    load_requested = True
                    try:
                        response = await self._client.post(_url(name) + '/load', timeout=120)
                        response.raise_for_status()
                    except _ERRORS as exc:
                        return dict(info, state='error', error=str(exc))
                    info = await self.status(name)
                    if info['state'] == 'ready' and info['loaded']:
                        return info
                    continue
                await asyncio.sleep(0.5)
                info = await self.status(name)
                if info['state'] == 'offline':
                    return dict(info, state='error', error='Worker exited during startup')
                if name == 'rerank':
                    if info['state'] == 'ready' and info['loaded']:
                        return info
                    if info['state'] not in ('starting', 'unloaded', 'ready'):
                        return info
                elif info['state'] != 'starting':
                    return info
            return dict(info, state='error', error='Worker startup timed out')

    async def stop(self, name, terminate=False):
        async with self._locks[name]:
            info, proc = await self._inspect(name)
            if name == 'rerank':
                if terminate:
                    if info['state'] == 'offline':
                        return info
                    if info['state'] not in ('ready', 'unloaded') or info['active']:
                        return info
                    try:
                        await asyncio.to_thread(_terminate, name, proc)
                    except _ERRORS as exc:
                        return dict(info, state='error', error=str(exc))
                    self._children.pop(name, None)
                    return await self.status(name)
                if info['state'] == 'unloaded' and not info['loaded']:
                    return info
                if info['state'] != 'ready' or info['active']:
                    return info
                try:
                    response = await self._client.post(_url(name) + '/unload', timeout=30)
                    response.raise_for_status()
                except _ERRORS as exc:
                    return dict(info, state='error', error=str(exc))
                deadline = time.monotonic() + 30
                while time.monotonic() < deadline:
                    info, _ = await self._inspect(name)
                    if (info['state'] == 'unloaded' and not info['loaded']) or info['state'] in ('offline', 'error'):
                        return info
                    await asyncio.sleep(0.2)
                return dict(info, state='error', error='Reranker unload timed out')
            if info['state'] != 'ready' or info['active']:
                return info
            try:
                await asyncio.to_thread(_terminate, name, proc)
            except _ERRORS as exc:
                return dict(info, state='error', error=str(exc))
            self._children.pop(name, None)
            return await self.status(name)


class _Relay:
    def __init__(self, name, scheduler):
        self.name = name
        self.scheduler = scheduler

    async def __call__(self, scope, receive, send):
        # The lease belongs to the transfer. Cancellation of the public ASGI
        # request must not cancel inference after the upload has completed.
        transfer = asyncio.create_task(self._forward(Request(scope, receive), send))
        try:
            await asyncio.shield(transfer)
        except asyncio.CancelledError:
            await asyncio.shield(transfer)
            raise

    async def _forward(self, request, send):
        started = disconnected = False

        async def emit(message):
            nonlocal disconnected
            if not disconnected:
                try:
                    await send(message)
                except OSError:
                    # Continue draining the backend until it finishes.
                    disconnected = True

        try:
            async with self.scheduler.use(self.name):
                headers = {k: request.headers[k] for k in ('content-type', 'content-length', 'content-encoding', 'accept')
                           if k in request.headers}
                url = httpx.URL(_url(self.name) + PATH[self.name], query=request.scope['query_string'])
                timeout = httpx.Timeout(3600, connect=5, read=14400 if self.name == 'asr' else 3600)
                async with httpx.AsyncClient(timeout=timeout, trust_env=False, verify=_TLS) as client:
                    async with client.stream('POST', url, headers=headers, content=request.stream()) as response:
                        allowed = {b'content-type', b'content-length', b'content-encoding', b'retry-after',
                                   b'content-disposition', b'cache-control'}
                        raw = [(k.lower(), v) for k, v in response.headers.raw if k.lower() in allowed]
                        started = True
                        await emit({'type': 'http.response.start', 'status': response.status_code, 'headers': raw})
                        async for chunk in response.aiter_raw():
                            await emit({'type': 'http.response.body', 'body': chunk, 'more_body': True})
                        await emit({'type': 'http.response.body', 'body': b''})
        except ClientDisconnect:
            return
        except (httpx.HTTPError, OSError, RuntimeError, HTTPException, asyncio.QueueFull) as exc:
            if started:
                raise
            status = 429 if isinstance(exc, asyncio.QueueFull) else getattr(exc, 'status_code', 503)
            status = 429 if status == 429 else 503
            message = 'Worker busy' if status == 429 else 'Worker unavailable'
            error = JSONResponse({'error': {'message': message}}, status, headers=getattr(exc, 'headers', None))
            await error(request.scope, request.receive, emit)


def _rerank_key():
    if 'RERANK_API_KEY' in os.environ:
        return os.environ['RERANK_API_KEY'].strip()
    try:
        return RERANK_KEY_FILE.read_text(encoding='ascii').strip()
    except OSError:
        return ''


def _rerank_allowed(peer_ip):
    if 'RERANK_ALLOWED_CLIENTS' in os.environ:
        text = os.environ['RERANK_ALLOWED_CLIENTS']
    else:
        try:
            text = RERANK_CLIENTS_FILE.read_text(encoding='utf-8')
        except OSError:
            text = ''
    for item in text.replace('\n', ',').split(','):
        item = item.strip()
        if not item:
            continue
        try:
            if peer_ip in ipaddress.ip_network(item, strict=False):
                return True
        except ValueError:
            continue
    return False


def _rerank_access_error(request):
    peer = request.client.host if request.client else ''
    try:
        peer_ip = ipaddress.ip_address(peer)
    except ValueError:
        return 403, 'Forbidden client', {}
    loopback = peer_ip.is_loopback
    if not loopback and (not peer_ip.is_private or not _rerank_allowed(peer_ip)):
        return 403, 'Client address is not allowed', {}
    key = _rerank_key()
    if key:
        header = request.headers.get('authorization', '')
        scheme, _, token = header.partition(' ')
        if scheme.lower() != 'bearer' or not secrets.compare_digest(token.strip(), key):
            return 401, 'Invalid or missing API key', {'WWW-Authenticate': 'Bearer'}
    elif not loopback:
        return 403, 'API key is required for non-loopback access', {}
    return None


def _guard_rerank(app):
    async def guarded(scope, receive, send):
        if scope['type'] == 'http':
            error = _rerank_access_error(Request(scope))
            if error is not None:
                status, detail, headers = error
                await JSONResponse({'detail': detail}, status, headers=headers)(scope, receive, send)
                return
        await app(scope, receive, send)
    return guarded


def make_app(name, scheduler):
    async def health(request):
        status = await scheduler.status(name)
        public = dict(status='error' if status['state'] == 'error' else 'ok', state=status['state'],
                      loaded=status['loaded'], model=MODEL[name], busy=bool(status['active']), active=status['active'])
        if name == 'asr':
            public.update(device=status.get('device') or 'cuda', dtype=status.get('dtype') or 'bfloat16',
                          max_seconds=7200, max_bytes=512 * 1024**2)
        elif name == 'rerank':
            public.update(device=status.get('device') or 'cuda', dtype=status.get('dtype') or 'float16')
        return JSONResponse(public)

    async def models(request):
        status = await scheduler.status(name)
        model = dict(id=status.get('model') or MODEL[name], object='model',
                     owned_by='BAAI' if name == 'rerank' else 'Qwen')
        if name == 'embedding':
            model['meta'] = {'ftype': 'Q8_0'}
        return JSONResponse({'object': 'list', 'data': [model]})

    app = Starlette(routes=[Route('/health', health), Route('/v1/models', models),
                            Route(PATH[name], _Relay(name, scheduler), methods=['POST'])])
    return _guard_rerank(app) if name == 'rerank' else app
