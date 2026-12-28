"""Проверка новостного пути без сети, Telegram и запросов к провайдеру."""
import json
from unittest.mock import AsyncMock

import pytest

from bot import llm
from bot.llm_schema import Completion
from bot.services import war_news, war_voice


@pytest.mark.asyncio
async def test_preserve_qualifications_and_keep_source_private(monkeypatch):
    text = "По словам представителя, обмен пока только готовят. Дата встречи неизвестна."
    answer = "Рано ещё. А рубашку бы я уже выгладила."
    material = await war_news.manual(text)
    material["url"] = "https://example.org/news"
    model = AsyncMock(side_effect=[
        Completion('{"choice":1}', "stub"),
        Completion(json.dumps({"text": answer, "mood": "тихо", "lead": text, "anchor": "рубашку"}), "stub"),
    ])
    monkeypatch.setattr(llm, "_completion", model)
    occasion = {"kind": "own", "material": await war_voice.choose([material])}
    assert (await war_voice.personal(occasion))["text"] == answer
    assert material["url"] in war_voice.preview(occasion)
    system, data = model.await_args.args[1]
    assert "Подготовка обмена не означает" in system["content"]
    assert "При свечах я необыкновенно хороша. Сколько можно." in system["content"]
    assert "Без пересказа" in system["content"]
    assert json.loads(data["content"])["news"]["text"] == text
    assert material["url"] not in data["content"]
