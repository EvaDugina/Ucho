"""Одна запись /news в трёх видах, от личной клавиатуры до отправки в группу."""
import json
from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import SendMessage
from test_admin_expansion import rig as admin_rig
from test_delegates import buttons
from test_groups import OWNER
from test_owner import click, mount, private
from test_war import ANSWER, HEADING, LEAD, LINE, TEXT, URL, article, other_news
from test_war import model as news_model

from bot import config, formatting, llm, session_log, userctx
from bot.errors import LLMFormatError
from bot.llm_schema import Completion
from bot.owner.publications import Publications
from bot.services import news_day, news_format, war_news, war_voice

pytestmark = pytest.mark.asyncio
rig = admin_rig
model = news_model


def requests(model, task="lisa_war"):
    return [json.loads(c.args[1][1]["content"]) for c in model.await_args_list if c.args[0] == task]


async def test_same_issue_remembers_delivered_entries_even_from_first_button(rig, monkeypatch):
    one = article()
    other = article(url="https://example.org/other")
    doc = news_day.load(rig.bot.id, news_day.issue_date())
    doc.update(names=["Редакция"], articles={r["id"]: r for r in (one, other)}, selected=[], ready=True, frozen=True)
    news_day.save(doc)
    texts = iter(["Первая.", "Вторая.", "Чужая.", "Третья.", "Четвёртая."])

    async def reply(task, messages, temperature):
        if task == "war_choice":
            return Completion('{"choice":1}', "stub")
        assert task == "lisa_war"
        text = next(texts)
        return Completion(json.dumps(dict(heading=HEADING, text=text, anchor=text,
                                          lead=LEAD, mood="тихо")), "stub")

    model = AsyncMock(side_effect=reply)
    monkeypatch.setattr(llm, "_completion", model)
    await private(rig, "/news")
    await click(rig, "Другой повод")
    menu = await click(rig, "Выбрать новость")
    first = await click(rig, "1 ·", menu)
    linked = await click(rig, "Со ссылкой", first)
    await click(rig, "Ещё вариант", linked)
    await click(rig, "2 ·", menu)
    mount(rig)
    third = await click(rig, "Ещё вариант", linked)
    assert third.text.endswith("Третья.") and "Только Лиза" in buttons(third)
    await private(rig, "/news")
    await click(rig, "Другой повод")
    menu = await click(rig, "Выбрать новость")
    await click(rig, "1 ·", menu)
    entries = [{"heading": HEADING, "text": s} for s in ("Первая.", "Вторая.", "Третья.")]
    assert [p.get("previous_entries") for p in requests(model)] == [
        None, entries[:1], None, entries[:2], entries]
    assert model.await_count == 8


async def test_send_uses_only_saved_draft_versions_and_allows_edits(rig, model):
    await rig.active()
    await private(rig, "/news " + TEXT)
    await private(rig, "/send")
    await click(rig, "Группа")
    await click(rig, "Новости")
    await click(rig, "Прислать свою")
    await private(rig, TEXT)
    await click(rig, "Продолжить")
    await click(rig, "Без адресата")
    await click(rig, "Ещё вариант")
    await click(rig, "Трепет")
    prompt = await click(rig, "Сказать, что изменить")
    await private(rig, "Короче", prompt)
    prompt = await click(rig, "Править текст")
    await private(rig, "Моя правка.", prompt)
    mount(rig)
    await private(rig, "/admin")
    await click(rig, "Требуют решения")
    await click(rig, "Вернуться к черновику")
    await click(rig, "Ещё вариант")
    await click(rig, "Трепет")
    first = {"heading": HEADING, "text": LINE}
    edited = {"heading": "", "text": "Моя правка."}
    assert [p.get("previous_entries") for p in requests(model)] == [None, None, [first], None, [first, edited]]
    assert all("previous_entries" not in p for p in requests(model, "lisa_choose"))
    assert requests(model)[3]["draft"] == LINE


async def test_manual_news_keeps_issue_of_first_request_on_repeat(rig, model, monkeypatch):
    today = news_day.issue_date()
    await private(rig, "/news " + TEXT)
    monkeypatch.setattr(news_day, "issue_date", lambda: today + timedelta(days=1))
    await click(rig, "Ещё вариант")
    await private(rig, "/news " + TEXT)
    assert [p.get("previous_entries") for p in requests(model)] == [
        None, [{"heading": HEADING, "text": LINE}], None]


async def test_entries_scope_and_context_budget(monkeypatch):
    row = article()
    war = dict(material=row, variant_issue=row["issue"], wartime=False)
    with userctx.user_scope(OWNER):
        for mid, changes in [(1, {}), (2, {"wartime": True}), (3, {"variant_issue": "2020-01-01"}), (None, {})]:
            session_log.append_required(session_id="war-1-test", role="assistant", kind="war", text=ANSWER,
                                        message_id=mid, metadata={"war": dict(war, heading=HEADING, line=LINE, **changes)})
        assert war_voice.delivered_entries(war) == [{"heading": HEADING, "text": LINE}] * 2
    with userctx.user_scope(OWNER + 1):
        assert not war_voice.delivered_entries(war)

    entries = [{"heading": HEADING, "text": "я" * 200}, {"heading": HEADING, "text": "Последняя."}]
    data = war_voice.context(war)
    limit = len(("Тест\n\n" + war_voice.variant_rules()).encode()) + len(
        json.dumps(dict(data, previous_entries=entries[-1:]), ensure_ascii=False).encode())
    monkeypatch.setattr(config, "GROUP_CONTEXT_BYTES", limit)
    assert "previous_entries" in war_voice.with_previous("Тест", data, entries)
    assert data["previous_entries"] == entries[-1:]
    monkeypatch.setattr(config, "GROUP_CONTEXT_BYTES", limit - 1)
    data = war_voice.context(war)
    assert war_voice.with_previous("Тест", data, entries) == "Тест"
    assert data == {"news": war_voice.facts(row)}


@pytest.mark.parametrize("title, report", [
    ("Перемирие", "По заявлению делегации, перемирие начнётся в полночь первого января."),
    ("Спасение кошек", "После обстрела хозяйка обошла все подвалы в поисках своих кошек."),
    ("Поиски собаки", "Житель после эвакуации каждый вечер возвращался к воротам и звал собаку."),
    ("Исполнили мечту сына погибшего", "Мальчику устроили встречу с любимым актёром. Он расспрашивал его о съёмках."),
])
async def test_diary_selection_rules_apply_only_to_automatic_choice(rig, monkeypatch, title, report):
    row = article(title=title, text=report)
    call = AsyncMock(side_effect=[Completion('{"choices":[]}', "stub"), Completion('{"choice":1}', "stub")])
    monkeypatch.setattr(llm, "_completion", call)
    doc = news_day.load(rig.bot.id, news_day.issue_date())
    doc.update(names=["АиФ"], articles={row["id"]: row}, ready=False, selected=[], cursor=0)
    await news_day.prepare(doc)
    refusal = await private(rig, "/news")
    assert "не нашла среди прочитанных новостей повода для дневника" in refusal.text
    assert "Другой повод" in buttons(refusal)
    call.assert_awaited_once()
    assert await war_voice.choose([row]) == row
    auto, manual = [c.args[1][0]["content"] for c in call.await_args_list]
    assert "обязательна живая человеческая подробность" in auto
    assert "благодетели, подарки или исполненные мечты" in auto and "благодетели" not in manual
    assert "истории о возвращении обычной жизни" in auto
    assert "Пропускай новости о кошках, собаках и других животных" in auto
    assert "без питомцев осталась одна сводка" in auto
    assert "Владелец уже выбрал" in manual and "обязательна" not in manual


async def test_return_to_daily_life_reaches_selector_even_when_helpers_are_mentioned(monkeypatch):
    gift = article(title="Исполнили мечту", text="Фонд подарил мальчику встречу с любимым актёром.")
    lift = article(title="Лифт снова работает", text=(
        "После обстрела волонтёры помогли запустить лифт. Жительница девятого этажа "
        "впервые за неделю вышла из квартиры за хлебом. На лестнице её встретила соседская собака."
    ))
    call = AsyncMock(return_value=Completion('{"choices":[2]}', "stub"))
    monkeypatch.setattr(llm, "_completion", call)
    assert await war_voice.morning([gift, lift], []) == [lift]
    _, data = call.await_args.args[1]
    assert [item["text"] for item in json.loads(data["content"])["items"]] == [gift["text"], lift["text"]]


async def test_same_article_in_three_views_and_transfer_after_restart(rig, model, monkeypatch):
    await rig.active()
    collect = AsyncMock(return_value=(["АиФ"], [article()]))
    monkeypatch.setattr(news_day, "edition", collect)
    await other_news(rig)
    await click(rig, "Выбрать новость")
    plain = await click(rig, "1 ·")
    count = len(rig.sent)
    quote = await click(rig, "С цитатой", plain)
    assert quote.message_id == plain.message_id and quote.text == LEAD + "\n" + LINE
    mark, = rig.sent[-1][1]["entities"]
    assert mark.type == "blockquote" and mark.extract_from(quote.text) == LEAD
    await click(rig, "Со ссылкой", plain)
    assert rig.sent[-1][0].text == quote.text
    mount(rig)
    clean = await click(rig, "Только Лиза", quote)
    assert clean.text == ANSWER
    heading, = rig.sent[-1][1]["entities"]
    assert heading.type == "italic" and heading.extract_from(clean.text) == HEADING
    linked = await click(rig, "Со ссылкой", clean)
    assert linked.message_id == plain.message_id and len(rig.sent) == count
    assert linked.text == ANSWER and URL not in linked.text
    assert rig.sent[-1][1]["link_preview_options"].is_disabled
    place, link = rig.sent[-1][1]["entities"]
    assert place.type == "italic" and place.extract_from(linked.text) == HEADING
    assert link.type == "text_link" and link.url == URL and link.extract_from(linked.text) == "ненавижу войну"
    mount(rig)
    await private(rig, "/send", linked)
    preview = await click(rig, "Группа")
    assert preview.text == linked.text and rig.sent[-1][1]["entities"] == [place, link]
    await click(rig, "Отправить")
    row = rig.rows()[-1]
    assert row["text"] == linked.text and row["entities"] == [e.model_dump(exclude_none=True) for e in (place, link)]
    sent = next(opt for msg, opt in rig.sent if msg.chat.id < 0 and msg.text == linked.text)
    assert sent["link_preview_options"].is_disabled
    collect.assert_awaited_once()
    assert model.await_count == 2


@pytest.mark.parametrize("episode", ["В Карачеве в 09:00", "В одном из домов"])
async def test_link_keeps_heading_with_or_without_event_time(rig, monkeypatch, episode):
    report = episode + " после обстрела отключили свет."
    material = article(text=report, date="2026-12-28T15:30:00+03:00")
    monkeypatch.setattr(war_news, "manual", AsyncMock(return_value=material))
    line = "🍎 Хожу по комнатам и трогаю стены ладонями."
    data = dict(heading="Опять без света.", text=line,
                anchor="трогаю стены ладонями", lead=report, mood="тихо")
    model = AsyncMock(side_effect=[Completion('{"choice":1}', "stub"), Completion(json.dumps(data), "stub")])
    monkeypatch.setattr(llm, "_completion", model)
    plain = await private(rig, "/news " + URL)
    assert "15:30" in rig.sent[-2][0].text
    linked = await click(rig, "Со ссылкой", plain)
    assert linked.text == plain.text == data["heading"] + "\n" + line
    *prefix, link = rig.sent[-1][1]["entities"]
    assert [(e.type, e.extract_from(linked.text)) for e in prefix] == [("italic", data["heading"])]
    assert link.type == "text_link" and link.url == URL and link.extract_from(linked.text) == data["anchor"]
    assert (await click(rig, "Только Лиза", linked)).text == plain.text
    assert model.await_count == 2
    assert "news.date относится к публикации" in model.await_args.args[1][0]["content"]
    assert requests(model)[0]["news"]["text"] == report


async def test_quiet_aside_keeps_its_line_in_all_views_and_send(rig, monkeypatch):
    await rig.active()
    heading = "Киев. Опять без света."
    lead = "В Киеве снова отключили электричество."
    line = "При свечах я необыкновенно хороша!\n(сколько можно.)"
    answer = dict(heading=heading, text=line, mood="досада", lead=lead, anchor="сколько можно")
    model = AsyncMock(side_effect=[Completion('{"choice":1}', "stub"), Completion(json.dumps(answer), "stub")])
    monkeypatch.setattr(llm, "_completion", model)
    monkeypatch.setattr(war_news, "manual", AsyncMock(return_value=article(title=heading, text=lead)))

    plain = await private(rig, "/news " + URL)
    assert plain.text == heading + "\n" + line
    assert line in model.await_args.args[1][0]["content"]
    quoted = await click(rig, "С цитатой", plain)
    assert quoted.text == lead + "\n" + line
    linked = await click(rig, "Со ссылкой", quoted)
    assert linked.text == plain.text
    place, link = rig.sent[-1][1]["entities"]
    assert place.type == "italic" and place.extract_from(linked.text) == heading
    assert link.extract_from(linked.text) == answer["anchor"] and link.url == URL

    mount(rig)
    await private(rig, "/send", linked)
    preview = await click(rig, "Группа")
    assert preview.text == linked.text and rig.sent[-1][1]["entities"] == [place, link]
    assert model.await_count == 2


async def test_own_without_url_and_manual_replacement_of_whole_quote(rig, model):
    await rig.active()
    first = await private(rig, "/news " + TEXT)
    assert "Со ссылкой" not in buttons(first)
    quoted = await click(rig, "С цитатой")
    assert quoted.message_id == first.message_id and quoted.text == LEAD + "\n" + LINE
    variant = await click(rig, "Ещё вариант")
    assert variant.text == quoted.text and variant.message_id != quoted.message_id
    await private(rig, "/send", variant)
    preview = await click(rig, "Группа")
    assert preview.text == quoted.text and "Со ссылкой" not in buttons(preview)
    ask = await click(rig, "Сказать, что изменить")
    assert (await private(rig, "Чуть короче", ask)).text == quoted.text
    assert json.loads(model.await_args.args[1][1]["content"])["draft"] == LINE
    prompt = await click(rig, "Править текст")
    changed = await private(rig, "У самого плинтуса.", prompt)
    assert changed.text == "У самого плинтуса."
    assert not set(news_format.LABELS.values()).intersection(buttons(changed))
    await click(rig, "Отправить")
    row = rig.rows()[-1]
    assert row["text"] == changed.text and not row.get("entities")
    assert model.await_count == 5


async def test_send_views_and_manual_text_without_source_link(rig, model, monkeypatch):
    await rig.active()
    monkeypatch.setattr(war_news, "manual", AsyncMock(return_value=article()))
    await private(rig, "/send")
    await click(rig, "Группа")
    await click(rig, "Новости")
    await click(rig, "Прислать свою")
    await private(rig, URL)
    await click(rig, "Продолжить")
    plain = await click(rig, "Без адресата")
    linked = await click(rig, "Со ссылкой")
    heading, link = rig.sent[-1][1]["entities"]
    assert linked.text == plain.text == ANSWER
    assert heading.type == "italic" and heading.extract_from(linked.text) == HEADING
    assert link.extract_from(linked.text) == "ненавижу войну" and link.url == URL
    assert (await click(rig, "Только Лиза")).text == plain.text
    assert rig.sent[-1][1]["entities"] == [heading]
    linked = await click(rig, "Со ссылкой")
    prompt = await click(rig, "Править текст")
    text = "О возвращении домой.\n\n🍎 Хочу вернуться домой."
    manual = await private(rig, text, prompt)
    assert manual.text == text and not rig.sent[-1][1]["entities"]
    assert not set(news_format.LABELS.values()).intersection(buttons(manual))
    await click(rig, "Только Лиза", linked)
    await click(rig, "Отправить", manual)
    assert rig.rows()[-1]["text"] == text and not rig.rows()[-1].get("entities")
    assert model.await_count == 3


async def test_inline_views_for_legacy_line_and_utf16_link():
    lead = "🍎 В городе нет света."
    war = dict(material=article(), lead=lead, anchor="нет света", line="Опять нет света.\n\nПишу на ощупь.")
    line = "Опять нет света. Пишу на ощупь."
    assert news_format.render(dict(war, view="plain")) == (line, [])
    assert news_format.render(dict(war, view="quote"))[0] == lead + "\n" + line
    text, marks = news_format.render(dict(war, view="link"))
    assert text == lead + " " + line
    link, = formatting.telegram(marks)
    assert link.offset == formatting.units("🍎 В городе ") and link.extract_from(text) == "нет света"


async def test_telegram_link_keeps_exact_occurrence_and_source(rig, model, monkeypatch):
    await rig.active()
    monkeypatch.setattr(war_news, "manual", AsyncMock(return_value=article()))
    await private(rig, "/news " + URL)
    linked = await click(rig, "Со ссылкой")
    await private(rig, "/send", linked)
    await click(rig, "Группа")
    line = "  🍎 Домой.  Домой.\n\nЕщё одна ссылка.  "
    offset = formatting.units("  🍎 Домой.  ")
    marks = [
        dict(type="italic", offset=2, length=offset + 3),
        dict(type="text_link", url="https://example.org/other#news", offset=offset, length=5),
        dict(type="text_link", url="https://example.com/", offset=formatting.units(line.split("ссылка")[0]), length=6),
    ]
    prompt = await click(rig, "Править текст")
    await rig.text(line, uid=OWNER, chat=OWNER, parent=prompt, entities=marks)
    message, kwargs = rig.sent[-1]
    assert message.text == line and kwargs["entities"] == formatting.telegram(marks)
    assert kwargs["entities"][1].extract_from(line) == "Домой"
    assert kwargs["entities"][2].extract_from(line) == "ссылка"
    assert URL in rig.sent[-2][0].text
    await click(rig, "Отправить")
    assert rig.rows()[-1]["entities"] == marks
    assert model.await_count == 2


async def test_explicit_model_edit_receives_whole_manual_publication(rig, model, monkeypatch):
    await rig.active()
    monkeypatch.setattr(war_news, "manual", AsyncMock(return_value=article()))
    plain = await private(rig, "/news " + URL)
    await private(rig, "/send", plain)
    await click(rig, "Группа")
    prompt = await click(rig, "Править текст")
    line = "🍎 Вечер.\n\nКак я хочу  вернуться домой."
    assert (await private(rig, line, prompt)).text == line
    assert model.await_count == 2
    ask = await click(rig, "Сказать, что изменить")
    result = await private(rig, "Чуть короче", ask)
    assert requests(model)[-1]["draft"] == line
    assert result.text == ANSWER and "Со ссылкой" in buttons(result)
    assert len(rig.rows()) == 1


@pytest.mark.parametrize("with_line", [True, False])
async def test_import_old_entry_once_without_reopening_source(rig, model, monkeypatch, with_line):
    await rig.active()
    monkeypatch.setattr(war_news, "manual", AsyncMock(return_value=article()))
    original = await private(rig, "/news " + URL)
    old = "Уж я бы собралась."
    war = dict(material=article(), wartime=False)
    if with_line:
        war.update(line="Опять дорога. " + old, lead=LEAD, view="link", anchor="вернуться домой")
    text = LEAD + " " + war["line"] if with_line else old
    with userctx.user_scope(OWNER):
        sid = session_log.iter_events()[-1]["session_id"]
        session_log.append_required(session_id=sid, role="assistant", kind="war", text=text,
                                    message_id=original.message_id, metadata={"mode": "war", "war": war})
    await private(rig, "/send", original)
    card = await click(rig, "Группа")
    assert card.text == ANSWER
    assert len(rig.sent[-1][1]["entities"]) == (2 if with_line else 1)
    assert json.loads(model.await_args.args[1][1]["content"])["previous"] == war.get("line", old)
    assert model.await_count == 3
    if with_line:
        await click(rig, "Только Лиза")
    prompt = await click(rig, "Править текст")
    exact = "Сама  соберусь."
    await private(rig, exact, prompt)
    mount(rig)
    draft, = Publications(rig.store).items.values()
    assert draft.manual_text and draft.text == exact
    await private(rig, "/admin")
    await click(rig, "Требуют решения")
    assert (await click(rig, "Вернуться к черновику")).text == draft.text
    with userctx.user_scope(OWNER):
        assert session_log.iter_events()[-1]["text"] == text
    assert model.await_count == 3


async def test_owner_two_lines_and_nine_character_link_after_restart(rig, model, monkeypatch):
    await rig.active()
    monkeypatch.setattr(war_news, "manual", AsyncMock(return_value=article()))
    heading = "Утром на пустом вокзале"
    line = "Мне надоело ждать. От окна до двери ровно девять шагов. Я считала"
    text = heading + "\n" + line
    assert len(text) == 89 and len(heading) == 23 and len(line) == 65
    marks = [dict(type="italic", offset=0, length=23), dict(type="text_link", offset=80, length=9, url=URL)]
    data = dict(heading=heading, text=line, anchor="Я считала", lead=LEAD, mood="тихо")
    model.side_effect = [Completion('{"choice":1}', "stub"), Completion(json.dumps(data), "stub")]
    plain = await private(rig, "/news " + URL)
    linked = await click(rig, "Со ссылкой")
    assert plain.text == linked.text == text and rig.sent[-1][1]["entities"] == formatting.telegram(marks)
    await private(rig, "/send", linked)
    await click(rig, "Группа")
    for _ in range(3):
        prompt = await click(rig, "Править текст")
        await rig.text(text, uid=OWNER, chat=OWNER, parent=prompt, entities=marks)
        preview, options = rig.sent[-1]
        assert preview.text == text and options["entities"] == formatting.telegram(marks)
        assert options["entities"][1].extract_from(preview.text) == "Я считала"
    mount(rig)
    await private(rig, "/admin")
    await click(rig, "Требуют решения")
    restored = await click(rig, "Вернуться к черновику")
    assert restored.text == text and rig.sent[-1][1]["entities"] == formatting.telegram(marks)
    assert not set(news_format.LABELS.values()).intersection(buttons(restored))
    await click(rig, "Отправить")
    sent, = [opts for m, opts in rig.sent if m.chat.id < 0 and m.text == text]
    assert sent["entities"] == formatting.telegram(marks)
    assert rig.rows()[-1]["entities"] == marks and model.await_count == 2


@pytest.mark.parametrize("failure", ["telegram", "offset", "model", "edited_preview"])
async def test_failed_replacement_preserves_manual_version(rig, model, failure):
    await rig.active()
    plain = await private(rig, "/news " + TEXT)
    await private(rig, "/send", plain)
    await click(rig, "Группа")
    prompt = await click(rig, "Править текст")
    exact = "  Мой  текст.\n\nЕщё строка."
    marks = [dict(type="italic", offset=2, length=3)]
    await rig.text(exact, uid=OWNER, chat=OWNER, parent=prompt, entities=marks)
    edit = failure in {"model", "edited_preview"}
    prompt = await click(rig, "Сказать, что изменить" if edit else "Править текст")
    new = "🍎 Другой вариант."

    def reject(chat, text, **values):
        if text in {new, ANSWER}:
            raise TelegramBadRequest(method=SendMessage(chat_id=chat, text=text), message="can't parse entities")
        return rig.send(chat, text, **values)

    if failure == "model":
        model.side_effect = LLMFormatError("lisa_war")
    if failure in {"telegram", "edited_preview"}:
        rig.bot.send_message.side_effect = reject
    await rig.text(new, uid=OWNER, chat=OWNER, parent=prompt,
                   entities=[dict(type="bold", offset=int(failure == "offset"), length=2)])
    draft, = Publications(rig.store).items.values()
    assert draft.manual_text and draft.text == exact and draft.entities == marks
    assert not any(m.text == new for m, _ in rig.sent)
    if failure != "model":
        assert "исправленный текст" in rig.sent[-1][0].text
        retry = await click(rig, "Править текст")
        assert (await private(rig, "Исправлено", retry)).text == "Исправлено"
        assert not rig.sent[-1][1]["entities"]


async def test_manual_limit_counts_whole_publication_without_losing_previous_draft(rig, model):
    await rig.active()
    plain = await private(rig, "/news " + TEXT)
    await private(rig, "/send", plain)
    await click(rig, "Группа")
    line = "я" * 300
    prompt = await click(rig, "Править текст")
    too_long = await private(rig, line + "я", prompt)
    assert "301" in too_long.text and "Отправить" not in buttons(too_long)
    assert (await click(rig, "Вернуться к предпросмотру")).text == ANSWER
    prompt = await click(rig, "Править текст")
    changed = await private(rig, line, prompt)
    assert changed.text == line
    assert "С цитатой" not in buttons(changed)
    await click(rig, "Отправить")
    assert rig.rows()[-1]["text"] == changed.text
    assert model.await_count == 2


@pytest.mark.parametrize("pending", [True, False])
async def test_old_manual_attempt_and_saved_preview_survive_restart(rig, model, monkeypatch, pending):
    await rig.active()
    monkeypatch.setattr(war_news, "manual", AsyncMock(return_value=article()))
    await private(rig, "/news " + URL)
    await private(rig, "/send", await click(rig, "Со ссылкой"))
    await click(rig, "Группа")
    book = Publications(rig.store)
    draft, = book.items.values()
    line = "я" * 295
    draft.war.update(view="link", line=line, anchor="" if pending else "я", dateline="Там.")
    draft.text = "" if pending else "Там.\n" + line
    draft.entities = [] if pending else [dict(type="bold", offset=0, length=4),
                                         dict(type="text_link", offset=5, length=1, url=URL)]
    book.save(draft)
    mount(rig)
    await private(rig, "/admin")
    await click(rig, "Требуют решения")
    preview = await click(rig, "Вернуться к черновику")
    assert preview.text == (line if pending else draft.text)
    assert rig.sent[-1][1]["entities"] == formatting.telegram(draft.entities)
    await click(rig, "Отправить")
    assert rig.rows()[-1]["text"] == preview.text and model.await_count == 2


async def test_link_limit_counts_same_heading_as_plain():
    war = dict(material=article(), heading="Темно.", line="я" * 300, lead=LEAD, view="link", anchor="я")
    assert not news_format.available(war)
    war.update(line="я" * (299 - len(war["heading"])), dateline="Брянская область. Утро.")
    assert list(news_format.available(war)) == ["link", "plain"]
    linked, marks = news_format.render(war)
    plain, heading = news_format.render(dict(war, view="plain"))
    assert len(linked) == 300 and linked == plain
    assert marks == heading + [dict(type="text_link", offset=7, length=1, url=URL)]


async def test_bad_url_absent_anchor_and_long_manual_text():
    war = {"material": article(url="tg://user?id=1")}
    news_format.prepare(war, dict(heading="Темно.", text="Хочу погасить свет. Сама.", lead="В городе нет света.",
                                  anchor="погасить свет"))
    assert "link" not in news_format.available(war)
    war["material"]["url"] = URL
    war["view"] = "link"
    war["anchor"] = "нет света"
    assert "link" not in news_format.available(war)
    assert news_format.render(war)[0] == "Темно.\nХочу погасить свет. Сама."
    war["line"] = "я" * (299 - len(war["heading"]))
    assert list(news_format.available(war)) == ["plain"]
    assert len(news_format.render(war)[0]) == 300
    war["line"] += "я"
    assert not news_format.available(war)
    with pytest.raises(ValueError):
        news_format.render(war)
