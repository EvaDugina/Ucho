"""Владелец согласует точный текст, получателей и при необходимости цель Reply."""
from __future__ import annotations

import asyncio
from datetime import datetime

from .. import session_log, telegram_ids
from ..groups.state import MOSCOW
from ..services import apples
from . import compose, delivery, health
from .compose import AUDIENCES, COMMANDS, Unavailable
from .publications import (
    LIMIT,
    PUBLISHING,
    Publications,
    destination,
    eligible,
    publishable,
    recipient,
)


def original(bot_id, mid):
    ids = telegram_ids.ChatMessages.current()
    if ids.bot_id != bot_id:
        raise Unavailable("Ответ принадлежит другому боту.")
    for event in reversed(session_log.iter_events()):
        if mid not in ids.message_ids(event):
            continue
        meta = event.get("metadata", {})
        if (event["role"] == "assistant" and not meta.get("partial") and event.get("text")
                and meta.get("mode") in apples.MODES):
            return event
        break
    raise Unavailable("Выбери полностью доставленную реплику Лизы из этой личной переписки.")


class Publisher:
    def __init__(self, ui, runtime):
        self.ui = ui
        self.runtime = runtime
        self.book = Publications(runtime.store)
        delivery.recover(runtime, self.book)
        self.busy = set()
        self.edits = {}

    def button(self, item, title, action, arg=None):
        return (title, self.act, item.id, item.version, action, arg)

    def pending(self):
        entries = []
        for item in list(self.book.items.values()):
            if item.id in self.busy or not self.book.current(item):
                continue
            title = "Проверить доставку" if item.stage == PUBLISHING else "Вернуться к черновику"
            where = f"{len(item.recipients)} бесед" if item.everyone else destination(item.recipients[0])
            entries.append(self.button(item, f"{title} · {delivery.identity(item)} · {where}", "open"))
        return entries

    async def start(self, mid=None):
        if mid is not None:
            original(self.ui.bot.id, mid)
        rooms = [r for r in self.runtime.rooms.values() if r.available]
        if not rooms:
            raise Unavailable("Нет доступных бесед. Проверь приглашения и режимы в /admin.")
        entries = [("Во все беседы", self.begin, None, mid)]
        entries.extend((destination(recipient(room)), self.begin, room.invite, mid) for room in rooms)
        await self.ui.listing("Куда отправить готовый ответ?" if mid else "Где опубликовать новую реплику?",
                              entries, footer=[("Отмена", self.ui.post, "Публикация отменена.")])

    async def begin(self, invite, mid=None):
        rooms = [r for r in self.runtime.rooms.values() if r.available and (not invite or r.invite == invite)]
        if not rooms:
            raise Unavailable("Беседа недоступна. Начни заново через /send.")
        event = original(self.ui.bot.id, mid) if mid is not None else None
        item = self.book.create(rooms, everyone=invite is None)
        if event:
            item.source = event["event_id"]
            item.text = event["text"]
            item.mode = "poem" if event["metadata"]["mode"] == "poem" else "free"
            item.audience = "none"
        await self.act(item.id, item.version, "open")

    async def modes(self, item):
        await self.ui.post("Что Лиза сделает?", *[
            self.button(item, command.title, "mode", mode) for mode, command in COMMANDS.items()
        ], self.button(item, "Отмена", "cancel"))

    async def audience(self, item):
        options = list(COMMANDS[item.mode].audiences)
        hint = ""
        item.history_allowed = False
        if "one" in options:
            if item.everyone:
                options.remove("one")
            else:
                room = compose.group(self.runtime, item)
                if not await compose.participates(self.runtime, room, item.owner):
                    hint = "\nУчастие не подтверждено. Доступна публикация без истории."
                elif compose.uncertain(self.runtime, room):
                    hint = "\nСначала проверь доставку в /admin."
                elif not compose.candidates(self.runtime, room, compose.group_edition(), item.mode):
                    hint = "\nПосле последней реплики Лизы нет доступных сообщений."
                if hint:
                    options.remove("one")
                else:
                    item.history_allowed = True
        self.book.save(item)
        if len(options) == 1 and not hint:
            await self.perform(item, "audience", options[0])
            return
        await self.ui.post("Кому адресовать реплику?" + hint,
                           *[self.button(item, AUDIENCES[name], "audience", name) for name in options],
                           *([self.button(item, "Обновить выбор", "open")] if hint else []),
                           self.button(item, "Отмена", "cancel"))

    async def freeze(self, item):
        if item.frozen:
            return
        rooms = list(self.runtime.rooms.values()) if item.everyone else [compose.group(self.runtime, item)]
        targets = []
        for room in rooms:
            async with self.runtime.locks[room.chat]:
                if (not room.available or self.runtime.rooms.get(room.chat) is not room
                        or not self.runtime.store.permits(room)):
                    continue
                try:
                    if await self.runtime.check(room, writing=True):
                        targets.append(recipient(room))
                except Exception:
                    # При сбое проверки не обещаем доставку в эту беседу.
                    continue
        if not targets:
            raise Unavailable("Нет бесед с подтверждённым правом отправки. Проверь доступ в /admin.")
        item.recipients = targets
        item.frozen = True
        self.book.save(item)

    async def view(self, item):
        if item.stage == PUBLISHING:
            await self.report(item)
            return
        if not item.mode:
            await self.modes(item)
            return
        if not item.audience:
            await self.audience(item)
            return
        if item.text and not publishable(item.text):
            await self.too_long(item, len(item.text))
            return
        if item.text:
            await self.freeze(item)
        rows = await compose.snapshot(self.runtime, item)
        if not self.book.current(item):
            raise Unavailable("Черновик недоступен.")
        if not item.text:
            retry = "choose" if item.audience == "one" and not item.parent else "another"
            actions = [self.button(item, "Попробовать ещё раз", retry)]
            if item.audience == "one":
                actions.extend(self.button(item, AUDIENCES[name], "audience", name)
                               for name in COMMANDS[item.mode].audiences if name != "one")
            await self.ui.post("Лиза не нашла подходящей реплики." if item.declined
                               else "Черновик ещё не готов.", *actions, self.button(item, "Отмена", "cancel"))
            return
        header = [f"Предпросмотр · {delivery.identity(item)} · версия {item.version}"]
        active = 0
        for target in item.recipients:
            room = self.runtime.rooms.get(target["chat"])
            available = eligible(self.runtime.store, room, target)
            active += int(bool(available))
            header.append("• " + destination(target) + ("" if available else " · пропуск"))
        if not active:
            raise Unavailable("Получателей не осталось. Начни новую публикацию через /send.")
        if item.parent:
            row = compose.selected(item, rows)
            time = datetime.fromtimestamp(row["at"], MOSCOW).strftime("%d.%m %H:%M")
            number = list(dict.fromkeys(r["uid"] for r in rows)).index(row["uid"]) + 1
            header.append(f"\nЛиза выбрала · Участник {number} · {time} МСК\n«{row['text']}»")
        elif not item.source:
            header.append(AUDIENCES[item.audience])
        if item.mask:
            name = compose.group_edition().moods.get(item.mask)
            header.append("Настроение · " + (name[0] if name else item.mask))
        label = f"Отправить во все ({active})" if item.everyone else "Отправить · " + destination(item.recipients[0])
        label += f" · №{item.id[:6]} v{item.version}"
        actions = [self.button(item, label, "send")]
        if item.edit:
            header.append("Последняя правка не применена. Показана предыдущая версия.")
            actions.append(self.button(item, "Повторить правку", "repeat_edit"))
        if not item.source:
            actions.append(self.button(item, "Ещё вариант", "another"))
            if item.parent:
                actions.append(self.button(item, "Выбрать заново", "choose"))
        actions.extend([self.button(item, "Сказать, что изменить", "ask_edit"),
                        self.button(item, "Править текст", "ask_replace"), self.button(item, "Отмена", "cancel")])
        mid = await self.ui.post("\n".join(header))
        if self.book.current(item):
            # Даже при двух одновременных генерациях текст связан со своим заголовком.
            item.preview_mid = await self.ui.post(item.text, *actions, poem=item.poem, parent=mid)
            self.book.save(item)

    async def too_long(self, item, size):
        actions = [self.button(item, "Править текст", "ask_replace")]
        if not item.source:
            actions.append(self.button(item, "Ещё вариант", "another"))
        if publishable(item.text):
            actions.append(self.button(item, "Вернуться к предпросмотру", "open"))
        await self.ui.post(f"В тексте {size} знаков. Допустимо до {LIMIT}, включая пробелы и переносы. "
                           "Отправка заблокирована. Пришли короткую замену одним сообщением.",
                           *actions, self.button(item, "Отмена", "cancel"))

    async def report(self, item):
        delivery.reconcile(self.runtime, self.book, item)
        actions = []
        statuses = {t["status"] for t in item.recipients}
        if "waiting" in statuses:
            actions.append(self.button(item, "Продолжить отправку", "resume"))
        if "failed" in statuses:
            actions.append(self.button(item, "Повторить неудачные", "retry"))
        for i, target in enumerate(item.recipients):
            if target["status"] == "unknown":
                actions.append(self.button(item, "Проверить · " + destination(target), "resolve", i))
        if actions and "unknown" not in statuses:
            actions.append(self.button(item, "Закрыть без повтора", "cancel"))
        await self.ui.listing(delivery.report(item), actions, parent=item.preview_mid or None)
        if not actions:
            health.record(None, publication=item)
            self.book.discard(item)

    async def act(self, pid, version, action, arg=None):
        item = self.book.items.get(pid)
        if not item or item.version != version or not self.book.current(item) or pid in self.busy:
            raise Unavailable("Эта кнопка устарела. Открой «Требуют решения» в /admin.")
        self.busy.add(pid)
        try:
            self.edits = {key: value for key, value in self.edits.items() if value[0] != pid}
            item.version += 1
            self.book.save(item)
            await self.perform(item, action, arg)
        except Unavailable as exc:
            if not self.book.current(item) or item.stage != "draft":
                raise
            retry = self.button(item, "Обновить", "open")
            if item.refs:
                retry = self.button(item, "Обновить выбор", "refresh")
            await self.ui.post(str(exc), retry,
                               self.button(item, "Отменить черновик", "cancel"))
        finally:
            self.busy.discard(pid)

    async def perform(self, item, action, arg=None):
        if action == "cancel":
            if item.stage == PUBLISHING:
                delivery.reconcile(self.runtime, self.book, item)
                if any(t["status"] == "unknown" for t in item.recipients):
                    return await self.report(item)
                health.record(None, publication=item)
            self.book.discard(item)
            await self.ui.post("Дальнейшие отправки отменены.")
            return
        if action == "open":
            await self.view(item)
            return
        if action == "mode":
            item.mode = arg
            self.book.save(item)
            await self.audience(item)
            return
        if action == "resolve":
            target = item.recipients[arg]
            actions = [self.button(item, "Уже отправлено", "seen", arg)]
            if delivery.can_retry(self.runtime, item, target):
                actions.append(self.button(item, "Повторить отправку", "again", arg))
            await self.ui.post(f"{destination(target)} · {delivery.identity(item)}. Доставка не подтверждена. "
                               "Повтор может создать дубликат.",
                               *actions, self.button(item, "Пропустить", "skip", arg),
                               parent=item.preview_mid or None)
            return
        if action in {"send", "retry", "resume", "again", "seen", "skip"}:
            if action == "send":
                if not publishable(item.text) or not item.frozen or item.stage != "draft":
                    raise Unavailable("Подтверди текущий предпросмотр.")
                await compose.snapshot(self.runtime, item)
                item.stage = PUBLISHING
                self.book.save(item)
            await delivery.deliver(self.runtime, self.book, item, action, arg)
            await self.report(item)
            return
        if action in {"ask_edit", "ask_replace"}:
            prompt = ("Ответь на это сообщение и опиши, что изменить." if action == "ask_edit" else
                      f"Пришли весь новый текст одним ответом до {LIMIT} знаков с пробелами и переносами.")
            mid = await self.ui.post(prompt, reply=True)
            self.edits[mid] = (item.id, item.version, action.removeprefix("ask_"))
            return
        if action in {"audience", "refresh"}:
            item.audience = arg or ""
            item.context.clear()
            item.refs.clear()
            item.parent = item.thread = 0
            item.boundary = None
            item.declined = False
            if action == "refresh":
                item.text = item.mask = item.edit = item.edition = ""
                self.book.save(item)
                await self.audience(item)
                return
        if action == "replace":
            if not publishable(arg):
                return await self.too_long(item, len(arg))
            item.text = arg
            item.edit = ""
            self.book.save(item)
        else:
            if action != "repeat_edit":
                item.edit = arg if action == "edit" else ""
            self.book.save(item)
            task = asyncio.create_task(compose.generate(self.runtime, self.book, item, choose=action == "choose"))
            self.book.generations[item.id] = task
            try:
                await task
            except asyncio.CancelledError:
                if asyncio.current_task().cancelling():
                    raise
                raise Unavailable("Доступ к переписке изменился. Черновик отменён.") from None
            finally:
                self.book.generations.pop(item.id, None)
        await self.view(item)
