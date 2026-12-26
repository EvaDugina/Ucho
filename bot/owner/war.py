"""Выбор повода /war в личке и в черновике /send. Не продолжает /ask."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

from .. import ratelimit, session_log, userctx
from ..atomic import atomic_write_json
from ..errors import LLMError
from ..groups.state import token
from ..services import war_news as news
from ..services import war_voice as voice
from .access import allowed
from .compose import Unavailable
from .ledger import office, safe, track

MODES = {
    "free": "Без новости",
    "auto": "Лиза выберет",
    "list": "Выбрать новость",
    "own": "Прислать свою",
}


def preference(bot_id, kind=None):
    path = userctx.user_root() / "_war_mode.json"
    if path.is_symlink():
        raise Unavailable("Настройки /war недоступны.")
    try:
        data = json.loads(path.read_text("utf-8"))
    except FileNotFoundError:
        data = {}
    if kind is not None:
        data[str(bot_id)] = kind
        atomic_write_json(path, data)
    return data.get(str(bot_id))


def submitted(message, args=None):
    text = args or message.text or message.caption or ""
    forward = message.forward_origin
    if forward:
        channel = getattr(forward, "chat", None)
        if channel:
            return text, channel.title or "Канал Telegram", forward.date.isoformat()
        return text, "Пересылка из Telegram", ""
    return text, "Материал собеседника", ""


class WarMenu:
    def __init__(self, ui, publisher=None):
        self.ui = ui
        self.publisher = publisher
        self.pending = None
        self.current = None
        self.target = self.parent = None

    def check(self, key):
        service = office(self.ui.bot)
        if (not key or key != self.current or not self.ui.valid()
                or not allowed(self.ui.bot, self.ui.owner, "war")
                or (self.ui.version and service and service.book.epoch)):
            raise Unavailable("Этот выбор /war больше не действует.")
        if self.target:
            pid, version = self.target
            item = self.publisher.book.items.get(pid)
            if (not item or not self.publisher.book.current(item) or item.version != version
                    or item.stage != "draft" or not self.publisher.has(item, "generate")):
                raise Unavailable("Черновик недоступен.")

    def reset(self):
        self.pending = self.current = None

    async def start(self, message=None, args=None, *, target=None):
        self.reset()
        key = self.current = token()
        self.target = target
        self.parent = None
        self.check(key)
        if message:
            parent = message.reply_to_message
            if parent or args:
                if parent and parent.chat.id != self.ui.owner:
                    raise Unavailable("Нужна цитата из этой переписки.")
                if parent and not args:
                    self.parent = parent.message_id
                return await self.act(key, "input", submitted(message if args else parent, args))
            kind = preference(self.ui.bot.id)
            if kind in MODES:
                return await self.act(key, kind)
        await self.menu(key)

    async def menu(self, key):
        self.check(key)
        self.pending = None
        await self.ui.post("О войне · Выбери повод", *[
            (label, self.act, key, kind) for kind, label in MODES.items()
        ], ("Отмена", self.act, key, "cancel"), widths=(2, 2, 1))

    async def accept(self, message, reply=False):
        key = self.pending
        self.pending = None
        if reply and not self.target:
            self.parent = message.message_id
        await self.act(key, "input", submitted(message))

    async def page(self, key, names, rows, start):
        # В узком окне Telegram длинный заголовок на кнопке обрывается.
        lines = ["Ленты прочитаны · " + ", ".join(names), "Выбери публикацию за последние 24 часа."]
        actions = []
        size = 5
        for i, row in enumerate(rows[start:start + size], start + 1):
            stamp = news.timestamp(row["date"]).astimezone(news.MSK).strftime("%d.%m %H:%M")
            lines.append(f"{i}. {row['title']}")
            actions.append((f"{i} · {row['source']} · {stamp} МСК", self.act, key, "pick", (row, names)))
        if start:
            actions.append(("← Назад", self.act, key, "page", (names, rows, start - size)))
        if start + size < len(rows):
            actions.append(("Ещё →", self.act, key, "page", (names, rows, start + size)))
        await self.ui.post("\n\n".join(lines), *actions, ("Другой повод", self.act, key, "menu"),
                           ("Отмена", self.act, key, "cancel"))

    async def act(self, key, action, arg=None):
        self.check(key)
        # Одна операция на экран. Ответ от предыдущей загрузки не оживляет старый выбор.
        key = self.current = token()
        self.pending = None
        if action == "cancel":
            self.reset()
            if self.target:
                await self.publisher.act(*self.target, "cancel")
            else:
                await self.ui.post("Выбор отменён.")
            return
        if action == "menu":
            self.parent = None
            return await self.menu(key)
        if action == "page":
            return await self.page(key, *arg)
        if not self.target and action in MODES:
            preference(self.ui.bot.id, action)
        if action == "own":
            self.pending = key
            await self.ui.post("Пришли следующим сообщением текст, пересылку или ссылку на статью. "
                               "Можно также ответить командой /war на исходное сообщение в личке.",
                               ("Другой повод", self.act, key, "menu"),
                               ("Отмена", self.act, key, "cancel"))
            return
        try:
            with track(self.ui.bot, "/war", self.ui.version is None):
                await self.prepare(key, action, arg)
        except (news.Unreadable, LLMError) as exc:
            self.check(key)
            notice = ("Не удалось получить ответ модели." if isinstance(exc, LLMError) else
                      "Не удалось прочитать достаточно сведений о событии. Запись не создана.")
            await self.ui.post(notice, ("Другой повод", self.act, key, "menu"),
                               ("Отмена", self.act, key, "cancel"))

    async def prepare(self, key, action, arg):
        sid = f"war-{self.ui.bot.id}-{key}"
        user_text = arg[0] if action == "input" else "/war"
        session_log.append_required(session_id=sid, role="user", kind="war", text=user_text)
        war = {}
        if action in {"auto", "list"}:
            names, rows = await news.collect()
            self.check(key)
            header = "Ленты прочитаны · " + (", ".join(names) or "нет доступных")
            if not rows:
                return await self.ui.post(header + "\nЗа последние сутки нет доступных новостей о войне.",
                                          ("Повторить", self.act, key, action),
                                          ("Другой повод", self.act, key, "menu"))
            if action == "list":
                return await self.page(key, names, rows, 0)
            materials = await news.candidates(rows)
            war = {"kind": "auto", "feeds": names}
        elif action == "input":
            materials = [await news.manual(*arg)]
            war = {"kind": "own"}
        elif action == "pick":
            row, names = arg
            if news.timestamp(row["date"]) < datetime.now(timezone.utc) - timedelta(days=1):
                raise news.Unreadable
            materials = [await news.read(row)]
            war = {"kind": "list", "feeds": names}
        elif action == "again":
            war = arg
        elif action == "free":
            war = {"kind": "free"}
        else:
            raise Unavailable("Выбери режим /war.")
        self.check(key)
        if action not in {"free", "again"}:
            async with ratelimit.public(uid=self.ui.owner):
                war["material"] = await voice.choose(materials)
            self.check(key)
        if self.target:
            return await self.publisher.act(*self.target, "occasion", war)
        async with ratelimit.public(uid=self.ui.owner):
            text = await voice.personal(war)
        self.check(key)
        details = voice.preview(war)
        mid = await self.ui.post(text + ("\n\n" + details if details else ""),
                                 ("Ещё вариант", self.act, key, "again", war),
                                 ("Другой повод", self.act, key, "menu"), widths=(2,), parent=self.parent,
                                 require_parent=True)
        if mid:
            session_log.append_required(session_id=sid, role="assistant", kind="war", text=text,
                                        message_id=mid, metadata={"mode": "war", "war": war})
            if service := office(self.ui.bot):
                safe(service.book.private, self.ui.owner, mid, "sent", command="/war", size=len(text))
