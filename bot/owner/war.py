"""Выбор повода /news в личке и в черновике /send. Не продолжает /ask."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

from .. import config, lisa_mode, ratelimit, request_runtime, session_log, userctx
from ..atomic import atomic_write_json
from ..errors import LLMError
from ..groups.state import token
from ..services import dialogue_memory, dialogue_pause
from ..services import war_news as news
from ..services import war_voice as voice
from ..validation import safe_user_text
from .compose import Unavailable
from .ledger import office, safe, track

MODES = {
    "auto": "Лиза выберет",
    "list": "Выбрать новость",
    "own": "Прислать свою",
}


def preference(bot_id, kind=None):
    path = userctx.user_root() / "_war_mode.json"
    if path.is_symlink():
        raise Unavailable("Настройки /news недоступны.")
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


def input_path(bot_id, uid):
    return userctx.root_for(uid) / ".ucho" / f"war-input-{bot_id}.json"


def pending_input(bot_id, uid):
    if uid != config.OWNER_TELEGRAM_ID:
        return None
    path = input_path(bot_id, uid)
    if path.is_symlink() or path.parent.is_symlink() or path.parent.parent.is_symlink():
        raise Unavailable("Недоступное хранилище /news.")
    if not path.exists():
        return None
    state = json.loads(path.read_text("utf-8"))
    if not isinstance(state, dict) or state and (
            (state["bot"], state["uid"], state["chat"]) != (bot_id, uid, uid)
            or state["step"] not in ("source", "accepted", "started", "dialogue")
            or not {"key", "target", "prompt", "material", "origin", "version"} <= state.keys()
            or (state["material"] and len(state["material"]["source"]) != 3)):
        raise ValueError("Неверное состояние /news.")
    return state


def material(message):
    return {"source": submitted(message), "message": {
        "message_id": message.message_id, "date": int(message.date.timestamp()),
        "chat": {"type": "private", "id": message.chat.id}, "text": message.text or message.caption,
        "from": {"id": message.chat.id, "is_bot": False, "first_name": "Автор"},
    }}


def dialogue_text(value):
    text, truncated = safe_user_text(value)
    return text if not truncated and not text.startswith("/") else ""


def hold_offline(bot_id, message):
    uid = message.chat.id
    state = pending_input(bot_id, uid)
    if not state:
        return False
    # Намерение во время простоя не определяем автоматически.
    if state["material"]:
        return state["origin"] == message.message_id
    if not dialogue_text(message.text or message.caption):
        return False
    state.update(origin=message.message_id, material=material(message))
    atomic_write_json(input_path(bot_id, uid), state)
    return True


class WarMenu:
    def __init__(self, ui, publisher=None):
        self.ui = ui
        self.publisher = publisher
        self.pending = None
        self.running = None
        self.current = None
        self.target = self.parent = None
        self.prompt = self.material = self.origin = None
        self.step = "source"
        try:
            state = pending_input(ui.bot.id, ui.owner)
        except (KeyError, TypeError, ValueError, OSError, Unavailable):
            # returns.finish оформит инцидент после загрузки учёта владельца.
            return
        if state:
            self.step, self.parent = state["step"], state.get("parent")
            self.pending = self.current = state["key"]
            self.target, self.prompt = state["target"], state["prompt"]
            self.material, self.origin = state["material"], state["origin"]
            self.saved_version = state["version"]

    def persist(self):
        state = {}
        if self.pending:
            state = dict(bot=self.ui.bot.id, uid=self.ui.owner, chat=self.ui.owner, step=self.step,
                         parent=self.parent,
                         key=self.pending, target=self.target, prompt=self.prompt, version=self.saved_version,
                         material=self.material, origin=self.origin)
        atomic_write_json(input_path(self.ui.bot.id, self.ui.owner), state)

    async def clarify(self):
        self.check(self.pending)
        if self.running == self.pending:
            raise Unavailable("Обрабатываю материал /news.")
        if self.step in ("source", "dialogue") and self.material:
            if not dialogue_text(self.material["message"].get("text")):
                # Старая версия могла сохранить пустую пересылку и уже принятый
                # выбор. Открываем новый ввод с новым ключом для кнопок.
                return await self.act(self.pending, "own")
        if self.step == "dialogue":
            return self.transfer_dialogue()
        if self.step != "source":
            sid = f"war-{self.ui.bot.id}-{self.pending}"
            rows = session_log.iter_events(strict=True, sessions={sid})
            if any(e["role"] == "assistant" and e["session_id"] == sid for e in rows):
                self.reset()
                return
            if self.step == "accepted":
                return await self.resume(self.pending)
            return await self.ui.post("Сохранила материал /news. Запись могла уже появиться. Продолжить?",
                                      ("Продолжить", self.resume, self.pending),
                                      ("Отмена", self.decide, self.pending, "cancel"))
        await self.ui.post("Куда отнести присланный текст?",
                           ("Для записи", self.decide, self.pending, "war"),
                           ("Для разговора", self.decide, self.pending, "dialogue"),
                           ("Отмена", self.decide, self.pending, "cancel"))

    def transfer_dialogue(self):
        from ..services import returns

        returns.accept_war(self.ui.bot, self.ui.owner, self.pending)
        self.reset()

    async def decide(self, key, choice):
        self.check(key)
        if not self.material or key != self.pending:
            raise Unavailable("Этот выбор уже закрыт.")
        saved = self.material
        if choice in ("war", "dialogue") and not dialogue_text(saved["message"].get("text")):
            return await self.act(key, "own")
        if choice == "war":
            return await self.act(key, "input", saved["source"])
        if choice == "dialogue":
            from ..services import returns

            # Старый callback после остановки не повторяется. Сохраняем принятое
            # решение до появления устойчивой ссылки в очереди разговора.
            self.step = "dialogue"
            self.persist()
            self.transfer_dialogue()
            if not request_runtime.returning(self.ui.bot.id, self.ui.owner):
                await returns.finish_user(self.ui.bot, self.ui.owner)
            return
        self.reset()
        await self.ui.post("Выбор отменён.")

    async def receive(self, message):
        self.check(self.pending)
        if self.material:
            self.ui.store.remember_service(self.ui.owner, message.message_id)
            return await self.clarify()
        if not dialogue_text(message.text or message.caption):
            return await self.ui.post("Не вижу текста. Пришли текст или пересылку с подписью.",
                                      ("Отмена", self.act, self.pending, "cancel"))
        self.origin = message.message_id
        parent = message.reply_to_message
        explicit = parent and parent.message_id == self.prompt and parent.chat.id == self.ui.owner
        if not explicit and not message.forward_origin and dialogue_memory.question_for(self.ui.bot.id):
            self.material = material(message)
            self.persist()
            self.ui.store.remember_service(self.ui.owner, message.message_id)
            return await self.clarify()
        return await self.accept(message)

    def check(self, key):
        service = office(self.ui.bot)
        if (not key or key != self.current or not self.ui.valid()
                or dialogue_pause.paused(self.ui.bot.id, self.ui.owner)
                or (self.pending and self.ui.version != self.saved_version)
                or self.ui.owner != config.OWNER_TELEGRAM_ID
                or (self.ui.version and service and service.book.epoch)):
            raise Unavailable("Этот выбор /news больше не действует.")
        if self.target:
            pid, version = self.target
            from .publications import eligible
            item = self.publisher.book.items.get(pid) if self.publisher else None
            if (not item or not self.publisher.book.current(item) or item.version != version
                    or item.stage != "draft" or not self.publisher.has(item, "generate")
                    or not all(eligible(self.ui.store, self.publisher.runtime.rooms.get(t["chat"]), t)
                               for t in item.recipients)):
                raise Unavailable("Черновик недоступен.")

    def reset(self):
        pending = self.pending
        self.step = "source"
        self.pending = self.current = self.material = self.origin = self.prompt = None
        if pending:
            self.persist()

    async def start(self, message=None, args=None, *, target=None):
        if self.pending and self.material:
            return await self.clarify()
        self.reset()
        key = self.current = token()
        self.target = target
        self.origin = message.message_id if message else None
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
        await self.ui.post("Новости · Выбери источник", *[
            (label, self.act, key, kind) for kind, label in MODES.items()
        ], ("Отмена", self.act, key, "cancel"), widths=(1,))

    async def accept(self, message, reply=False):
        key = self.pending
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
        was_pending = self.pending
        self.pending = None
        if was_pending and action != "input":
            self.persist()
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
            self.step = "source"
            self.pending = key
            self.saved_version = self.ui.version
            self.prompt = self.material = None
            self.persist()
            self.prompt = await self.ui.post("Пришли следующим сообщением текст, пересылку или ссылку на статью. "
                               "Можно также ответить командой /news на исходное сообщение в личке.",
                               ("Другой повод", self.act, key, "menu"),
                               ("Отмена", self.act, key, "cancel"))
            if self.pending == key:
                self.persist()
            return
        if action == "input":
            self.pending = key
            self.saved_version = self.ui.version
            self.step = "accepted"
            self.material = {"source": arg}
            self.persist()
            return await self.resume(key)
        sid = f"war-{self.ui.bot.id}-{key}"
        session_log.append_required(session_id=sid, role="user", kind="war", text="/news",
                                    message_id=self.origin)
        if self.origin and self.ui.store:
            self.ui.store.remember_service(self.ui.owner, self.origin)
        if was_pending:
            self.persist()
        self.origin = None
        await request_runtime.after_admission(lambda: self.generate(key, action, arg))

    async def resume(self, key):
        self.check(key)
        if self.pending != key or self.step == "source" or self.running == key:
            raise Unavailable("Этот выбор закрыт.")
        sid = f"war-{self.ui.bot.id}-{key}"
        source = self.material["source"]
        rows = session_log.iter_events(strict=True, sessions={sid})
        if not any(e["session_id"] == sid and e["role"] == "user" for e in rows):
            session_log.append_required(session_id=sid, role="user", kind="war",
                                        text=source[0], message_id=self.origin)
        if self.origin and self.ui.store:
            self.ui.store.remember_service(self.ui.owner, self.origin)

        async def work():
            self.check(key)
            self.step = "started"
            self.persist()
            await self.generate(key, "input", source)
            if self.pending == key:
                self.pending = self.material = self.origin = None
                self.step = "source"
                self.persist()

        async def guarded():
            try:
                await work()
            finally:
                if self.running == key:
                    self.running = None

        self.running = key
        await request_runtime.after_admission(guarded)

    async def generate(self, key, action, arg):
        try:
            with track(self.ui.bot, "/news", self.ui.version is None):
                await self.prepare(key, action, arg)
        except (news.Unreadable, LLMError) as exc:
            self.check(key)
            notice = ("Не удалось получить ответ модели." if isinstance(exc, LLMError) else
                      "Не удалось прочитать достаточно сведений о событии. Запись не создана.")
            await self.ui.post(notice, ("Другой повод", self.act, key, "menu"),
                               ("Отмена", self.act, key, "cancel"))

    async def prepare(self, key, action, arg):
        sid = f"war-{self.ui.bot.id}-{key}"
        self.check(key)
        wartime = lisa_mode.current()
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
        else:
            raise Unavailable("Выбери режим /news.")
        self.check(key)
        if action != "again":
            async with ratelimit.public(uid=self.ui.owner):
                war["material"] = await voice.choose(materials)
            self.check(key)
        if self.target:
            return await self.publisher.act(*self.target, "occasion", war)
        if action != "again":
            war["wartime"] = wartime
        with lisa_mode.using(war["wartime"]):
            async with ratelimit.public(uid=self.ui.owner):
                text = await voice.personal(war)
        self.check(key)
        if details := voice.preview(war):
            await self.ui.post(details)
            self.check(key)
        mid = await self.ui.post(text,
                                 ("Ещё вариант", self.act, key, "again", war),
                                 ("Другой повод", self.act, key, "menu"), widths=(2,), parent=self.parent,
                                 require_parent=True)
        if mid:
            session_log.append_required(session_id=sid, role="assistant", kind="war", text=text,
                                        message_id=mid, metadata={"mode": "war", "war": war, "wartime": war["wartime"]})
            if service := office(self.ui.bot):
                safe(service.book.private, self.ui.owner, mid, "sent", command="/news", size=len(text))
