"""Открытые страницы личной подборки. Черновики /send сюда не попадают."""
from __future__ import annotations

import asyncio
import json

from aiogram.utils.keyboard import InlineKeyboardBuilder

from .. import session_log, userctx
from ..atomic import atomic_write_json
from ..callbacks import remove_buttons
from ..groups.state import token
from ..services import news_day, news_format
from ..services import war_news as news
from .compose import Unavailable


def page(names, rows, start):
    # В узком окне Telegram длинный заголовок на кнопке обрывается.
    day = news.timestamp(rows[0]["date"]).astimezone(news.MSK).strftime("%d.%m.%Y")
    lines = ["Ленты прочитаны · " + ", ".join(names), f"Выбери публикацию за {day}."]
    choices = []
    size = 5
    for i, row in enumerate(rows[start:start + size], start + 1):
        stamp = news.timestamp(row["date"]).astimezone(news.MSK).strftime("%d.%m %H:%M")
        lines.append(f"{i}. {row['title']}")
        choices.append((f"{i} · {row['source']} · {stamp} МСК", "pick", i - 1))
    if start:
        choices.append(("← Назад", "page", start - size))
    if start + size < len(rows):
        choices.append(("Ещё →", "page", start + size))
    choices.extend([("Другой повод", "menu", None), ("Отмена", "cancel", None)])
    return "\n\n".join(lines), choices


class NewsPages:
    def __init__(self, ui):
        self.ui = ui
        self.lock = asyncio.Lock()
        self.jobs = set()
        self.data = None
        self.revision = 0

    @property
    def path(self):
        path = userctx.root_for(self.ui.owner) / ".ucho" / f"news-pages-{self.ui.bot.id}.json"
        if any(p.is_symlink() for p in (path, path.parent, path.parent.parent)):
            raise Unavailable("Подборка недоступна.")
        return path

    def load(self):
        if self.data is None:
            try:
                data = json.loads(self.path.read_text("utf-8"))
                if (isinstance(data, dict) and data.get("bot") == self.ui.bot.id
                        and data.get("owner") == self.ui.owner and isinstance(data["rows"], list) and data["rows"]
                        and isinstance(data["seen"], list) and isinstance(data["names"], list)
                        and isinstance(data["screens"], dict)
                        and all(mid.isdecimal() and int(mid) > 0 and isinstance(key, str)
                                and (type(screen) is int and 0 <= screen < len(data["rows"])
                                     or isinstance(screen, str) and screen.startswith(f"war-{self.ui.bot.id}-"))
                                for mid, (key, screen) in data["screens"].items())):
                    self.data = data
            except (FileNotFoundError, ValueError, KeyError, TypeError):
                pass
            if self.data is None:
                self.data = {}
        return self.data

    def persist(self):
        # Страницы переживают перезапуск, но не продлевают жизнь копиям всех статей.
        headers = [{key: r[key] for key in ("id", "issue", "date", "title", "source") if key in r}
                   for r in self.data["rows"]]
        atomic_write_json(self.path, dict(self.data, rows=headers))

    def cancel(self):
        self.revision += 1
        # У ожидающих выбора тоже есть временные сообщения. Не оставляем
        # их до завершения сетевого запроса по первой статье.
        for task in self.jobs:
            task.cancel()
        self.jobs.clear()

    async def close(self):
        old = self.load()
        self.cancel()
        if old:
            # Сначала закрываем выбор, даже если Telegram не даст убрать разметку.
            atomic_write_json(self.path, {})
            self.data = {}
            for mid in old["screens"]:
                await remove_buttons(self.ui.bot, self.ui.owner, int(mid))

    async def show(self, start=0, *, names=None, rows=None):
        data = self.load()
        if data and rows and data["rows"][0].get("issue") != rows[0]["issue"]:
            await self.close()
            data = self.data
        if not data:
            if not rows:
                return
            self.data = data = dict(bot=self.ui.bot.id, owner=self.ui.owner,
                                    names=names, rows=rows, screens={}, seen=[])
        text, choices = page(data["names"], data["rows"], start)
        await self.post(text, start, choices)

    @staticmethod
    def variants(sid, war):
        choices = [("Ещё вариант", "again", war), ("Другой повод", "menu", None)]
        if "line" in war:
            choices.extend((label, "view", (sid, war, view)) for label, view in news_format.alternatives(war))
        # В сохранённых клавиатурах Telegram номер действия входит в callback.
        choices.append(("Прислать свою", "own", None))
        return choices

    async def post(self, text, screen, choices, *, entities=None, replace=None):
        data = self.data
        key = token()
        builder = InlineKeyboardBuilder()
        for index, (label, _, _) in enumerate(choices):
            builder.button(text=label, callback_data=f"news:{key}:{index}")
        mid = await self.ui.post(text, markup=builder.adjust(2 if isinstance(screen, str) else 1).as_markup(),
                                 entities=entities, replace=replace)
        if mid:
            if data is not self.data:
                await remove_buttons(self.ui.bot, self.ui.owner, mid)
            else:
                if replace and mid != replace:
                    data["screens"].pop(str(replace), None)
                data["screens"][str(mid)] = [key, screen]
                self.persist()
        return mid

    def identify(self, query):
        data = self.load()
        mid = query.message.message_id
        entry = data.get("screens", {}).get(str(mid))
        if not entry:
            return None
        key, screen = entry
        if not query.data.startswith(f"news:{key}:"):
            return None
        if isinstance(screen, str):
            # Одна запись может сменить оформление, сохранив свой ID в Telegram.
            events = session_log.iter_events(strict=True, sessions={screen})
            war = next((e["metadata"]["war"] for e in reversed(events) if e["role"] == "assistant"
                        and e["kind"] == "war" and e["telegram_message_id"] == mid), None)
            if not war:
                raise Unavailable("Не удалось найти исходную запись.")
            choices = self.variants(screen, war)
        else:
            if data["rows"][0].get("issue") != news_day.issue_date().isoformat():
                raise Unavailable("Уже вышла новая подборка. Открой /news заново.")
            _, choices = page(data["names"], data["rows"], screen)
        for index, (_, action, value) in enumerate(choices):
            if query.data == f"news:{key}:{index}":
                if query.id in data["seen"]:
                    return None
                # Повтор того же update не является новым выбором новости.
                data["seen"].append(query.id)
                self.persist()
                if action == "pick":
                    value = data["rows"][value], data["names"]
                return action, value
        return None
