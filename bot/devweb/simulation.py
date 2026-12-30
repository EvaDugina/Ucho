"""Группа студии. События проходят через штатный роутер, транспорт не выходит в Telegram."""
from __future__ import annotations

import asyncio
import os
import re
import shutil
import time
from datetime import datetime
from itertools import islice
from pathlib import Path
from types import SimpleNamespace

from aiogram import Bot, Dispatcher
from aiogram.types import ChatMemberAdministrator, Message, Update, User

from .. import config, formatting, model_context, ratelimit
from ..errors import LLMError, LLMFormatError
from ..groups import consent, voice
from ..groups.router import make_router
from ..groups.runtime import Runtime
from ..groups.state import MOSCOW, QUIET, sunday
from ..groups.store import Store
from ..owner import compose
from ..services import apples
from ..telegram_extras import CheckOriginal, DeleteNotice, PrivateReminder, SendPrivateNotice
from .chat import LocalTransport, now_ms
from .generation import Experiment

PEOPLE = {101: "Саша", 102: "Миша", 103: "Аня"}
BOT = 9001
LABELS = {"first": "Знакомство", "reply": "Ответ", "burst": "После разговора",
          "random": "Наблюдение за день", "sunday": "Воскресная запись"}
SAMPLE = (
    "У булочной сегодня стоял рояль.", "Прямо на улице?", "Да, с вазой на крышке.",
    "А кто играл?", "Булочник. Одной рукой.", "А в другой что было?",
    "Бумажный пакет с круассанами.", "Удивительно, что голуби не слетелись.",
    "Слетелись. Сидели в первом ряду.", "Похоже, у него постоянная публика.",
    "Завтра опять пойду за хлебом.", "Возьми и мне билет в первый ряд.",
)


def _paths(folder, uid):
    # У каждого стенда отдельный корень Store. Чужие группы не загружаются даже при старте.
    keys = Path(os.getenv("UCHO_WEB_GROUP_KEYS") or folder / "simulation-keys")
    return folder / "simulations" / str(int(uid)), keys / str(int(uid))


def erase_group(folder, uid):
    for path in reversed(_paths(folder, uid)):
        if path.is_symlink() or path.parent.is_symlink():
            raise ValueError("Недопустимый путь группы студии.")
        if path.exists():
            shutil.rmtree(path)


def person(uid):
    return {"id": uid, "is_bot": uid == BOT, "first_name": "Лиза" if uid == BOT else PEOPLE.get(uid, "Владелец")}


def membership(status):
    data = {"user": person(BOT), "status": status}
    if status == "administrator":
        for key, field in ChatMemberAdministrator.model_fields.items():
            if field.is_required() and key not in data:
                data[key] = False
    return data


class GroupTransport(LocalTransport):
    def __init__(self, simulation):
        super().__init__()
        self.sim = simulation
        # Виртуальный Telegram хранит только последний оригинал каждого автора до ответа.
        self.originals = {}

    async def make_request(self, bot, method, timeout=None):
        sim = self.sim
        name = method.__api_method__
        if name == "getMe":
            return User(**person(BOT), username="lisa_studio_bot")
        if name == "getChat":
            return SimpleNamespace(title=sim.chat.title, permissions=SimpleNamespace(can_send_messages=True))
        if name == "getChatMember":
            return SimpleNamespace(status=sim.status if method.user_id == BOT else "member")
        if isinstance(method, (SendPrivateNotice, PrivateReminder, CheckOriginal)):
            if method.ephemeral_message_parameters["receiver_user_id"] not in PEOPLE:
                raise ValueError("Неизвестный участник")
            uid = method.ephemeral_message_parameters["receiver_user_id"]
            extra = {}
            if isinstance(method, CheckOriginal):
                extra["reply_to_message"] = self.originals.pop(uid, None)
            msg = sim.message(sim.cid, BOT, 0, ephemeral_message_id=sim.chat.allocate(), **extra)
            return Message.model_validate(msg).as_(bot)
        if isinstance(method, DeleteNotice):
            return True
        if name == "answerCallbackQuery":
            return True
        if name == "leaveChat":
            sim.status = "left"
            return True
        if name == "sendMessage" and method.chat_id in {sim.cid, config.OWNER_TELEGRAM_ID, *PEOPLE}:
            # Только Store сохраняет групповые реплики. Личные панели не попадают в общую ленту.
            msg = sim.message(method.chat_id, BOT, sim.chat.allocate(), text=method.text)
            if method.chat_id == config.OWNER_TELEGRAM_ID:
                sim.invitation = method.text
            return Message.model_validate(msg).as_(bot)
        raise ValueError("Метод недоступен в виртуальной группе.")


class GroupExperiment(Experiment):
    """Трасса живёт до следующего ответа или отзыва. В снимок личных чатов она не входит."""

    async def generate(self, client, task, messages, default_temperature):
        self.apple_mode = "free" if self.turn["kind"] == "sunday" else "reaction"
        self.apple_sections = {"Групповой запрос": messages[0]["content"]}
        return await super().generate(client, task, messages, default_temperature)


class Simulation(Runtime):
    def __init__(self, chat, drafts, folder):
        self.chat, self.drafts = chat, drafts
        self.cid = -chat.uid
        self.invitation = ""
        self.trace = []
        self.edition_note = ""
        self.info = ""
        self.lock = asyncio.Lock()
        root, keys = _paths(folder, chat.uid)
        self.chat.virtual_time = chat.virtual_time or int(time.time())
        super().__init__(Bot(f"{BOT}:studio", session=GroupTransport(self)),
                         store=Store(BOT, root=root, keys=keys), clock=lambda: chat.virtual_time, jobs_enabled=True)
        if self.blocked:
            raise ValueError("Архив группы недоступен. Проверь том ключей студии.")
        self.dispatcher = Dispatcher()
        self.dispatcher.include_router(make_router(self))
        self.replaying = False
        self.status = "left"
        if room := self.room:
            if room.stage != "left":
                self.status = "administrator" if room.admin else "member"
            # SQLite может отстать от зафиксированного на диске события при остановке процесса.
            latest = next(self.store.events(room), None)
            last_sent = max(latest["ids"], default=0) if latest else 0
            chat.next_id = max(chat.next_id, last_sent + 1, room.last_mid + 1, room.member_update + 1,
                               room.last_service_mid + 1)
            chat.virtual_time = max(chat.virtual_time, room.last_at, room.member_at)

    @property
    def room(self):
        return self.rooms.get(self.cid)

    def experiment(self, kind):
        # У эксперимента нет личного хранилища, SSE-превью и снимков для лаборатории.
        trace = {"id": 0, "model": self.chat.model, "kind": kind, "steps": [], "preview": ""}
        experiment = GroupExperiment(self.chat, trace, self.drafts, apples.MASK)
        edition = voice.for_group(experiment.edition)
        self.edition_note = ("Базовые 15 масок и инструкции /send из архивной редакции."
                             if edition is not experiment.edition else "15 масок и инструкции /send текущей редакции.")
        experiment.edition = edition
        self.trace = trace["steps"]
        return experiment

    async def generate(self, room, job, valid):
        token = model_context.experiment.set(self.experiment(job["kind"]))
        try:
            return await voice.generate(self.store, room, job, self.now(), valid, virtual=True)
        finally:
            model_context.experiment.reset(token)

    async def try_return(self):
        """Проба только на виртуальной группе, без заданий действующего бота."""
        from ..owner.maintenance import group_history

        experiment = self.experiment("return")
        rows = [r for r in self.store.events(self.room, after=self.room.last_lisa or 0) if r["uid"]]
        self.chat.allocate()
        if not rows:
            self.info = "После последней реплики Лизы нет доступных сообщений."
            return
        token = model_context.experiment.set(experiment)
        try:
            async with ratelimit.public(chat=self.cid):
                history = await group_history(self.store, self.cid, reversed(rows))
                result = await apples.generate("reaction", context={"history": history}, returning="group")
            self.info = "После перерыва · " + result["text"]
        except LLMError:
            self.info = "Не удалось подготовить возвращение. Повтори пробу позже."
        finally:
            model_context.experiment.reset(token)

    async def try_choice(self, mode):
        if mode not in ("question", "poem"):
            raise ValueError("Выбери вопрос или стихотворение.")
        experiment = self.experiment("group_choice")
        rows = compose.candidates(self, self.room, experiment.edition, mode)
        self.chat.allocate()
        if not rows:
            self.info = "После последней реплики Лизы нет доступных сообщений."
            return
        token = model_context.experiment.set(experiment)
        try:
            async with ratelimit.public(chat=self.cid):
                history = compose.numbered_history(self.store, self.cid, rows)
                index = await compose.choose_message(experiment.edition, mode, history)
                row = rows[index] if index is not None else None
            self.info = (f"Лиза выбрала · {PEOPLE[row['uid']]} · «{row['text']}»" if row
                         else "Лиза не нашла подходящей реплики.")
        except LLMFormatError:
            self.info = "Модель дважды вернула неверный формат. Повтори выбор адресата."
        except LLMError:
            self.info = "Модель недоступна. Повтори выбор адресата позже."
        finally:
            model_context.experiment.reset(token)

    def message(self, chat, sender, mid, **values):
        channel = {"id": chat, "type": "private" if chat > 0 else "supergroup", "title": self.chat.title}
        return {"message_id": mid, "chat": channel, "date": self.now(), "from": person(sender), **values}

    async def feed(self, **event):
        update = Update.model_validate({"update_id": self.chat.allocate(), **event})
        handled = await self.dispatcher.feed_update(self.bot, update)
        # Успех нажатия определяет обработчик. Подсказка Лизы может быть любой или отсутствовать.
        if update.callback_query and handled is not True:
            raise ValueError("Кнопка устарела. Обнови группу.")
        await self.drain()

    async def drain(self):
        while self.tasks:
            await asyncio.gather(*list(self.tasks.values()))
            await asyncio.sleep(0)
        if self.room and self.room.retry_at > self.now():
            delay = (self.room.retry_at - self.now() + 59) // 60
            self.info = f"Ответ не доставлен. Для повтора перемотай время на {delay} мин."
        elif self.room and self.room.last_failure.get("at") == self.now():
            self.info = "Не удалось ответить. Автоматические повторы для этой реплики остановлены."

    async def change_status(self, status):
        old, self.status = self.status, status
        await self.feed(my_chat_member={
            "chat": {"id": self.cid, "type": "supergroup", "title": self.chat.title},
            "date": self.now(), "from": person(101),
            "old_chat_member": membership(old), "new_chat_member": membership(status),
        })

    def notice(self, uid):
        return consent.pending(self.room, uid) if self.room else None

    async def press(self, action, uid):
        room = self.room
        if action == "directGrant":
            item = self.notice(uid)
            if not item or not (card := item.get("card")):
                raise ValueError("Просьба уже устарела.")
            await self.feed(callback_query={
                "id": str(self.chat.next_id), "chat_instance": "studio", "from": person(uid),
                "message": self.message(self.cid, BOT, 0, ephemeral_message_id=card["identifier"],
                                        caption=consent.ASK, receiver_user=person(uid)),
                "data": f"notice:{item['nonce']}:accept",
            })
            return
        if action in {"allow", "deny"}:
            uid = config.OWNER_TELEGRAM_ID
            mid, nonce = room.request_id, room.attempt
        else:
            payload = "g_" + room.invite
            if item := self.notice(uid):
                if action != "grant":
                    raise ValueError("У этой просьбы есть только кнопка «Разрешить».")
                payload = (await consent.url(self.bot, room, item)).split("?start=")[1]
                action = "accept"
            await self.feed(message=self.message(uid, uid, self.chat.allocate(), text="/start " + payload))
            panel = room.panels[str(uid)]
            mid, nonce = panel["mid"], panel["nonce"]
        await self.feed(callback_query={
            "id": str(self.chat.next_id), "chat_instance": "studio", "from": person(uid),
            "message": self.message(uid, BOT, mid, text="Участие"),
            "data": f"grp:{room.invite}:{nonce}:{action}",
        })
        if action == "revoke":
            self.trace = []
            self.info = "Согласие отозвано. Реплики участника удалены из архива и инспектора."
        elif action == "later":
            self.info = "Участник пока не дал согласие. Его текст не будет сохранён."

    async def say(self, uid, data):
        room = self.room
        parent = data.get("parent")
        direct = False
        values = {}
        if parent is not None:
            if type(parent) is not int:
                raise ValueError("Выбери сообщение в этой группе.")
            row = next((r for r in self.store.events(room) if parent in r["ids"]), None)
            if row is None:
                raise ValueError("Реплика уже недоступна.")
            values["reply_to_message"] = self.message(self.cid, row["uid"] or BOT, parent, text=row["text"])
            direct = not row["uid"]
        if data["action"] == "sticker":
            values["sticker"] = dict(file_id="local", file_unique_id="local", width=64, height=64,
                                     type="regular", is_animated=False, is_video=False)
            self.info = "Стикер отодвинул наблюдение на 20 минут." if room.admin else "Стикер не вызывает ответ."
        else:
            text = data.get("text")
            if not isinstance(text, str) or not 0 < len(text.strip()) <= 4096:
                raise ValueError("Введи сообщение до 4096 символов.")
            values["text"] = text.strip()
            tag = re.search(r"(?<!\w)@lisa_studio_bot(?!\w)", values["text"], flags=re.I)
            if tag:
                values["entities"] = [dict(type="mention", offset=formatting.units(values["text"][:tag.start()]),
                                           length=len(tag.group()))]
                direct = True
            if str(uid) not in room.grants:
                self.info = "Нет согласия. Лиза не сохраняет текст и не отвечает."
            elif values["text"].startswith("/"):
                self.info = "В группе команды не запускают ответ."
            elif not direct:
                self.info = ("Лиза учитывает разговор и ждёт паузы." if room.admin else
                             "Лиза отвечает на Reply или @lisa_studio_bot.")
        reminder = bool(self.notice(uid))
        msg = self.message(self.cid, uid, self.chat.allocate(), **values)
        await self.feed(message=msg)
        if (item := self.notice(uid)) and item["mid"] == msg["message_id"]:
            self.bot.session.originals[uid] = dict(msg, reminder=reminder)
        elif not item:
            self.bot.session.originals.pop(uid, None)

    async def sample(self):
        authors = [uid for uid in PEOPLE if str(uid) in self.room.grants]
        if not self.room.admin or len(authors) < 2:
            raise ValueError("Нужны права администратора и согласие двух участников.")
        # Обычные сообщения без Reply. До перемотки времени вызова модели нет.
        for i, text in enumerate(SAMPLE):
            await self.say(authors[i % 2], {"action": "say", "text": text})
        self.info = "12 пробных реплик добавлены. Перемотай время на 20 минут для наблюдения."

    async def advance(self, minutes):
        if minutes == "sunday":
            end = sunday(self.now() + 1)
        elif type(minutes) is int and 1 <= minutes <= 1440:
            end = self.now() + minutes * 60
        else:
            raise ValueError("Выбери от 1 до 1440 минут или воскресенье.")
        while self.now() < end:
            room = self.room
            quiet = room.last_at + QUIET
            dates = [end]
            if room.admin:
                dates.append(max(quiet, room.next_sunday))
                if room.burst or room.reached:
                    dates.append(quiet)
            if room.retry_at:
                dates.append(room.retry_at)
            self.chat.virtual_time = min(t for t in dates if t > self.now())
            self.chat.save()
            self.tick()
            await self.drain()
            # Не зацикливать обращения к недоступному провайдеру при длинной перемотке.
            if room.retry_at > self.now():
                break

    async def act(self, data):
        if self.lock.locked() or type(data.get("version")) is not int or data["version"] != self.chat.next_id:
            raise ValueError("Группа изменилась. Дождись ответа или обнови страницу.")
        async with self.lock:
            room, action = self.room, data.get("action")
            uid = data.get("uid")
            self.info = ""
            try:
                if action == "invite" and (not room or room.stage == "left"):
                    await self.change_status("member")
                elif room and room.stage == "pending" and action in ("allow", "deny"):
                    await self.press(action, uid)
                elif not room or room.stage != "active":
                    raise ValueError("Сначала разреши приглашение.")
                elif action in ("admin", "member"):
                    await self.change_status("administrator" if action == "admin" else "member")
                elif action == "advance":
                    await self.advance(data.get("minutes"))
                    self.chat.allocate()
                elif action == "sample":
                    await self.sample()
                elif action == "choose":
                    await self.try_choice(data.get("mode"))
                elif action == "return":
                    await self.try_return()
                elif type(uid) is not int or uid not in PEOPLE:
                    raise ValueError("Выбери участника группы.")
                elif action in ("grant", "directGrant", "later", "revoke"):
                    if (str(uid) in room.grants) != (action == "revoke"):
                        raise ValueError("Согласие уже изменилось.")
                    if "notice" in data:
                        current = self.notice(uid)
                        if not current or current["nonce"] != data["notice"]:
                            raise ValueError("Просьба уже устарела.")
                    await self.press(action, uid)
                elif action in ("say", "sticker"):
                    await self.say(uid, data)
                else:
                    raise ValueError("Неизвестное действие в группе.")
            finally:
                # Ошибочный запрос без события не продлевает хранение истории.
                if self.chat.next_id != data["version"]:
                    self.chat.last_at = now_ms()
                    self.chat.save()
                    self.chat.emit("group", {"version": self.chat.next_id})

    def view(self, viewer=None):
        room = self.room
        now = self.now()
        state = dict(version=self.chat.next_id, stage=room.stage if room else "left", info=self.info,
                     time=datetime.fromtimestamp(now, MOSCOW).strftime("%d.%m.%Y, %H:%M"),
                     participants=[dict(uid=uid, name=name, allowed=bool(room and str(uid) in room.grants))
                                   for uid, name in PEOPLE.items()])
        if not room or room.stage != "active":
            if room and room.stage == "pending":
                state["invitation"] = self.invitation
            return state
        if viewer in PEOPLE and (item := self.notice(viewer)):
            original = self.bot.session.originals.get(viewer, {})
            reminder = "card" not in item or original.get("reminder", False)
            state["notice"] = dict(uid=viewer, text=consent.REMINDER if reminder else consent.ASK,
                                   nonce=item["nonce"], reminder=reminder, terms=consent.TERMS.format(title=room.title))
        rows = list(islice(self.store.events(room), 150))
        state.update(admin=room.admin, count=room.count, target=room.target, burst=room.burst,
                     edition_note=self.edition_note,
                     quiet=max(0, room.last_at + QUIET - now), trace=self.trace,
                     window=sum(1 for at, _ in room.window if at >= now - QUIET),
                     authors=len({uid for at, uid in room.window if at >= now - QUIET}),
                     messages=[dict(id=r["ids"][0], parent=r["parent"], text=r["text"], uid=r["uid"],
                                    entities=r.get("entities", []), quoteRange=r.get("quote_range"),
                                    label=PEOPLE.get(r["uid"]) or LABELS.get(r["kind"], "Лиза"),
                                    mask=apples.MOODS.get(r["mask"], ("",))[0],
                                    time=datetime.fromtimestamp(r["at"], MOSCOW).strftime("%H:%M"))
                               for r in reversed(rows) if r["ids"]])
        return state
