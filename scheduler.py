"""Serialize model transitions, allowing concurrent work within one group."""
import asyncio
from collections import Counter
from contextlib import asynccontextmanager
import json
import time

import psutil

DEFAULTS = {'asr': 180, 'embedding': 3600, 'rerank': 1800}
NAMES = ('golden', *DEFAULTS)


class Scheduler:
    def __init__(self, ctl, workers, path, clock=time.monotonic):
        self.ctl, self.workers, self.path, self.clock = ctl, workers, path, clock
        self.idle = DEFAULTS.copy()
        if path.exists():
            for name, value in json.loads(path.read_text(encoding='utf8')).items():
                self.validate(name, value)
                self.idle[name] = value
        self.last = {name: clock() for name in DEFAULTS}
        self.active, self.pending = Counter(), Counter()
        self.gate = asyncio.Lock()
        self.bridges = {}

    @staticmethod
    def validate(name, seconds):
        if name not in DEFAULTS or type(seconds) is not int or not (seconds == 0 or 30 <= seconds <= 86400):
            raise ValueError('辅助模型空闲时间应为 0 或 30 至 86400 秒')

    def configure(self, name, seconds=None, reset=False):
        if reset and seconds is None:
            seconds = DEFAULTS[name]
        if seconds is not None:
            self.validate(name, seconds)
            updated = {**self.idle, name: seconds}
            tmp = self.path.with_suffix('.tmp')
            tmp.write_text(json.dumps(updated), encoding='utf8')
            tmp.replace(self.path)
            self.idle = updated
            self.last[name] = self.clock()
        return {'model': name, 'idle_seconds': self.idle[name]}

    def busy(self, name):
        if name == 'golden':
            # win_bridge runs exactly once per SSH request, including streaming.
            self.bridges = {pid: p for pid, p in self.bridges.items() if p.is_running()}
            return self.active[name] + len(self.bridges)
        return self.active[name]

    async def status(self, name):
        if name == 'golden':
            return {**await self.ctl.status(), 'pending': self.pending[name], 'reservations': self.busy(name)}
        info = await self.workers.status(name)
        active = max(self.active[name], int(info['active']))
        ttl = self.idle[name]
        remaining = None
        if info['loaded'] and ttl and not active and not self.pending[name]:
            remaining = max(0, ttl - int(self.clock() - self.last[name]))
        return {**info, 'active': active, 'pending': self.pending[name], 'idle_seconds': ttl,
                'idle_remaining_seconds': remaining}

    async def all_status(self):
        states = await asyncio.gather(*(self.status(n) for n in NAMES), return_exceptions=True)
        return {n: s if isinstance(s, dict) else {'state': 'error', 'loaded': False, 'active': 0,
                'pending': self.pending[n], 'idle_seconds': self.idle.get(n), 'idle_remaining_seconds': None,
                'ram_mib': None, 'error': type(s).__name__} for n, s in zip(NAMES, states)}

    async def drain(self, name):
        other = tuple(DEFAULTS) if name == 'golden' else ('golden',)
        # Holding admission while waiting prevents new arrivals starving the switch.
        # Completion never needs this lock.
        while True:
            if not any(self.busy(n) for n in other):
                if name != 'golden' and hasattr(type(self.ctl.engine), 'offline_for_switch'):
                    if await self.ctl.engine.offline_for_switch():
                        return
                states = [await self.status(n) for n in other]
                if any(s['state'] not in ('ready', 'unloaded', 'offline') for s in states):
                    raise RuntimeError('无法确认互斥组状态，请稍后重试')
                if not any(s['active'] for s in states):
                    break
            await asyncio.sleep(0.25)
        for n, state in zip(other, states):
            if state['loaded'] or (n == 'rerank' and state['state'] == 'unloaded'):
                await self.unload(n, terminate=name == 'golden')
                allowed = ('offline',) if name == 'golden' else ('offline', 'unloaded')
                if (await self.status(n))['state'] not in allowed:
                    raise RuntimeError('未确认释放互斥模型')

    async def unload(self, name, terminate=False):
        if name == 'golden':
            await self.ctl.change()
        else:
            result = await self.workers.stop(name, terminate=terminate)
            if result['state'] not in ('offline', 'unloaded'):
                raise RuntimeError('辅助模型仍在运行或状态异常')

    @asynccontextmanager
    async def use(self, name, restart=False):
        if self.pending[name] + self.active[name] >= 8:
            raise asyncio.QueueFull('模型队列已满')
        if restart and (self.busy(name) or self.pending[name] or self.gate.locked()):
            raise RuntimeError('模型正忙')
        self.pending[name] += 1
        try:
            async with asyncio.timeout(600):
                async with self.gate:
                    await self.drain(name)
                    if restart:
                        await self.unload(name, terminate=True)
                    if name != 'golden':
                        info = await self.workers.start(name)
                        if info['state'] != 'ready' or not info['loaded']:
                            raise RuntimeError('辅助模型启动失败，请检查本机日志')
                    self.active[name] += 1
        except TimeoutError as exc:
            raise RuntimeError('等待模型切换超时') from exc
        finally:
            self.pending[name] -= 1
        try:
            yield
        finally:
            self.active[name] -= 1
            if name != 'golden':
                self.last[name] = self.clock()

    async def start(self, name, restart=False, bridge_pid=None):
        async with self.use(name, restart):
            if name == 'golden':
                proc = psutil.Process(bridge_pid) if bridge_pid else None
                result = await self.ctl.start()
                if proc and proc.is_running():
                    self.bridges[bridge_pid] = proc
                return result
        return await self.status(name)

    async def stop(self, name):
        if self.busy(name) or self.pending[name] or self.gate.locked():
            raise RuntimeError('模型正忙或有排队请求')
        async with self.gate:
            await self.unload(name)
            return await self.status(name)

    async def tick(self):
        if self.gate.locked():
            return
        async with self.gate:
            if not self.busy('golden') and not self.pending['golden']:
                await self.ctl.tick()
            for name, ttl in self.idle.items():
                if not ttl or self.active[name] or self.pending[name] or self.clock() - self.last[name] < ttl:
                    continue
                info = await self.status(name)
                if info['active']:
                    self.last[name] = self.clock()
                elif info['loaded'] and info['idle_remaining_seconds'] == 0 and not self.pending[name]:
                    await self.unload(name)
