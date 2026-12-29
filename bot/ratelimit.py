"""Общий бюджет публичных ответов одного процесса Telegram или студии."""
from __future__ import annotations

import asyncio
import time
from asyncio import sleep
from collections import deque
from contextlib import AsyncExitStack, asynccontextmanager
from contextvars import ContextVar
from weakref import WeakValueDictionary

from . import config


class Budget:
    def __init__(self):
        self.loop = asyncio.get_running_loop()
        self.slots = asyncio.Semaphore(config.LLM_PUBLIC_CONCURRENCY)
        self.selection_slots = asyncio.Semaphore(2)
        self.locks = WeakValueDictionary()
        self.starts = {}
        self.calls = deque()

    async def enter(self, stack, keys, *, batch=False):
        for key in keys:
            await stack.enter_async_context(self.locks.setdefault(key, asyncio.Lock()))
        interval = config.LLM_COOLDOWN_SEC
        delay = max((self.starts.get(key, -interval) for key in keys)) + interval - time.monotonic()
        if delay > 0:
            await sleep(delay)
        if not batch:
            await stack.enter_async_context(self.slots)
        # Замена реплики отменяет работу, но не возвращает потраченный старт.
        now = time.monotonic()
        while self.starts and now - self.starts[next(iter(self.starts))] >= interval:
            del self.starts[next(iter(self.starts))]
        for key in keys:
            self.starts[key] = now

    async def charge(self):
        while True:
            now = time.monotonic()
            while self.calls and now - self.calls[0] >= 60:
                self.calls.popleft()
            if len(self.calls) < config.LLM_PUBLIC_CALLS_PER_MINUTE:
                self.calls.append(now)
                return
            await sleep(self.calls[0] + 60 - now)


_budget: Budget | None = None
_current: ContextVar[Budget | None] = ContextVar("public_budget", default=None)


@asynccontextmanager
async def public(*, uid=None, chat=None, batch=False):
    global _budget
    if _budget is None or _budget.loop is not asyncio.get_running_loop():
        _budget = Budget()
    budget = _budget
    keys = [key for key in (chat, uid) if key is not None]
    async with AsyncExitStack() as stack:
        await budget.enter(stack, keys, batch=batch)
        token = _current.set(budget)
        try:
            yield
        finally:
            _current.reset(token)


@asynccontextmanager
async def variant():
    # Блокировки автора и беседы уже взяты на всю очередь. Каждый вариант
    # занимает отдельное место, а ожидающие подборки не отнимают общий запас.
    budget = _current.get()
    async with budget.selection_slots, budget.slots:
        yield


async def before_call():
    """Включая шаги памяти, повтор JSON и обращение к запасной модели."""
    if budget := _current.get():
        await budget.charge()
