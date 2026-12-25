"""Одноразовые кнопки. В Telegram уходит только ключ экрана и номер действия."""
from __future__ import annotations

from collections import OrderedDict

from aiogram.types import ForceReply, InlineKeyboardButton, InlineKeyboardMarkup, ReplyParameters

from .. import config
from ..groups.state import token
from ..services.session_messages import pre_entity, split_for_telegram


class Panels:
    def __init__(self, bot, store):
        self.bot = bot
        self.store = store
        self.screens = OrderedDict()
        self.owner = config.OWNER_TELEGRAM_ID

    async def post(self, text, *actions, poem=False, reply=False, width=1, parent=None):
        key = token()
        keyboard = ForceReply(selective=True) if reply else None
        if actions:
            buttons = [InlineKeyboardButton(text=action[0], callback_data=f"own:{key}:{i}")
                       for i, action in enumerate(actions)]
            keyboard = InlineKeyboardMarkup(inline_keyboard=[
                buttons[i:i + width] for i in range(0, len(buttons), width)
            ])
        parts = split_for_telegram(text)
        for i, part in enumerate(parts):
            sent = await self.bot.send_message(self.owner, part, parse_mode=None,
                                               reply_parameters=ReplyParameters(
                                                   message_id=parent, allow_sending_without_reply=True
                                               ) if parent else None,
                                               entities=[pre_entity(part)] if poem else None,
                                               reply_markup=keyboard if i == len(parts) - 1 else None)
            if self.store:
                self.store.remember_service(self.owner, sent.message_id)
        if actions:
            self.screens[key] = sent.message_id, actions
            while len(self.screens) > 96:
                self.screens.popitem(last=False)
        return sent.message_id

    def consume(self, query):
        fields = query.data.split(":")
        if len(fields) != 3 or not fields[2].isascii() or not fields[2].isdecimal() or len(fields[2]) > 3:
            return None
        _, key, number = fields
        mid, actions = self.screens.get(key, (None, ()))
        if query.message.message_id != mid or int(number) >= len(actions):
            return None
        del self.screens[key]
        return actions[int(number)]

    async def listing(self, title, entries, page=0, footer=(), parent=None):
        # Для длинного списка каждая страница повторно строится с актуальными данными
        # при выборе конкретной беседы. Сами кнопки хранят исходное приглашение.
        start = page * 8
        actions = list(entries[start:start + 8])
        if page:
            actions.append(("← Назад", self.listing, title, entries, page - 1, footer, parent))
        if start + 8 < len(entries):
            actions.append(("Ещё →", self.listing, title, entries, page + 1, footer, parent))
        await self.post(title, *actions, *footer, parent=parent)
