"""Два независимых личных чата, общий бот и настоящий диспетчер aiogram."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import SendMessage
from test_admin_expansion import flush
from test_admin_expansion import rig as delegate_rig
from test_apples import CHOSEN, POEM, QUESTION, REACTION
from test_apples import tg as telegram_session
from test_groups import CHAT, OWNER, channel, user
from test_owner import choose_model, click, mount, private

from bot import commands, llm, session_log, userctx
from bot.owner.access import Grant
from bot.owner.ledger import office
from bot.owner.router import make_router
from bot.services import waiting_messages

pytestmark = pytest.mark.asyncio
EDITOR = 7
# Обе фикстуры используют Telegram без сети, с разными обработчиками.
rig = delegate_rig
tg = telegram_session


def grant(r, uid=EDITOR, role="editor", **kwargs):
    g = Grant(uid, f"Автор{uid}", role, **kwargs)
    g.rooms.setdefault(str(CHAT), "*")
    assert r.service.directory.change(g)
    return g


def update(r, g, remove=False):
    assert r.service.directory.change(g, existing=True, remove=remove)
    r.service.changed(g.uid)


def buttons(msg):
    return (
        [b.text for row in msg.reply_markup.inline_keyboard for b in row]
        if msg.reply_markup
        else []
    )


def last(r, uid):
    return next(msg for msg, _ in reversed(r.sent) if msg.chat.id == uid)


async def dm(r, text, uid=EDITOR, parent=None):
    await r.text(text, uid=uid, chat=uid, parent=parent)
    return last(r, uid)


async def tap(r, title, uid=EDITOR, msg=None):
    await click(r, title, msg or last(r, uid), uid)
    return last(r, uid)


async def draft(r, target="Группа", *, reply=False):
    await dm(r, "/send")
    await tap(r, target)
    await tap(r, "Задать вопрос" if reply else "Дневник")
    msg = await tap(r, "Продолжить")
    if reply:
        msg = await tap(r, "Одному")
    return msg


async def test_link_single_candidate_restart_and_delete(rig):
    r = rig
    await r.active()
    await private(r, "/admin")
    await click(r, "👥 Администраторы")
    await click(r, "➕ Добавить")
    await click(r, "🔗 Одноразовая")
    await click(r, "🎭 Изменить")
    await click(r, "✍️ Редактор")
    await click(r, "💬 Беседы")
    await click(r, "Все текущие")
    await click(r, "К карточке")
    await click(r, "Проверить")
    invitation = await click(r, "🔗 Создать")
    payload = invitation.text.split("?start=")[1]
    await dm(r, "/start " + payload)
    assert not r.service.directory.get(EDITOR)
    assert "недоступно" in (await dm(r, "/start " + payload, uid=8)).text
    mount(r)
    r.service = office(r.bot)
    await private(r, "/admin")
    await click(r, "Требуют решения")
    card = await click(r, "Назначение")
    assert "Имя7" in card.text and str(CHAT) in card.text
    await click(r, "✅ Назначить")
    assert r.service.directory.get(EDITOR).allows("submit", CHAT)
    assert not r.service.directory.get(8)
    home = await dm(r, "/admin")
    assert "Бюджет" in home.text
    assert not any("Система" in b or "Администраторы" in b for b in buttons(home))
    await private(r, "/admin")
    await click(r, "👥 Администраторы")
    await click(r, "Имя7")
    await click(r, "🗑 Удалить")
    await click(r, "Да, удалить")
    assert not r.service.directory.get(EDITOR)
    before = len(r.sent)
    await click(r, "💰", home, EDITOR)
    await r.text("/admin", uid=EDITOR, chat=EDITOR)
    assert len(r.sent) == before


async def test_pick_requires_current_owner_request_and_confirmation(rig):
    r = rig
    await private(r, "/admin")
    await click(r, "👥 Администраторы")
    await click(r, "➕ Добавить")
    await click(r, "👤 Выбрать")
    select = r.sent[-1][1]["reply_markup"].keyboard[0][0].request_users

    async def share(uid, request):
        await r.feed(
            {
                "message": {
                    "chat": channel(uid),
                    "from": user(uid),
                    "message_id": r.n + 1,
                    "date": r.now,
                    "users_shared": {
                        "request_id": request,
                        "users": [{"user_id": EDITOR, "first_name": "Лена", "username": "len"}],
                    },
                }
            }
        )

    before = len(r.sent)
    await share(EDITOR, select.request_id)
    await share(OWNER, select.request_id + 1)
    assert len(r.sent) == before
    await share(OWNER, select.request_id)
    assert "Лена" in last(r, OWNER).text
    assert not r.service.directory.get(EDITOR)
    await click(r, "📊 Отчёты")
    await click(r, "✅ /poem")
    await click(r, "К карточке")
    await click(r, "Проверить")
    await click(r, "✅ Назначить")
    g = r.service.directory.get(EDITOR)
    assert not g.allows("poem") and g.allows("ask") and g.role == "observer"
    assert {b.command for b in commands.delegate_commands(g)} == {
        "liza",
        "ask",
        "muse",
        "pebble",
        "admin",
        "waiting",
    }


async def test_roles_reinvite_new_rooms_and_migration(rig):
    r = rig
    await r.active()
    g = grant(r, role="admin", future=True, rooms={str(CHAT): "", "-701": "observer"})
    other = grant(r, uid=8, role="publisher", overrides={str(CHAT): {"publish": False}})
    assert not other.allows("publish", CHAT)
    assert not g.allows("mode", CHAT)
    await r.join("left")
    await r.active()
    await r.join(chat=-701)
    await r.join(chat=-702)
    a = r.service.directory.get(EDITOR)
    assert not a.role_at(CHAT) and a.role_at(-701) == "observer" and a.allows("mode", -702)
    assert not r.service.directory.get(8).role_at(-702)
    await r.text(None, migrate_to_chat_id=-887)
    await r.text(None, chat=-887, migrate_from_chat_id=CHAT)
    assert not r.service.directory.get(EDITOR).role_at(-887)
    other = r.service.directory.get(8)
    assert other.role_at(-887) == "publisher" and not other.allows("publish", -887)
    assert not other.role_at(CHAT)


async def test_restricted_admin_and_old_buttons(rig):
    r = rig
    await r.active()
    g = grant(r, role="admin")
    old = await dm(r, "/admin")
    await tap(r, "Беседы")
    room = await tap(r, "Группа")
    assert "На паузе" in buttons(room) and "Покинуть беседу" not in buttons(room)
    await tap(r, "Без инициативы")
    assert r.room.presence == "quiet"
    g.options.update(mode=False, money=False, own=False, dm=False)
    update(r, g)
    before = len(r.sent)
    await click(r, "💰", old, EDITOR)
    assert len(r.sent) == before
    home = await dm(r, "/admin")
    assert "Бюджет" not in home.text and "В личке" not in home.text
    assert not any("Экономика" in x or "Режимы" in x for x in buttons(home))
    screen = await tap(r, "📊")
    assert not any("Владелец" in x or "Все" in x for x in buttons(screen))
    assert "Личные команды" not in screen.text
    await tap(r, "🏠")
    await tap(r, "Беседы")
    card = await tap(r, "Группа")
    assert "На паузе" not in buttons(card)
    grant(r, uid=8, role="observer")
    await dm(r, "/admin", 8)
    before = len(r.sent)
    await click(r, "Отправить", card, 8)
    assert len(r.sent) == before
    assert "Нет доступных" in (await dm(r, "/send", 8)).text


async def test_outside_review_source_only_exit_and_exact_reply(rig, monkeypatch):
    r = rig
    await r.active()
    await r.agree()
    await r.text("Только эта цитата", message_thread_id=44, is_topic_message=True)
    mid = r.rows()[-1]["ids"][0]
    await r.text("Закрытая история")
    grant(r)
    choose_model(monkeypatch, iter([1]))
    preview = await draft(r, reply=True)
    assert not any(x.startswith("Отправить") for x in buttons(preview))
    await tap(r, "📩")
    card = last(r, OWNER)
    owner_text = "\n".join(m.text for m, _ in r.sent if m.chat.id == OWNER)
    assert "Только эта цитата" in owner_text and "Закрытая история" not in owner_text
    r.bot.get_chat_member.side_effect = lambda chat, uid: (
        SimpleNamespace(status="left") if uid in {EDITOR, OWNER} else r.member(chat, uid)
    )
    llm._completion.reset_mock()
    prompt = await click(r, "💬 Дать", card)
    modified = await private(r, "Сделай мягче", prompt)
    assert llm._completion.await_count == 2
    for call in llm._completion.await_args_list:
        data = json.loads(call.args[1][1]["content"])
        assert data["reply"] == "Только эта цитата" and "history" not in data
        assert "Закрытая история" not in str(call)
    await click(r, "✅ Согласовать", modified)
    assert r.rows()[-1]["parent"] == mid and r.rows()[-1]["thread"] == 44
    assert "Согласовано" in last(r, EDITOR).text
    await click(r, "✅ Согласовать", modified)
    assert len([row for row in r.rows() if row["kind"] == "publication"]) == 1


async def test_selection_editor_submits_only_final_text(rig):
    r = rig
    await r.active()
    grant(r)
    await dm(r, "/send")
    panel = await tap(r, "Группа")
    await r.press(panel, index=2, uid=EDITOR)
    await tap(r, "Продолжить")
    version = await tap(r, "Продолжить")
    assert version.text == "Ответ Лизы"
    await click(r, "Выбрать", version, uid=OWNER)
    assert last(r, EDITOR) == version
    preview = await tap(r, "Выбрать", msg=version)
    assert not any(x.startswith("Отправить") for x in buttons(preview))
    prompt = await tap(r, "Править текст")
    marks = [dict(type="italic", offset=0, length=6),
             dict(type="text_link", offset=7, length=4, url="https://example.org/")]
    await r.text("Только итог", uid=EDITOR, chat=EDITOR, parent=prompt, entities=marks)
    assert [e.model_dump(exclude_none=True) for e in r.sent[-1][1]["entities"]] == marks
    await tap(r, "📩")
    card = last(r, OWNER)
    assert card.text == "Только итог"
    assert [e.model_dump(exclude_none=True) for e in next(o for m, o in r.sent if m == card)["entities"]] == marks
    assert not any(m.text == "Ответ Лизы" and m.chat.id == OWNER for m, _ in r.sent)
    before = len(r.sent)
    await tap(r, "Выбрать", msg=version)
    assert len(r.sent) == before
    await click(r, "✅ Согласовать", card)
    assert r.rows()[-1]["text"] == "Только итог"
    assert r.rows()[-1]["entities"] == marks


async def test_withdraw_return_and_rejection(rig):
    r = rig
    await r.active()
    grant(r)
    draft_text = (await draft(r)).text
    await tap(r, "📩")
    review = last(r, OWNER)
    prompt = await click(r, "✏️", review)
    fixed = await private(r, "Мой вариант", prompt)
    initial = await tap(r, "Отозвать")
    assert initial.text == draft_text
    await click(r, "✅", fixed)
    assert len(r.rows()) == 1
    await tap(r, "📩")
    prompt = await click(r, "↩️", last(r, OWNER))
    await private(r, "Чуть короче", prompt)
    assert "Чуть короче" in last(r, EDITOR).text
    await dm(r, "/admin")
    await tap(r, "Требуют")
    await tap(r, "Вернуться")
    await tap(r, "📩")
    await click(r, "❌ Отклонить", last(r, OWNER))
    assert "отклонил" in last(r, EDITOR).text and not r.service.publisher.book.items


async def test_consent_cancels_edited_review(rig, monkeypatch):
    r = rig
    await r.active()
    panel = await r.agree()
    await r.text("Выбери меня")
    grant(r)
    choose_model(monkeypatch, iter([1]))
    await draft(r, reply=True)
    await tap(r, "📩")
    prompt = await click(r, "✏️", last(r, OWNER))
    pending = await private(r, "Другой текст", prompt)
    await r.press(panel, uid=2)
    assert not r.service.publisher.book.items
    receipt = last(r, 2)
    assert buttons(receipt) == ["Я передумал"]
    await r.press(receipt, uid=2)
    assert not r.room.grants
    await r.press(last(r, 2), uid=2)
    assert "2" in r.room.grants
    await click(r, "✅", pending)
    assert not r.service.publisher.book.items
    assert len(r.rows()) == 1


async def test_mixed_roles_skip_revoked_and_never_readd(rig):
    r = rig
    await r.active()
    for chat in (-701, -702, -703):
        await r.join(chat=chat)
        await r.press(r.sent[-1][0])
    g = grant(r, role="admin", rooms={"-701": "publisher", "-702": "editor", "-703": "observer"})
    await draft(r, "Рассылка на согласование")
    await tap(r, "📩")
    card = last(r, OWNER)
    assert len(next(iter(r.service.publisher.book.items.values())).recipients) == 3
    g.rooms["-702"] = "observer"
    update(r, g)
    g.rooms["-702"] = "editor"
    update(r, g)
    await click(r, "✅", card)
    posts = [m for m, _ in r.sent if m.chat.id < 0 and m.text == "Ответ Лизы"]
    assert {m.chat.id for m in posts} == {CHAT, -701}
    assert "права автора отозваны" in last(r, OWNER).text
    direct = await draft(r, "Рассылка самостоятельно")
    assert not any(x.startswith("📩") for x in buttons(direct))
    await tap(r, "Отправить во все (1)")
    assert len([m for m, _ in r.sent if m.chat.id < 0 and m.text == direct.text]) == 3


async def test_restart_after_partial_review_delivery(rig):
    r = rig
    await r.active()
    await r.join(chat=-701)
    await r.press(r.sent[-1][0])
    grant(r, rooms={"-701": "editor"})
    await draft(r, "Рассылка на согласование")
    await tap(r, "📩")

    def reject_once(chat, text, **values):
        if chat == -701 and text == "Ответ Лизы":
            r.bot.send_message.side_effect = r.send
            raise TelegramBadRequest(method=SendMessage(chat_id=chat, text=text), message="denied")
        return r.send(chat, text, **values)

    r.bot.send_message.side_effect = reject_once
    await click(r, "✅", last(r, OWNER))
    assert "Повторить неудачные" in buttons(last(r, OWNER))
    del r.bot._apple_admin
    mount(r)
    r.service = office(r.bot)
    await private(r, "/admin")
    await click(r, "Требуют")
    await click(r, "Проверить доставку")
    assert not any(m.chat.id == -701 and m.text == "Ответ Лизы" for m, _ in r.sent)
    await click(r, "Повторить неудачные", last(r, OWNER))
    for chat in (CHAT, -701):
        assert sum(m.chat.id == chat and m.text == "Ответ Лизы" for m, _ in r.sent) == 1


@pytest.mark.parametrize("mode", ["free", "question"])
@pytest.mark.parametrize("hidden", [False, True])
async def test_source_style_survives_review_and_restart(rig, mode, hidden):
    r = rig
    await r.active()
    grant(r)
    text = "Я привезла яблоки." + (" Будешь?" if mode == "question" else "")
    source = r.send(EDITOR, text)
    marks = [{"type": "spoiler", "offset": 11, "length": 6}] if hidden else []
    with userctx.user_scope(EDITOR):
        session_log.append_required(
            session_id="editor", role="assistant", kind="question" if mode == "question" else "miniature",
            text=text, message_id=source.message_id, metadata={"mode": mode, "entities": marks, "lisa_mask": "plain"},
        )
    await dm(r, "/send", parent=source)
    await tap(r, "Рассылка на согласование")
    await tap(r, "📩")
    mount(r)
    r.service = office(r.bot)
    await private(r, "/admin")
    await click(r, "Требуют")
    await click(r, "📩")
    await click(r, "✅", last(r, OWNER))
    shown = set()
    for message, options in r.sent:
        if message.text == text and message is not source:
            shown.add(message.chat.id)
            assert [e.extract_from(text) for e in options.get("entities") or []] == (["яблоки"] if hidden else [])
    assert shown == {EDITOR, OWNER, CHAT}
    assert r.rows()[-1]["text"] == text and r.rows()[-1].get("entities", []) == marks


async def test_review_pending_after_restart_and_limit(rig):
    r = rig
    await r.active()
    grant(r)
    await draft(r)
    await tap(r, "📩")
    mount(r)
    r.service = office(r.bot)
    await private(r, "/admin")
    await click(r, "Требуют")
    await click(r, "📩")
    prompt = await click(r, "✏️")
    await private(r, "я" * 301, prompt)
    assert "300" in r.sent[-3][0].text
    prompt = await click(r, "✏️")
    preview = await private(r, "я" * 300, prompt)
    await click(r, "✅", preview)
    assert r.rows()[-1]["text"] == "я" * 300


async def test_withdraw_while_model_running(rig, monkeypatch):
    r = rig
    await r.active()
    grant(r)
    await draft(r)
    await tap(r, "📩")
    prompt = await click(r, "💬 Дать", last(r, OWNER))
    started = asyncio.Event()

    async def block(*args, **kwargs):
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(llm, "_completion", block)
    pending = asyncio.create_task(private(r, "Уточни", prompt))
    await asyncio.wait_for(started.wait(), 5)
    await tap(r, "Отозвать")
    await asyncio.wait_for(pending, 5)
    item = next(iter(r.service.publisher.book.items.values()))
    assert item.stage == "draft" and item.text == "Ответ Лизы"


async def test_started_delivery_prevents_withdrawal(rig):
    r = rig
    await r.active()
    grant(r)
    await draft(r)
    await tap(r, "📩")
    started, finish = asyncio.Event(), asyncio.Event()

    async def wait_for_send(chat, text, **kwargs):
        if chat == CHAT:
            started.set()
            await finish.wait()
        return r.send(chat, text, **kwargs)

    r.bot.send_message.side_effect = wait_for_send
    sending = asyncio.create_task(click(r, "✅", last(r, OWNER)))
    try:
        await asyncio.wait_for(started.wait(), 5)
        status = await tap(r, "Отозвать")
        assert "Отправка уже началась" in status.text and not buttons(status)
    finally:
        finish.set()
        await asyncio.wait_for(sending, 5)
    assert sum(row["kind"] == "publication" for row in r.rows()) == 1


async def test_maintenance_blocks_editor_generation_on_old_and_new_screens(rig):
    r = rig
    await r.active()
    grant(r, role="admin")
    await dm(r, "/send")
    await tap(r, "Группа")
    old = await tap(r, "Дневник")
    await r.service.toggle("maintenance", True)
    assert "обслуживание" in (await dm(r, "/send")).text
    await tap(r, "Продолжить", msg=old)
    llm._completion.assert_not_awaited()
    await r.service.toggle("maintenance", False)
    assert (await draft(r)).text == "Ответ Лизы"


async def test_subscriptions_separate_and_revoked(rig):
    r = rig
    await r.active()
    g = grant(r, role="admin")
    grant(r, uid=8, role="observer", options={"money": False})
    r.service.issue("budget", lines=["Сумма 123"])
    r.service.issue("rights", chat=CHAT)
    await flush(r)
    assert not [m for m, _ in r.sent if m.chat.id == 8 and "123" in m.text]
    assert any(m.chat.id == EDITOR and "123" in m.text for m, _ in r.sent)
    assert "Потеря прав" in last(r, EDITOR).text
    await dm(r, "/admin")
    await tap(r, "🔔")
    await tap(r, "✅ Пороги")
    assert not r.service.directory.get(EDITOR).subscribed("budget")
    assert r.book.setting("alert:budget", True)
    r.service.issue("failure")
    update(r, g, remove=True)
    before = len(r.sent)
    await flush(r)
    assert not [m for m, _ in r.sent[before:] if m.chat.id == EDITOR]


async def test_private_waiting_scoped_to_actor(rig, monkeypatch):
    r = rig
    g = grant(r, role="observer")
    finding = SimpleNamespace(terminal_text=lambda: "Записка")
    mock = AsyncMock(return_value=finding)
    monkeypatch.setattr(waiting_messages, "generate_finding", mock)
    assert (await dm(r, "/waiting")).text == "Записка"
    with userctx.user_scope(EDITOR):
        assert [e["text"] for e in session_log.iter_events()] == ["/waiting", "Записка"]
    with userctx.user_scope(OWNER):
        assert not list(session_log.iter_events())
    g.options["waiting"] = False
    update(r, g)
    await dm(r, "/waiting")
    mock.assert_awaited_once()


@pytest.mark.parametrize(
    ("command", "answer"), [("poem", POEM), ("ask", QUESTION), ("muse", REACTION), ("liza", REACTION)]
)
async def test_personal_commands_and_revoked_callbacks(
    tg, command, answer, stub_completion, monkeypatch, tmp_path
):
    monkeypatch.setattr(userctx, "VAULT_PATH", tmp_path / "vault")
    make_router(tg.bot, None)
    directory = office(tg.bot).directory
    uid = tg.uid + 70000
    g = Grant(uid, "Коллега")
    assert directory.change(g)
    model = AsyncMock(side_effect=[CHOSEN, answer, CHOSEN, REACTION])
    stub_completion(model)
    await tg.feed("/" + command, uid=uid)
    assert "мне" in tg.calls[-1].text and "Лизе" not in tg.calls[-1].text
    mid = 1000 + len(tg.calls)
    await tg.feed(tg.button("write"), tap=mid, uid=uid)
    assert tg.calls[-1].text == answer["text"]
    assert tg.calls[-1].chat_id == uid and tg.calls[-1].reply_markup
    assert not list(session_log.iter_events())
    if command == "ask":
        await tg.feed("Финик", uid=uid)
        with userctx.user_scope(uid):
            events = list(session_log.iter_events())
            question = next(e for e in events if e["metadata"].get("mode") == "question")
            assert any(e["metadata"].get("ask_event_id") == question["event_id"] for e in events)
    g.options[command] = False
    assert directory.change(g, existing=True)
    count = model.await_count
    await tg.feed("ctx:open", tap=mid + 1, uid=uid)
    await tg.feed("/" + command, uid=uid)
    assert model.await_count == count
    await tg.feed("/unknown", uid=uid)
    assert "/" + command not in tg.calls[-1].text and "/admin" in tg.calls[-1].text


@pytest.mark.parametrize("reappoint", [False, True])
async def test_old_personal_menu_cannot_be_resurrected(
    tg, stub_completion, monkeypatch, tmp_path, reappoint
):
    monkeypatch.setattr(userctx, "VAULT_PATH", tmp_path / "vault")
    make_router(tg.bot, None)
    directory = office(tg.bot).directory
    uid = tg.uid + 70000
    g = Grant(uid, "Коллега")
    assert directory.change(g)
    model = AsyncMock(side_effect=[CHOSEN, POEM])
    stub_completion(model)
    await tg.feed("/poem", uid=uid)
    mid, button = 1000 + len(tg.calls), tg.button("write")
    g.options["poem"] = False
    assert directory.change(g, existing=True, remove=reappoint)
    if reappoint:
        assert directory.change(Grant(uid, "Коллега"))
    else:
        g.options["poem"] = True
        assert directory.change(g, existing=True)
    await tg.feed(button, tap=mid, uid=uid)
    model.assert_not_awaited()
    await tg.feed("/poem", uid=uid)
    await tg.feed(tg.button("write"), tap=1000 + len(tg.calls), uid=uid)
    assert tg.calls[-1].text == POEM["text"]


async def test_no_shared_edit_when_one_room_denies_it(rig):
    r = rig
    await r.active()
    await r.join(chat=-701)
    await r.press(r.sent[-1][0])
    g = grant(r, role="admin", rooms={"-701": "editor"})
    g.overrides["-701"] = {"edit": False}
    update(r, g)
    preview = await draft(r, "Рассылка на согласование")
    assert "Править текст" not in buttons(preview)
    assert "Сказать, что изменить" not in buttons(preview)
    assert "📩 На согласование" in buttons(preview)


async def test_personal_digest_time_and_filtered_costs(rig):
    r = rig
    grant(r, role="observer", options={"money": False})
    grant(r, uid=8, role="publisher")
    await dm(r, "/admin")
    await tap(r, "🔔")
    prompt = await tap(r, "🕘")
    await dm(r, "15:30", parent=prompt)
    assert r.service.directory.get(EDITOR).time == "15:30"
    assert r.book.setting("time", "09:00") == "09:00"
    r.now += 86400
    await flush(r)
    assert "Все расходы" in last(r, 8).text
    assert not any(m.chat.id == EDITOR and "Итоги дня ·" in m.text for m, _ in r.sent)
    r.now += 4 * 3600
    await flush(r)
    assert "Итоги дня" in last(r, EDITOR).text and "расходы" not in last(r, EDITOR).text
    assert len([m for m, _ in r.sent if m.chat.id == 8 and "Итоги дня ·" in m.text]) == 1


async def test_pending_cancelled_on_removal_and_no_old_access_when_reappointed(rig):
    r = rig
    await r.active()
    g = grant(r)
    await draft(r)
    await tap(r, "📩")
    old = last(r, OWNER)
    update(r, g, remove=True)
    assert not r.service.publisher.book.items
    grant(r)
    await click(r, "✅", old)
    assert len(r.rows()) == 1


async def test_editor_draft_survives_exit_without_new_history(rig, monkeypatch):
    r = rig
    await r.active()
    await r.agree()
    await r.text("Изначально")
    grant(r)
    choose_model(monkeypatch, iter([1]))
    await draft(r, reply=True)
    r.bot.get_chat_member.side_effect = lambda chat, uid: (
        SimpleNamespace(status="left") if uid == EDITOR else r.member(chat, uid)
    )
    await r.text("Новая запись")
    llm._completion.reset_mock()
    prompt = await tap(r, "Сказать")
    await dm(r, "Мягче", parent=prompt)
    assert "Изначально" in str(llm._completion.await_args_list)
    assert "Новая запись" not in str(llm._completion.await_args_list)
    await tap(r, "📩")
    await click(r, "✅", last(r, OWNER))
    assert r.rows()[-1]["kind"] == "publication"
    await dm(r, "/send")
    await tap(r, "Группа")
    menu = await tap(r, "Задать")
    assert "без истории" in menu.text
    assert not any("Одному" in x for x in buttons(await tap(r, "Продолжить")))


async def test_self_publish_without_access_to_second_editor(rig):
    r = rig
    await r.active()
    grant(r, role="publisher")
    grant(r, uid=8, role="admin")
    preview = await draft(r)
    await dm(r, "/admin", 8)
    pending = await tap(r, "Требуют", 8)
    assert "Ожидающих решений нет" in pending.text
    await click(r, "Отправить", preview, uid=8)
    assert len(r.rows()) == 1
    await tap(r, "Отправить", msg=preview)
    assert r.rows()[-1]["kind"] == "publication" and not r.rows()[-1]["own"]
    assert len([m for m, _ in r.sent if m.chat.id == OWNER and "согласовании" in m.text]) == 0
