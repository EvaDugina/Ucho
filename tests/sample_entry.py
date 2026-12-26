"""Запускается test_mvp_catalog в отдельном процессе с добавленной командой."""
from unittest.mock import AsyncMock

import pytest
from test_apples import CHOSEN, ENTRY
from test_apples import tg as apples_fixture

from bot import commands, session_log
from bot.owner.access import Grant
from bot.services import apples, waiting_messages

tg = apples_fixture


@pytest.mark.asyncio
async def test_synthetic(tg, stub_completion):
    apples.validate_prompts()
    assert "sketch" in {item.command for item in commands.LISA_COMMANDS}
    assert "sketch" in {item.command for item in commands.delegate_commands(Grant(2, "Автор"))}
    assert waiting_messages.next_finding(tg.bot.id, tg.uid, "sketch")
    model = AsyncMock(side_effect=[CHOSEN, ENTRY])
    stub_completion(model)
    await tg.feed("/sketch", uid=tg.uid + 9999)
    assert not tg.calls
    await tg.feed("/sketch")
    key = tg.button("write")
    mid = 1000 + len(tg.calls)
    await tg.feed(key, tap=mid)
    await tg.feed(key, tap=mid)
    assert model.await_count == 2
    assert "Напиши короткий этюд." in str(model.await_args)
    assert len([m for m in tg.calls if m.text == ENTRY["text"]]) == 1
    assert session_log.iter_events()[-1]["metadata"]["mode"] == "sketch"
