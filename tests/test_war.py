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

from bot import commands, lisa_mode, llm, session_log, userctx
from bot.llm_schema import GROUP_SCHEMAS, Completion
from bot.owner.ledger import office
from bot.services import news_day, war_voice
from bot.services import war_news as news

rig = admin_rig
TEXT = "По предварительным данным, семьи из приграничного района смогут вернуться домой после разминирования."
HEADING = "Может быть, разрешат вернуться домой."
DATELINE = "Приграничный район."
LINE = "Сколько я сегодня раз начинала писать, что ненавижу войну. И всякий раз такое чувство, будто я расписалась в получении."
ANSWER = HEADING + "\n" + LINE
URL = "https://example.org/event"
LEAD = "Семьи смогут вернуться домой, если район разминируют."


def article(**kw):
    row = dict(dict(title="Возвращение семей", text=TEXT, source="Редакция",
                    date=datetime.now(timezone.utc).isoformat(), url=URL,
                    issue=news_day.issue_date().isoformat(), full=True), **kw)
    return dict(row, id=news_day.key(row))


def news_pair(rig, start):
    (source, _), (reply, _) = rig.sent[start:]
    assert source.reply_markup is None and ANSWER not in source.text
    assert reply.text == ANSWER
    assert set(buttons(reply)) == {"Ещё вариант", "Другой повод", "Прислать свою", "С цитатой"} | (
        {"Со ссылкой"} if URL in source.text else set())
    return source, reply


async def other_news(rig):
    """Начинаем с меню «Другой повод» без предварительного расхода автоматической новости."""
    with userctx.user_scope(OWNER):
        await office(rig.bot).publisher.war.start()
    return rig.sent[-1][0]


@pytest.fixture
def model(monkeypatch):
    async def call(task, messages, temperature):
        if task == "lisa_choose":
            payload = {"mask": "plain"}
        elif task == "war_choice":
            payload = {"choice": 1}
        elif task == "war_occasion":
            payload = {"choice": 1, "mask": "plain"}
        elif task == "war_anchor":
            payload = {"anchor": "вернуться домой"}
        else:
            assert task == "lisa_war"
            assert "Единственное основание для новости" in messages[0]["content"]
            payload = {"heading": HEADING, "dateline": DATELINE, "text": LINE, "mood": "тихо", "lead": LEAD,
                       "anchor": "ненавижу войну"}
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
    data = {"heading": HEADING, "dateline": "", "text": "я" * (299 - len(LEAD)), "mood": "тихо",
            "lead": LEAD, "anchor": "я"}
    schema.validate_python(data)
    entry = schema.validate_python(dict(data, text="Вечер.\n\nГасила свет.", anchor="свет"))
    assert entry.text == "Вечер. Гасила свет."
    for text, expected in (
        ("Хочу погасить свет.\nСама.", "Хочу погасить свет. Сама."),
        ("Гасила свет. (Сама.)", "Гасила свет. (Сама.)"),
        ("Гасила\nсвет.\r\n\r\n(сама.)", "Гасила свет.\n(сама.)"),
    ):
        assert schema.validate_python(dict(data, text=text, anchor="свет")).text == expected
    with pytest.raises(ValidationError, match="дословно"):
        schema.validate_python(dict(data, text=LINE, anchor="вернуться домой"))
    for heading in ("", " ", "Две\nстроки", URL, "я" * (len(LEAD) + 1)):
        with pytest.raises(ValidationError):
            schema.validate_python(dict(data, heading=heading))
    schema.validate_python(dict(data, dateline="я" * len(LEAD)))
    for dateline in ("Две\nстроки", URL, "я" * (len(LEAD) + 1), None):
        with pytest.raises(ValidationError):
            schema.validate_python(dict(data, dateline=dateline))
    for text in ("", data["text"] + "я", "я" * 301, URL, "Подробнее на aif.ru"):
        with pytest.raises(ValidationError):
            schema.validate_python(dict(data, text=text))
    for lead in ("", "  ", "Два\nабзаца", URL, "я" * 141):
        with pytest.raises(ValidationError):
            schema.validate_python(dict(data, text="я", lead=lead))


@pytest.mark.asyncio
async def test_owner_mode_is_explicit_persistent_and_independent_of_news(rig, model, monkeypatch):
    fetch = AsyncMock(side_effect=news_day.Notice("Ещё нет выпуска."))
    monkeypatch.setattr(news_day, "edition", fetch)
    assert "Обычный" in (await private(rig, "/war")).text
    assert not lisa_mode.current()
    await click(rig, "Включить")
    mount(rig)
    assert lisa_mode.current()
    assert (await private(rig, "/news")).text == "Ещё нет выпуска."
    menu = await click(rig, "Другой повод")
    assert set(buttons(menu)) == {"Лиза выберет", "Выбрать новость", "Прислать свою", "Отмена"}
    assert lisa_mode.current()
    await private(rig, "/war")
    await click(rig, "Выключить")
    assert not lisa_mode.current()
    model.assert_not_awaited()
    fetch.assert_awaited_once_with(rig.bot.id, automatic=True)


@pytest.mark.asyncio
async def test_feed_choice_variant_and_ready_publication(rig, model, monkeypatch):
    await rig.active()
    one = article()
    collect = AsyncMock(return_value=(["АиФ"], [one]))
    monkeypatch.setattr(news_day, "edition", collect)
    await other_news(rig)
    menu = await click(rig, "Выбрать новость")
    assert "АиФ" in menu.text
    assert len(rig.findings) == 1
    start = len(rig.sent)
    await click(rig, "1 · Редакция")
    source, reply = news_pair(rig, start)
    assert URL in source.text and "Ленты прочитаны · АиФ" in source.text
    start = len(rig.sent)
    await click(rig, "Ещё вариант", reply)
    repeated, second = news_pair(rig, start)
    assert len(rig.findings) == 3
    actions = [c.args[1] for c in rig.bot.session.await_args_list]
    assert [m.message_id for m in actions if m.__api_method__ == "deleteMessage"] == [
        msg.message_id for msg, _ in rig.findings]
    assert [m.chat_id for m in actions if m.__api_method__ == "sendChatAction"] == [OWNER] * 3
    assert repeated.text == source.text and collect.await_count == 1
    assert [call.args[0] for call in model.await_args_list] == ["war_choice", "lisa_war", "lisa_war"]
    assert json.loads(model.await_args.args[1][1]["content"])["news"]["text"] == TEXT
    with userctx.user_scope(OWNER):
        replies = [e for e in session_log.iter_events() if e["role"] == "assistant"]
    assert sorted(e["telegram_message_id"] for e in replies) == [reply.message_id, second.message_id]
    assert all(e["metadata"]["war"]["material"] == one for e in replies)
    await private(rig, "/send", second)
    card = await click(rig, "Группа")
    assert card.text == ANSWER and URL in rig.sent[-2][0].text
    await click(rig, "Отправить")
    assert [x["text"] for x in rig.rows()[1:]] == [ANSWER]
    assert model.await_count == 3
    await private(rig, "/news")
    assert collect.await_count == 2
    collect.assert_awaited_with(rig.bot.id, automatic=True)


@pytest.mark.asyncio
async def test_empty_or_selected_unreadable_never_switches_event(rig, model, monkeypatch):
    collect = AsyncMock(return_value=([], []))
    monkeypatch.setattr(news_day, "edition", collect)
    assert "нет доступных" in (await private(rig, "/news")).text
    await click(rig, "Другой повод")
    collect.return_value = (["АиФ"], [article(text=""), article(title="Другое событие")])
    monkeypatch.setattr(news, "download", AsyncMock(side_effect=news.Unreadable))
    await click(rig, "Выбрать новость")
    assert "не создана" in (await click(rig, "1 · Редакция")).text
    model.assert_not_awaited()


@pytest.mark.asyncio
async def test_manual_forward_reply_no_dialogue_and_repeat_chooses_automatically(rig, model):
    await private(rig, "/news")
    await click(rig, "Прислать свою")
    start = len(rig.sent)
    await rig.text(TEXT, uid=OWNER, chat=OWNER, forward_origin={
        "type": "hidden_user", "date": 1000, "sender_user_name": "Автор",
    })
    source, _ = news_pair(rig, start)
    assert "Пересылка" in source.text
    assert "Подборка пока недоступна" in (await private(rig, "/news")).text
    await click(rig, "Отмена")
    original = await rig.text(TEXT, uid=OWNER, chat=OWNER)
    start = len(rig.sent)
    await private(rig, "/news", original)
    source, _ = news_pair(rig, start)
    assert "Материал собеседника" in source.text and rig.sent[-2][1]["reply_parameters"] is None
    assert rig.sent[-1][1]["reply_parameters"].message_id == original.message_id
    assert not rig.sent[-1][1]["reply_parameters"].allow_sending_without_reply
    with userctx.user_scope(OWNER):
        events = list(session_log.iter_events())
    assert all(row["kind"] == "war" for row in events)
    assert sum(row["text"] == ANSWER for row in events) == 2
    assert model.await_count == 4


@pytest.mark.asyncio
async def test_legacy_grant_never_authorizes_mode_or_news(rig, model):
    await rig.active()
    g = grant(rig, role="admin")
    for enabled in (False, True):
        g.options["war"] = enabled
        update(rig, g)
        assert not {"war", "news"}.intersection(cmd.command for cmd in commands.delegate_commands(g))
        n = len(rig.sent)
        for command in ("/war", "/news", "/news " + TEXT):
            await rig.text(command, uid=g.uid, chat=g.uid)
        assert n == len(rig.sent)
        await dm(rig, "/send")
        assert "Новости" not in buttons(await tap(rig, "Группа"))
    assert not lisa_mode.current()
    model.assert_not_awaited()


@pytest.mark.asyncio
async def test_publication_with_own_material_and_edits(rig, model):
    await rig.active()
    await private(rig, "/send")
    await click(rig, "Группа")
    await click(rig, "Новости")
    await click(rig, "Прислать свою")
    await private(rig, TEXT)
    await click(rig, "Продолжить")
    preview = await click(rig, "Без адресата")
    assert preview.text == ANSWER
    assert "Материал собеседника" in rig.sent[-2][0].text
    prompt = await click(rig, "Сказать, что изменить")
    fixed = await private(rig, "Короче", prompt)
    assert fixed.text == ANSWER
    generated, edited = [c.args[1][0]["content"] for c in model.await_args_list if c.args[0] == "lisa_war"]
    assert all(war_voice.rules() in system for system in (generated, edited))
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
async def test_news_always_starts_auto_and_own_button_replaces_source(rig, model, monkeypatch):
    one, two = article(title="Первая"), article(title="Вторая", url=URL + "-2")
    doc = news_day.load(rig.bot.id, news_day.issue_date())
    doc.update(names=["АиФ"], articles={r["id"]: r for r in (one, two)}, selected=[one["id"], two["id"]],
               ready=True, frozen=True, used=[], sending={})
    news_day.save(doc)
    with userctx.user_scope(OWNER):
        path = userctx.user_root() / "_war_mode.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        old = json.dumps({str(rig.bot.id): "own"})
        path.write_text(old, encoding="utf-8")
    first = await private(rig, "/news")
    assert first.text == ANSWER
    assert [b.text for b in first.reply_markup.inline_keyboard[1]] == ["Прислать свою"]
    linked = await click(rig, "Со ссылкой", first)
    await click(rig, "Прислать свою", linked)
    url = URL + "-mine"
    read = AsyncMock(return_value=article(title="Своя", url=url))
    monkeypatch.setattr(news, "read", read)
    assert (await private(rig, url)).text == ANSWER
    assert read.await_args.args[0]["url"] == url
    mount(rig)
    assert (await private(rig, "/news")).text == ANSWER
    assert path.read_text("utf-8") == old
    titles = [json.loads(c.args[1][1]["content"])["news"]["title"]
              for c in model.await_args_list if c.args[0] == "lisa_war"]
    assert titles[1] == "Своя" and {titles[0], titles[2]} == {"Первая", "Вторая"}
    assert [c.args[0] for c in model.await_args_list] == [
        "war_occasion", "lisa_war", "war_choice", "lisa_war", "war_occasion", "lisa_war"]


@pytest.mark.asyncio
async def test_automatic_uses_saved_story_once_without_downloading(rig, model, monkeypatch):
    source = article(title="В Белгороде после обстрела эвакуировали семьи")
    doc = news_day.load(rig.bot.id, news_day.issue_date())
    doc.update(names=["АСИ", "АиФ"], articles={source["id"]: source}, selected=[source["id"]],
               ready=True, frozen=True, used=[], sending={})
    news_day.save(doc)
    get = AsyncMock(side_effect=AssertionError("Повторное чтение сайта"))
    monkeypatch.setattr(news, "download", get)
    start = len(rig.sent)
    await private(rig, "/news")
    details, _ = news_pair(rig, start)
    assert source["title"] in details.text and "АСИ, АиФ" in details.text
    assert json.loads(model.await_args.args[1][1]["content"])["news"]["text"] == TEXT
    assert "уже использованы" in (await private(rig, "/news")).text
    get.assert_not_awaited()
    assert [c.args[0] for c in model.await_args_list] == ["war_occasion", "lisa_war"]


@pytest.mark.asyncio
async def test_delegate_cannot_transfer_old_personal_news(rig, model):
    await rig.active()
    g = grant(rig, role="observer", options={"war": True, "publish": True})
    assert not g.allows("generate", CHAT)
    msg = rig.send(g.uid, ANSWER)
    with userctx.user_scope(g.uid):
        session_log.append_required(session_id="old-news", role="assistant", kind="war", text=ANSWER,
                                    message_id=msg.message_id, metadata={"mode": "war",
                                    "war": {"kind": "own", "material": article()}})
    assert "доступ" in (await dm(rig, "/send", parent=msg)).text
    assert len(rig.rows()) == 1
    model.assert_not_awaited()


@pytest.mark.asyncio
async def test_pending_own_accepts_visible_reply(rig, model):
    original = await rig.text(TEXT, uid=OWNER, chat=OWNER)
    await private(rig, "/news")
    await click(rig, "Прислать свою")
    await private(rig, "/news", original)
    assert rig.sent[-1][1]["reply_parameters"].message_id == original.message_id
    assert model.await_count == 2


@pytest.mark.asyncio
async def test_browse_pages_and_pick_one_material(rig, model, monkeypatch):
    rows = [article(title=f"Заголовок {i}") for i in range(6)]
    fetch = AsyncMock(return_value=(["АиФ"], rows))
    monkeypatch.setattr(news_day, "edition", fetch)
    await other_news(rig)
    page = await click(rig, "Выбрать новость")
    assert rows[0]["title"] in page.text and rows[-1]["title"] not in page.text
    page = await click(rig, "Ещё →")
    assert rows[-1]["title"] in page.text
    await click(rig, "6 · Редакция")
    assert json.loads(model.await_args.args[1][1]["content"])["news"]["title"] == rows[-1]["title"]
    fetch.assert_awaited_once()


@pytest.mark.asyncio
async def test_forward_from_channel_keeps_original_publication_time(rig, model):
    await private(rig, "/news")
    await click(rig, "Прислать свою")
    await rig.text(TEXT, uid=OWNER, chat=OWNER, forward_origin={
        "type": "channel", "date": 1704067200, "message_id": 7,
        "chat": {"id": -10012345, "type": "channel", "title": "Редакция"},
    })
    data = json.loads(model.await_args.args[1][1]["content"])
    assert data["news"]["date"].startswith("2024-01-01") and "01.01.2024" in rig.sent[-2][0].text
