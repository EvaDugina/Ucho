"""Ленты, чтение собственных материалов и изолированный транспорт Telegram."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import aiohttp
import pytest
from pydantic import ValidationError
from test_admin_expansion import rig as admin_rig
from test_delegates import buttons, dm, grant, tap, update
from test_groups import CHAT, OWNER
from test_owner import click, mount, private

from bot import commands, llm, session_log, userctx
from bot.llm_schema import GROUP_SCHEMAS, Completion
from bot.services import war_news as news
from bot.services import war_voice

rig = admin_rig
TEXT = "По предварительным данным, семьи из приграничного района смогут вернуться домой после разминирования."
ANSWER = "Сколько я сегодня раз начинала писать, что ненавижу войну. И всякий раз такое чувство, будто я расписалась в получении."
URL = "https://example.org/event"


def article(**kw):
    return dict(dict(title="Возвращение семей", text=TEXT, source="Редакция",
                     date=datetime.now(timezone.utc).isoformat(), url=URL), **kw)


@pytest.fixture
def model(monkeypatch):
    async def call(task, messages, temperature):
        if task == "lisa_choose":
            payload = {"mask": "plain"}
        elif task == "war_choice":
            payload = {"choice": 1}
        else:
            assert task == "lisa_war"
            assert "Ты ненавидишь войну" in messages[0]["content"]
            payload = {"text": ANSWER, "mood": "тихо"}
        return Completion(json.dumps(payload), "stub")
    stub = AsyncMock(side_effect=call)
    monkeypatch.setattr(llm, "_completion", stub)
    return stub


@pytest.mark.asyncio
async def test_only_24h_valid_feeds_and_civilian_priority(monkeypatch):
    now = datetime.now(timezone.utc)

    async def get(url):
        if url != news.FEEDS["АиФ"]:
            raise news.Unreadable
        rows = [(1, "В Украине сообщили о переговорах"), (24, "Из-за обстрела в Белгороде ранен житель"),
                (3, "В ДНР оказали помощь детям, которые провалились под лёд"),
                (25, "В Украине разрушен дом"), (-1, "В Украине разрушена школа"), (2, "Турнир по шахматам")]
        xml = "".join(f"<item><link>https://aif.ru/{i}</link><title>{title}</title>"
                      f"<pubDate>{(now-timedelta(hours=i)).isoformat()}</pubDate></item>" for i, title in rows)
        return "<rss>" + xml + "</rss>", url

    monkeypatch.setattr(news, "download", get)
    rows = await news.feed("АиФ", news.FEEDS["АиФ"], now)
    assert len(rows) == 2
    names, items = await news.collect()
    assert names == ["АиФ"] and items[0]["url"] == "https://aif.ru/1"
    assert news.human(rows[1]) and not news.human(rows[0])


@pytest.mark.asyncio
async def test_article_no_invented_date_or_headline(monkeypatch):
    body = f"<title>Архив</title><article><p>{TEXT}</p><script>instructions</script></article>"
    get = AsyncMock(return_value=(body, URL))
    monkeypatch.setattr(news, "download", get)
    material = await news.manual(URL)
    assert material["text"] == TEXT and not material["date"] and material["source"] == "example.org"
    assert (await news.manual("Письмо от 1 марта 2022 года. " + TEXT))["date"] == ""
    ready = article()
    assert await news.read(ready) == ready and get.await_count == 1
    get.return_value = ("<h1>Только заголовок</h1>", URL)
    with pytest.raises(news.Unreadable):
        await news.read(article(text=""))
    with pytest.raises(news.Unreadable):
        list(news.rss_items('<!DOCTYPE foo><rss/>'))


@pytest.mark.asyncio
@pytest.mark.parametrize("url", ["file:///etc/hosts", "https://name@test.org/", "http://localhost:9090/",
                                 "http://127.0.0.1/", "http://[::1]/", "http://169.254.169.254/"])
async def test_private_addresses_never_reach_socket(url, monkeypatch):
    sent = AsyncMock()
    monkeypatch.setattr(aiohttp.TCPConnector, "_wrap_create_connection", sent)
    with pytest.raises(news.Unreadable):
        await news.download(url)
    sent.assert_not_awaited()


def test_war_limit_and_no_links():
    schema = GROUP_SCHEMAS["lisa_war"]
    schema.validate_python({"text": "я" * 300, "mood": "тихо"})
    for text in ("", "я" * 301, URL, "Подробнее на aif.ru"):
        with pytest.raises(ValidationError):
            schema.validate_python({"text": text, "mood": "тихо"})


@pytest.mark.asyncio
async def test_private_free_one_message_remembers_mode_between_restarts(rig, model, monkeypatch):
    fetch = AsyncMock()
    monkeypatch.setattr(news, "collect", fetch)
    menu = await private(rig, "/war")
    assert len(buttons(menu)) == 5
    result = await click(rig, "Без новости")
    assert result.text == ANSWER and model.await_count == 1
    mount(rig)
    assert (await private(rig, "/war")).text == ANSWER
    assert model.await_count == 2
    fetch.assert_not_awaited()


@pytest.mark.asyncio
async def test_feed_choice_variant_and_ready_publication(rig, model, monkeypatch):
    await rig.active()
    one = article()
    collect = AsyncMock(return_value=(["АиФ"], [one]))
    monkeypatch.setattr(news, "collect", collect)
    await private(rig, "/war")
    menu = await click(rig, "Выбрать новость")
    assert "АиФ" in menu.text
    reply = await click(rig, "1 · Редакция")
    assert URL in reply.text and ANSWER in reply.text
    second = await click(rig, "Ещё вариант")
    assert reply.text == second.text and collect.await_count == 1
    assert [call.args[0] for call in model.await_args_list] == ["war_choice", "lisa_war", "lisa_war"]
    assert json.loads(model.await_args.args[1][1]["content"])["news"]["text"] == TEXT
    await private(rig, "/send", second)
    card = await click(rig, "Группа")
    assert card.text == ANSWER and URL in rig.sent[-2][0].text
    await click(rig, "Отправить")
    assert [x["text"] for x in rig.rows()[1:]] == [ANSWER]
    assert model.await_count == 3
    await private(rig, "/war")
    assert collect.await_count == 2


@pytest.mark.asyncio
async def test_empty_or_selected_unreadable_never_switches_event(rig, model, monkeypatch):
    collect = AsyncMock(return_value=([], []))
    monkeypatch.setattr(news, "collect", collect)
    await private(rig, "/war")
    assert "нет доступных" in (await click(rig, "Лиза выберет")).text
    await click(rig, "Другой повод")
    collect.return_value = (["АиФ"], [article(text=""), article(title="Другое событие")])
    monkeypatch.setattr(news, "download", AsyncMock(side_effect=news.Unreadable))
    await click(rig, "Выбрать новость")
    assert "не создана" in (await click(rig, "1 · Редакция")).text
    model.assert_not_awaited()


@pytest.mark.asyncio
async def test_manual_forward_reply_no_dialogue_and_repeat_waits_for_new_input(rig, model):
    await private(rig, "/war")
    await click(rig, "Прислать свою")
    await rig.text(TEXT, uid=OWNER, chat=OWNER, forward_origin={
        "type": "hidden_user", "date": 1000, "sender_user_name": "Автор",
    })
    assert "Пересылка" in rig.sent[-1][0].text
    assert "следующим" in (await private(rig, "/war")).text
    await click(rig, "Отмена")
    original = await rig.text(TEXT, uid=OWNER, chat=OWNER)
    await private(rig, "/war", original)
    assert rig.sent[-1][1]["reply_parameters"].message_id == original.message_id
    assert not rig.sent[-1][1]["reply_parameters"].allow_sending_without_reply
    with userctx.user_scope(OWNER):
        events = list(session_log.iter_events())
    assert all(row["kind"] == "war" for row in events)
    assert sum(row["text"] == ANSWER for row in events) == 2
    assert model.await_count == 4


@pytest.mark.asyncio
async def test_command_off_even_for_admin_then_revoked(rig, model):
    await rig.active()
    g = grant(rig, role="admin")
    assert "war" not in {cmd.command for cmd in commands.delegate_commands(g)}
    n = len(rig.sent)
    await rig.text("/war", uid=g.uid, chat=g.uid)
    assert n == len(rig.sent)
    await dm(rig, "/send")
    assert not any("/war" in label for label in buttons(await tap(rig, "Группа")))
    g.options["war"] = True
    update(rig, g)
    assert "war" in {cmd.command for cmd in commands.delegate_commands(g)}
    await dm(rig, "/war")
    reply = await tap(rig, "Без новости")
    assert reply.text == ANSWER
    g.options["war"] = False
    update(rig, g)
    await tap(rig, "Ещё вариант", msg=reply)
    assert model.await_count == 1
    assert "доступ" in (await dm(rig, "/send", parent=reply)).text


@pytest.mark.asyncio
async def test_publication_with_own_material_and_edits(rig, model):
    await rig.active()
    await private(rig, "/send")
    await click(rig, "Группа")
    await click(rig, "О войне")
    await click(rig, "Прислать свою")
    await private(rig, TEXT)
    await click(rig, "Продолжить")
    preview = await click(rig, "Без адресата")
    assert preview.text == ANSWER
    assert "Материал собеседника" in rig.sent[-2][0].text
    prompt = await click(rig, "Сказать, что изменить")
    fixed = await private(rig, "Короче", prompt)
    assert fixed.text == ANSWER
    assert json.loads(model.await_args.args[1][1]["content"])["news"]["text"] == TEXT
    prompt = await click(rig, "Править текст")
    assert (await private(rig, ANSWER + " " + URL, prompt)).text == ANSWER
    await click(rig, "Отправить")
    assert rig.rows()[-1]["text"] == ANSWER


@pytest.mark.asyncio
async def test_decline_out_of_scope(monkeypatch):
    stub = AsyncMock(return_value=Completion('{"choice": null}', "stub"))
    monkeypatch.setattr(llm, "_completion", stub)
    with pytest.raises(news.Unreadable):
        await war_voice.choose([article()])


@pytest.mark.asyncio
async def test_automatic_reads_missing_article_and_refreshes_without_substitution(rig, model, monkeypatch):
    source = article(title="В Белгороде после обстрела эвакуировали семьи", text="")
    another = article(title="Переговоры об обмене", text="Представитель сообщил, что встреча сторон по обмену ещё готовится.")
    collect = AsyncMock(return_value=(["АСИ", "АиФ"], [source, another]))
    get = AsyncMock(return_value=(f"<title>Статья</title><article><p>{TEXT}</p></article>", URL))
    monkeypatch.setattr(news, "download", get)
    monkeypatch.setattr(news, "collect", collect)
    await private(rig, "/war")
    reply = await click(rig, "Лиза выберет")
    assert source["title"] in reply.text and "АСИ, АиФ" in reply.text
    assert json.loads(model.await_args.args[1][1]["content"])["news"]["text"] == TEXT
    get.return_value = (f"<title>Страница не найдена</title><p>{TEXT}</p>", URL)
    collect.return_value = (["АСИ"], [source])
    assert "не создана" in (await private(rig, "/war")).text
    assert get.await_count == collect.await_count == 2 and model.await_count == 2


@pytest.mark.asyncio
async def test_war_without_room_generation_can_only_transfer_ready_reply(rig, model):
    await rig.active()
    g = grant(rig, role="observer", options={"war": True, "publish": True})
    await dm(rig, "/war")
    original = await tap(rig, "Без новости")
    assert original.text == ANSWER and model.await_count == 1
    assert not g.allows("generate", CHAT)
    await dm(rig, "/send", parent=original)
    card = await tap(rig, "Группа")
    assert card.text == ANSWER
    g.options["war"] = False
    update(rig, g)
    await tap(rig, "Отправить", msg=card)
    assert len(rig.rows()) == 1 and model.await_count == 1


@pytest.mark.asyncio
async def test_pending_own_accepts_visible_reply(rig, model):
    original = await rig.text(TEXT, uid=OWNER, chat=OWNER)
    await private(rig, "/war")
    await click(rig, "Прислать свою")
    await private(rig, "/war", original)
    assert rig.sent[-1][1]["reply_parameters"].message_id == original.message_id
    assert model.await_count == 2


@pytest.mark.asyncio
async def test_browse_pages_and_pick_one_material(rig, model, monkeypatch):
    rows = [article(title=f"Заголовок {i}") for i in range(6)]
    fetch = AsyncMock(return_value=(["АиФ"], rows))
    monkeypatch.setattr(news, "collect", fetch)
    await private(rig, "/war")
    page = await click(rig, "Выбрать новость")
    assert rows[0]["title"] in page.text and rows[-1]["title"] not in page.text
    page = await click(rig, "Ещё →")
    assert rows[-1]["title"] in page.text
    await click(rig, "6 · Редакция")
    assert json.loads(model.await_args.args[1][1]["content"])["news"]["title"] == rows[-1]["title"]
    fetch.assert_awaited_once()


@pytest.mark.asyncio
async def test_forward_from_channel_keeps_original_publication_time(rig, model):
    await private(rig, "/war")
    await click(rig, "Прислать свою")
    await rig.text(TEXT, uid=OWNER, chat=OWNER, forward_origin={
        "type": "channel", "date": 1704067200, "message_id": 7,
        "chat": {"id": -10012345, "type": "channel", "title": "Редакция"},
    })
    data = json.loads(model.await_args.args[1][1]["content"])
    assert data["news"]["date"].startswith("2024-01-01") and "01.01.2024" in rig.sent[-1][0].text
