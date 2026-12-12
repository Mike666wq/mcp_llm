"""Authenticated Streamable HTTP MCP for one local Golden instance."""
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

from typing import Annotated, Any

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


def create_app(ctl, token, hosts):
    security = TransportSecuritySettings(enable_dns_rebinding_protection=True,
                                         allowed_hosts=hosts, allowed_origins=[])
    mcp = FastMCP('Golden Local LLM', stateless_http=True, json_response=True, log_level='WARNING',
                  transport_security=security, instructions=(
                      '调用 model_chat 可自动唤醒本机 Golden 并等待回复。无需提前启动。'
                      '只有用户明确要求时才调整共享配置、卸载或重启模型。'))

    @mcp.tool()
    async def model_status() -> dict[str, Any]:
        """查看引擎、当前模型、驻留量、请求数、空闲倒计时和 MCP 默认参数。不会唤醒模型。"""
        return await ctl.status()

    @mcp.tool()
    async def model_start() -> dict[str, Any]:
        """按需启动 Golden，等待 ready 后返回。已加载时复用，并刷新空闲计时。"""
        return await ctl.start()

    @mcp.tool()
    async def model_stop() -> dict[str, Any]:
        """卸载 Golden 释放模型资源，保留轻量 HTTP 服务供下次唤醒。忙时拒绝。"""
        return await ctl.change()

    @mcp.tool()
    async def model_restart() -> dict[str, Any]:
        """卸载再重新加载 Golden 预设，等待模型就绪。忙时拒绝。"""
        return await ctl.change(restart=True)

    @mcp.tool()
    async def model_configure(options: Sampling | None = None, idle_seconds: int | None = None,
                              reset: bool = False) -> dict[str, Any]:
        """查看或持久化所有 MCP 调用的默认参数。idle_seconds 为 30~86400，0 禁用。reset 先恢复默认。"""
        return ctl.configure(options, idle_seconds, reset)

    @mcp.tool()
    async def model_chat(prompt: Annotated[str, Field(min_length=1, max_length=500000)],
                         system: str = '', history: list[Message] | None = None,
                         options: Sampling | None = None) -> dict[str, Any]:
        """委派文本任务给本机子模型，自动加载并返回 answer、用量和截断标记。history 按时间排列，options 仅本次生效。"""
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
            task = asyncio.create_task(monitor(ctl))
            try:
                yield
            finally:
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task
                await ctl.engine.close()

    app.router.lifespan_context = lifespan
    return app


def main():
    from golden_engine import Engine, MODEL
    parser = argparse.ArgumentParser()
    parser.add_argument('--port', type=int, default=8765)
    args = parser.parse_args()
    RUNTIME.mkdir(mode=0o700, exist_ok=True)
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        if os.name == 'nt':
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        sock.bind(('127.0.0.1', args.port))
        sock.setblocking(False)
        ctl = Controller(Engine(), MODEL, RUNTIME / 'settings.json')
        hosts = [f'127.0.0.1:{args.port}', f'localhost:{args.port}']
        app = create_app(ctl, get_token(RUNTIME), hosts)
        print(f'MCP http://127.0.0.1:{args.port}/mcp', flush=True)
        config = uvicorn.Config(app, access_log=False, proxy_headers=False, workers=1,
                                ws='none', timeout_graceful_shutdown=600)
        uvicorn.Server(config).run(sockets=[sock])


if __name__ == '__main__':
    main()
