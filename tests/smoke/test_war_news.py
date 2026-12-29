"""Проверка новостного пути без сети, Telegram и запросов к провайдеру."""
import json
from unittest.mock import AsyncMock

import pytest

from bot import lisa_mode, llm
from bot.llm_schema import Completion
from bot.services import war_news, war_voice


@pytest.mark.asyncio
@pytest.mark.parametrize("wartime", [False, True])
async def test_preserve_qualifications_and_keep_source_private(monkeypatch, wartime):
    text = "По словам представителя, обмен пока только готовят. Дата встречи неизвестна."
    answer = "Рано ещё. А рубашку бы я уже выгладила."
    material = await war_news.manual(text)
    material["url"] = "https://example.org/news"
    model = AsyncMock(side_effect=[
        Completion('{"choice":1}', "stub"),
        Completion(json.dumps({"heading": "Готовят обмен.", "dateline": "", "text": answer, "mood": "тихо",
                               "lead": text, "anchor": "рубашку"}), "stub"),
    ])
    monkeypatch.setattr(llm, "_completion", model)
    occasion = {"kind": "own", "material": await war_voice.choose([material])}
    with lisa_mode.using(wartime):
        assert (await war_voice.personal(occasion))["text"] == answer
    assert material["url"] in war_voice.preview(occasion)
    system, data = model.await_args.args[1]
    assert "Подготовка обмена не означает" in system["content"]
    assert "Грела в ладонях воск для новой свечки.\n" in system["content"]
    assert "Что она мне, собственно, сделает?" in system["content"]
    assert "Без пересказа" in system["content"]
    assert "Дышала на маленькое зеркальце, пока не запотело. Жива, представьте себе." in system["content"]
    assert "Смешной здесь можешь оказаться ты сама" in system["content"]
    assert "оставь за пределами пометы, реплики и пояснения" in system["content"]
    assert "«при параде» или «при всём параде» тебе чужды" in system["content"]
    assert "Надела к звонку лучшие серьги. Пусть блестят и слепят." in system["content"]
    assert "Бросила шитье и швырнула ножницы в стену." in system["content"]
    assert "внутри text" in system["content"]
    assert "вместо heading" in system["content"]
    assert json.loads(data["content"]) == {"news": {"text": text, "source": material["source"]}}
    assert material["url"] not in data["content"]
