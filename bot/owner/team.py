"""Только владелец назначает людей. Ссылка резервирует кандидата до подтверждения."""

from __future__ import annotations

import secrets
from copy import deepcopy

from aiogram.types import (
    KeyboardButton,
    KeyboardButtonRequestUsers,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
)

from .. import commands, config
from ..groups.state import token
from .access import GLOBAL, LOCAL, ROLES, TOPICS, Grant
from .compose import Unavailable


def person(user):
    name = " ".join(filter(None, [user.first_name, user.last_name])) or str(user.user_id)
    return " ".join(name.split())[:60] + (f" · @{user.username}" if user.username else "")


class Team:
    def __init__(self, admin):
        self.admin = admin
        self.ui = admin.ui
        self.directory = admin.service.directory
        self.request = None
        self.screen = None

    def guard(self):
        if self.ui.owner != config.OWNER_TELEGRAM_ID:
            raise Unavailable("Только для владельца.")

    def rooms(self):
        runtime = self.admin.runtime
        return list(runtime.rooms.values()) if runtime else []

    async def home(self):
        self.guard()
        await self.ui.close("team")
        self.screen = self.request = None
        entries = [("➕ Добавить администратора", self.add)]
        for grant in self.directory.all():
            count = sum(bool(r) for r in grant.rooms.values())
            entries.append((f"{grant.name} · {ROLES[grant.role]} · {count}", self.open, grant.uid))
        for key, grant in self.directory.pending().items():
            entries.append((f"⏳ {grant.name} · {ROLES[grant.role]}", self.pending, key))
        await self.ui.listing(
            "👥 Администраторы · роли и приглашения", entries, footer=[("Назад", self.admin.home)]
        )

    async def add(self):
        self.guard()
        await self.ui.post(
            "Как добавить администратора?",
            ("👤 Выбрать пользователя", self.pick),
            ("🔗 Одноразовая ссылка", self.open, 0),
            ("Назад", self.home),
        )

    async def pick(self):
        self.guard()
        self.request = secrets.randbelow(2**31)
        button = KeyboardButton(
            text="Выбрать пользователя",
            request_users=KeyboardButtonRequestUsers(
                request_id=self.request,
                user_is_bot=False,
                max_quantity=1,
                request_name=True,
                request_username=True,
            ),
        )
        await self.ui.post(
            "Выбери одного человека в Telegram. Для отмены открой /admin.",
            markup=ReplyKeyboardMarkup(
                keyboard=[[button]], resize_keyboard=True, one_time_keyboard=True
            ),
        )

    async def shared(self, data):
        self.guard()
        if data.request_id != self.request or len(data.users) != 1:
            return
        self.request = None
        user = data.users[0]
        await self.ui.post("Проверь кандидата и разрешения.", markup=ReplyKeyboardRemove())
        if user.user_id in {self.ui.owner, self.ui.bot.id} or user.user_id <= 0:
            raise Unavailable("Этому аккаунту нельзя назначить роль.")
        await self.open(user.user_id, person(user))

    async def open(self, uid, name=None):
        self.guard()
        profile = self.directory.get(uid)
        self.existing = bool(profile)
        if not profile and uid and not name:
            raise Unavailable("Назначение уже удалено.")
        self.draft = profile or Grant(
            uid, name or "Приглашение", rooms={str(r.chat): "" for r in self.rooms()}
        )
        await self.show()

    async def show(self, section="main", chat=None, page=0):
        self.guard()
        await self.ui.close("team")
        g = self.draft
        self.screen = token()
        buttons = []

        def button(label, action, *args):
            buttons.append((label, self.action, self.screen, action, *args))

        body = [f"👤 {g.name}" + (f" · ID {g.uid}" if g.uid else ""), ROLES[g.role]]
        if section == "main":
            body.append(f"💬 Назначено бесед · {sum(bool(r) for r in g.rooms.values())}")
            button("🎭 Изменить роль", "show", "roles")
            button("💬 Беседы", "show", "rooms")
            button("🔑 Права в беседах", "show", "local")
            button("📊 Отчёты и личные команды", "show", "global")
            button("🔔 Уведомления", "show", "topics")
            button("Проверить назначение", "show", "confirm")
            if self.existing:
                button("🗑 Удалить администратора", "show", "delete")
        elif section == "roles":
            for key, title in ROLES.items():
                button(title, "role", key)
        elif section == "rooms":
            rooms = self.rooms()
            body.append(
                "Общая роль действует в отмеченных беседах. В каждой можно задать исключения."
            )
            button("Все текущие беседы", "all", "*")
            button("Снять все назначения", "all", "")
            button(("✅" if g.future else "▫️") + " Новые беседы автоматически", "future")
            for room in rooms[page : page + 8]:
                role = g.role_at(room.chat)
                button(
                    f"{room.title[:30]} · {ROLES.get(role, 'Нет доступа')}",
                    "show",
                    "room",
                    str(room.chat),
                    page,
                )
            if page:
                button("←", "show", "rooms", None, page - 8)
            if len(rooms) > page + 8:
                button("→", "show", "rooms", None, page + 8)
        elif section == "room":
            room = next((r for r in self.rooms() if str(r.chat) == chat), None)
            if not room:
                raise Unavailable("Беседа недоступна.")
            body.append(f"{room.title} · {chat} · {ROLES.get(g.role_at(chat), 'Нет доступа')}")
            for key, label in {"*": "Общая роль", **ROLES, "": "Нет доступа"}.items():
                button(
                    ("✓ " if g.rooms.get(chat) == key else "") + label, "assign", chat, key, page
                )
            if g.role_at(chat):
                button("🔑 Права в этой беседе", "show", "local", chat, page)
            button("К беседам", "show", "rooms", None, page)
        elif section in {"global", "local", "topics"}:
            labels = {"global": GLOBAL, "local": LOCAL, "topics": TOPICS}[section]
            sample = deepcopy(g)
            if chat is None:
                sample.rooms["*"] = "*"
            if section == "topics":
                body.append("Разрешённые категории. Подписки каждый настраивает сам.")
            if section == "local":
                body.append(
                    "Индивидуальные изменения отмечены знаком •. У настроек беседы высший приоритет."
                )
            for k, label in labels.items():
                value = sample.allows(k, chat or "*")
                key = "alert:" + k if section == "topics" else k
                override = key in (g.overrides.get(chat, {}) if chat else g.options)
                button(
                    ("✅ " if value else "▫️ ") + label + (" •" if override else ""),
                    "toggle",
                    section,
                    chat,
                    page,
                    key,
                    not value,
                )
            button("Сбросить изменения раздела", "reset", section, chat, page)
            if chat:
                button("К беседе", "show", "room", chat, page)
        elif section == "confirm":
            body = self.details(g)
            button(
                "✅ Сохранить"
                if self.existing
                else "✅ Назначить"
                if g.uid
                else "🔗 Создать ссылку",
                "save",
            )
        elif section == "delete":
            body.append("Снять все административные права? Личный диалог сохранится.")
            button("Да, удалить", "remove")
        if section != "main":
            button("К карточке", "show")
        buttons.append(("К списку", self.home))
        await self.ui.post("\n".join(body), *buttons, formatted=True, scope="team")

    def details(self, g):
        # Пока ссылка ждала кандидата, бот мог вступить в новые беседы.
        g = deepcopy(g)
        self.directory.fill(g)
        lines = [
            f"👤 {g.name} · ID {g.uid}" if g.uid else "🔗 Одноразовая ссылка",
            ROLES[g.role],
            "Новые беседы · " + ("автоматически" if g.future else "вручную"),
            "📊 "
            + (", ".join(label for key, label in GLOBAL.items() if g.allows(key)) or "Нет прав"),
            "🔔 "
            + (
                ", ".join(label for key, label in TOPICS.items() if g.subscribed(key))
                or "Нет подписок"
            ),
        ]
        if g.future:
            g.rooms["*"] = "*"
            rights = ", ".join(label for key, label in LOCAL.items() if g.allows(key, "*"))
            lines.append("В новых беседах · " + (rights or "Только просмотр"))
            del g.rooms["*"]
        titles = {str(r.chat): r.title for r in self.rooms()}
        for chat in g.rooms:
            if role := g.role_at(chat):
                rights = ", ".join(label for key, label in LOCAL.items() if g.allows(key, chat))
                lines.append(
                    f"💬 {titles.get(chat, chat)} · {chat} · {ROLES[role]}\n{rights or 'Только просмотр'}"
                )
        if not any(g.rooms.values()):
            lines.append("Беседы не назначены")
        return lines

    async def action(self, screen, action, *args):
        self.guard()
        if not self.screen or screen != self.screen:
            raise Unavailable("Карточка устарела.")
        self.screen = None
        g = self.draft
        if action == "show":
            return await self.show(*args)
        if action == "role":
            g.role = args[0]
        if action == "all":
            g.rooms = {str(r.chat): args[0] for r in self.rooms()}
            g.overrides.clear()
            return await self.show("rooms")
        if action == "future":
            g.future = not g.future
            return await self.show("rooms")
        if action == "assign":
            chat, role, page = args
            g.rooms[chat] = role
            if not role:
                g.overrides.pop(chat, None)
            return await self.show("room", chat, page)
        if action in {"toggle", "reset"}:
            section, chat, page, *change = args
            values = g.overrides.setdefault(chat, {}) if chat else g.options
            if change:
                values[change[0]] = change[1]
            else:
                for key in {"global": GLOBAL, "local": LOCAL, "topics": TOPICS}[section]:
                    values.pop("alert:" + key if section == "topics" else key, None)
            return await self.show(section, chat, page)
        if action in {"save", "remove"}:
            if not g.uid:
                key = self.directory.invite(g)
                return await self.pending(key)
            return await self.commit(g, self.existing, remove=action == "remove")
        await self.show()

    async def pending(self, key):
        self.guard()
        grant = self.directory.pending().get(key)
        if not grant:
            raise Unavailable("Приглашение закрыто.")
        buttons = []
        body = self.details(grant)
        if key.startswith("restore-"):
            body.insert(0, "После восстановления доступа нет. Сверь роль и список бесед.")
        if grant.uid:
            buttons.append(("✅ Назначить", self.commit, grant, False, key))
        else:
            bot = await self.ui.bot.me()
            body += [
                "Передай ссылку кандидату. Окончательное решение останется за тобой.",
                f"https://t.me/{bot.username}?start=adm_{key}",
            ]
        await self.ui.post(
            "\n".join(body),
            *buttons,
            ("Отклонить", self.cancel, key, grant.version),
            ("К списку", self.home),
            formatted=True,
        )

    async def cancel(self, key, version):
        self.guard()
        if not self.directory.cancel(key, version):
            raise Unavailable("Приглашение изменилось.")
        await self.home()

    async def commit(self, grant, existing, invite=None, remove=False):
        self.guard()
        if not self.directory.change(grant, existing=existing, invite=invite, remove=remove):
            raise Unavailable("Карточка устарела. Открой список администраторов заново.")
        service = self.admin.service
        previous = service.changed(grant.uid)
        await commands.update_delegate(self.ui.bot, grant.uid, None if remove else grant)
        if previous:
            await previous[1].ui.close()
        from ..services.private_reply import remove_revoked_controls
        await remove_revoked_controls(self.ui.bot, grant.uid)
        await self.ui.post(
            "Администратор удалён." if remove else "✅ Назначение сохранено.",
            ("👥 Администраторы", self.home),
        )
