import asyncio
from contextlib import asynccontextmanager
import json
import secrets

import httpx
import pytest

import mint_gateway as gw


@pytest.fixture
def api(monkeypatch):
    token = secrets.token_urlsafe(32)
    app = gw.build(token)
    calls = []

    @asynccontextmanager
    async def fake(payload):
        calls.append(payload)
        reader = asyncio.StreamReader()
        event = payload.get('body', {}).get('stream')
        reader.feed_data(b'data: first\n\ndata: [DONE]\n\n' if event else b'{"state":"ready"}')
        reader.feed_eof()
        yield 200, 'text/event-stream' if event else 'application/json', reader

    monkeypatch.setattr(gw, 'bridge', fake)

    async def call(path, body, headers=None):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url=f'http://{gw.BIND}:{gw.PORT}') as client:
            return await client.post(path, json=body, headers=headers if headers is not None else
                                     {'Authorization':'Bearer '+token})
    return call, calls


@pytest.mark.parametrize('path',gw.PATHS)
@pytest.mark.parametrize('stream',[True,False])
def test_magpie_aliases_and_streams(api,path,stream):
    call,calls=api
    body={'model':gw.MODEL,'messages':[], 'stream':stream, 'tools':[{'type':'function'}]}
    for url in (path,path[3:]):
        r=asyncio.run(call(url,body))
        assert r.status_code==200
        assert calls[-1]=={'op':'infer','path':path,'body':body}
        if stream:
            assert r.headers['content-type'].startswith('text/event-stream')
            assert r.content==b'data: first\n\ndata: [DONE]\n\n'
        else:
            assert r.json()['state']=='ready'


def test_no_remote_control_or_other_model(api):
    call,calls=api
    assert asyncio.run(call('/v1/chat/completions',{},{})).status_code==401
    assert asyncio.run(call('/v1/chat/completions',{'model':'cloud'})).status_code==400
    assert asyncio.run(call('/v1/engine/unload',{})).status_code==404
    assert asyncio.run(call('/mcp',{},{})).status_code==401
    assert not calls


def test_offline_is_not_retried_or_rerouted(api,monkeypatch):
    @asynccontextmanager
    async def offline(payload):
        raise ConnectionError('sensitive diagnostic data')
        yield
    monkeypatch.setattr(gw,'bridge',offline)
    r=asyncio.run(api[0]('/v1/chat/completions',{'model':gw.MODEL}))
    assert r.status_code==502
    assert 'diagnostic' not in r.text


def test_fixed_ssh_command():
    argv=gw.ssh_command()
    assert argv[-1]=='golden-bridge-v1'
    for flag in ['StrictHostKeyChecking=yes','IdentitiesOnly=yes','ClearAllForwardings=yes','BatchMode=yes']:
        assert flag in argv


def _mcp_app():
    original = gw.Guard
    try:
        gw.Guard = lambda app, token: app
        return gw.build('test-token-' * 4)
    finally:
        gw.Guard = original


def test_mcp_exposes_all_model_tools(api):
    from contextlib import asynccontextmanager as acm
    from mcp import ClientSession
    from mcp.client.streamable_http import streamable_http_client
    calls = api[1]
    token = 'test-token-' * 4
    app = _mcp_app()

    @acm
    async def fake(payload):
        calls.append(payload)
        reader = asyncio.StreamReader()
        reader.feed_eof()
        yield 200, 'application/json', reader

    async def run():
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                         base_url=f'http://{gw.BIND}:{gw.PORT}') as http:
                async with streamable_http_client(f'http://{gw.BIND}:{gw.PORT}/mcp',
                                                  http_client=http) as (r, w, _):
                    async with ClientSession(r, w) as session:
                        await session.initialize()
                        tools = {t.name for t in (await session.list_tools()).tools}
                        await session.call_tool('models_status', {})
                        await session.call_tool('model_stop', {'model': 'asr'})
                        await session.call_tool('model_configure',
                                                {'model': 'embedding', 'idle_seconds': 600})
                        return tools

    saved = gw.bridge
    gw.bridge = fake
    try:
        tools = asyncio.run(run())
    finally:
        gw.bridge = saved
    assert {'models_status', 'model_status', 'model_start', 'model_stop',
            'model_restart', 'model_configure', 'model_chat'} <= tools
    assert calls == [{'op': 'models'}, {'op': 'stop', 'model': 'asr'},
                     {'op': 'configure', 'model': 'embedding', 'idle_seconds': 600}]


def test_invalid_model_is_rejected(api):
    from mcp import ClientSession
    from mcp.client.streamable_http import streamable_http_client
    app = _mcp_app()
    token = 'test-token-' * 4

    async def run():
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                         base_url=f'http://{gw.BIND}:{gw.PORT}') as http:
                async with streamable_http_client(f'http://{gw.BIND}:{gw.PORT}/mcp',
                                                  http_client=http) as (r, w, _):
                    async with ClientSession(r, w) as session:
                        await session.initialize()
                        return await session.call_tool('model_stop', {'model': 'cloud'})
    result = asyncio.run(run())
    assert result.isError
