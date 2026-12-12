import asyncio
from unittest.mock import AsyncMock

import httpx
import pytest
from pydantic import ValidationError

from controller import Controller, Message, Sampling
from mcp_server import create_app, get_token


@pytest.fixture
def rig(tmp_path):
    state = dict(state='ready', loaded=True, active=0, requests=1, model='test')
    engine = AsyncMock()
    engine.status.return_value = state
    engine.start.return_value = state
    stopped = {**state, 'state': 'unloaded', 'loaded': False}

    async def stop():
        state.update(stopped)
        return dict(stopped)
    engine.stop.side_effect = stop
    engine.chat.return_value = {'choices': [{'message': {'content': 'answer'}, 'finish_reason': 'length'}]}
    now = [0]

    async def start():
        state.update(state='ready', loaded=True)
        return dict(state)
    engine.start.side_effect = start
    return Controller(engine, 'test', tmp_path / 'settings.json', lambda: now[0]), state, now


def test_only_adopt_after_start_and_count_direct_activity(rig):
    ctl, s, now = rig
    async def run():
        await ctl.status()
        now[0] = 1000
        await ctl.tick()
        ctl.engine.stop.assert_not_awaited()
        await ctl.start()
        now[0] += 901
        s['active'] = 1
        await ctl.tick()
        s['active'] = 0
        s['requests'] += 1
        now[0] += 905
        await ctl.tick()
        now[0] += 899
        await ctl.tick()
        ctl.engine.stop.assert_not_awaited()
        now[0] += 1
        await ctl.tick()
        await ctl.tick()
        ctl.engine.stop.assert_awaited_once()
        assert not ctl.managed
    asyncio.run(run())


def test_failed_metrics_defer_idle(rig):
    ctl, _, now = rig
    async def run():
        await ctl.start()
        now[0] += 1000
        ctl.engine.status.side_effect = RuntimeError('metrics unavailable')
        with pytest.raises(RuntimeError):
            await ctl.tick()
        ctl.engine.status.side_effect = None
        await ctl.tick()
        ctl.engine.stop.assert_not_awaited()
    asyncio.run(run())


def test_persistence_and_per_call_overrides(rig):
    ctl, _, now = rig
    ctl.configure(Sampling(top_k=5, thinking=True), 0)
    restored = Controller(ctl.engine, 'test', ctl.path, lambda: now[0])
    assert restored.settings.top_k == 5 and restored.settings.idle_seconds == 0
    result = asyncio.run(restored.chat('task', 'system', [Message(role='user', content='previous')],
                                       Sampling(top_k=12, thinking=False)))
    args = restored.engine.chat.await_args.args[0]
    assert args['top_k'] == 12 and not args['chat_template_kwargs']['enable_thinking']
    assert [m['content'] for m in args['messages']] == ['system', 'previous', 'task']
    assert restored.settings.thinking and result['truncated']
    now[0] += 90000
    asyncio.run(restored.tick())
    ctl.engine.stop.assert_not_awaited()
    assert restored.configure(reset=True)['idle_seconds'] == 900


@pytest.mark.parametrize('bad', [{'max_tokens': -5}, {'temperature': 3}, {'top_p': 0},
                                 {'thinking': 'true'}, {'engine_args': ['--other']}, {'top_k': 1024}])
def test_bad_settings(rig, bad):
    with pytest.raises(ValidationError):
        Sampling(**bad)
    with pytest.raises(ValidationError):
        rig[0].configure(idle_seconds=1)
    assert not rig[0].path.exists()


def test_queue_busy_and_cancellation(rig):
    ctl, _, now = rig
    async def run():
        entered, release = asyncio.Event(), asyncio.Event()
        async def slow(payload):
            entered.set()
            await release.wait()
            return ctl.engine.chat.return_value
        ctl.engine.chat.side_effect = slow
        first = asyncio.create_task(ctl.chat('one'))
        await entered.wait()
        others = [asyncio.create_task(ctl.chat('next')) for _ in range(7)]
        await asyncio.sleep(0)
        assert ctl.pending == 8
        with pytest.raises(RuntimeError):
            await ctl.chat('over capacity')
        with pytest.raises(RuntimeError):
            await ctl.change(restart=True)
        for t in others:
            t.cancel()
        await asyncio.gather(*others, return_exceptions=True)
        now[0] += 1000
        await ctl.tick()
        ctl.engine.stop.assert_not_awaited()
        release.set()
        await first
        assert ctl.pending == 0
        await ctl.change(restart=True)
        ctl.engine.stop.assert_awaited_once()
        assert ctl.engine.start.await_count == 2
    asyncio.run(run())


def test_no_request_before_ready(rig):
    ctl, s, _ = rig
    s['state'] = 'loading'
    ctl.engine.start.side_effect = None
    ctl.engine.start.return_value = {'state': 'loading', 'loaded': False, 'model': None}
    with pytest.raises(RuntimeError):
        asyncio.run(ctl.chat('task'))
    ctl.engine.chat.assert_not_awaited()
    assert ctl.pending == 0


def test_http_guards(rig, tmp_path):
    ctl, _, _ = rig
    token = get_token(tmp_path)
    assert get_token(tmp_path) == token
    app = create_app(ctl, token, ['127.0.0.1:8765'])
    async def run():
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                         base_url='http://127.0.0.1:8765') as h:
                assert (await h.get('/mcp')).status_code == 401
                h.headers['Authorization'] = 'Bearer ' + token
                assert (await h.get('/mcp', headers={'Origin': 'http://untrusted'})).status_code == 403
                assert (await h.get('/mcp', headers={'Host': 'untrusted'})).status_code == 421
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=('192.168.2.40', 443)),
                                         base_url='http://127.0.0.1:8765') as h:
                assert (await h.get('/mcp', headers={'Authorization': 'Bearer ' + token})).status_code == 403
    asyncio.run(run())


def test_start_and_stop_report_managed_state(rig):
    ctl, s, _ = rig
    async def run():
        started = await ctl.start()
        assert started['managed'] is True
        assert started['state'] == 'ready' and started['loaded'] is True
        assert isinstance(started['idle_remaining_seconds'], int)
        stopped = await ctl.change()
        assert stopped['managed'] is False and stopped['loaded'] is False
        restarted = await ctl.change(restart=True)
        assert restarted['managed'] is True and restarted['loaded'] is True
    asyncio.run(run())
