import asyncio
from unittest.mock import AsyncMock, Mock
import pytest
from scheduler import Scheduler


def rig(tmp_path):
    loaded = set()
    clock = [0]
    async def status(name='golden'):
        return dict(state='ready' if name in loaded else 'offline', loaded=name in loaded, active=0)
    async def start(name='golden'):
        assert not (name == 'golden' and loaded - {'golden'})
        assert not (name != 'golden' and 'golden' in loaded)
        loaded.add(name)
        return await status(name)
    async def stop(name='golden', terminate=False):
        loaded.discard(name)
        return await status(name)
    ctl = Mock(start=start, change=stop, status=status, tick=AsyncMock())
    worker = Mock(start=start, stop=stop, status=status)
    return Scheduler(ctl, worker, tmp_path/'aux.json', lambda: clock[0]), loaded, clock


def test_switch_waits_and_coexists(tmp_path):
    s, loaded, _ = rig(tmp_path)
    async def run():
        async with s.use('asr'), s.use('embedding'), s.use('rerank'):
            with pytest.raises(RuntimeError):
                await s.stop('asr')
            task = asyncio.create_task(s.start('golden'))
            await asyncio.sleep(0)
            assert s.pending['golden'] == 1 and loaded == {'asr', 'embedding', 'rerank'}
        await asyncio.wait_for(task, 2)
        assert loaded == {'golden'}
        await s.start('asr')
        assert loaded == {'asr'}
    asyncio.run(run())


def test_idle_separate_and_persistent(tmp_path):
    s, loaded, clock = rig(tmp_path)
    async def run():
        assert not any(v['loaded'] for v in (await s.all_status()).values())
        s.configure('embedding', 0)
        s.configure('asr', 30)
        await s.start('embedding')
        async with s.use('asr'):
            clock[0] += 300
            await s.tick()
            assert len(loaded) == 2
        clock[0] += 30
        await s.tick()
        assert loaded == {'embedding'}
        assert rig(tmp_path)[0].idle == {'asr': 30, 'embedding': 0, 'rerank': 1800}
    asyncio.run(run())


def test_bridge_and_cancel(tmp_path):
    s, loaded, _ = rig(tmp_path)
    async def run():
        await s.start('golden')
        proc = Mock()
        s.bridges[123] = proc
        task = asyncio.create_task(s.start('asr'))
        await asyncio.sleep(0)
        assert loaded == {'golden'} and not task.done()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not s.pending['asr'] and not s.gate.locked()
        proc.is_running.return_value = False
        await s.start('asr')
        assert loaded == {'asr'}
    asyncio.run(run())


def test_unknown_state_blocks_start(tmp_path):
    s, loaded, _ = rig(tmp_path)
    s.workers.status = AsyncMock(return_value={'state': 'error', 'loaded': False, 'active': 0})
    with pytest.raises(RuntimeError):
        asyncio.run(s.start('golden'))
    assert not loaded and not s.pending['golden']


def test_golden_switch_terminates_warm_rerank(tmp_path):
    clock = [0]
    calls = []
    rerank = {'state': 'unloaded', 'loaded': False, 'active': 0}

    async def status(name='golden'):
        if name == 'golden':
            return {'state': 'offline', 'loaded': False, 'active': 0}
        if name == 'rerank':
            return dict(rerank)
        return {'state': 'offline', 'loaded': False, 'active': 0}

    async def worker_stop(name='golden', terminate=False):
        calls.append((name, terminate))
        if name == 'rerank' and terminate:
            rerank.update(state='offline', loaded=False, active=0)
        return await status(name)

    ctl = Mock(status=status, tick=AsyncMock(), start=AsyncMock(return_value={'state': 'ready', 'loaded': True}), change=AsyncMock())
    worker = Mock(start=AsyncMock(), stop=worker_stop, status=status)
    s = Scheduler(ctl, worker, tmp_path / 'aux.json', lambda: clock[0])

    async def run():
        await s.start('golden')
        assert calls == [('rerank', True)]
        assert (await s.status('rerank'))['state'] == 'offline'

    asyncio.run(run())
