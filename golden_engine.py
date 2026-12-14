"""Local Windows adapter for the Golden SlenderEngine launcher."""
import asyncio
import errno
import hashlib
import json
import os
import subprocess
import sys
import threading
from pathlib import Path

import httpx
import psutil

MODEL = 'Qwen4-35B-A3B'
PRESET = 'golden_qwen4_8gb'
_ROOT = Path(__file__).resolve().parent.parent
_LAUNCH_LOCK = threading.Lock()
_CHILDREN = {}
_LOG_LIMIT = 20 * 1024 * 1024
_RUNTIME = Path(__file__).resolve().parent / '.runtime'


def log_dir():
    override = os.environ.get('GOLDEN_LOG_DIR')
    return Path(override) if override else _RUNTIME


def read_log(tail=200, limit=256 * 1024, port=None):
    """Return the engine log's tail. Never raises for a missing or locked file."""
    port = os.environ.get('GOLDEN_PORT', '8090') if port is None else str(port)
    if not port.isascii() or not port.isdecimal():
        return ''
    try:
        port = int(port)
    except ValueError:
        return ''
    if not 1 <= port <= 65535:
        return ''
    path = log_dir() / f'slender-{port}.log'
    try:
        with open(path, 'rb') as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            handle.seek(max(0, size - limit))
            text = handle.read(limit).decode('utf-8', 'replace')
    except OSError:
        return ''
    lines = text.splitlines()
    return '\n'.join(lines[-tail:])


def _listening(port):
    return any(c.status == psutil.CONN_LISTEN and c.laddr.port == port
               for c in psutil.net_connections(kind='tcp'))


def _starting(port):
    for proc in psutil.process_iter(['name', 'cmdline']):
        args = proc.info['cmdline'] or []
        if (proc.info['name'] or '').lower() not in ('python.exe', 'pythonw.exe'):
            continue
        if 'server' in args and '--port' in args and str(port) in args:
            return True
    return False


def _refused(exc):
    while exc is not None:
        if isinstance(exc, ConnectionRefusedError) or (
                isinstance(exc, OSError) and exc.errno in (errno.ECONNREFUSED, 10061)):
            return True
        exc = exc.__cause__ or exc.__context__
    return False


def _object(response):
    try:
        data = response.json()
    except (ValueError, RecursionError):
        data = None
    if not isinstance(data, dict) or data.get('error'):
        raise RuntimeError('SlenderEngine 返回无效响应或报告错误')
    return data


def _metrics(text, loaded):
    names = ('slenderengine_loaded', 'slenderengine_active_requests', 'slenderengine_requests_total')
    values = {}
    for line in text.splitlines():
        parts = line.split()
        if not parts or parts[0] not in names:
            continue
        if (len(parts) != 2 or parts[0] in values or not parts[1].isascii()
                or not parts[1].isdigit() or len(parts[1]) > 20):
            raise RuntimeError('SlenderEngine 指标无效')
        values[parts[0]] = int(parts[1])
    if len(values) != 3 or values[names[0]] != int(loaded):
        raise RuntimeError('SlenderEngine 指标缺失或状态不一致')
    return values[names[1]], values[names[2]]


class Engine:
    def __init__(self):
        env = os.environ.get
        try:
            self.port = int(env('GOLDEN_PORT', '8090'))
            self.timeout = int(env('GOLDEN_START_TIMEOUT', '300'))
            if not 1 <= self.port <= 65535 or not 0 < self.timeout <= 86400:
                raise ValueError
        except ValueError:
            raise RuntimeError('端口或启动超时配置无效') from None
        self.bind = env('GOLDEN_BIND', '127.0.0.1')
        if self.bind not in ('0.0.0.0', '127.0.0.1'):
            raise RuntimeError('绑定地址配置无效')
        self.home = Path(env('GOLDEN_ENGINE_DIR', _ROOT / 'Golden-Qwen4-8GB' / 'SlenderEngine'))
        self.python = Path(env('GOLDEN_PYTHON', 'D:/python/python.exe'))
        self.cuda = env('GOLDEN_CUDA_BIN', r'C:\Program Files\NVIDIA GPU Computing Toolkit\CUDA\v13.5\bin')
        local = Path(env('LOCALAPPDATA', Path.home() / 'AppData' / 'Local'))
        self.presets = Path(env('GOLDEN_PRESETS_FILE', local / 'golden-qwen4-8gb' / 'presets' /
                                f'{PRESET}_port{self.port}.json'))
        self.gguf = self.home.parent / 'Golden-Qwen4-35B-A3B-8GB-Q4.gguf'
        self._lock = asyncio.Lock()
        self._client = httpx.AsyncClient(base_url=f'http://127.0.0.1:{self.port}',
                                         trust_env=False, timeout=5)

    def _check_config(self, cfg):
        model = cfg.get('model') if isinstance(cfg, dict) else None
        if not isinstance(model, str) or Path(model) != self.gguf:
            raise RuntimeError('模型文件与 Golden 预设不符')

    def _check_presets(self, data):
        items = data.get('presets') if isinstance(data, dict) else None
        matches = [p for p in items if isinstance(p, dict) and p.get('id') == PRESET] if isinstance(items, list) else []
        if len(matches) != 1:
            raise RuntimeError('无法确认 Golden 预设')
        self._check_config(matches[0].get('engine'))

    async def _request(self, method, path, **kwargs):
        try:
            response = await self._client.request(method, path, **kwargs)
        except httpx.ConnectError as exc:
            if path == '/v1/status' and _refused(exc):
                try:
                    if not await asyncio.to_thread(_listening, self.port):
                        return None
                except (OSError, psutil.Error):
                    pass
            raise RuntimeError('无法确认 SlenderEngine 连接或端口状态') from None
        except (httpx.HTTPError, RuntimeError, ValueError, TypeError, OverflowError, RecursionError):
            raise RuntimeError('SlenderEngine 请求失败或超时') from None
        if response.status_code != 200:
            raise RuntimeError(f'SlenderEngine 请求失败 (HTTP {response.status_code})')
        return response

    async def offline_for_switch(self):
        # Windows may spend two seconds refusing a connect to an unused port.
        return not await asyncio.to_thread(_listening, self.port)

    async def status(self) -> dict:
        response = await self._request('GET', '/v1/status')
        if response is None:
            return dict(state='offline', loaded=False, model=None, active_preset=None,
                        resident_mib=None, max_context=0, active=0, requests=0)
        data = _object(response)
        state, loaded = data.get('state'), data.get('loaded')
        if (state not in ('ready', 'loading', 'unloaded', 'unloading')
                or loaded is not (state == 'ready') or data.get('active_preset') != PRESET
                or data.get('model') != (MODEL if loaded else None)):
            raise RuntimeError('无法确认目标模型、预设或引擎状态')
        self._check_config(data.get('launch_config'))
        context, resident = data.get('max_context'), data.get('resident_mib')
        if (type(context) is not int or context < int(loaded) or
                (resident is not None and (type(resident) not in (int, float) or not 0 <= resident < float('inf')))):
            raise RuntimeError('SlenderEngine 状态数据无效')
        active, requests = _metrics((await self._request('GET', '/metrics')).text, loaded)
        gpu = data.get('vram') or {}
        capacity = {f'gpu_{key}': gpu[key] for key in ('total_mib', 'free_mib', 'used_mib')
                    if isinstance(gpu, dict) and type(gpu.get(key)) in (int, float)}
        progress = data.get('load_progress')
        percent = progress.get('percent') if isinstance(progress, dict) else progress
        if type(percent) is not float and type(percent) is not int:
            percent = None
        elif not 0 <= percent <= 100:
            percent = None
        return dict(state=state, loaded=loaded, model=data.get('model'), active_preset=PRESET,
                    resident_mib=resident, max_context=context, active=active, requests=requests,
                    load_percent=percent, **capacity)

    def _launch_presets(self):
        # PresetStore reads strict UTF-8. Some Windows launchers write GBK or a BOM.
        raw = self.presets.read_bytes()
        try:
            text = raw.decode('utf-8-sig')
        except UnicodeDecodeError:
            text = raw.decode('gbk')
        self._check_presets(json.loads(text))
        encoded = text.encode('utf-8')
        if encoded == raw:
            return self.presets
        runtime = Path(__file__).resolve().parent / '.runtime'
        runtime.mkdir(mode=0o700, exist_ok=True)
        digest = hashlib.sha256(encoded).hexdigest()[:16]
        copy = runtime / f'presets-{digest}.utf8.json'
        try:
            with copy.open('xb') as out:
                out.write(encoded)
        except FileExistsError:
            if copy.read_bytes() != encoded:
                raise RuntimeError('UTF-8 预设副本与原文件不一致，请检查预设配置') from None
        return copy

    def _launch(self):
        with _LAUNCH_LOCK:
            child = _CHILDREN.get(self.port)
            if child is not None and child.poll() is None:
                return child
            if _listening(self.port) or _starting(self.port):
                return None
            if not self.home.is_absolute() or not self.presets.is_absolute():
                raise RuntimeError('引擎和预设必须使用绝对路径')
            python = self.python.resolve()
            if (not self.python.is_absolute() or not python.is_file() or
                    python.is_relative_to(Path(__file__).parent / '.venv') or
                    (sys.prefix != sys.base_prefix and python.is_relative_to(Path(sys.prefix)))):
                raise RuntimeError('请配置独立的 SlenderEngine Python 解释器')
            presets = self._launch_presets()
            env = os.environ.copy()
            for key in ('VIRTUAL_ENV', 'PYTHONHOME', '__PYVENV_LAUNCHER__'):
                env.pop(key, None)
            env.update(PYTHONPATH=str(self.home), PYTHONIOENCODING='utf-8', PYTHONUNBUFFERED='1',
                       PATH=os.pathsep.join((self.cuda, str(python.parent), env.get('PATH', ''))))
            args = [str(python), '-m', 'server', '--host', self.bind, '--port', str(self.port),
                    '--bin-dir', str(self.home / 'build'), '--park', 'ram',
                    '--presets-file', str(presets), '--preset', PRESET]
            # The shim owns the engine and its rotating log, so output survives a
            # manager restart. It runs no pip/venv code and takes the same argv.
            wrapper = [str(self._python_for_shim()), str(Path(__file__).with_name('engine_log.py')),
                       '--port', str(self.port), '--', *args]
            child = subprocess.Popen(wrapper, cwd=self.home, env=env, shell=False,
                                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                     stderr=subprocess.DEVNULL, creationflags=0x08000000)
            _CHILDREN[self.port] = child
            return child

    def _python_for_shim(self):
        exe = Path(sys.executable)
        windowless = exe.with_name('pythonw.exe')
        return windowless if windowless.is_file() else exe

    async def start(self) -> dict:
        async with self._lock:
            try:
                async with asyncio.timeout(self.timeout):
                    return await self._start()
            except TimeoutError:
                raise RuntimeError('等待 SlenderEngine 就绪超时') from None

    async def _start(self):
        launched = activated = False
        child = None
        while True:
            info = await self.status()
            if info['loaded']:
                return info
            if info['state'] == 'offline':
                if activated:
                    raise RuntimeError('预设激活后服务失去连接')
                try:
                    if not launched:
                        child = await asyncio.to_thread(self._launch)
                        launched = True
                    if child is not None and child.poll() is not None:
                        raise RuntimeError('SlenderEngine 启动进程已退出')
                except (OSError, ValueError, psutil.Error, subprocess.SubprocessError, RecursionError):
                    raise RuntimeError('无法检查或启动 SlenderEngine，请检查本地配置') from None
            elif info['state'] == 'unloaded' and not activated:
                presets = _object(await self._request('GET', '/v1/presets'))
                self._check_presets(presets)
                if presets.get('active_preset') != PRESET or info['active']:
                    raise RuntimeError('预设不符或引擎忙，无法激活')
                current = await self.status()
                if current['state'] == 'unloaded' and not current['active']:
                    _object(await self._request('POST', f'/v1/presets/{PRESET}/activate', timeout=self.timeout))
                    activated = True
                    continue
            await asyncio.sleep(0.5)

    async def stop(self) -> dict:
        async with self._lock:
            previous = None
            for _ in range(2):
                info = await self.status()
                if info['state'] in ('offline', 'unloaded'):
                    return info
                if (not info['loaded'] or info['active'] or
                        (previous is not None and info['requests'] != previous)):
                    raise RuntimeError('引擎忙或状态变化，拒绝卸载')
                previous = info['requests']
            _object(await self._request('POST', '/v1/engine/unload', timeout=120))
            info = await self.status()
            if info['state'] != 'unloaded' or info['active']:
                raise RuntimeError('无法确认模型已卸载')
            return info

    async def chat(self, payload: dict) -> dict:
        if not isinstance(payload, dict) or payload.get('model', MODEL) != MODEL:
            raise RuntimeError('聊天请求或模型无效')
        if not (await self.status())['loaded']:
            raise RuntimeError('目标模型尚未就绪')
        body = {**payload, 'model': MODEL, 'stream': False}
        return _object(await self._request('POST', '/v1/chat/completions', json=body, timeout=600))

    async def close(self):
        try:
            await self._client.aclose()
        except (httpx.HTTPError, OSError, RuntimeError):
            raise RuntimeError('关闭 SlenderEngine 客户端失败') from None


def capped_log(port):
    """Append-only writer that rotates at a fixed size instead of growing without bound."""
    directory = log_dir()
    directory.mkdir(mode=0o700, exist_ok=True)
    return _CappedLog(directory, port, limit=_LOG_LIMIT)


class _CappedLog:
    def __init__(self, directory, port, limit=None):
        self.path = directory / f'slender-{port}.log'
        self.old = directory / f'slender-{port}.1.log'
        self.limit = limit or _LOG_LIMIT
        self.handle = open(self.path, 'ab')

    def _rotate(self):
        self.handle.close()
        try:
            self.path.replace(self.old)
        except OSError:
            try:
                self.path.unlink()
            except OSError:
                pass
        self.handle = open(self.path, 'ab')

    def write(self, chunk):
        if self.handle.tell() + len(chunk) > self.limit:
            self._rotate()
        self.handle.write(chunk)
        self.handle.flush()

    def close(self):
        if not self.handle.closed:
            self.handle.close()
