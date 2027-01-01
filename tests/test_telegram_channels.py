"""Публикации владельца через aiogram без обращений к Telegram и внешней модели."""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from aiogram.types import ChatMemberAdministrator
from test_admin_expansion import rig as admin_rig
from test_delegates import buttons, dm, grant
from test_groups import CHAT, OWNER, user
from test_owner import click, mount, private, saved

from bot import lisa_mode, llm
from bot.owner.ledger import office
from deploy.transfer import verify_groups

pytestmark = pytest.mark.asyncio
rig = admin_rig
FIRST, SECOND, THIRD = -1000000000001, -1000000000002, -1000000000003


def info(chat):
    return dict(id=chat, type="channel", title=f"Лента {abs(chat) % 10}")


@pytest.fixture
def bot(rig):
    r = rig
    group = r.bot.get_chat.side_effect
    member = r.bot.get_chat_member.side_effect
    r.rights = dict.fromkeys([FIRST, SECOND, THIRD], True)

    def get(chat):
        if chat in r.rights:
            return SimpleNamespace(**info(chat))
        return group(chat)

    def status(chat, uid):
        if chat in r.rights:
            ok = r.rights[chat]
            return SimpleNamespace(status="administrator" if ok is not None else "left",
                                   can_post_messages=ok)
        return member(chat, uid)

    r.bot.get_chat.side_effect = get
    r.bot.get_chat_member.side_effect = status
    return r


def restart(r):
    r.start()
    mount(r)
    r.service = office(r.bot)


async def join(r, chat=FIRST, by=OWNER, *, old="left", leave=False):
    def status(name):
        data = dict(status=name, user=user(1))
        if name == "administrator":
            for key, field in ChatMemberAdministrator.model_fields.items():
                if field.is_required():
                    data.setdefault(key, False)
            data["can_post_messages"] = r.rights[chat]
        return data

    await r.feed({"my_chat_member": {
        "chat": info(chat), "from": user(by), "date": r.now,
        "old_chat_member": status(old),
        "new_chat_member": status("left" if leave else "administrator"),
    }})


async def post(r, mid, text, *, chat=FIRST, edit=False, caption=False, **extra):
    data = dict(chat=info(chat), date=r.now, message_id=mid, sender_chat=info(chat), **extra)
    if caption:
        data.update(caption=text, photo=[dict(file_id="img", file_unique_id="one", width=5, height=5)])
    else:
        data["text"] = text
    if edit:
        data["edit_date"] = r.now
    await r.feed({"edited_channel_post" if edit else "channel_post": data})


def rows(r, chat=FIRST):
    return list(r.store.events(r.runtime.channels[chat]))


async def card(r):
    await private(r, "/admin")
    await click(r, "Каналы")
    return await click(r, "📢 Лента 1")


async def allow(r):
    await card(r)
    await click(r, "Включить историю")
    await click(r, "Я единственный")


async def test_channel_mode_without_groups_survives_restart(bot):
    await join(bot)
    await join(bot, SECOND)
    await private(bot, "/war")
    menu = await click(bot, "Канал · Лента 1")
    await click(bot, "Включить", menu, uid=42)
    assert not lisa_mode.state(FIRST)[0]
    await click(bot, "Включить", menu)
    restart(bot)
    assert lisa_mode.state(FIRST)[0] and not lisa_mode.state(SECOND)[0] and not lisa_mode.current()
    assert not any(m.chat.id < 0 for m, _ in bot.sent)
    targets = await private(bot, "/send")
    assert not any("Во все" in b for b in buttons(targets))
    await click(bot, "📢 Лента 1")
    await click(bot, "Дневник")
    preview = await click(bot, "Продолжить")
    assert "собирательный дух матерей" in llm._completion.await_args.args[1][0]["content"]
    await click(bot, "Отправить", preview)
    assert rows(bot)[0]["wartime"]
    await bot.active()
    assert not lisa_mode.state(CHAT)[0]
    await private(bot, "/war")
    old = await click(bot, "Канал · Лента 1")
    await join(bot, old="administrator", leave=True)
    await join(bot)
    await click(bot, "Выключить", old)
    assert lisa_mode.state(FIRST)[0]


async def test_silent_owner_no_jobs_or_greetings(bot):
    assert {"channel_post", "edited_channel_post", "my_chat_member"} <= set(bot.dp.resolve_used_update_types())
    await join(bot)
    c = bot.runtime.channels[FIRST]
    assert c.available and not bot.runtime.rooms and not bot.sent
    await join(bot, by=4, old="administrator")
    assert bot.runtime.channels[FIRST].invite == c.invite
    await post(bot, 1, "До разрешения")
    assert rows(bot) == []
    await allow(bot)
    count = len(bot.sent)
    for i in range(2, 50):
        await post(bot, i, "Новость")
    bot.now += 8 * 86400
    restart(bot)
    await bot.tick()
    assert len(rows(bot)) == 48
    assert len(bot.sent) == count and not bot.runtime.tasks
    assert not any(m.chat.id == FIRST for m, _ in bot.sent)
    llm._completion.assert_not_called()


async def test_invitation_by_other_and_old_channel(bot):
    await join(bot, by=42)
    panel = bot.sent[-1][0]
    assert panel.chat.id == OWNER and "Подключить канал" in buttons(panel)
    await post(bot, 1, "Не читать")
    await join(bot, by=OWNER, old="administrator")
    assert len(bot.sent) == 1 and not bot.runtime.channels[FIRST].available
    await click(bot, "Подключить", panel, uid=42)
    assert not bot.runtime.channels[FIRST].available
    await click(bot, "Подключить", panel)
    await click(bot, "Не ходи", panel)
    assert bot.runtime.channels[FIRST].available and not rows(bot)
    await post(bot, 10, "Уже добавлена", chat=SECOND)
    await post(bot, 11, "Ещё", chat=SECOND)
    assert not bot.runtime.channels[SECOND].available
    assert len([m for m, _ in bot.sent if "Лента 2" in m.text]) == 1
    restart(bot)
    await private(bot, "/admin")
    await click(bot, "Требуют")
    await click(bot, "📢 Подключить")
    await click(bot, "Не ходи")
    bot.bot.leave_chat.assert_awaited_once_with(SECOND)
    await post(bot, 12, "Запоздалое", chat=SECOND)
    assert bot.runtime.channels[SECOND].stage == "left"
    assert not any(m.chat.id < 0 for m, _ in bot.sent)


async def test_existing_channel_picker_and_permissions(bot):
    await private(bot, "/admin")
    await click(bot, "Подключить канал")
    request = bot.sent[-1][1]["reply_markup"].keyboard[0][0].request_chat
    assert request.chat_is_channel

    async def share(uid, req):
        await bot.feed({"message": {"chat": {"id": uid, "type": "private"}, "date": bot.now,
                                    "from": user(uid), "message_id": bot.n + 1,
                                    "chat_shared": {"request_id": req, "chat_id": FIRST}}})

    await share(55, request.request_id)
    await share(OWNER, request.request_id + 1)
    assert not bot.runtime.channels
    bot.rights[FIRST] = False
    await share(OWNER, request.request_id)
    assert not bot.runtime.channels[FIRST].available
    panel = await click(bot, "Подключить")
    assert "Публикация сообщений" in panel.text
    assert "Отправить сообщение" not in buttons(panel)
    count = len(bot.sent)
    await share(OWNER, request.request_id)
    assert len(bot.sent) == count
    invite = bot.runtime.channels[FIRST].invite
    bot.rights[FIRST] = True
    assert "Отправить сообщение" in buttons(await click(bot, "Проверить права"))
    await private(bot, f"/admin {FIRST}")
    assert bot.runtime.channels[FIRST].invite == invite
    assert not any(m.chat.id < 0 for m, _ in bot.sent)


async def test_history_edit_revoke_and_outgoing(bot):
    await join(bot)
    await allow(bot)
    await post(bot, 1, "Ранняя весна")
    await post(bot, 1, "Повтор")
    await post(bot, 2, "Подпись фото", caption=True)
    await post(bot, 3, "Пересылка", forward_origin={"type": "user", "date": bot.now, "sender_user": user(2)})
    await post(bot, 4, "Другой автор", **{"from": user(2)})
    await post(bot, 1, "Поздняя осень", edit=True)
    assert [row["text"] for row in rows(bot)] == ["Подпись фото", "Поздняя осень"]
    restart(bot)
    await private(bot, "/send")
    await click(bot, "📢 Лента 1")
    menu = await click(bot, "Дневник")
    assert "Публикации канала  ✅" in buttons(menu)
    draft = await click(bot, "Продолжить")
    payload = json.loads(llm._completion.await_args.args[1][-1]["content"])
    assert payload["history"] == [
        {"role": "user", "text": "Поздняя осень"}, {"role": "user", "text": "Подпись фото"}]
    await click(bot, "Отправить", draft)
    await click(bot, "Отправить", draft)
    delivered = [m for m, _ in bot.sent if m.chat.id == FIRST]
    assert len(delivered) == 1
    await post(bot, delivered[0].message_id, delivered[0].text)
    assert len(rows(bot)) == 3 and rows(bot)[0]["uid"] == 0
    verify_groups(bot.store.root.parent.parent, bot.store.keys.parent)
    await private(bot, "/send")
    await click(bot, "📢 Лента 1")
    await click(bot, "Дневник")
    draft = await click(bot, "Продолжить")
    await card(bot)
    await click(bot, "Отозвать согласие")
    await click(bot, "Отозвать и удалить")
    await click(bot, "Отправить", draft)
    restart(bot)
    assert [r["uid"] for r in rows(bot)] == [0]
    assert not bot.runtime.channels[FIRST].grants
    verify_groups(bot.store.root.parent.parent, bot.store.keys.parent)
    assert len([m for m, _ in bot.sent if m.chat.id == FIRST]) == 1


async def test_separate_broadcast_pause_and_delegate(bot):
    await bot.active()
    grant(bot, role="admin", future=True)
    await join(bot)
    await join(bot, SECOND)
    assert not any("канал" in b.lower() or "Лента" in b for b in buttons(await dm(bot, "/send")))
    assert not any("канал" in b.lower() for b in buttons(await dm(bot, "/admin")))
    await private(bot, "/send", saved(bot, "Только беседы"))
    await click(bot, "Во все беседы")
    await click(bot, "Отправить во все")
    assert [m.chat.id for m, _ in bot.sent if m.chat.id < 0 and m.text == "Только беседы"] == [CHAT]
    menu = await private(bot, "/send", saved(bot, "Только канал"))
    assert "Во все каналы" not in buttons(menu)
    preview = await click(bot, "📢 Лента 1")
    await join(bot, THIRD)
    await card(bot)
    await click(bot, "На паузе")
    await click(bot, "Возобновить")
    await click(bot, "Отправить", preview)
    assert not any(m.chat.id < 0 and m.text == "Только канал" for m, _ in bot.sent)
    await private(bot, "/send", saved(bot, "Только канал"))
    await click(bot, "📢 Лента 2")
    await click(bot, "Отправить")
    assert [m.chat.id for m, _ in bot.sent if m.chat.id < 0 and m.text == "Только канал"] == [SECOND]


async def test_revoked_post_right_and_reinvite_before_send(bot):
    await join(bot)
    await private(bot, "/send", saved(bot, "Черновик"))
    preview = await click(bot, "📢 Лента")
    bot.rights[FIRST] = False
    report = await click(bot, "Отправить", preview)
    assert "Публикация сообщений" in report.text
    bot.rights[FIRST] = True
    await join(bot, old="administrator", leave=True)
    await join(bot)
    await click(bot, "Повторить неудачные", report)
    assert not any(m.chat.id < 0 for m, _ in bot.sent)


async def test_offline_decisions_only_after_backlog(bot):
    bot.runtime.replaying = True
    await join(bot, FIRST, by=42)
    await join(bot, FIRST, old="administrator", leave=True)
    await post(bot, 1, "Новость", chat=SECOND)
    await join(bot, THIRD)
    assert not bot.sent
    restart(bot)
    await bot.service.channel_panel.resume()
    await bot.service.channel_panel.resume()
    assert len(bot.sent) == 1
    panel = bot.sent[0][0]
    assert panel.chat.id == OWNER and "Лента 2" in panel.text
    await click(bot, "Подключить", panel)
    assert bot.runtime.channels[SECOND].available and not rows(bot, SECOND)
    assert bot.runtime.channels[THIRD].available


async def test_rollback_cannot_restore_channel_access(bot):
    await join(bot)
    await allow(bot)
    await post(bot, 1, "Первый пост")
    archive = bot.store._dir(FIRST) / "channel.bin"
    old = archive.read_bytes()
    await card(bot)
    await click(bot, "На паузе")
    archive.write_bytes(old)
    restart(bot)
    assert not bot.runtime.channels[FIRST].available
    await post(bot, 2, "После отката")
    assert not rows(bot)
    await private(bot, f"/admin {FIRST}")
    await click(bot, "Подключить")
    assert bot.runtime.channels[FIRST].available and not rows(bot)
    archive.write_bytes(b"damaged")
    restart(bot)
    await join(bot)
    await post(bot, 3, "Не затирать сломанный архив")
    assert FIRST in bot.runtime.blocked and FIRST not in bot.runtime.channels
    assert archive.read_bytes() == b"damaged"


async def test_edit_invalidates_draft_and_period_is_local(bot):
    await join(bot)
    await allow(bot)
    await post(bot, 1, "Вчерашний пост")
    bot.now += 86400
    await post(bot, 2, "Версия до правки")
    await private(bot, "/send")
    await click(bot, "📢 Лента 1")
    menu = await click(bot, "Дневник")
    assert any("За весь день (1)" in b for b in buttons(menu))
    assert any("За 2 дня (2)" in b for b in buttons(menu))
    draft = await click(bot, "Продолжить")
    await post(bot, 2, "Изменённый пост", edit=True)
    await click(bot, "Отправить", draft)
    assert not any(m.chat.id == FIRST for m, _ in bot.sent)
    assert not bot.service.publisher.book.items
    await private(bot, "/send")
    await click(bot, "📢 Лента 1")
    await click(bot, "Дневник")
    await click(bot, "За 2 дня")
    await click(bot, "Реплики Лизы")
    await click(bot, "Продолжить")
    data = json.loads(llm._completion.await_args.args[1][-1]["content"])
    assert [r["text"] for r in data["history"]] == ["Вчерашний пост", "Изменённый пост"]


async def test_restart_after_post_fsync_never_sends_again(bot, monkeypatch):
    await join(bot)
    await private(bot, "/send", saved(bot, "Доставлено"))
    await click(bot, "📢 Лента 1")
    channel = bot.runtime.channels[FIRST]

    def fail_save(store):
        raise OSError("Сбой после записи raw")

    monkeypatch.setattr(channel, "save", fail_save)
    await click(bot, "Отправить")
    restart(bot)
    await private(bot, "/admin")
    await click(bot, "Требуют")
    report = await click(bot, "Проверить доставку")
    assert "доставлено" in report.text
    assert [r["text"] for r in rows(bot)] == ["Доставлено"]
    assert len([m for m, _ in bot.sent if m.chat.id == FIRST]) == 1


async def test_ambiguous_channel_delivery_requires_owner_decision(bot):
    await join(bot)
    await private(bot, "/send", saved(bot, "Один пост"))
    await click(bot, "📢 Лента 1")
    bot.fail = True
    assert "не подтверждена" in (await click(bot, "Отправить")).text
    restart(bot)
    await bot.tick()
    assert not rows(bot)
    await private(bot, "/admin")
    await click(bot, "Требуют")
    await click(bot, "Проверить доставку")
    await click(bot, "Проверить ·")
    await click(bot, "Уже отправлено")
    assert [r["text"] for r in rows(bot)] == ["Один пост"]
    assert len([m for m, _ in bot.sent if m.chat.id == FIRST]) == 1
