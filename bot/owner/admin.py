"""Карточки групп и очередь решений не содержат текстов переписки."""
from __future__ import annotations

import logging
import sqlite3

from .. import config
from ..callbacks import remove_buttons
from ..groups import consent, delivery
from ..groups.state import token
from ..services import dialogue_pause
from . import compose, health
from .access import allowed, profile
from .channel_panel import ChannelPanel
from .compose import Unavailable
from .dashboard import Dashboard
from .ledger import span
from .reports import Report
from .service import Service
from .team import Team
from .war import WarMenu

MODES = {"active": "Активна", "quiet": "Без инициативы", "paused": "На паузе"}
STAGES = {"pending": "Приглашение", "approved": "Знакомство", "uncertain": "Проверить знакомство",
          "leaving": "Выходит", "left": "Вышла"}


class Admin(Dashboard):
    def __init__(self, ui, runtime, publisher, shared=None):
        self.ui = ui
        self.runtime = runtime
        self.publisher = publisher
        self.war = publisher.war if publisher else WarMenu(ui)
        self.inputs = {}
        self.team = None
        self.channels = ChannelPanel(self) if self.chief and runtime else None
        if shared:
            self.service = shared
            return
        try:
            self.service = Service(ui, runtime)
            self.service.publisher = publisher
            self.team = Team(self)
        except (OSError, ValueError, sqlite3.Error) as exc:
            logging.getLogger(__name__).error("Учёт недоступен: %s", type(exc).__name__)
            self.service = None
            if runtime:
                runtime.admin_unavailable = True

    @property
    def chief(self):
        return self.ui.owner == config.OWNER_TELEGRAM_ID

    def can(self, key, chat=None):
        return allowed(self.ui.bot, self.ui.owner, key, chat)

    def visible(self, room):
        if self.chief:
            return True
        grant = self.service.directory.get(self.ui.owner)
        return bool(grant and room.stage == "active" and grant.role_at(room.chat))

    def rooms(self):
        return [r for r in self.runtime.rooms.values() if r.stage != "left" and self.visible(r)]

    async def status(self):
        book = self.publisher.book if self.publisher else None
        await self.panel("🩺 Диагностика · прежние счётчики\n"+health.summary(self.runtime, book), ("Назад", self.home))

    def lookup(self, invite):
        room = self.runtime.room_for(invite)
        if not room or room.stage == "left" or not self.visible(room):
            raise Unavailable("Приглашение больше не действует.")
        return room

    async def list_rooms(self, modes=False):
        entries = []
        for room in self.rooms():
            if modes and (room.stage != "active" or not self.can("mode", room.chat)):
                continue
            stage = STAGES.get(room.stage, MODES[room.presence])
            entries.append((f"{room.title[:30]} · {room.chat} · {stage}", self.card, room.invite))
        await self.ui.listing("Выбери беседу." if entries else "Бесед пока нет.", entries,
                              footer=[("Назад", self.home)])

    async def card(self, invite):
        room = self.lookup(invite)
        if room.stage != "active":
            await self.panel(f"«{room.title}» · {STAGES[room.stage]}",
                               ("Требуют решения", self.queue), ("Назад", self.home))
            return
        member = await compose.participates(self.runtime, room, self.ui.owner)
        text = [f"«{room.title}» · {room.chat} · {MODES[room.presence]}",
                "Лиза · " + ("администратор" if room.admin else "участник"),
                "Твоё участие " + ("подтверждено" if member else "не подтверждено · без истории и Reply")]
        if self.service and self.can("stats"):
            grant = profile(self.ui.bot, self.ui.owner)
            if self.chief or grant:
                text.append(Report(self.service.book, *span(self.service.book.now()), grant=grant).card(room))
        if room.last_failure:
            text.append("Последний сбой · " + room.last_failure["reason"])
        actions = []
        if room.available:
            if (self.can("generate", room.chat)
                    and (self.can("publish", room.chat) or self.can("submit", room.chat))):
                actions.append(("Отправить сообщение", self.publisher.begin, invite))
        else:
            text.append("Приём сообщений и публикации остановлены.")
        actions.extend((title, self.mode, invite, room.revision, mode)
                       for mode, title in MODES.items() if mode != room.presence and self.can("mode", room.chat))
        if self.chief:
            actions.append(("Покинуть беседу", self.confirm_leave, invite, room.revision))
        await self.panel("\n".join(text), *actions, ("Назад", self.home))

    async def mode(self, invite, revision, mode):
        room = self.lookup(invite)
        async with self.runtime.locks[room.chat]:
            if not self.can("mode", room.chat):
                raise Unavailable("Нет права менять режим.")
            if self.lookup(invite).stage == "active" and room.revision == revision:
                self.runtime.interrupt(room, automatic_only=mode != "paused")
                if mode == "paused":
                    consent.forget(self.runtime, room.chat)
                room.change_presence(mode, self.runtime.now())
                if self.service:
                    if mode == "paused":
                        self.service.away.pause(room)
                    self.service.book.visibility(room, False)
                self.runtime.store.save(room)
        await self.card(invite)

    async def confirm_leave(self, invite, revision):
        self.require_owner()
        room = self.lookup(invite)
        if room.stage != "active" or room.revision != revision:
            return await self.card(invite)
        await self.ui.post(f"Выйти из беседы «{room.title}» · {room.chat}?\n\nДля возврата нужно новое приглашение.",
                           ("Выйти", self.leave, invite, revision), ("Отмена", self.card, invite), formatted=True)

    async def leave(self, invite, revision):
        self.require_owner()
        room = self.lookup(invite)
        async with self.runtime.locks[room.chat]:
            if self.lookup(invite).stage != "active" or room.revision != revision:
                return await self.card(invite)
            consent.forget(self.runtime, room.chat)
            self.runtime.interrupt(room)
            room.stage = "leaving"
            room.publication_epoch = ""
            room.revision += 1
            room.retry_at = 0
            room.replies.clear()
            room.clear_activity()
            self.runtime.store.save(room)
            self.runtime.enqueue(room)
        await self.ui.post("Запрошен выход из беседы.", ("Беседы", self.list_rooms))

    async def queue(self):
        entries = self.publisher.pending() if self.publisher else []
        if not self.chief:
            return await self.ui.listing("Требуют решения" if entries else "Ожидающих решений нет.", entries,
                                         footer=[("Назад", self.home)])
        if self.team:
            entries += [(("Сверить после восстановления · " if key.startswith("restore-") else "Назначение · ") + g.name, self.team.pending, key)
                        for key, g in self.team.directory.pending().items() if g.uid]
        entries.extend((f"Диалог {uid} · приостановлен", self.review_dialogue, uid)
                       for uid in dialogue_pause.active(self.ui.bot.id))
        if self.service and self.service.uncertain():
            entries.append(("⚠️ Служебные доставки", self.inspect))
        if self.channels:
            entries.extend((f"📢 Подключить · {c.title[:32]} · {c.chat}", self.channels.card, c)
                           for c in self.runtime.channels.values() if c.stage == "pending")
        for room in self.rooms() if self.runtime else []:
            if room.stage in {"pending", "uncertain"}:
                label = STAGES[room.stage]
                entries.append((f"{label} · {room.title[:32]} · {room.chat}", self.remind, room.invite, room.attempt))
            for nonce in room.unconfirmed:
                entries.append((f"Проверить часть · {room.title[:32]} · {room.chat}", self.remind, room.invite, nonce))
        await self.ui.listing("Требуют решения" if entries else "Ожидающих решений нет.", entries,
                              footer=[("Назад", self.home)])

    async def review_dialogue(self, uid, expected=None):
        self.require_owner()
        if expected is None:
            incident = dialogue_pause.incident_id(self.ui.bot.id, uid)
            if not incident:
                return await self.ui.post("Этот инцидент уже закрыт.")
            return await self.ui.post(
                f"Диалог {uid}. Сначала восстанови журнал и состояние, сверь права и спорные отправки. "
                "После проверки сохранённые сообщения будут разобраны как за время простоя.",
                ("Данные сверены · продолжить", self.review_dialogue, uid, incident), ("Назад", self.queue))
        try:
            ok = await dialogue_pause.reopen(self.ui.bot, uid, expected=expected)
        except (*dialogue_pause.STATE_ERRORS, sqlite3.Error):
            ok = False
        await self.ui.post("Диалог возобновлён." if ok else "Не удалось подтвердить готовность диалога.")

    async def remind(self, invite, nonce):
        self.require_owner()
        room = self.lookup(invite)
        async with self.runtime.locks[room.chat]:
            self.lookup(invite)
            if room.attempt == nonce and room.stage in {"pending", "uncertain"}:
                old = room.request_id if room.stage == "pending" else room.notice_id
                room.request_id = room.notice_id = 0
                room.attempt = token()
                await delivery.notify(self.ui.bot, self.runtime.store, room)
            elif nonce in room.unconfirmed:
                old = room.unconfirmed[nonce].pop("notice_id", None)
                await delivery.notify_delivery(self.ui.bot, self.runtime.store, room)
            else:
                raise Unavailable("Решение уже принято.")
        if old:
            await remove_buttons(self.ui.bot, self.ui.owner, old)
