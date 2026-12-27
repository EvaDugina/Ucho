"""Одинаковые маркеры для проверки исходной и новой версий на синтетических чатах."""

import asyncio
import json
from collections import Counter
from statistics import median
from time import monotonic

import pytest
from test_apples import CHOSEN, REACTION
from test_apples import tg as apples_fixture

from bot import config, ratelimit, session_log, userctx
from bot.services import apples

tg = apples_fixture


@pytest.mark.asyncio
@pytest.mark.parametrize("count", [1, 5, 10, 20])
async def test_new_private_chats(tg, stub_completion, monkeypatch, count):
    monkeypatch.setattr(config, "LLM_COOLDOWN_SEC", 4)
    monkeypatch.setattr(config, "LLM_PUBLIC_CONCURRENCY", 4)
    monkeypatch.setattr(config, "LLM_PUBLIC_CALLS_PER_MINUTE", 60)
    monkeypatch.setattr(ratelimit, "_budget", None)
    first = 80000 + count * 100
    ids = range(first, first + count)
    active = 0
    peak = 0
    started, admitted, generated, sent = {}, {}, {}, {}
    original = tg.transport

    async def observe(bot, method, **kwargs):
        result = await original(bot, method, **kwargs)
        if getattr(method, "chat_id", None) in ids and str(getattr(method, "text", "")).startswith("reply-"):
            sent[method.chat_id] = monotonic()
        return result

    tg.bot.session.side_effect = observe
    calls = Counter()
    errors = []
    latencies = []

    async def reply(task, messages, **kwargs):
        nonlocal active, peak
        # stub_completion подменяет именно _completion, где обычно списывается вызов.
        await ratelimit.before_call()
        uid = userctx.current_uid()
        admitted.setdefault(uid, monotonic())
        calls[task] += 1
        active += 1
        peak = max(peak, active)
        try:
            await asyncio.sleep(0.02)
            if uid not in ids or userctx.current_uid() != uid:
                errors.append("scope")
            content = json.dumps(messages, ensure_ascii=False)
            markers = [n for n in ids if f"probe-{n}-end" in content]
            if any(n != uid for n in markers) or (task == "lisa_dialogue" and not markers):
                errors.append("context")
            if task == apples.CHOOSE_TASK:
                return CHOSEN
            return {**REACTION, "text": f"reply-{uid}-end."}
        finally:
            generated[uid] = monotonic()
            active -= 1

    async def send(uid):
        started[uid] = monotonic()
        await tg.feed(f"probe-{uid}-end", uid=uid)
        latencies.append(monotonic() - start)

    stub_completion(reply)
    start = monotonic()
    await asyncio.gather(*(send(uid) for uid in ids))
    for uid in ids:
        with userctx.user_scope(uid):
            rows = session_log.iter_events()
            if [r["text"] for r in rows] != [f"probe-{uid}-end", f"reply-{uid}-end."]:
                errors.append("rows")
        if sum(m.chat_id == uid and m.text == f"reply-{uid}-end." for m in tg.calls) != 1:
            errors.append("delivery")
    print("CHATS", len(ids), "CALLS", calls, "PEAK", peak, "ERRORS", Counter(errors))
    print("FINISH_SECONDS median, p95, last", round(median(latencies), 2),
          round(sorted(latencies)[(count * 95 - 1) // 100], 2), round(max(latencies), 2))
    for name, a, b in [("intake+queue", started, admitted), ("generation", admitted, generated),
                       ("delivery", generated, sent)]:
        times = sorted((b[uid] - a[uid]) * 1000 for uid in ids)
        print(name, "ms median,p95,max", *(round(t, 1) for t in
              (median(times), times[(count * 95 - 1) // 100], max(times))))
    assert not errors and peak <= 4 and sum(calls.values()) == 2 * count


@pytest.mark.asyncio
async def test_twenty_returns_after_page_break(tg, stub_completion, monkeypatch):
    from unittest.mock import AsyncMock

    from aiogram.types import Update

    from bot import recovery, request_runtime
    from bot.intake import DurableDispatcher

    dp = DurableDispatcher()
    ids = range(94001, 94021)
    pages = []
    expected = {}
    for uid in ids:
        expected[uid] = []
        for i in range(8):
            mid = len(pages) + 1
            text = f"{uid}-part-{i}"
            if uid % 4 == 0 or (uid % 4 == 1 and i == 4):
                text = "/war секрет"
            else:
                expected[uid].append(text)
            pages.append(Update.model_validate({"update_id": mid, "message": {
                "date": 1700000000, "message_id": mid, "chat": {"id": uid, "type": "private"},
                "from": {"id": uid, "first_name": "Автор", "is_bot": False}, "text": text,
            }}))

    generated = {}

    async def reply(task, messages, **kwargs):
        if task == apples.CHOOSE_TASK:
            return CHOSEN
        assert task == "lisa_dialogue"
        uid = userctx.current_uid()
        assert uid not in generated
        generated[uid] = json.loads(messages[-1]["content"])["message"].splitlines()
        return REACTION

    stub_completion(reply)
    start = monotonic()
    tg.bot.get_updates = AsyncMock(side_effect=[pages[:100], TimeoutError()])
    assert not await recovery.process_offline_backlog(tg.bot, dp)
    assert not generated and not tg.calls
    tg.bot.get_updates = AsyncMock(side_effect=[pages[99:], []])
    assert await recovery.process_offline_backlog(tg.bot, dp)
    await asyncio.gather(*(req.task for req in list(request_runtime._active.values())))
    assert generated == {k: v for k, v in expected.items() if v}
    assert Counter(m.chat_id for m in tg.calls if not m.disable_notification) == Counter(ids)
    assert Counter(m.chat_id for m in tg.calls if m.disable_notification) == Counter(generated.keys())
    assert sum(m.text == "Я вернулась." for m in tg.calls) == 5
    assert not request_runtime._active
    print("OFFLINE 20 CHATS 160 EVENTS", len(generated), "MODEL REPLIES", round(monotonic() - start, 2))
