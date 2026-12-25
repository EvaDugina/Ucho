"""Сквозная проверка бесед через aiogram, без подключения к Telegram и моделям."""
from __future__ import annotations

import asyncio
import json
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram import Bot, Dispatcher
from aiogram.types import Message, Update

from bot import backup, config, llm, scheduler
from bot.groups import voice
from bot.groups.router import make_router
from bot.groups.runtime import Runtime
from bot.groups.state import MOSCOW, Room, day_start, sunday
from bot.groups.store import Store
from bot.llm_schema import Completion
from bot.services import apples, garden_weather

OWNER = 11
CHAT = -700
FIRST = ("Пока собиралась с духом вам написать, вычистила в доме всё серебро. "
         "Одну только ложечку приберегла на случай, если вы не сразу ответите!")


def at(date):
    return int(datetime.fromisoformat(date).replace(tzinfo=MOSCOW).timestamp())


def user(uid):
    return {"id": uid, "is_bot": uid == 1, "first_name": f"Имя{uid}"}


def channel(chat):
    return {"id": chat, "type": "supergroup" if chat < 0 else "private", "title": f"Группа {chat}"}


class Rig:
    def __init__(self, path):
        self.now = at("2026-04-11 12:00")
        self.n = 100
        self.bot = Bot("1:offline", session=AsyncMock(return_value=True))
        self.bot.me = AsyncMock(return_value=SimpleNamespace(username="lisa_test_bot"))
        self.bot.send_message = AsyncMock(side_effect=self.send)
        self.bot.answer_callback_query = AsyncMock(return_value=True)
        self.bot.leave_chat = AsyncMock(return_value=True)
        self.bot.get_chat_member = AsyncMock(side_effect=self.member)
        self.status = {}
        self.sent = []
        self.fail = False
        self.store = Store(1, root=path / "vault", keys=path / "keys")
        self.start()

    def member(self, chat, uid):
        return SimpleNamespace(status=self.status[chat] if uid == 1 else "member")

    def start(self):
        self.runtime = Runtime(self.bot, store=self.store, clock=lambda: self.now)
        self.runtime.replaying = False
        self.dp = Dispatcher()
        self.dp.include_router(make_router(self.runtime))

    @property
    def room(self):
        return self.runtime.rooms[CHAT]

    def rows(self):
        return list(reversed(list(self.store.events(self.room))))

    async def drain(self):
        while self.runtime.tasks:
            await asyncio.gather(*list(self.runtime.tasks.values()))
            await asyncio.sleep(0)

    def send(self, chat_id, text, **kw):
        self.n += 1
        row = dict(chat=channel(chat_id), message_id=self.n, date=self.now,
                   text=text, reply_markup=kw.get("reply_markup"), from_user=user(1))
        msg = Message.model_validate(row).as_(self.bot)
        self.sent.append((msg, kw))
        if chat_id < 0 and self.fail:
            self.fail = False
            raise TimeoutError
        return msg

    async def feed(self, event, *, wait=True):
        self.n += 1
        update = Update.model_validate(dict(update_id=self.n, **event))
        await self.dp.feed_update(self.bot, update)
        if wait:
            await self.drain()

    async def join(self, status="administrator", chat=CHAT, *, uid=1):
        old = self.status.get(chat, "left") if uid == 1 else "left"
        if uid == 1:
            self.status[chat] = status
        def membership(value):
            data = dict(status=value, user=user(uid))
            if value == "administrator":
                from aiogram.types import ChatMemberAdministrator
                for key, field in ChatMemberAdministrator.model_fields.items():
                    if field.is_required() and key not in data:
                        data[key] = False
            return data
        kind = "my_chat_member" if uid == 1 else "chat_member"
        await self.feed({kind: {"chat": channel(chat), "from": user(2), "date": self.now,
                                "old_chat_member": membership(old), "new_chat_member": membership(status)}})

    async def press(self, panel, index=0, uid=OWNER):
        button = panel.reply_markup.inline_keyboard[0][index]
        await self.feed({"callback_query": {"id": str(self.n), "from": user(uid), "chat_instance": "g",
                                            "message": panel, "data": button.callback_data}})

    async def text(self, text, uid=2, parent=None, chat=CHAT, wait=True, **extras):
        message = {"date": self.now, "message_id": self.n + 1, "chat": channel(chat),
                   "from": user(uid), "text": text, "reply_to_message": parent, **extras}
        await self.feed({"message": message}, wait=wait)
        return Message.model_validate(message)

    async def active(self, status="administrator"):
        await self.join(status)
        await self.press(self.sent[-1][0])
        return self.sent[-1][0]

    async def agree(self, uid=2):
        await self.text("/start g_" + self.room.invite, uid=uid, chat=uid)
        await self.press(self.sent[-1][0], uid=uid)
        return self.sent[-1][0]

    async def tick(self):
        self.runtime.tick()
        await self.drain()


@pytest.fixture
def rig(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "OWNER_TELEGRAM_ID", OWNER)
    monkeypatch.setattr(config, "GROUP_JOBS_ENABLED", True)
    monkeypatch.setattr(garden_weather, "current", AsyncMock(return_value=None))
    async def answer(task, data, temperature):
        if task == "lisa_choose":
            return Completion('{"mask":"plain"}', "stub")
        return Completion('{"text":"Ответ Лизы","mood":"тихо"}', "stub")
    monkeypatch.setattr(llm, "_completion", AsyncMock(side_effect=answer))
    return Rig(tmp_path)


@pytest.mark.asyncio
async def test_invitations_buttons_and_independent_chats(rig):
    assert {"message", "callback_query", "my_chat_member", "chat_member"} <= set(rig.dp.resolve_used_update_types())
    await rig.join("member")
    panel = rig.sent[-1][0]
    assert panel.chat.id == OWNER
    await rig.join("administrator")
    await rig.join(chat=-701)
    assert len(rig.sent) == 2
    await rig.press(rig.sent[-1][0], 1)
    rig.bot.leave_chat.assert_awaited_once_with(-701)
    await rig.text("Пока нельзя")
    await rig.press(panel, uid=2)
    assert rig.room.stage == "pending" and not rig.rows()
    await rig.press(panel)
    await rig.press(panel)
    assert len(rig.sent) == 3
    welcome = rig.sent[-1][0]
    assert welcome.text == FIRST
    assert welcome.reply_markup.inline_keyboard[0][0].url.endswith("g_" + rig.room.invite)
    assert rig.room.stage == "active"
    assert rig.rows()[0]["ids"] == [welcome.message_id]
    llm._completion.assert_not_called()
    await rig.join("left")
    await rig.join()
    await rig.press(panel)
    assert rig.room.stage == "pending" and len(rig.sent) == 4


@pytest.mark.asyncio
@pytest.mark.parametrize("repeat", [False, True])
async def test_lost_first_confirmation_restart(rig, repeat):
    rig.fail = True
    notice = await rig.active()
    assert rig.room.stage == "uncertain"
    assert "не подтвердил" in notice.text and notice.chat.id == OWNER
    rig.start()
    await rig.tick()
    assert len(rig.sent) == 3
    await rig.press(notice, int(repeat))
    await rig.press(notice, 1)
    assert len(rig.sent) == 3 + int(repeat)
    assert rig.room.stage == "active" and len(rig.rows()) == 1
    await rig.agree()
    await rig.text("Как ложечка?", parent=rig.sent[1][0] if not repeat else rig.sent[3][0])
    assert FIRST in llm._completion.await_args.args[1][1]["content"]


@pytest.mark.asyncio
async def test_private_link_and_thread_only(rig):
    first = await rig.active("member")
    link = "/start g_" + rig.room.invite
    await rig.text(link, chat=2)
    assert not rig.room.grants
    await rig.press(rig.sent[-1][0], uid=2)
    await rig.agree(3)
    await rig.text("В стороне")
    await rig.text("Секрет", uid=4, parent=first)
    await rig.text("/unknown", parent=first)
    llm._completion.assert_not_called()
    ask = await rig.text("А мне?", parent=first)
    response, fields = rig.sent[-1]
    assert response.text == "Ответ Лизы"
    assert fields["reply_parameters"].message_id == ask.message_id
    await rig.text("Другая ветка", uid=3, parent=first)
    await rig.text("Спасибо", parent=response)
    calls = llm._completion.await_args_list
    assert len(calls) == 6 and calls[-1].args[1][1] == calls[-2].args[1][1]
    data = json.loads(calls[-1].args[1][1]["content"])
    assert [m["text"] for m in data["history"]] == [FIRST, "А мне?", "Ответ Лизы", "Спасибо"]
    assert len(rig.rows()) == 7
    assert not rig.room.count and not rig.room.admin


@pytest.mark.asyncio
async def test_silence_all_users_and_sunday_priority(rig):
    await rig.active()
    await rig.agree()
    await rig.agree(3)
    await rig.join("member", uid=7)
    rig.now = at("2026-04-12 06:55")
    rig.room.target = 15
    for n in range(15):
        await rig.text(f"Слова {n}", uid=2 + n % 2)
    assert rig.room.burst and rig.room.reached
    rig.now = at("2026-04-12 07:12")
    await rig.text(None, uid=4, photo=[dict(file_id="x", file_unique_id="x", width=1, height=1)])
    assert rig.room.count == 15 and len(rig.rows()) == 16
    rig.now += 1199
    await rig.tick()
    llm._completion.assert_not_called()
    rig.now += 1
    await rig.tick()
    assert rig.sent[-1][0].reply_markup
    assert rig.rows()[-1]["kind"] == "sunday"
    assert not rig.room.count and not rig.room.burst and not rig.room.reached
    assert 15 <= rig.room.target <= 40
    for call in llm._completion.await_args_list:
        data = json.loads(call.args[1][1]["content"])
        assert "history" not in data and "place" in data and "time" in data
    await rig.tick()
    assert llm._completion.await_count == 2


@pytest.mark.asyncio
async def test_burst_and_day_threshold(rig):
    await rig.active()
    await rig.agree()
    await rig.agree(3)
    rig.room.target = 40
    await rig.text("Заранее")
    rig.now += 1800
    for i in range(11):
        await rig.text(str(i))
    assert not rig.room.burst
    await rig.text("Ещё один")
    assert not rig.room.burst
    await rig.text("Другой", uid=3)
    rig.now += 1200
    await rig.tick()
    assert rig.rows()[-1]["kind"] == "burst"
    payload = llm._completion.await_args.args[1][1]["content"]
    assert "Заранее" in payload and FIRST not in payload
    rig.room.target = 15
    for i in range(15):
        await rig.text(f"Реплика {i}")
    rig.now += 1200
    await rig.tick()
    assert rig.rows()[-1]["kind"] == "random"
    payload = llm._completion.await_args.args[1][1]["content"]
    assert FIRST in payload and "Ответ Лизы" in payload
    assert rig.room.count == 0
    assert day_start(at("2026-04-12 04:59")) == at("2026-04-11 05:00")
    assert day_start(at("2026-04-12 05:00")) == at("2026-04-12 05:00")


@pytest.mark.asyncio
async def test_revoke_restored_archive_and_rejoin(rig, tmp_path):
    await rig.active()
    panel = await rig.agree()
    await rig.agree(3)
    await rig.text("Убираем на всех снимках")
    await rig.text("Оставляем", uid=3)
    result = backup.create_backup(rig.store.root.parent.parent, tmp_path / "backups")
    assert backup.verify_backup(result.path)
    for path in result.path.rglob("*.bin"):
        assert "Убираем".encode() not in path.read_bytes()
    await rig.press(panel, uid=2)
    assert rig.room.count == 1
    assert [row["text"] for row in rig.rows()] == [FIRST, "Оставляем"]
    await rig.agree()
    await rig.text("С чистого листа")
    destination = backup.restore_backup(result.path, tmp_path / "restore")
    restored = Store(1, root=destination, keys=tmp_path / "keys")
    room = restored.load(CHAT)
    assert set(room.grants) == {"3"}
    assert {r["text"] for r in restored.events(room)} == {FIRST, "Оставляем"}
    assert backup.verify_backup(result.path)


@pytest.mark.asyncio
async def test_pending_during_updates_and_demotion(rig):
    rig.runtime.replaying = True
    await rig.join()
    assert not rig.sent
    rig.runtime.replaying = False
    await rig.tick()
    await rig.press(rig.sent[-1][0])
    await rig.agree()
    rig.room.target = 15
    for i in range(15):
        await rig.text(str(i))
    rig.now += 1200
    started, release = asyncio.Event(), asyncio.Event()
    async def wait(*args, **kwargs):
        started.set()
        await release.wait()
        return Completion('{"mask":"plain"}', "stub")
    llm._completion.side_effect = wait
    rig.runtime.tick()
    await asyncio.wait_for(started.wait(), 2)
    await rig.text("Пауза закончилась", uid=4, wait=False)
    release.set()
    await rig.drain()
    assert rig.room.reached and llm._completion.await_count == 1
    await rig.join("member")
    assert not rig.room.reached
    assert rig.room.grants
    assert len([m for m, _ in rig.sent if m.chat.id == CHAT]) == 1


@pytest.mark.asyncio
async def test_context_cuts_only_oldest_and_retry_step(rig):
    first = await rig.active()
    await rig.agree()
    rig.room.target = 15
    for i in range(15):
        await rig.text(f"Текст {i}")
    rows = voice.history(rig.store, rig.room, {"kind":"random", "seq":16}, 220)
    assert 0 < len(rows) < 15 and rows[-1]["text"] == "Текст 14"
    llm._completion.side_effect = [
        Completion('{"mask":"plain"}', "stub"), Completion("bad","stub"),
        Completion('{"text":"Получилось","mood":"да"}', "stub"),
    ]
    await rig.text("Давай?", parent=first)
    assert rig.sent[-1][0].text == "Получилось"
    assert [c.args[0] for c in llm._completion.await_args_list] == ["lisa_choose","lisa_dialogue","lisa_dialogue"]
    assert len(apples.active_edition().choices()) == 15
    assert not rig.room.reached


@pytest.mark.asyncio
async def test_scheduler_independent_of_legacy_and_backup(rig, monkeypatch):
    monkeypatch.setattr(scheduler, "BACKGROUND_JOBS_ENABLED", False)
    monkeypatch.setattr(scheduler, "BACKUP_ENABLED", False)
    jobs = scheduler.start_scheduler(rig.bot, groups=rig.runtime)
    try:
        assert [job.id for job in jobs.get_jobs()] == ["groups"]
    finally:
        jobs.shutdown(wait=False)


def test_day_and_rolling_window():
    room = Room(CHAT, "Тест", admin=True, stage="active", target=40)
    for n in range(11):
        room.activity(1, 1000 + n)
    room.activity(2, 2201)
    assert not room.burst
    room.activity(2, 2201)
    assert room.burst
    assert sunday(at("2026-04-12 07:00")) == at("2026-04-12 07:00")
    assert sunday(at("2026-04-12 07:01")) == at("2026-04-19 07:00")


@pytest.mark.asyncio
async def test_recover_raw_before_state_and_multipart_delivery(rig, monkeypatch):
    first = await rig.active()
    await rig.agree()
    # На диске есть raw, а состояние отстаёт на одну запись.
    rig.store.append(rig.room, uid=2, at=rig.now, ids=[222], parent=first.message_id,
                     text="После сбоя", kind="direct")
    rig.start()
    assert rig.room.replies[0]["mid"] == 222
    text = "Слово " * 900
    llm._completion.side_effect = [
        Completion('{"mask":"plain"}', "stub"),
        Completion(json.dumps(dict(text=text, mood="тихо")), "stub"),
    ]
    await rig.tick()
    assert len(rig.rows()[-1]["ids"]) == 2 and rig.rows()[-1]["text"] == text
    assert rig.rows()[-1]["parent"] == 222
    assert rig.sent[-2][1]["reply_parameters"].message_id == 222
    rig.start()
    await rig.tick()
    assert len(rig.rows()) == 3 and llm._completion.await_count == 2

    def fail(*args, **kwargs):
        raise OSError("disk full")
    monkeypatch.setattr(rig.store, "append", fail)
    rig.n = 300
    with pytest.raises(OSError):
        await rig.text("Запись до модели", parent=first)
    assert llm._completion.await_count == 2


@pytest.mark.asyncio
async def test_cancel_active_reply_on_revocation(rig):
    first = await rig.active()
    panel = await rig.agree()
    entered = asyncio.Event()
    async def slow(*args):
        entered.set()
        await asyncio.Event().wait()
    llm._completion.side_effect = slow
    await rig.text("Не сохраняй", parent=first, wait=False)
    await asyncio.wait_for(entered.wait(), 2)
    await rig.press(panel, uid=2)
    assert not rig.room.replies and not rig.room.grants
    assert [r["text"] for r in rig.rows()] == [FIRST]
    assert not [msg for msg, _ in rig.sent if msg.chat.id == CHAT and msg.text != FIRST]
    await rig.press(panel, uid=2)
    assert not rig.room.grants


@pytest.mark.asyncio
async def test_quiet_sunday_known_members_only(rig):
    await rig.active()
    panel = await rig.agree()
    rig.now = at("2026-04-12 07:00")
    await rig.tick()
    assert rig.sent[-1][0].chat.id == CHAT and rig.sent[-1][0].reply_markup is None
    assert rig.rows()[-1]["kind"] == "sunday"
    await rig.press(panel, uid=2)
    rig.now = at("2026-04-19 07:00")
    await rig.tick()
    assert rig.sent[-1][0].reply_markup.inline_keyboard[0][0].text == "Как общаться с Лизой"


@pytest.mark.asyncio
async def test_day_rolls_while_waiting_and_no_cross_chat_history(rig):
    first = await rig.active()
    await rig.agree()
    await rig.join(chat=-701)
    await rig.press(rig.sent[-1][0])
    await rig.text("Нет согласия здесь", chat=-701)
    assert len(list(rig.store.events(rig.runtime.rooms[-701]))) == 1
    rig.now = at("2026-04-12 04:50")
    rig.room.target = 15
    for i in range(15):
        await rig.text(f"Ночь {i}")
    rig.now += 1200
    rig.start()
    await rig.tick()
    assert rig.rows()[-1]["kind"] == "random"
    prompt = llm._completion.await_args.args[1][1]["content"]
    assert first.text in prompt and "Ночь 0" in prompt and "Нет согласия" not in prompt


@pytest.mark.asyncio
async def test_offline_join_decision_leave_no_publication(rig):
    await rig.join()
    panel = rig.sent[-1][0]
    rig.runtime.replaying = True
    await rig.press(panel)
    await rig.join("left")
    await rig.join()
    assert len(rig.sent) == 1
    rig.runtime.replaying = False
    await rig.tick()
    assert len(rig.sent) == 2 and rig.sent[-1][0].chat.id == OWNER
    await rig.press(panel)
    assert rig.room.stage == "pending"


@pytest.mark.asyncio
async def test_failed_llm_restores_mask_and_does_not_reread_other_branches(rig):
    first = await rig.active()
    await rig.agree()
    llm._completion.side_effect = [Completion('{"mask":"plain"}', "stub"), TimeoutError]
    await rig.text("Нужен ответ", parent=first)
    assert rig.room.replies[0]["mask"] == "plain"
    await rig.text("Сторонняя ветка")
    rig.start()
    rig.now += 60
    llm._completion.side_effect = [Completion('{"text":"Ответ","mood":"да"}', "stub")]
    await rig.tick()
    assert not rig.room.replies
    assert [c.args[0] for c in llm._completion.await_args_list] == ["lisa_choose", "lisa_dialogue", "lisa_dialogue"]
    assert "Сторонняя ветка" not in llm._completion.await_args.args[1][1]["content"]


@pytest.mark.asyncio
async def test_ordinary_approval_when_membership_lookup_unavailable(rig):
    first = await rig.active("member")
    def only_bot(chat, uid):
        if uid == 1:
            return rig.member(chat, uid)
        raise TimeoutError

    rig.bot.get_chat_member.side_effect = only_bot
    await rig.agree()
    assert not rig.room.grants
    await rig.text("Ответ по месту", parent=first)
    assert set(rig.room.grants) == {"2"}
    assert rig.rows()[-1]["kind"] == "reply"


@pytest.mark.asyncio
async def test_replies_use_all_masks(rig):
    first = await rig.active()
    await rig.agree()
    for mask in apples.active_edition().choices():
        llm._completion.side_effect = [
            Completion(json.dumps({"mask": mask}), "stub"),
            Completion('{"text":"Ответ","mood":"да"}', "stub"),
        ]
        await rig.text(mask, parent=first)
        assert rig.rows()[-1]["mask"] == mask
    assert llm._completion.await_count == 30
