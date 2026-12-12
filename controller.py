"""One queue and idle clock for all MCP clients on this machine."""
import asyncio
import os
import time
from pathlib import Path
from typing import Annotated, Literal

import psutil
from pydantic import BaseModel, ConfigDict, Field, model_validator


class StrictModel(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True, allow_inf_nan=False)


class Sampling(StrictModel):
    temperature: Annotated[float, Field(ge=0, le=2)] | None = None
    top_p: Annotated[float, Field(gt=0, le=1)] | None = None
    top_k: Annotated[int, Field(ge=0, le=512)] | None = None
    max_tokens: Annotated[int, Field(ge=1, le=16384)] | None = None
    thinking: bool | None = None


class Settings(Sampling):
    temperature: float = Field(0.3, ge=0, le=2)
    top_p: float = Field(0.95, gt=0, le=1)
    top_k: int = Field(40, ge=0, le=512)
    max_tokens: int = Field(2048, ge=1, le=16384)
    thinking: bool = False
    idle_seconds: int = Field(900, ge=0, le=86400)

    @model_validator(mode='after')
    def check_idle(self):
        if 0 < self.idle_seconds < 30:
            raise ValueError('idle_seconds must be 0 or 30..86400')
        return self


class Message(StrictModel):
    role: Literal['user', 'assistant']
    content: str = Field(min_length=1, max_length=500000)


class Controller:
    def __init__(self, engine, model: str, path: Path, clock=time.monotonic):
        self.engine, self.model, self.path, self.clock = engine, model, path, clock
        self.settings = Settings.model_validate_json(path.read_bytes()) if path.exists() else Settings()
        self.lock = asyncio.Lock()
        self.pending = 0
        self.managed = False
        self.previous = None
        self.last_use = clock()

    def configure(self, options=None, idle_seconds=None, reset=False):
        updates = options.model_dump(exclude_none=True) if options else {}
        if idle_seconds is not None:
            updates['idle_seconds'] = idle_seconds
        base = Settings() if reset else self.settings
        cfg = Settings.model_validate({**base.model_dump(), **updates})
        if reset or updates:
            tmp = self.path.with_suffix('.tmp')
            tmp.write_text(cfg.model_dump_json(indent=2), encoding='utf-8')
            os.replace(tmp, self.path)
            if cfg.idle_seconds != self.settings.idle_seconds:
                self.last_use = self.clock()
            self.settings = cfg
        return cfg.model_dump()

    def observe(self, s):
        if s['active'] or s['requests'] != self.previous:
            self.last_use = self.clock()
        self.previous = s['requests']
        if s['state'] in ('offline', 'unloaded'):
            self.managed = False

    async def status(self):
        s = await self.engine.status()
        self.observe(s)
        remaining = None
        if self.managed and self.settings.idle_seconds and not self.pending and not s['active']:
            remaining = max(0, self.settings.idle_seconds - int(self.clock() - self.last_use))
        ram = psutil.virtual_memory()
        return {**s, 'ram_available_mib': ram.available // 1048576, 'ram_total_mib': ram.total // 1048576,
                'managed': self.managed, 'mcp_pending': self.pending,
                'idle_remaining_seconds': remaining, 'settings': self.settings.model_dump()}

    async def ensure(self):
        s = await self.engine.start()
        if not s['loaded'] or s['state'] != 'ready' or s['model'] != self.model:
            raise RuntimeError('Golden 尚未就绪')
        self.managed = True
        self.previous = s['requests']
        self.last_use = self.clock()
        return s

    async def start(self):
        async with self.lock:
            await self.ensure()
        # Report the same shape as status(), so callers see the new idle countdown.
        return await self.status()

    async def change(self, restart=False):
        if self.pending or self.lock.locked():
            raise RuntimeError('模型正忙或有排队请求，稍后重试')
        async with self.lock:
            await self.engine.stop()
            self.managed = False
            if restart:
                await self.ensure()
        return await self.status()

    async def tick(self):
        if not self.managed or self.pending or self.lock.locked() or not self.settings.idle_seconds:
            return
        async with self.lock:
            try:
                s = await self.engine.status()
                self.observe(s)
                if (self.managed and not self.pending and not s['active'] and s['state'] == 'ready'
                        and self.settings.idle_seconds and self.clock() - self.last_use >= self.settings.idle_seconds):
                    await self.engine.stop()
                    self.managed = False
            except Exception:
                # If the monitoring interval is incomplete, begin a fresh idle window.
                self.last_use = self.clock()
                raise

    async def chat(self, prompt, system='', history=None, options=None):
        if not prompt.strip():
            raise ValueError('任务不能为空')
        messages = [{'role': 'system', 'content': system}] if system else []
        messages.extend(m.model_dump() for m in (history or []))
        messages.append({'role': 'user', 'content': prompt})
        if sum(len(m['content']) for m in messages) > 500000:
            raise ValueError('总输入超过 500000 字符，实际上下文还受模型 token 限制')
        if self.pending >= 8:
            raise RuntimeError('队列已满，稍后重试')
        self.pending += 1
        try:
            async with self.lock:
                await self.ensure()
                params = self.settings.model_dump(exclude={'idle_seconds'})
                if options:
                    params.update(options.model_dump(exclude_none=True))
                payload = {'model': self.model, 'messages': messages, 'stream': False,
                           'chat_template_kwargs': {'enable_thinking': params.pop('thinking')}, **params}
                raw = await self.engine.chat(payload)
                choice = raw['choices'][0]
                text = choice['message'].get('content') or ''
                reason = choice.get('finish_reason')
                if not text.strip():
                    raise RuntimeError('没有可见回复，请增加 max_tokens 或关闭 thinking')
                return {'model': self.model, 'answer': text, 'finish_reason': reason,
                        'truncated': reason == 'length', 'usage': raw.get('usage', {})}
        finally:
            self.pending -= 1
            self.last_use = self.clock()
