"""Образы меняет только владелец. Карточка привязана к приглашению и версии настройки."""
from __future__ import annotations

from .. import lisa_mode
from ..groups.channels import Channel
from .compose import Unavailable


def toggle(active):
    return "Выключить военное положение" if active else "Включить военное положение"


def name(room):
    prefix = "Канал" if isinstance(room, Channel) else "Беседа"
    return f"{prefix} · {room.title[:32]} · {room.chat}"


class Modes:
    def __init__(self, admin):
        self.admin = admin
        self.ui = admin.ui
        self.runtime = admin.runtime

    async def menu(self):
        self.admin.require_owner()
        active, version = lisa_mode.state()
        entries = [(toggle(active) + " в ЛС", self.change, None, version, not active)]
        if self.runtime:
            rooms = [r for registry in (self.runtime.rooms, self.runtime.channels)
                     for r in registry.values() if r.stage == "active"]
            modes = lisa_mode.modes(r.chat for r in rooms)
            entries.extend((name(r) + " · " + lisa_mode.label(modes[r.chat]), self.card, r)
                           for r in rooms)
        title = (f"Все личные диалоги · {lisa_mode.label(active)}\n"
                 "Выбери беседу или канал, чтобы изменить только его образ. "
                 "Начатые ответы и готовые тексты сохраняются. Новости — /news.")
        if self.runtime:
            title += "\nПодключить канал можно через /admin."
        await self.ui.listing(title, entries)

    def validate(self, room):
        self.admin.require_owner()
        registry = self.runtime.channels if isinstance(room, Channel) else self.runtime.rooms
        if (registry.get(room.chat) is not room or room.stage != "active"
                or not self.runtime.store.permits(room)):
            raise Unavailable("Подключение изменилось. Открой /war заново.")

    async def card(self, room):
        self.validate(room)
        active, version = lisa_mode.state(room.chat)
        await self.ui.post(f"{name(room)}\nОбраз Лизы · {lisa_mode.label(active)}",
                           (toggle(active), self.change, room, version, not active),
                           ("Все режимы", self.menu))

    async def change(self, room, version, enabled):
        self.admin.require_owner()
        if room:
            self.validate(room)
        if not lisa_mode.change(enabled, version, room.chat if room else None):
            await self.ui.post("Режим уже изменился. Показываю текущую настройку.")
        await (self.card(room) if room else self.menu())
