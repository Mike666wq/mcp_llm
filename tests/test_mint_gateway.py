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
