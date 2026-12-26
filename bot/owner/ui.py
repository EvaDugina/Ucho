"""Одноразовые кнопки. В Telegram уходит только ключ экрана и номер действия."""
from __future__ import annotations

from collections import OrderedDict

from aiogram.exceptions import TelegramBadRequest
from aiogram.types import ForceReply, MessageEntity, ReplyParameters
from aiogram.utils.keyboard import InlineKeyboardBuilder

from .. import config
from ..groups.state import token
from ..services.session_messages import pre_entity, split_for_telegram


def headings(text):
    entities = []
    pos = 0
    for line in text.splitlines(keepends=True):
        title = line.rstrip().split(" · ", 1)[0]
        if title and (not pos or ord(title[0]) > 8192):
            entities.append(MessageEntity(type="bold", offset=pos, length=len(title.encode("utf-16-le"))//2))
        pos += len(line.encode("utf-16-le"))//2
    return entities


class Panels:
    def __init__(self, bot, store, uid=None):
        self.bot = bot
        self.store = store
        self.screens = OrderedDict()
        self.owner = uid or config.OWNER_TELEGRAM_ID
        self.version = None

    def valid(self):
        if self.version is None:
            return True
        from .access import profile
        grant = profile(self.bot, self.owner)
        return bool(grant and grant.version == self.version)

    async def post(self, text, *actions, poem=False, reply=False, widths=(1,), parent=None, replace=None,
                   formatted=False, markup=None, require_parent=False):
        if not self.valid():
            return None
        key = token()
        # В личке у запроса правки нет ни упоминания, ни исходного сообщения владельца для selective.
        keyboard = ForceReply() if reply else markup
        if actions:
            builder = InlineKeyboardBuilder()
            for i, action in enumerate(actions):
                builder.button(text=action[0], callback_data=f"own:{key}:{i}")
            keyboard = builder.adjust(*widths).as_markup()
        parts = split_for_telegram(text)
        if replace and len(parts) == 1:
            try:
                await self.bot.edit_message_text(text, chat_id=self.owner, message_id=replace,
                                                 parse_mode=None, reply_markup=keyboard,
                                                 **({"entities": headings(text)} if formatted else {}))
            except TelegramBadRequest:
                # Старый экран мог быть удалён. Открываем новый с одноразовыми кнопками.
                pass
            else:
                self._remember(key, replace, actions)
                return replace
        for i, part in enumerate(parts):
            if not self.valid():
                return None
            sent = await self.bot.send_message(self.owner, part, parse_mode=None,
                                               reply_parameters=ReplyParameters(
                                                   message_id=parent, allow_sending_without_reply=not require_parent
                                               ) if parent else None,
                                               entities=[pre_entity(part)] if poem else headings(part) if formatted else None,
                                               reply_markup=keyboard if i == len(parts) - 1 else None)
            if self.store:
                self.store.remember_service(self.owner, sent.message_id)
        if actions:
            self._remember(key, sent.message_id, actions)
        return sent.message_id

    def _remember(self, key, mid, actions):
        self.screens[key] = mid, actions
        while len(self.screens) > 96:
            self.screens.popitem(last=False)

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
