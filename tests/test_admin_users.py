"""Контакты владельца. Telegram и модель заменены тестовым транспортом."""
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram.types import User
from test_admin_expansion import flush
from test_admin_expansion import rig as admin_rig
from test_delegates import EDITOR, buttons, dm, grant, last, update
from test_groups import CHAT, OWNER, user
from test_owner import click, mount, private

from bot import apple_telegram, llm, request_runtime, userctx
from bot.owner import contacts
from bot.owner.ledger import Ledger, office
from bot.services import deletion_service, returns

pytestmark = pytest.mark.asyncio
rig = admin_rig


def person(uid=22, username="tester_22"):
    return User(**user(uid), last_name="🍏", username=username)


async def show(rig):
    await private(rig, "/admin")
    return await click(rig, "👤 Пользователи")


async def test_filters_refresh_and_late_taps_on_one_message(rig):
    rig.bot.edit_message_reply_markup = AsyncMock()
    rig.book.private(22, 0, "start", sender=person())
    home = await private(rig, "/admin")
    assert (await click(rig, "🔄 Обновить")).message_id == home.message_id
    page = await click(rig, "👤 Пользователи")
    active = await click(rig, "Активные")
    assert "ID 22" not in active.text
    await click(rig, "Без /start", page)
    assert rig.sent[-1][0] == active
    rig.book.private(22, 2, "message", sender=person())
    fresh = await click(rig, "🔄 Обновить")
    assert "ID 22" in fresh.text
    inactive = await click(rig, "Неактивные")
    assert "ID 22" not in inactive.text
    everyone = await click(rig, "Все")
    assert "ID 22" in everyone.text
    assert all(m.message_id == home.message_id for m in (page, active, fresh, inactive, everyone))
    rig.bot.edit_message_reply_markup.assert_not_awaited()


async def test_reports_check_access_on_every_tap(rig):
    grant_admin = grant(rig, role="admin")
    home = await dm(rig, "/admin")
    report = await click(rig, "📊", home, EDITOR)
    assert report.message_id == home.message_id
    update(rig, grant_admin, remove=True)
    page = await show(rig)
    before = len(rig.sent)
    rig.bot.edit_message_text.reset_mock()
    await click(rig, "🔄 Обновить", report, EDITOR)
    await click(rig, "📅 Период", report, EDITOR)
    await click(rig, "Активные", page, 9)
    await rig.text("/admin", uid=9, chat=9)
    assert len(rig.sent) == before
    rig.bot.edit_message_text.assert_not_awaited()
    assert (await click(rig, "Активные", page)).message_id == page.message_id


async def test_start_then_activity_one_notice_after_restart(rig, monkeypatch):
    grant(rig)
    monkeypatch.setattr(apple_telegram, "cmd_start", AsyncMock())
    monkeypatch.setattr(apple_telegram.session_messages, "send_question",
                        AsyncMock(return_value=SimpleNamespace(message_id=200)))
    with userctx.user_scope(22):
        message = await rig.text("/start", uid=22, chat=22, **{"from": person()})
        await apple_telegram.start(message.as_(rig.bot))
    mount(rig)
    rig.service = office(rig.bot)
    rig.book = rig.service.book
    await flush(rig)
    assert "Имя22 🍏 · @tester_22 · ID 22" in last(rig, OWNER).text
    assert "Новый собеседник" in last(rig, EDITOR).text
    assert "Имя22" not in last(rig, EDITOR).text and "22" not in last(rig, EDITOR).text
    assert not any("Пользователи" in b for b in buttons(await dm(rig, "/admin")))
    page = await show(rig)
    assert "Неактивны · 1 из 1" in page.text
    assert "@tester_22" in (await click(rig, "Неактивные")).text
    before = len(rig.sent)
    rig.book.private(22, 2, "pebble", sender=person(username=None))
    rig.book.private(22, 0, "start", sender=person(username=None))
    await flush(rig)
    assert len(rig.sent) == before
    page = await show(rig)
    assert "Из них активны · 1 из 1" in page.text
    assert "Имя22 🍏 · ID 22" in page.text and "@" not in page.text
    assert "Имя22" in (await click(rig, "Активные")).text
    assert "Имя22" not in (await click(rig, "Неактивные")).text
    assert sum("Новый собеседник" in m.text for m, _ in rig.sent if m.chat.id == OWNER) == 1
    assert not contacts.roster(Ledger(2, clock=rig.runtime.clock))
    llm._completion.assert_not_awaited()


async def test_cancelled_greeting_and_reused_username(rig, monkeypatch):
    # Пришедшая следом реплика может вытеснить не начатое ещё приветствие.
    monkeypatch.setattr(request_runtime, "run", AsyncMock(return_value=False))
    with userctx.user_scope(22):
        msg = await rig.text("/start", uid=22, chat=22, **{"from": person()})
        await apple_telegram.start(msg.as_(rig.bot))
    rig.book.private(22, 5, "message", sender=person(username=None))
    rig.book.private(23, 6, "pebble", sender=person(23, "tester_22"))
    await flush(rig)
    notices = [m.text for m, _ in rig.sent if m.chat.id == OWNER and "Новый собеседник" in m.text]
    assert len(notices) == 2
    assert any("/start" in t and "ID 22" in t and "@" not in t for t in notices)
    page = await show(rig)
    assert "Пользователи · 2" in page.text and "Из них активны · 1 из 1" in page.text
    assert page.text.count("@tester_22") == 1 and "@tester_22 · ID 23" in page.text


async def test_consent_and_private_sources_are_independent(rig):
    first = await rig.active()
    await rig.agree()
    rig.book.private(2, 0, "start", sender=person(2, "initial_name"))
    await rig.text("Разговор в группе", **{"from": person(2, "other_name")})
    assert contacts.roster(rig.book)[2].status == "inactive"
    await rig.text("Обращение к Лизе", parent=first, **{"from": person(2, "changed_name")})
    page = await show(rig)
    assert page.text.count("ID 2") == 1 and "@changed_name" in page.text
    assert "Из них активны · 1 из 1" in page.text
    assert "changed_name" not in str(rig.rows()) and "changed_name" not in str(llm._completion.await_args_list)
    with rig.book.db() as db:
        assert "changed_name" not in "\n".join(db.iterdump())
    rig.store.revoke(rig.room, 2)
    page = await show(rig)
    assert "Неактивны · 1 из 1" in page.text and "@initial_name" in page.text
    assert "@changed_name" not in page.text
    with userctx.user_scope(2):
        deletion_service.delete_current_user_data()
    await flush(rig)
    assert "Пользователей пока нет" in (await show(rig)).text
    assert not any("Новый собеседник" in m.text for m, _ in rig.sent)


async def test_group_only_contact_and_fallback_after_revoke(rig):
    first = await rig.active()
    await rig.agree()
    await rig.text("Прямой вопрос", parent=first, **{"from": person(2, "first_name")})
    await flush(rig)
    assert "@first_name" in last(rig, OWNER).text
    assert "Без /start · 1" in (await show(rig)).text
    rig.book.private(2, 0, "start", sender=person(2, None))
    rig.book.private(2, 3, "message", sender=person(2, None))
    await flush(rig)
    assert "Впервые в личке" in last(rig, OWNER).text
    assert "Имя2 🍏 · ID 2" in last(rig, OWNER).text
    assert "@" not in (await show(rig)).text
    with userctx.user_scope(2):
        deletion_service.delete_current_user_data()
    assert "@first_name" in (await show(rig)).text
    rig.store.revoke(rig.room, 2)
    assert not contacts.roster(rig.book)


async def test_old_contacts_lookup_only_visible_page(rig):
    rig.book.private(OWNER, 0, "start")
    for uid in range(20, 33):
        rig.book.private(uid, 0, "start")
        rig.book.private(uid, 1, "message")
    rig.book.private(33, 1, "message")

    async def lookup(uid):
        if uid == 20:
            raise TimeoutError
        return person(uid, None)

    rig.bot.get_chat = AsyncMock(side_effect=lookup)
    page = await show(rig)
    assert "Пользователи · 14" in page.text and "Из них активны · 13 из 13" in page.text
    assert "ID 20" in page.text and "Имя21 🍏 · ID 21" in page.text
    assert rig.bot.get_chat.await_count == 12 and "ID 32" not in page.text
    second = await click(rig, "Ещё")
    assert "ID 32" in second.text and second.message_id == page.message_id
    first = await click(rig, "← Назад")
    assert "ID 20" in first.text and first.message_id == page.message_id
    assert rig.bot.get_chat.await_count == 15
    other = await click(rig, "Без /start")
    assert "Имя33" in other.text and "Имя32" not in other.text
    assert rig.bot.get_chat.await_count == 15


async def test_revoke_during_profile_lookup(rig):
    await rig.active()
    await rig.agree()
    rig.store.append(rig.room, uid=2, at=rig.now, text="Привет", ids=[300], kind="direct")

    async def revoke(chat, uid):
        assert chat == CHAT and uid == 2
        rig.store.revoke(rig.room, uid)
        return SimpleNamespace(user=person(uid, "forgotten"))

    rig.bot.get_chat_member = AsyncMock(side_effect=revoke)
    page = await show(rig)
    rig.bot.get_chat_member.assert_awaited_once()
    assert "forgotten" not in page.text and "ID 2" not in page.text
    assert "Пользователей пока нет" in page.text


async def test_offline_start_and_text(rig):
    for command in ("/start g_mine", "/start adm_key", "/unknown"):
        message = await rig.text(command, uid=2, chat=2)
        assert returns.collect(rig.bot, message.as_(rig.bot))
    assert not contacts.roster(rig.book)
    for text in ("/start", "Добрый день"):
        message = await rig.text(text, uid=2, chat=2, **{"from": person(2, "offline_name")})
        assert returns.collect(rig.bot, message.as_(rig.bot))
    await flush(rig)
    assert "@offline_name" in last(rig, OWNER).text
    assert "Из них активны · 1 из 1" in (await show(rig)).text
