"""Mint-only Magpie upstream and MCP server. No LAN listener or user-supplied command."""
import asyncio
from contextlib import asynccontextmanager
import json
import os
from pathlib import Path
import secrets
from typing import Any

import httpx
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from starlette.requests import Request
from starlette.responses import JSONResponse, StreamingResponse
from starlette.routing import Route
import uvicorn

ROOT = Path(__file__).resolve().parent
PRIVATE = ROOT / 'private'
BIND = os.getenv('GOLDEN_DOCKER_HOST', '172.24.0.1')
PORT = 18765
MODEL = 'Qwen4-35B-A3B'
GROUP = 'group/locl-qwen4'
DEST = os.getenv('GOLDEN_SSH', 'golden-pc')
LIMIT = 20 * 1024 * 1024
PATHS = ('/v1/chat/completions', '/v1/responses', '/v1/messages', '/v1/completions')
MODELS = ('golden', 'asr', 'embedding', 'rerank')


def credential(name):
    value = (PRIVATE / name).read_text('ascii').strip()
    if len(value) < 24:
        raise RuntimeError('Missing local credential')
    return value


def ssh_command():
    return ['ssh', '-T', '-F', '/dev/null', '-i', str(PRIVATE / 'id_ed25519'),
            '-o', 'BatchMode=yes', '-o', 'IdentitiesOnly=yes', '-o', 'StrictHostKeyChecking=yes',
            '-o', f'UserKnownHostsFile={PRIVATE / "known_hosts"}', '-o', 'ConnectTimeout=8',
            '-o', 'ServerAliveInterval=20', '-o', 'ServerAliveCountMax=3',
            '-o', 'ClearAllForwardings=yes', '-o', 'ForwardAgent=no', '--', DEST, 'golden-bridge-v1']


@asynccontextmanager
async def bridge(payload):
    wire = json.dumps(payload, ensure_ascii=False, allow_nan=False, separators=(',', ':')).encode() + b'\n'
    if len(wire) > LIMIT:
        raise ValueError('body size')
    proc = await asyncio.create_subprocess_exec(*ssh_command(), stdin=asyncio.subprocess.PIPE,
                                                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    try:
        async with asyncio.timeout(930):
            proc.stdin.write(wire)
            await proc.stdin.drain()
            proc.stdin.close()
            line = await proc.stdout.readline()
            meta = json.loads(line)
            if not isinstance(meta, dict) or meta.get('type') not in ('application/json', 'text/event-stream'):
                raise RuntimeError('Bad bridge response')
            status = meta.get('status')
            if type(status) is not int or not 200 <= status < 600:
                raise RuntimeError('Bad bridge status')
            yield status, meta['type'], proc.stdout
    finally:
        if proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            await proc.wait()


def check_model(model):
    if model not in MODELS:
        raise ValueError('model must be golden, asr, embedding or rerank')
    return model


async def control(op, model=None, idle_seconds=None, reset=False, options=None, any_state=False):
    payload = {'op': op}
    if model is not None:
        payload['model'] = model
    if op == 'configure':
        if idle_seconds is not None:
            payload['idle_seconds'] = idle_seconds
        if reset:
            payload['reset'] = True
        if options is not None:
            payload['options'] = options
    try:
        async with bridge(payload) as (status, mime, stdout):
            if status != 200 or mime != 'application/json':
                raise RuntimeError
            data = json.loads(await stdout.read())
            if not isinstance(data, dict) or (not any_state and 'state' not in data):
                raise RuntimeError
            return data
    except Exception:
        raise RuntimeError('Golden unavailable. Check the Windows host and SSH service.') from None


def failure(code):
    return JSONResponse({'error': {'message': 'Golden rejected the input' if code < 500 else 'Golden unavailable',
                                   'type': 'invalid_request_error' if code < 500 else 'server_error'}}, status_code=code)


class Relay:
    """Keep the SSH stream open until the last byte or client disconnect."""
    def __init__(self, payload):
        self.payload = payload

    async def __call__(self, scope, receive, send):
        started = False
        try:
            async with bridge(self.payload) as (status, mime, stdout):
                if status != 200:
                    response = failure(status if status >= 400 else 502)
                elif mime == 'application/json':
                    data = json.loads(await stdout.read())
                    response = JSONResponse(data)
                else:
                    async def chunks():
                        while data := await stdout.read(65536):
                            yield data
                    response = StreamingResponse(chunks(), media_type=mime,
                                                 headers={'Cache-Control':'no-cache', 'X-Accel-Buffering':'no'})
                started = True
                await response(scope, receive, send)
        except Exception:
            if started:
                raise
            await failure(502)(scope, receive, send)


async def infer(request: Request):
    data = bytearray()
    async for chunk in request.stream():
        if len(data) + len(chunk) >= LIMIT:
            return failure(413)
        data.extend(chunk)
    try:
        body = json.loads(data)
        if not isinstance(body, dict) or body.get('model') != MODEL:
            return failure(400)
    except (ValueError, RecursionError):
        return failure(400)
    path = request.url.path
    return Relay({'op': 'infer', 'path': path if path in PATHS else '/v1' + path, 'body': body})


async def models(request):
    return JSONResponse({'object': 'list', 'data': [{'id': MODEL, 'object': 'model', 'owned_by': 'golden'}]})


class Guard:
    def __init__(self, app, token):
        self.app = app
        self.expected = b'Bearer ' + token.encode('ascii')

    async def __call__(self, scope, receive, send):
        if scope['type'] == 'http':
            headers = dict(scope['headers'])
            if b'origin' in headers or not secrets.compare_digest(headers.get(b'authorization', b''), self.expected):
                return await JSONResponse({'error':'unauthorized'}, 401)(scope, receive, send)
        await self.app(scope, receive, send)


def build(token):
    mcp = FastMCP('Golden', stateless_http=True, json_response=True, log_level='WARNING',
                  transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=True,
                                                             allowed_hosts=[f'{BIND}:{PORT}']))

    @mcp.tool()
    async def models_status() -> dict[str, Any]:
        """查看 Golden、ASR、Embedding 三个模型的状态、内存、活动请求和空闲倒计时。不会加载模型。"""
        return await control('models', any_state=True)

    @mcp.tool()
    async def model_status(model: str = 'golden') -> dict[str, Any]:
        """查看单个模型状态：golden、asr、embedding 或 rerank。默认 golden。不会加载模型。"""
        return await control('status', check_model(model))

    @mcp.tool()
    async def model_start(model: str = 'golden') -> dict[str, Any]:
        """预热指定模型并等待可用。加载辅助模型前会先释放 Golden；普通 group/locl-qwen4 请求也会自动启动。"""
        return await control('start', check_model(model))

    @mcp.tool()
    async def model_stop(model: str = 'golden') -> dict[str, Any]:
        """在空闲时卸载指定模型，释放内存和显存。忙时拒绝。"""
        return await control('stop', check_model(model))

    @mcp.tool()
    async def model_restart(model: str = 'golden') -> dict[str, Any]:
        """卸载后重新加载指定模型。忙时拒绝。"""
        return await control('restart', check_model(model))

    @mcp.tool()
    async def model_configure(model: str = 'golden', idle_seconds: int | None = None,
                              reset: bool = False, options: dict[str, Any] | None = None
                              ) -> dict[str, Any]:
        """调整空闲回收时间或 Golden 的采样默认值。辅助模型只接受 idle_seconds。
        idle_seconds 取 0 或 30~86400 秒，0 关闭定时回收；reset=true 先恢复默认值。"""
        return await control('configure', check_model(model), idle_seconds, reset, options,
                             any_state=True)

    @mcp.tool()
    async def model_chat(prompt: str, max_tokens: int = 2048, thinking: bool = False,
                         temperature: float = 0.3, system: str = '') -> dict[str, Any]:
        """将文本任务委派给 Windows Golden。经 Magpie 本地专属组推理，自动唤醒。"""
        if not prompt.strip() or len(prompt) + len(system) > 500000 or not 1 <= max_tokens <= 16384 or not 0 <= temperature <= 2:
            raise ValueError('Invalid prompt or generation settings')
        messages = [{'role':'system','content':system}] if system else []
        messages.append({'role':'user','content':prompt})
        body = {'model':GROUP, 'messages':messages, 'stream':False, 'temperature':temperature,
                'max_tokens':max_tokens, 'chat_template_kwargs':{'enable_thinking':thinking}}
        try:
            async with httpx.AsyncClient(timeout=940, trust_env=False) as client:
                res = await client.post('http://127.0.0.1:3425/v1/chat/completions', json=body,
                                        headers={'Authorization':'Bearer ' + credential('caller')})
                res.raise_for_status()
                raw = res.json()
                choice = raw['choices'][0]
                answer = choice['message']['content']
                if not isinstance(answer, str) or not answer.strip():
                    raise ValueError
                return {'answer':answer,'model':GROUP,'usage':raw.get('usage',{}),
                        'finish_reason':choice.get('finish_reason'),'truncated':choice.get('finish_reason') == 'length'}
        except Exception:
            raise RuntimeError('Golden returned no answer. Check availability and token budget.') from None

    app = mcp.streamable_http_app()
    for prefix in ('/v1', ''):
        app.router.routes.extend(Route(prefix + path[3:], infer, methods=['POST']) for path in PATHS)
        app.router.routes.append(Route(prefix + '/models', models, methods=['GET']))
    return Guard(app, token)


if __name__ == '__main__':
    uvicorn.run(build(credential('internal')), host=BIND, port=PORT, proxy_headers=False,
                access_log=False, ws='none', limit_concurrency=25, log_level='warning')
