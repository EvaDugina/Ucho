"""Срок жизни кнопок в Telegram. Сохранённое сообщение имитирует запоздалый callback."""
import asyncio
import json
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest
from test_admin_expansion import rig as admin_rig
from test_apples import CHOSEN, POEM, REACTION
from test_apples import tg as telegram
from test_delegates import EDITOR, grant
from test_groups import OWNER, user
from test_owner import click, mount, private
from test_war import ANSWER, TEXT, article, other_news
from test_war import model as news_model

from bot import request_runtime, session_log, userctx
from bot.owner.access import Grant
from bot.owner.ledger import office
from bot.owner.router import make_router
from bot.owner.ui import cleanup_panels
from bot.services import news_day, war_voice
from bot.services import war_news as news

pytestmark = pytest.mark.asyncio
rig = admin_rig
tg = telegram
model = news_model


@pytest.fixture
def edits(rig):
    rig.bot.edit_message_reply_markup = AsyncMock(return_value=True)
    return rig.bot.edit_message_reply_markup


def removed(edits):
    return {c.kwargs["message_id"] for c in edits.await_args_list if c.kwargs["reply_markup"] is None}


@pytest.fixture
def feeds(monkeypatch, rig):
    rows = [article(title=f"Событие №{i}", url=f"https://example.org/news/{i}") for i in range(1, 8)]
    doc = news_day.load(rig.bot.id, news_day.issue_date())
    doc.update(articles={r["id"]: r for r in rows}, selected=[], used=[], sending={})
    news_day.save(doc)
    collect = AsyncMock(return_value=(["АиФ"], rows))
    monkeypatch.setattr(news_day, "edition", collect)
    return collect


async def select(rig):
    await other_news(rig)
    return await click(rig, "Выбрать новость")


@pytest.mark.parametrize("failure", [None, "feed", "article"])
async def test_waiting_covers_fetch_and_ends_before_result(rig, feeds, model, monkeypatch, failure):
    entering, release = asyncio.Event(), asyncio.Event()
    rig.bot.send_chat_action = AsyncMock()
    rig.bot.delete_message = AsyncMock()
    deleted_at_send = []

    def send(chat_id, text, **kwargs):
        if not kwargs.get("disable_notification"):
            deleted_at_send.append(rig.bot.delete_message.await_count)
        return rig.send(chat_id, text, **kwargs)

    rig.bot.send_message.side_effect = send

    async def fetch(arg, **kwargs):
        entering.set()
        await release.wait()
        if failure == ("article" if isinstance(arg, dict) else "feed"):
            raise news.Unreadable
        return arg if isinstance(arg, dict) else feeds.return_value

    feeds.side_effect = fetch
    monkeypatch.setattr(news, "read", fetch)
    await other_news(rig)
    for count, label in enumerate(("Выбрать новость", "1 ·"), 1):
        entering.clear()
        release.clear()
        pending = asyncio.create_task(click(rig, label))
        try:
            await asyncio.wait_for(entering.wait(), 5)
            assert len(rig.findings) == count
            block, options = rig.findings[-1]
            assert [e.type for e in options["entities"]] == ["pre"]
            assert rig.bot.send_chat_action.await_count >= count
            rig.bot.send_chat_action.assert_awaited_with(chat_id=OWNER, action="typing")
            assert rig.bot.delete_message.await_count == count - 1
        finally:
            release.set()
            result = await pending
        rig.bot.delete_message.assert_awaited_with(chat_id=OWNER, message_id=block.message_id)
        assert deleted_at_send[-1] == count
        if failure == "feed":
            break
    if failure:
        model.assert_not_awaited()
    else:
        assert result.text == ANSWER and deleted_at_send[-2:] == [2, 2]
        await click(rig, "С цитатой")
        assert len(rig.findings) == 2
        await click(rig, "Ещё вариант")
        assert len(rig.findings) == 3 and deleted_at_send[-1] == 3


async def test_all_open_pages_and_variants_survive_until_next_command(rig, edits, feeds, model):
    first = await select(rig)
    second = await click(rig, "Ещё →", first)
    assert len(rig.findings) == 1
    assert "№1" in first.text and "№6" not in first.text and "№6" in second.text
    reply = await click(rig, "1 ·", first)
    another = await click(rig, "7 ·", second)
    await private(rig, "/admin")
    mount(rig)
    back = await click(rig, "← Назад", second)
    repeated = await click(rig, "1 ·", first)
    variant = await click(rig, "Ещё вариант", another)
    messages = [first, second, reply, another, back, repeated, variant]
    assert not removed(edits).intersection(m.message_id for m in messages)
    assert [json.loads(c.args[1][1]["content"])["news"]["title"]
            for c in model.await_args_list if c.args[0] == "lisa_war"] == [
                "Событие №1", "Событие №7", "Событие №1", "Событие №7"]
    feeds.assert_awaited_once()
    new = await private(rig, "/news")
    assert feeds.await_count == 2
    feeds.assert_awaited_with(rig.bot.id, automatic=True)
    assert all(m.message_id in removed(edits) for m in messages)
    await click(rig, "2 ·", first)
    await click(rig, "Ещё вариант", another)
    await click(rig, "Прислать свою", another)
    await click(rig, "← Назад", second)
    assert rig.sent[-1][0] == new and new.message_id not in removed(edits)
    assert new.text == ANSWER
    await click(rig, "Другой повод", new)
    await click(rig, "Выбрать новость")
    assert (await click(rig, "3 ·")).text == ANSWER


async def test_submit_own_from_saved_selection_after_restart(rig, feeds, model):
    first = await select(rig)
    reply = await click(rig, "1 ·", first)
    mount(rig)
    prompt = await click(rig, "Прислать свою", reply)
    assert "следующим сообщением" in prompt.text
    assert (await private(rig, TEXT)).text == ANSWER
    data = json.loads(model.await_args.args[1][1]["content"])
    assert data["news"]["text"] == TEXT and "url" not in data["news"]
    assert rig.sent[-1][1]["reply_parameters"] is None
    assert (await click(rig, "2 ·", first)).text == ANSWER


async def test_selection_is_bound_to_message_owner_and_callback(rig, edits, feeds, model):
    grant(rig)
    first = await select(rig)
    other = await click(rig, "Ещё", first)
    data = first.reply_markup.inline_keyboard[0][0].callback_data
    event = {"callback_query": {"id": "one", "from": user(OWNER), "chat_instance": "x",
                                "message": other, "data": data}}
    await rig.feed(event)
    await click(rig, "1 ·", first, EDITOR)
    model.assert_not_awaited()
    event["callback_query"]["message"] = first
    await rig.feed(event)
    await rig.feed(event)
    assert model.await_count == 2
    assert first.message_id not in removed(edits) and other.message_id not in removed(edits)


async def test_failure_then_retry_does_not_age_or_replace_the_choice(rig, edits, feeds, model, monkeypatch):
    row = feeds.return_value[1][0]
    row["date"] = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat()
    read = AsyncMock(side_effect=[news.Unreadable, row])
    monkeypatch.setattr(news, "read", read)
    first = await select(rig)
    assert "не создана" in (await click(rig, "1 ·", first)).text
    assert (await click(rig, "1 ·", first)).text == ANSWER
    assert first.message_id not in removed(edits)
    assert [c.args[0] for c in read.await_args_list] == [row, row]
    await click(rig, "Другой повод", first)
    await click(rig, "Выбрать новость")
    await click(rig, "Отмена", first)
    assert "№6" in (await click(rig, "Ещё →", first)).text
    feeds.assert_awaited_once()


@pytest.mark.parametrize("replace", ["/news", "Отмена", None])
async def test_clicks_during_writing(rig, edits, feeds, model, monkeypatch, replace):
    entered, release = asyncio.Event(), asyncio.Event()
    answers = []
    queued = asyncio.Event()
    rig.bot.delete_message = AsyncMock()

    async def typing(*, chat_id, action):
        if len(rig.findings) == 3 and chat_id == OWNER and action == "typing":
            queued.set()

    rig.bot.send_chat_action = AsyncMock(side_effect=typing)

    async def write(war):
        entered.set()
        await release.wait()
        answers.append(war["material"]["title"])
        return {"heading": "Здесь.", "dateline": "", "text": answers[-1], "anchor": "Событие",
                "lead": "Повод.", "mood": "тихо"}

    monkeypatch.setattr(war_voice, "personal", write)
    first = await select(rig)
    with request_runtime.defer():
        await click(rig, "1 ·", first)
    try:
        await asyncio.wait_for(entered.wait(), 5)
        with request_runtime.defer():
            await click(rig, "2 ·", first)
        await asyncio.wait_for(queued.wait(), 5)
        assert len(rig.findings) == 3 and rig.bot.delete_message.await_count == 1
        assert first.message_id not in removed(edits)
        if replace == "/news":
            feeds.side_effect = news_day.Notice("Новостей пока нет.")
            await private(rig, "/news")
        elif replace:
            await click(rig, replace, first)
        if replace:
            await asyncio.wait_for(asyncio.gather(*list(request_runtime._background)), 5)
            assert not answers
    finally:
        release.set()
        await asyncio.gather(*list(request_runtime._background))
    assert {c.kwargs["message_id"] for c in rig.bot.delete_message.await_args_list} == {
        m.message_id for m, _ in rig.findings
    }
    with userctx.user_scope(OWNER):
        events = session_log.iter_events()
    replies = [e for e in events if e["role"] == "assistant"]
    if replace:
        assert not replies
        assert (first.message_id in removed(edits)) == (replace == "/news")
    else:
        assert answers == ["Событие №1", "Событие №2"]
        assert len(replies) == 2 and len({e["session_id"] for e in replies}) == 2
        for reply in replies:
            assert any(e["role"] == "user" and e["session_id"] == reply["session_id"] for e in events)


async def test_personal_choice_does_not_bind_to_send_draft(rig, edits, feeds, model):
    await rig.active()
    first = await select(rig)
    await private(rig, "/send")
    await click(rig, "Группа")
    await click(rig, "Новости")
    draft = await click(rig, "Выбрать новость")
    assert (await click(rig, "1 ·", first)).text == ANSWER
    await click(rig, "2 ·", draft)
    assert draft.message_id in removed(edits) and first.message_id not in removed(edits)
    assert (await click(rig, "3 ·", first)).text == ANSWER
    assert len(rig.rows()) == 1


async def test_replace_and_failed_removal_do_not_open_stale_actions(rig, edits, feeds, model):
    old = await other_news(rig)
    first = await other_news(rig)
    assert old.message_id in removed(edits)
    edits.side_effect = TimeoutError
    await click(rig, "Выбрать новость", first)
    await click(rig, "Прислать свою", first)
    assert feeds.await_count == 1 and first.message_id in removed(edits)
    await click(rig, "1 ·")
    assert rig.sent[-1][0].text == ANSWER
    await private(rig, "/news " + TEXT)
    assert model.await_count == 4


async def test_regular_menus_and_group_decisions_are_single_use(rig, edits):
    await rig.join()
    initial = rig.sent[-1][0]
    home = await private(rig, "/admin")
    await click(rig, "Требуют решения")
    panel = await click(rig, "Приглашение")
    assert {initial.message_id, home.message_id} <= removed(edits)
    await rig.press(panel)
    assert panel.message_id in removed(edits)
    agreed = await rig.agree()
    await rig.text("/start g_mine", uid=2, chat=2)
    assert agreed.message_id in removed(edits)
    current = rig.sent[-1][0]
    await rig.press(agreed, uid=2)
    assert current.message_id not in removed(edits) and "2" in rig.room.grants
    await rig.press(current, uid=2)
    assert current.message_id in removed(edits) and "2" not in rig.room.grants


async def test_menu_limit_and_restart_do_not_retire_news(rig, edits, feeds, model):
    first = await select(rig)
    ui = rig.service.ui
    old = await ui.post("Меню", ("Назад", ui.post, "Назад"))
    for _ in range(96):
        await ui.post("Меню", ("Назад", ui.post, "Назад"))
    assert old in removed(edits)
    await cleanup_panels(rig.bot)
    assert set(ui.screens) <= removed(edits)
    assert first.message_id not in removed(edits)
    mount(rig)
    assert (await click(rig, "1 ·", first)).text == ANSWER


async def test_late_click_does_not_clear_new_keyboard_on_same_message(rig, edits):
    ui = rig.service.ui
    mid = await ui.post("Меню", ("Шаг", ui.post, "Первый"))
    old = rig.sent[-1][0]
    await ui.post("Меню", ("Шаг", ui.post, "Второй"), replace=mid)
    await click(rig, "Шаг", old)
    assert mid not in removed(edits)
    assert (await click(rig, "Шаг")).text == "Второй"
    assert mid in removed(edits)


async def test_decision_on_saved_material_retires_all_reminders(rig, edits, model, monkeypatch):
    from bot.services import dialogue_memory

    monkeypatch.setattr(dialogue_memory, "question_for", lambda bot_id: True)
    await private(rig, "/news")
    prompt = await click(rig, "Прислать свою")
    original = await private(rig, TEXT)
    reminder = await private(rig, "/news")
    assert original.message_id != reminder.message_id
    assert prompt.message_id in removed(edits) and original.message_id not in removed(edits)
    await click(rig, "Для записи", original)
    assert {original.message_id, reminder.message_id} <= removed(edits)
    await click(rig, "Для записи", reminder)
    assert model.await_count == 2


async def test_delegate_new_dialogue_retires_old_personal_buttons(tg, stub_completion, monkeypatch, tmp_path):
    monkeypatch.setattr(userctx, "VAULT_PATH", tmp_path / "vault")
    make_router(tg.bot, None)
    assert office(tg.bot).directory.change(Grant(EDITOR, "Коллега"))
    stub_completion(AsyncMock(side_effect=[CHOSEN, POEM, CHOSEN, REACTION]))
    tg.bot.edit_message_reply_markup = AsyncMock()
    await tg.feed("/poem", uid=EDITOR)
    await tg.feed(tg.button("write"), tap=1000 + len(tg.calls), uid=EDITOR)
    assert tg.calls[-1].reply_markup
    answer = 1000 + len(tg.calls)
    await tg.feed("Здравствуй", uid=EDITOR)
    assert answer in removed(tg.bot.edit_message_reply_markup)
