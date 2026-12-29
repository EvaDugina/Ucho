import asyncio
from types import SimpleNamespace

import pytest

from bot import config, ratelimit


@pytest.mark.asyncio
async def test_process_slots_cancellation_and_sliding_minute(monkeypatch):
    monkeypatch.setattr(config, "LLM_PUBLIC_CONCURRENCY", 1)
    monkeypatch.setattr(config, "LLM_PUBLIC_CALLS_PER_MINUTE", 2)
    clock = SimpleNamespace(now=100)
    delays = []

    async def pause(seconds):
        delays.append(seconds)
        clock.now += seconds

    monkeypatch.setattr(ratelimit, "time", SimpleNamespace(monotonic=lambda: clock.now))
    monkeypatch.setattr(ratelimit, "sleep", pause)

    async def other():
        async with ratelimit.public(chat=-300):
            await ratelimit.before_call()

    async with ratelimit.public(uid=100):
        await ratelimit.before_call()
        await ratelimit.before_call()
        pending = asyncio.create_task(other())
        await asyncio.sleep(0)
        assert not pending.done()
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
    await ratelimit.before_call()
    assert not delays
    clock.now += 10
    await other()
    assert delays == [50]
    assert list(ratelimit._budget.starts) == [-300]


@pytest.mark.asyncio
async def test_user_cooldown_is_shared_across_private_and_group(monkeypatch):
    monkeypatch.setattr(config, "LLM_COOLDOWN_SEC", 4)
    pauses = []
    monkeypatch.setattr(ratelimit, "time", SimpleNamespace(monotonic=lambda: 100))

    async def pause(seconds):
        pauses.append(seconds)

    monkeypatch.setattr(ratelimit, "sleep", pause)
    async with ratelimit.public(uid=110):
        pass
    async with ratelimit.public(uid=110, chat=-1):
        pass
    assert pauses == [4]


@pytest.mark.asyncio
async def test_two_selection_slots_shared_by_different_admins(monkeypatch):
    monkeypatch.setattr(config, "LLM_PUBLIC_CONCURRENCY", 4)
    monkeypatch.setattr(config, "LLM_COOLDOWN_SEC", 0)
    started = [asyncio.Event() for _ in range(3)]
    release = asyncio.Event()

    async def one(index):
        async with ratelimit.public(uid=100 + index, chat=-300 - index, batch=True):
            async with ratelimit.variant():
                started[index].set()
                await release.wait()

    first, second, third = (asyncio.create_task(one(i)) for i in range(3))
    try:
        await asyncio.gather(started[0].wait(), started[1].wait())
        assert not started[2].is_set()
        async with asyncio.timeout(2):
            async with ratelimit.public(chat=-400), ratelimit.public(uid=11):
                assert not started[2].is_set()
            first.cancel()
            await started[2].wait()
    finally:
        release.set()
        await asyncio.gather(first, second, third, return_exceptions=True)
    assert first.cancelled() and second.exception() is None and third.exception() is None
