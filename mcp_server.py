"""Authenticated Streamable HTTP MCP and local on-demand inference."""
import argparse
import asyncio
from contextlib import asynccontextmanager, suppress
import ipaddress
import logging
import os
from pathlib import Path
import secrets
import socket
import sys

if __name__ == '__main__' and sys.stdout is None:
    log_dir = Path(__file__).resolve().parent / '.runtime'
    log_dir.mkdir(mode=0o700, exist_ok=True)
    sys.stderr = sys.stdout = (log_dir / 'manager.log').open('a', encoding='utf-8', buffering=1)

from typing import Annotated, Any, Literal
from scheduler import Scheduler

ModelName = Literal['golden', 'asr', 'embedding', 'rerank']

import uvicorn
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import Field
from starlette.responses import PlainTextResponse

from controller import Controller, Message, Sampling

RUNTIME = Path(__file__).resolve().parent / '.runtime'
LOG = logging.getLogger('uvicorn.error')


def get_token(directory):
    path = directory / 'token'
    if not path.exists():
        with path.open('x', encoding='ascii') as out:
            out.write(secrets.token_urlsafe(36))
    value = path.read_text(encoding='ascii').strip()
    if len(value) < 32 or not value.isprintable() or ' ' in value:
        raise RuntimeError('Invalid local token file')
    return value


async def monitor(ctl):
    while True:
        await asyncio.sleep(5)
        try:
            await ctl.tick()
        except Exception as exc:
            LOG.warning('Idle check deferred (%s)', type(exc).__name__)


def create_app(ctl, token, hosts, scheduler=None):
    def pool():
        if scheduler is None:
            raise RuntimeError('辅助服务未启用')
        return scheduler

    security = TransportSecuritySettings(enable_dns_rebinding_protection=True,
                                         allowed_hosts=hosts, allowed_origins=[])
    mcp = FastMCP('Golden Local LLM', stateless_http=True, json_response=True, log_level='WARNING',
                  transport_security=security, instructions=(
                      '调用 model_chat 可自动唤醒本机 Golden 并等待回复。无需提前启动。'
                      '只有用户明确要求时才调整共享配置、卸载或重启模型。'))

    @mcp.tool()
    async def models_status() -> dict[str, Any]:
        """查看所有模型、活动请求和空闲倒计时，不触发加载。"""
        if scheduler is None:
            return {'golden': await ctl.status()}
        return await scheduler.all_status()

    @mcp.tool()
    async def model_status(model: ModelName = 'golden') -> dict[str, Any]:
        """查看引擎、当前模型、驻留量、请求数、空闲倒计时和 MCP 默认参数。不会唤醒模型。"""
        return await ctl.status() if model == 'golden' else await pool().status(model)

    @mcp.tool()
    async def model_start(model: ModelName = 'golden', bridge_pid: int | None = None) -> dict[str, Any]:
        """预热指定模型，必要时等待另一组完成并卸载。bridge_pid 仅供本机桥接进程使用。"""
        if scheduler is None and model == 'golden':
            return await ctl.start()
        return await pool().start(model, bridge_pid=bridge_pid)

    @mcp.tool()
    async def model_stop(model: ModelName = 'golden') -> dict[str, Any]:
        """释放指定模型，保留入口。忙时拒绝。"""
        if scheduler is None and model == 'golden':
            return await ctl.change()
        return await pool().stop(model)

    @mcp.tool()
    async def model_restart(model: ModelName = 'golden') -> dict[str, Any]:
        """重启指定模型。忙时拒绝。"""
        if scheduler is None and model == 'golden':
            return await ctl.change(restart=True)
        return await pool().start(model, restart=True)

    @mcp.tool()
    async def model_configure(options: Sampling | None = None, idle_seconds: int | None = None,
                              reset: bool = False, model: ModelName = 'golden') -> dict[str, Any]:
        """查看或持久化所有 MCP 调用的默认参数。idle_seconds 为 30~86400，0 禁用。reset 先恢复默认。"""
        if model != 'golden':
            if options is not None:
                raise ValueError('辅助服务仅支持空闲时间')
            return pool().configure(model, idle_seconds, reset)
        return ctl.configure(options, idle_seconds, reset)

    @mcp.tool()
    async def model_chat(prompt: Annotated[str, Field(min_length=1, max_length=500000)],
                         system: str = '', history: list[Message] | None = None,
                         options: Sampling | None = None) -> dict[str, Any]:
        """委派文本任务给本机子模型，自动加载并返回 answer、用量和截断标记。history 按时间排列，options 仅本次生效。"""
        if scheduler is None:
            return await ctl.chat(prompt, system, history, options)
        async with scheduler.use('golden'):
            return await ctl.chat(prompt, system, history, options)

    app = mcp.streamable_http_app()
    expected = ('Bearer ' + token).encode('ascii')

    from starlette.middleware.base import BaseHTTPMiddleware

    async def guard(request, call_next):
        peer = request.client.host if request.client else ''
        try:
            ip = ipaddress.ip_address(peer)
        except ValueError:
            return PlainTextResponse('Forbidden', 403)
        if not ip.is_loopback:
            return PlainTextResponse('Forbidden', 403)
        if 'origin' in request.headers:
            return PlainTextResponse('Browser origins are disabled', 403)
        if not secrets.compare_digest(request.headers.get('authorization', '').encode(), expected):
            return PlainTextResponse('Unauthorized', 401, headers={'WWW-Authenticate': 'Bearer'})
        return await call_next(request)

    app.add_middleware(BaseHTTPMiddleware, dispatch=guard)
    sdk_lifespan = app.router.lifespan_context

    @asynccontextmanager
    async def lifespan(application):
        async with sdk_lifespan(application):
            task = asyncio.create_task(monitor(scheduler or ctl))
            try:
                yield
            finally:
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task
                if scheduler is not None:
                    await scheduler.workers.close()
                await ctl.engine.close()

    app.router.lifespan_context = lifespan
    return app


def main():
    from golden_engine import Engine, MODEL
    parser = argparse.ArgumentParser()
    parser.add_argument('--port', type=int, default=8765)
    parser.add_argument('--golden-only', action='store_true')
    args = parser.parse_args()
    RUNTIME.mkdir(mode=0o700, exist_ok=True)
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        if os.name == 'nt':
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        sock.bind(('127.0.0.1', args.port))
        sock.setblocking(False)
        ctl = Controller(Engine(), MODEL, RUNTIME / 'settings.json')
        hosts = [f'127.0.0.1:{args.port}', f'localhost:{args.port}']
        from contextlib import ExitStack
        lab = RUNTIME.parents[1] / 'local-llm-lab' / 'models'
        enabled = not args.golden_only and args.port == 8765 and (lab / 'qwen3-asr-1.7b' / 'server.py').is_file()
        scheduler, routes = None, {}
        if enabled:
            from auxiliary import Workers, make_app
            scheduler = Scheduler(ctl, Workers(), RUNTIME / 'auxiliary.json')
            routes = {18081: make_app('asr', scheduler), 18082: make_app('embedding', scheduler),
                      18083: make_app('rerank', scheduler)}
        management = create_app(ctl, get_token(RUNTIME), hosts, scheduler)

        async def app(scope, receive, send):
            if scope['type'] == 'lifespan':
                target = management
            else:
                target = routes.get(scope['server'][1], management)
            await target(scope, receive, send)

        print(f'MCP http://127.0.0.1:{args.port}/mcp', flush=True)
        config = uvicorn.Config(app, access_log=False, proxy_headers=False, workers=1,
                                ws='none', timeout_graceful_shutdown=600)
        with ExitStack() as stack:
            sockets = [sock]
            for port in routes:
                public = stack.enter_context(socket.socket(socket.AF_INET, socket.SOCK_STREAM))
                if os.name == 'nt':
                    public.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
                public.bind(('0.0.0.0', port))
                public.setblocking(False)
                sockets.append(public)
            uvicorn.Server(config).run(sockets=sockets)


if __name__ == '__main__':
    main()
