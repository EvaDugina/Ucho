"""Каналы владельца. Выбор в Telegram сообщает ID, но сам по себе не даёт доступ."""
from __future__ import annotations

import secrets

from aiogram.exceptions import TelegramAPIError
from aiogram.types import (
    KeyboardButton,
    KeyboardButtonRequestChat,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
)

from .. import config
from ..groups import channel_history, channels
from ..groups.delivery import member
from .compose import Unavailable


class ChannelPanel:
    def __init__(self, admin):
        self.admin = admin
        self.ui = admin.ui
        self.runtime = admin.runtime
        self.request = None

    def validate(self, channel, stage=None, revision=None):
        self.admin.require_owner()
        if (self.runtime.channels.get(channel.chat) is not channel
                or not self.runtime.store.permits(channel)
                or channel.stage not in {"pending", "active"}
                or (stage and channel.stage != stage)
                or (revision is not None and channel.revision != revision)):
            raise Unavailable("Состояние канала изменилось. Открой /admin заново.")

    async def menu(self):
        self.admin.require_owner()
        entries = []
        for channel in self.runtime.channels.values():
            if channel.stage in {"pending", "active"}:
                label = "Ожидает решения" if channel.stage == "pending" else (
                    "На паузе" if channel.paused else "Вручную")
                entries.append((f"📢 {channel.title[:32]} · {label}", self.card, channel))
        await self.ui.listing("Каналы · только ручная публикация", entries,
                              footer=[("Подключить канал", self.pick), ("Назад", self.admin.home)])

    async def pick(self):
        self.admin.require_owner()
        self.request = secrets.randbelow(2**31)
        button = KeyboardButton(text="Выбрать канал", request_chat=KeyboardButtonRequestChat(
            request_id=self.request, chat_is_channel=True))
        await self.ui.post(
            "Выбери канал, куда уже добавлена Лиза. Удалять её или публиковать пробный пост не нужно. "
            "Если канала нет в списке, пришли /admin @имя_канала или /admin -100… с его ID. "
            "Для отмены открой /admin.",
            markup=ReplyKeyboardMarkup(keyboard=[[button]], resize_keyboard=True, one_time_keyboard=True))

    async def cancel_pick(self):
        if self.request is not None:
            self.request = None
            await self.ui.post("Выбор канала закрыт.", markup=ReplyKeyboardRemove())

    async def shared(self, data):
        self.admin.require_owner()
        if data.request_id != self.request:
            return
        self.request = None
        await self.ui.post("Проверяю канал и права Лизы.", markup=ReplyKeyboardRemove())
        await self.find(data.chat_id)

    async def find(self, address):
        self.admin.require_owner()
        try:
            chat = await self.ui.bot.get_chat(address)
            if chat.type != "channel" or getattr(chat, "is_direct_messages", False):
                raise Unavailable("Выбери канал Telegram.")
            channel = await channels.discover(self.runtime, chat, manual=True)
        except TelegramAPIError as exc:
            raise Unavailable("Канал недоступен. Проверь адрес и участие Лизы.") from exc
        if not channel:
            raise Unavailable("Не удалось подтвердить участие Лизы. Проверь её права в канале.")
        await self.card(channel)

    async def notify(self, channel):
        if channel.stage != "pending" or channel.notified or self.runtime.replaying:
            return
        await self.card(channel)

    async def resume(self):
        # В очереди Telegram после приглашения может оказаться и выход.
        for channel in list(self.runtime.channels.values()):
            try:
                await self.notify(channel)
            except (TelegramAPIError, TimeoutError, Unavailable, OSError):
                # Даже при недоступности лички решение остаётся в /admin.
                continue

    async def card(self, channel):
        self.validate(channel)
        revision = channel.revision
        if channel.stage == "pending":
            await self.ui.post(
                f"📢 {channel.title} · {channel.chat}\nПодключить канал? Писать туда буду только по твоей команде. "
                "Чтение постов включается отдельно.",
                ("Подключить канал", self.decide, channel, revision, True),
                ("Не ходи", self.decide, channel, revision, False))
            if channel.stage == "pending" and not channel.notified:
                channel.notified = True
                channel.save(self.runtime.store)
            return
        lines = ["На паузе" if channel.paused else "Публикации только через /send"]
        actions = []
        try:
            async with self.runtime.locks[channel.chat]:
                self.validate(channel, "active", revision)
                writable = await channels.check(self.runtime, channel)
                self.validate(channel, "active")
        except TelegramAPIError:
            writable = False
        lines.insert(0, f"📢 {channel.title} · {channel.chat}")
        if not writable:
            lines.append("Проверь, что Лиза администратор с правом «Публикация сообщений».")
            actions.append(("Проверить права", self.card, channel))
        elif channel.available:
            actions.append(("Отправить сообщение", self.admin.publisher.begin, channel.invite))
        enabled = bool(channel.grants)
        lines.append("История автора · " + ("включена" if enabled else "выключена"))
        actions.extend([
            ("Отозвать согласие" if enabled else "Включить историю", self.terms, channel, channel.revision),
            ("Возобновить" if channel.paused else "На паузе", self.pause, channel, channel.revision),
            ("Покинуть канал", self.leave_prompt, channel, channel.revision),
            ("Все каналы", self.menu),
        ])
        await self.ui.post("\n".join(lines), *actions)

    async def decide(self, channel, revision, accept):
        async with self.runtime.locks[channel.chat]:
            self.validate(channel, "pending", revision)
            if accept:
                if not await channels.check(self.runtime, channel, writing=False):
                    raise Unavailable("Не удалось подтвердить участие Лизы.")
                self.validate(channel, "pending", revision)
                channel.stage = "active"
                channel.revision += 1
                channel.save(self.runtime.store)
            else:
                await self.ui.bot.leave_chat(channel.chat)
                channels.close(self.runtime, channel)
        await (self.card(channel) if accept else self.menu())

    async def terms(self, channel, revision):
        self.validate(channel, "active", revision)
        if channel.grants:
            text = ("Удалить сохранённые тексты автора и отменить зависящие от них черновики? "
                    "Публикации в Telegram останутся.")
            label = "Отозвать и удалить"
        else:
            text = (
                "Разреши сохранять новые авторские тексты и подписи в этом канале до отзыва. "
                "Для подготовки и правки постов в /send выбранные записи передаются дословно "
                f"в {config.LLM_PROVIDER_NAME}. Медиа и комментарии не передаются.\n\n"
                "Подтверди, только если ты единственный автор. Если авторы изменятся, отключи историю. "
                "Удаление поста в Telegram не очищает архив. В карточке канала можно отозвать согласие "
                "и удалить все сохранённые тексты автора.")
            label = "Я единственный автор, разрешаю"
        await self.ui.post(f"«{channel.title}»\n{text}", (label, self.history, channel, revision),
                           ("Назад", self.card, channel))

    async def history(self, channel, revision):
        async with self.runtime.locks[channel.chat]:
            self.validate(channel, "active", revision)
            if channel.grants:
                channel_history.revoke(self.runtime.store, channel)
            else:
                status = await self.ui.bot.get_chat_member(channel.chat, self.ui.owner)
                if not member(status) or not await channels.check(self.runtime, channel, writing=False):
                    raise Unavailable("Не удалось подтвердить участие в канале.")
                self.validate(channel, "active", revision)
                channel_history.enable(self.runtime.store, channel, self.runtime.now())
        await self.card(channel)

    async def pause(self, channel, revision):
        async with self.runtime.locks[channel.chat]:
            self.validate(channel, "active", revision)
            channel.paused = not channel.paused
            channel.publication_epoch = ""
            channel.revision += 1
            channel.save(self.runtime.store)
        await self.card(channel)

    async def leave_prompt(self, channel, revision):
        self.validate(channel, "active", revision)
        await self.ui.post(f"Выйти из канала «{channel.title}» и удалить сохранённую историю автора?",
                           ("Выйти", self.leave, channel, revision), ("Отмена", self.card, channel))

    async def leave(self, channel, revision):
        async with self.runtime.locks[channel.chat]:
            self.validate(channel, "active", revision)
            await self.ui.bot.leave_chat(channel.chat)
            channels.close(self.runtime, channel)
        await self.menu()
