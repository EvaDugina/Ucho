"""Одна запись /news в трёх видах, от личной клавиатуры до отправки в группу."""
import json
from unittest.mock import AsyncMock

import pytest
from test_admin_expansion import rig as admin_rig
from test_delegates import buttons
from test_owner import click, mount, private
from test_war import ANSWER, LEAD, TEXT, URL, article
from test_war import model as news_model

from bot import formatting, llm
from bot.llm_schema import Completion
from bot.services import news_format, war_news, war_voice

pytestmark = pytest.mark.asyncio
rig = admin_rig
model = news_model


async def test_only_automatic_selection_requires_a_human_detail(rig, monkeypatch):
    row = article(text="По заявлению делегации, перемирие начнётся в полночь первого января.")
    call = AsyncMock(side_effect=[Completion('{"choice":null}', "stub"), Completion('{"choice":1}', "stub")])
    monkeypatch.setattr(llm, "_completion", call)
    monkeypatch.setattr(war_news, "collect", AsyncMock(return_value=(["АиФ"], [row])))
    await private(rig, "/news")
    assert "нет живой человеческой подробности" in (await click(rig, "Лиза выберет")).text
    call.assert_awaited_once()
    assert await war_voice.choose([row]) == row
    auto, manual = [c.args[1][0]["content"] for c in call.await_args_list]
    assert "обязательна живая человеческая подробность" in auto
    assert "Владелец уже выбрал" in manual and "обязательна" not in manual


async def test_same_article_in_three_views_and_transfer_after_restart(rig, model, monkeypatch):
    await rig.active()
    collect = AsyncMock(return_value=(["АиФ"], [article()]))
    monkeypatch.setattr(war_news, "collect", collect)
    await private(rig, "/news")
    await click(rig, "Выбрать новость")
    plain = await click(rig, "1 ·")
    count = len(rig.sent)
    quote = await click(rig, "С цитатой", plain)
    assert quote.message_id == plain.message_id and quote.text == LEAD + "\n\n" + ANSWER
    mark, = rig.sent[-1][1]["entities"]
    assert mark.type == "blockquote" and mark.extract_from(quote.text) == LEAD
    await click(rig, "Со ссылкой", plain)
    assert rig.sent[-1][0].text == quote.text
    mount(rig)
    clean = await click(rig, "Только Лиза", quote)
    assert clean.text == ANSWER and not rig.sent[-1][1]["entities"]
    linked = await click(rig, "Со ссылкой", clean)
    assert linked.message_id == plain.message_id and len(rig.sent) == count
    assert linked.text == ANSWER and URL not in linked.text
    assert rig.sent[-1][1]["link_preview_options"].is_disabled
    link, = rig.sent[-1][1]["entities"]
    assert link.type == "text_link" and link.url == URL and link.extract_from(linked.text) == "ненавижу войну"
    mount(rig)
    await private(rig, "/send", linked)
    preview = await click(rig, "Группа")
    assert preview.text == ANSWER and rig.sent[-1][1]["entities"] == [link]
    await click(rig, "Отправить")
    row = rig.rows()[-1]
    assert row["text"] == ANSWER and row["entities"] == [link.model_dump(exclude_none=True)]
    assert next(opt for msg, opt in rig.sent if msg.chat.id < 0 and msg.text == ANSWER)["link_preview_options"].is_disabled
    collect.assert_awaited_once()
    assert model.await_count == 2


async def test_own_without_url_and_edit_only_the_line(rig, model):
    await rig.active()
    first = await private(rig, "/news " + TEXT)
    assert "Со ссылкой" not in buttons(first)
    quoted = await click(rig, "С цитатой")
    assert quoted.message_id == first.message_id and quoted.text == LEAD + "\n\n" + ANSWER
    variant = await click(rig, "Ещё вариант")
    assert variant.text == quoted.text and variant.message_id != quoted.message_id
    await private(rig, "/send", variant)
    preview = await click(rig, "Группа")
    assert preview.text == quoted.text and "Со ссылкой" not in buttons(preview)
    ask = await click(rig, "Сказать, что изменить")
    assert (await private(rig, "Чуть короче", ask)).text == quoted.text
    assert json.loads(model.await_args.args[1][1]["content"])["draft"] == ANSWER
    prompt = await click(rig, "Править текст")
    changed = await private(rig, "У самого плинтуса.", prompt)
    assert changed.text == LEAD + "\n\nУ самого плинтуса."
    assert (await click(rig, "Только Лиза")).text == "У самого плинтуса."
    await click(rig, "С цитатой")
    await click(rig, "Отправить")
    row = rig.rows()[-1]
    assert row["text"] == changed.text
    assert row["entities"] == [dict(type="blockquote", offset=0, length=len(LEAD))]
    assert model.await_count == 5


async def test_link_uses_material_url_and_utf16_after_edit(rig, model, monkeypatch):
    await rig.active()
    monkeypatch.setattr(war_news, "manual", AsyncMock(return_value=article()))
    await private(rig, "/send")
    await click(rig, "Группа")
    await click(rig, "Новости")
    await click(rig, "Прислать свою")
    await private(rig, URL)
    await click(rig, "Продолжить")
    await click(rig, "Без адресата")
    await click(rig, "Со ссылкой")
    prompt = await click(rig, "Править текст")
    note = "О возвращении домой.\n"
    text = note + "🍎 Я ненавижу войну."
    assert (await private(rig, text, prompt)).text == text
    link, = rig.sent[-1][1]["entities"]
    assert link.offset == len(note) + 5
    assert link.url == URL and link.extract_from(text) == "ненавижу войну"
    clean = await click(rig, "Только Лиза")
    assert clean.text == text and not rig.sent[-1][1]["entities"]
    await click(rig, "Отправить")
    assert rig.rows()[-1]["text"] == text and not rig.rows()[-1].get("entities")
    assert model.await_count == 3


async def test_bad_url_absent_anchor_and_long_manual_text():
    war = {"material": article(url="tg://user?id=1")}
    news_format.prepare(war, "Хочу погасить свет. Сама.", lead="В городе нет света.", anchor="другое")
    assert "link" not in news_format.available(war)
    war["material"]["url"] = URL
    war["view"] = "link"
    text, marks = news_format.render(war)
    assert formatting.telegram(marks)[0].extract_from(text) == "Хочу погасить свет."
    assert formatting.telegram(marks)[0].url == URL
    news_format.prepare(war, "я" * 300, lead="Пояснение.", anchor=None)
    assert "quote" not in news_format.available(war)
