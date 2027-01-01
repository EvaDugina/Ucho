"""Владелец согласует точный текст, получателей и при необходимости цель Reply."""
from __future__ import annotations

import asyncio
from dataclasses import replace

from aiogram.exceptions import TelegramBadRequest

from .. import formatting, lisa_mode, ratelimit, session_log, telegram_ids
from ..services import apples, news_format, war_voice
from . import compose, delivery, draft_state, health, message_links, preferences
from .access import profile
from .compose import COMMANDS, Unavailable
from .ledger import safe, track
from .preferences import PERIODS, SURROUNDINGS, SWITCHES
from .publications import (
    LIMIT,
    PUBLISHING,
    REVIEW,
    Publications,
    destination,
    eligible,
    publishable,
    recipient,
    target_room,
)
from .review import Review
from .selection import SelectionFlow, apply_custom
from .war import WarMenu


def original(bot_id, mid):
    ids = telegram_ids.ChatMessages.current()
    if ids.bot_id != bot_id:
        raise Unavailable("Ответ принадлежит другому боту.")
    for event in reversed(session_log.iter_events()):
        if mid not in ids.message_ids(event):
            continue
        meta = event.get("metadata", {})
        if (event["role"] == "assistant" and not meta.get("partial") and event.get("text")
                and meta.get("mode") in (*apples.MODES, "war")):
            return event
        break
    raise Unavailable("Выбери полностью доставленную реплику Лизы из этой личной переписки.")


class Publisher(SelectionFlow, Review):
    def __init__(self, ui, runtime, shared=None):
        self.ui = ui
        self.runtime = runtime
        self.book = shared or Publications(runtime.store)
        self.busy = self.book.busy
        self.edits = {}
        self.war = WarMenu(ui, self)

    def original(self, mid):
        event = original(self.ui.bot.id, mid)
        if event["metadata"]["mode"] == "war" and not self.chief:
            raise Unavailable("Нет доступа к /news.")
        return event

    def button(self, item, title, action, arg=None):
        return (title, self.act, item.id, item.version, action, arg)

    def pending(self):
        entries = []
        for item in list(self.book.items.values()):
            if item.id in self.busy or not self.book.current(item) or not self.visible(item):
                continue
            title = "Проверить доставку" if item.stage == PUBLISHING else "Вернуться к черновику"
            if item.stage == REVIEW:
                title = "📩 На согласовании"
            where = f"{len(item.recipients)} бесед" if item.everyone else destination(item.recipients[0])
            if item.everyone and item.is_channel:
                where = f"Каналов · {len(item.recipients)}"
            label = f"{title} · {delivery.identity(item)} · {where}"
            entries.append(self.button(item, label, "open"))
        return entries

    def targets(self, mid, *, invite=None, review=False, listing=False):
        grant = profile(self.ui.bot, self.ui.owner)
        result = []
        if self.chief and not review and (listing or invite):
            result.extend(c for c in self.runtime.channels.values()
                          if c.available and (invite is None or c.invite == invite))
        for r in self.runtime.rooms.values():
            if not r.available or (invite and r.invite != invite):
                continue
            if self.chief:
                result.append(r)
                continue
            if not grant or (mid is None and not grant.allows("generate", r.chat)):
                continue
            if listing or invite:
                ok = grant.allows("publish", r.chat) or grant.allows("submit", r.chat)
            else:
                ok = grant.allows("submit" if review else "broadcast", r.chat)
            if ok:
                result.append(r)
        return result

    async def start(self, mid=None):
        if not self.chief and self.runtime.paused():
            raise Unavailable("Идёт обслуживание. Открой /send после возвращения Лизы.")
        if mid is not None:
            self.original(mid)
        rooms = self.targets(mid, listing=True)
        entries = []
        if self.targets(mid):
            entries.append(("Во все беседы" if self.chief else "Рассылка самостоятельно", self.begin, None, mid))
        if not self.chief and self.targets(mid, review=True):
            entries.append(("Рассылка на согласование", self.begin, None, mid, True))
        entries.extend((destination(recipient(room)), self.begin, room.invite, mid) for room in rooms)
        if not entries:
            raise Unavailable("Нет доступных бесед. Проверь приглашения и режимы в /admin.")
        await self.ui.listing("Куда отправить готовый ответ?" if mid else "Где опубликовать новую реплику?",
                              entries, footer=[("Отмена", self.ui.post, "Публикация отменена.")])

    async def begin(self, invite, mid=None, review=False, broadcast_mode=None):
        if not self.chief and self.runtime.paused():
            raise Unavailable("Идёт обслуживание. Открой /send после возвращения Лизы.")
        rooms = self.targets(mid, invite=invite, review=review)
        if invite is None and mid is None:
            modes = lisa_mode.modes(r.chat for r in rooms)
            if broadcast_mode is None and len(set(modes.values())) > 1:
                return await self.ui.post(
                    "В беседах разные образы Лизы. Для каких бесед подготовить текст?",
                    *[(f"{lisa_mode.label(enabled)} · {sum(m == enabled for m in modes.values())}",
                       self.begin, None, None, review, enabled) for enabled in (False, True)],
                    ("Отмена", self.ui.post, "Публикация отменена."))
            if broadcast_mode is not None:
                rooms = [r for r in rooms if modes[r.chat] == broadcast_mode]
        if not rooms:
            raise Unavailable("Беседа недоступна. Начни заново через /send.")
        event = self.original(mid) if mid is not None else None
        grant = profile(self.ui.bot, self.ui.owner)
        if not self.chief and not grant:
            raise Unavailable("Не удалось проверить права.")
        item = self.book.create(rooms, everyone=invite is None, grant=grant, via_review=review,
                                broadcast_mode=broadcast_mode)
        if event:
            item.source = event["event_id"]
            item.text = event["text"]
            mode = event["metadata"]["mode"]
            item.source_mode = mode
            item.wartime = event["metadata"].get("wartime", False)
            item.entities = event["metadata"].get("entities", [])
            item.mode = mode if mode in {"poem", "war"} else "free"
            if mode == "war":
                item.war = dict(event["metadata"]["war"])
                if "heading" not in item.war:
                    # Только новый перенос. Открытие уже существующего черновика не повод менять его текст.
                    item.war["reformat"] = True
            item.audience = "none"
        await self.act(item.id, item.version, "open")

    async def modes(self, item):
        if not item.everyone and not item.source:
            return await self.counters(item)
        await self.ui.post("Что Лиза сделает?\nРежим Лизы · " + lisa_mode.label(compose.generation_mode(item)), *[
            self.button(item, command.title, "mode", mode) for mode, command in COMMANDS.items()
            if mode != "war" or self.chief
        ], self.button(item, "Отмена", "cancel"))

    async def history_access(self, item, *, refresh):
        if item.everyone:
            if "broadcast_mode" in item.recipients[0]:
                return f"Беседы · {lisa_mode.label(item.wartime)}. Один текст без истории групп."
            return "Во все беседы · один текст без истории групп."
        room = compose.group(self.runtime, item)
        # Восстановление членства не должно молча добавлять скрытые источники.
        if not self.has(item, "generate"):
            raise Unavailable("Нет права на работу с перепиской.")
        if not refresh and not item.history_allowed:
            return "Публикация без истории. Чтобы проверить доступ, обнови выбор."
        if not await compose.participates(self.runtime, room, item.owner):
            return "Участие не подтверждено. Доступна публикация без истории."
        if compose.uncertain(self.runtime, room):
            return "Доступна публикация без истории. Проверь доставку в /admin."
        return ""

    async def context_menu(self, item, *, update=False, confirm=False):
        mode = "selection" if item.selection and len(item.selection.counts) > 1 else item.mode
        if not item.flags:
            item.flags = preferences.load(self.ui.bot.id, mode, channel=item.is_channel)
            item.period = "day"
        elif not SURROUNDINGS.keys() <= item.flags.keys():
            item.flags = {**preferences.defaults(mode), **item.flags}
        was_allowed = item.history_allowed
        hint = await self.history_access(item, refresh=not update)
        if not self.book.current(item) or not self.has(item, "generate"):
            raise Unavailable("Черновик недоступен.")
        item.history_allowed = not hint
        room = compose.group(self.runtime, item) if item.history_allowed else None
        counts = dict.fromkeys(PERIODS, 0)
        rows, total = compose.history(self.runtime, room, item, counts) if room else ([], 0)
        # Между экраном и нажатием «Продолжить» могло наступить 05:00.
        changed = was_allowed != item.history_allowed or bool(item.history_count) != bool(total)
        item.history_count = total
        if confirm and not changed:
            preferences.confirm(self.ui.bot.id, item, mode)
            if room and (item.flags["people"] or item.flags["lisa"]):
                item.boundary = compose.boundary(self.runtime, room)
                item.refs = compose.current_refs(room, rows)
            self.book.save(item)
            await self.audience(item)
            return

        title = COMMANDS[item.mode].title
        if item.selection:
            title = f"Подборка · {sum(item.selection.counts.values())} · {lisa_mode.label(item.active_mode())}"
        lines = [f"{title} · Контекст"]
        actions = []
        widths = []
        if confirm and changed:
            lines.append("Доступная история изменилась. Проверь выбор ещё раз.")
        if hint:
            lines.append(hint)
        else:
            lines.append(f"История · {PERIODS[item.period]}")
            if not (item.flags["people"] or item.flags["lisa"]):
                lines.append("Оба источника переписки выключены.")
            elif not total:
                lines.append("За этот период нет доступных реплик. Можно сменить период или продолжить без истории.")
            else:
                people = sum(bool(r["uid"]) for r in rows)
                source = "Автор" if item.is_channel else "Участники"
                lines.append(f"Реплик в запросе · {len(rows)} из {total}. {source} · {people}, Лиза · {len(rows) - people}.")
            if item.is_channel and not room.grants:
                lines.append("Чтобы учитывать свои посты, включи историю в /admin → Каналы.")
            for period, label in PERIODS.items():
                actions.append(self.button(item, f"{label} ({counts[period]})" + ("  ●" if period == item.period else "  ○"),
                                           "period", period))
            widths.extend((1, 2, 1, 1, 1))
        for key, label in (SWITCHES if item.history_allowed else SURROUNDINGS).items():
            if item.is_channel and key == "people":
                label = "Публикации канала"
            actions.append(self.button(item, label + ("  ✅" if item.flags[key] else "  ⬜"), "toggle", key))
        widths.extend((1, 2))
        if not item.everyone and not item.history_allowed:
            actions.append(self.button(item, "Обновить выбор", "open"))
            widths.append(1)
        actions.extend([self.button(item, "Продолжить", "continue"), self.button(item, "Отмена", "cancel")])
        self.book.save(item)
        item.context_mid = await self.ui.post("\n".join(lines), *actions, widths=(*widths, 2),
                                              replace=item.context_mid if update else None)

    async def audience(self, item):
        if item.selection:
            return await self.selection_audience(item)
        options = list(COMMANDS[item.mode].audiences)
        if "one" in options and not item.has_people:
            options.remove("one")
        links = self.link_buttons(item)
        if not links and (options == ["none"] or (item.everyone and len(options) == 1)):
            await self.perform(item, "audience", options[0])
            return
        await self.ui.post("Кому адресовать реплику?",
                           *[self.button(item, compose.audience_label(item, name), "audience", name) for name in options],
                           *links,
                           self.button(item, "Изменить контекст", "refresh"),
                           self.button(item, "Отмена", "cancel"))

    def link_buttons(self, item):
        modes = item.selection.counts if item.selection else {item.mode}
        if (item.is_channel or item.everyone or item.source or not item.history_allowed
                or not any("one" in COMMANDS[m].audiences for m in modes)):
            return []
        buttons = [self.button(item, "Ответить по ссылке", "ask_link", False)]
        if "question" in modes and "poem" in modes:
            buttons.append(self.button(item, "По ссылке · стих без адресата", "ask_link", True))
        return buttons

    def clear_link_input(self):
        self.edits = {mid: edit for mid, edit in self.edits.items() if edit[2] not in message_links.ACTIONS}

    async def ask_link(self, item, plain_poem, error=""):
        self.clear_link_input()
        prompt = (f"Пришли ссылку на сообщение участника в «{destination(item.recipients[0])}». "
                  "В Telegram выбери «Копировать ссылку» и вставь её сюда. "
                  "Если реплики нет в выбранной истории, добавлю только её для ответа.")
        mid = await self.ui.post((error + "\n\n" if error else "") + prompt,
                                 self.button(item, "Назад", "link_back"),
                                 self.button(item, "Отмена", "cancel"))
        if mid and self.book.current(item):
            self.edits[mid] = (item.id, item.version, "link_plain" if plain_poem else "link")

    async def freeze(self, item):
        if item.frozen:
            return
        if item.everyone and item.is_channel:
            raise Unavailable("Выбери один канал через /send.")
        rooms = (self.targets(item.source or None, review=item.via_review)
                 if item.everyone else [compose.group(self.runtime, item)])
        grant = self.grant(item)
        if item.identity and not grant:
            raise Unavailable("Назначение изменилось. Начни заново через /send.")
        targets = []
        for room in rooms:
            async with self.runtime.locks[room.chat]:
                registry = self.runtime.channels if item.is_channel else self.runtime.rooms
                if (not room.available or registry.get(room.chat) is not room
                        or not self.runtime.store.permits(room)):
                    continue
                try:
                    if await self.runtime.check(room, writing=True):
                        target = recipient(room)
                        if grant:
                            target["rights"] = grant.publication_rights(room.chat)
                        targets.append(target)
                except Exception:
                    # При сбое проверки не обещаем доставку в эту беседу.
                    continue
        if item.everyone and not item.source:
            # Состав меняется до предпросмотра. Готовая реплика из ЛС подходит всем.
            modes = lisa_mode.modes(t["chat"] for t in targets)
            targets = [t for t in targets if modes[t["chat"]] == item.wartime]
        if not targets:
            if item.is_channel:
                raise Unavailable("Нет доступных каналов. Проверь право Лизы «Публикация сообщений» и паузу в /admin.")
            raise Unavailable("Нет бесед с подтверждённым правом отправки. Проверь доступ в /admin.")
        item.recipients = targets
        item.frozen = True
        self.book.save(item)

    async def restore_entry(self, item):
        war = item.war
        if not war.get("material", {}).get("text"):
            raise Unavailable("Нет сохранённого материала для этой записи. Пришли его через /news.")
        async with ratelimit.public(uid=item.owner):
            with lisa_mode.generation(item.wartime) as wartime:
                result = await war_voice.personal(war, previous=war.get("line") or item.text)
        if not self.book.current(item):
            raise Unavailable("Черновик недоступен.")
        news_format.prepare(war, result)
        item.wartime = war["wartime"] = wartime
        item.text, item.entities = news_format.render(war)
        del war["reformat"]
        self.book.save(item)

    async def view(self, item, *, quote_mid=None, proposed=None):
        if (proposed or item).stage == REVIEW:
            return await self.review_card(item, proposed=proposed)
        current = item
        item = proposed or current
        if item.stage == PUBLISHING:
            await self.report(item)
            return
        if not item.mode:
            await self.modes(item)
            return
        if item.mode == "war" and not item.war:
            await self.war.start(target=(item.id, item.version))
            return
        if item.mode == "war" and not item.manual_text and item.war.get("reformat"):
            await self.restore_entry(item)
        if not item.audience or (not item.source and not item.flags and not item.context_ready):
            await self.perform(item, "refresh")
            return
        if item.text and not publishable(item.text):
            await self.too_long(item, len(item.text))
            return
        if item.text:
            await self.freeze(item)
        rows = await compose.snapshot(self.runtime, item)
        if not self.book.current(current):
            raise Unavailable("Черновик недоступен.")
        if not item.text:
            retry = "choose" if item.audience == "one" and not item.parent else "another"
            actions = [self.button(item, "Попробовать ещё раз", retry)]
            if item.audience == "one":
                actions.extend(self.button(item, compose.audience_label(item, name), "audience", name)
                               for name in COMMANDS[item.mode].audiences if name != "one")
            await self.ui.post("Лиза не нашла подходящей реплики." if item.declined
                               else "Черновик ещё не готов.", *actions, self.button(item, "Отмена", "cancel"))
            return
        if item.identity and item.refs:
            item.captured = True
        header = [f"Предпросмотр · {delivery.identity(item)} · версия {item.version}"]
        header.append(lisa_mode.preview(item.wartime, item.active_mode()))
        if details := war_voice.preview(item.war):
            header.append(details)
        if item.comment:
            header.append("↩️ Замечания владельца · " + item.comment)
        active = 0
        for target in item.recipients:
            room = target_room(self.runtime, target)
            allowed = self.permitted(item, item.permission, target)
            if not item.everyone:
                allowed |= self.permitted(item, "submit", target)
            available = allowed and eligible(self.runtime.store, room, target)
            active += int(bool(available))
            header.append("• " + destination(target) + ("" if available else " · пропуск"))
        if not active:
            raise Unavailable("Получателей не осталось. Начни новую публикацию через /send.")
        if not item.source:
            if item.history_allowed and (item.refs or item.flags.get("people") or item.flags.get("lisa")):
                count = len(rows) - bool(item.extra_reply)
                header.append(f"История · {PERIODS[item.period]} · реплик {count} из {item.history_count}")
            else:
                header.append("Без истории")
            enabled = [title for key, title in SURROUNDINGS.items() if key in item.context]
            if enabled:
                header.append(" · ".join(enabled))
            if item.flags.get("weather") and "weather" not in item.context:
                header.append("Погода недоступна")
        if item.parent:
            header.insert(0, compose.reply_preview(item, rows) + "\n")
        elif not item.source:
            header.append(compose.audience_label(item, item.audience))
        if item.mask:
            name = compose.group_edition().moods.get(item.mask)
            header.append("Настроение · " + (name[0] if name else item.mask))
        label = f"Отправить во все ({active})" if item.everyone else "Отправить · " + destination(item.recipients[0])
        if item.everyone and item.is_channel:
            label = f"Отправить во все каналы ({active})"
        label += f" · №{item.id[:6]} v{item.version}"
        actions = []
        if not item.via_review and self.has(item, item.permission):
            actions.append(self.button(item, label, "send"))
        if not self.chief and (not item.everyone or item.via_review) and self.has(item, "submit"):
            actions.append(self.button(item, "📩 На согласование", "submit"))
        if self.chief and item.mode == "war" and not item.manual_text and "line" in item.war:
            actions.extend(self.button(item, label, "news_view", key)
                           for label, key in news_format.alternatives(item.war))
        if item.edit and self.has(item, "edit") and self.has(item, "generate"):
            header.append("Последняя правка не применена. Показана предыдущая версия.")
            actions.append(self.button(item, "Повторить правку", "repeat_edit"))
        if item.selection and item.selection.custom and item.selection.parent and self.has(item, "edit"):
            for audience in ("none", "one"):
                title = "Отдельное сообщение" if audience == "none" else "Ответ участнику"
                actions.append(self.button(item, ("✓ " if item.audience == audience else "") + title,
                                           "address", audience))
        if not item.selection and not item.source and self.has(item, "generate"):
            actions.append(self.button(item, apples.ANOTHER_LABEL, "masks"))
            if item.parent and any(tag != "room" and seq != item.extra_reply for seq, tag in item.refs):
                actions.append(self.button(item, "Выбрать заново", "choose"))
        if self.has(item, "edit"):
            if self.has(item, "generate") and not (item.selection and item.selection.custom):
                actions.append(self.button(item, "Сказать, что изменить", "ask_edit"))
            actions.append(self.button(item, "Править текст", "ask_replace"))
        actions.append(self.button(item, "Отмена", "cancel"))
        mid = await self.ui.post("\n".join(header), replace=quote_mid)
        return await self.post_preview(current, item, mid, actions)

    async def post_preview(self, current, item, mid, actions):
        if not mid or not self.book.current(current):
            return False
        sent = await self.ui.post(item.text, *actions, poem=item.poem, parent=mid, entities=item.entities)
        if not sent or not self.book.current(current):
            return False
        # До показа текста хранится прежняя версия. Список получателей, отзывы
        # прав и параллельно готовящиеся варианты не заменяем копией.
        if item is not current:
            current.pending_wartime = None
            if current.stage == PUBLISHING:
                # После отказа новый предпросмотр охватывает только оставшиеся
                # беседы. Старые отметки не сбрасываем до успешного показа.
                current.recipients = item.recipients
                for target in current.recipients:
                    target["status"] = "waiting"
                    target.pop("format_error", None)
                    target.pop("reason", None)
                current.stage = item.stage
                current.review_id = ""
            for field in ("text", "entities", "manual_text", "edit", "mask", "manual_mask", "war",
                          "wartime", "mode", "audience", "parent", "thread", "captured", "declined"):
                setattr(current, field, getattr(item, field))
            if item.selection:
                current.selection.custom = item.selection.custom
                current.selection.selected = item.selection.selected
        if current.stage == REVIEW:
            current.reviewer_mid = sent
        else:
            current.preview_mid = sent
        self.book.save(current)
        return True

    async def masks(self, item):
        await compose.snapshot(self.runtime, item)
        if not self.book.current(item):
            raise Unavailable("Черновик недоступен.")
        options = [
            self.button(item, ("✓ " if key == item.mask else "") + name, "another", key)
            for key, (name, _, _) in compose.group_edition().moods.items()
        ]
        await self.ui.post("Выбери маску для нового варианта. Можно оставить ту, что отмечена галочкой.",
                           self.button(item, "Пусть Лиза выберет другую", "another"),
                           *options, self.button(item, "Назад", "open"), widths=(1, 3),
                           parent=item.preview_mid if publishable(item.text) else None)

    async def too_long(self, item, size):
        actions = []
        if self.has(item, "edit"):
            actions.append(self.button(item, "Править текст", "ask_replace"))
        if not item.selection and not item.source and self.has(item, "generate"):
            actions.append(self.button(item, apples.ANOTHER_LABEL, "masks"))
        if publishable(item.text):
            actions.append(self.button(item, "Вернуться к предпросмотру", "open"))
        await self.ui.post(f"В тексте {size} знаков. Допустимо до {LIMIT}, включая пробелы и переносы. "
                           "Отправка заблокирована. Пришли короткую замену одним сообщением.",
                           *actions, self.button(item, "Отмена", "cancel"))

    async def report(self, item):
        delivery.reconcile(self.runtime, self.book, item)
        actions = []
        statuses = {t["status"] for t in item.recipients}
        blocked = delivery.needs_correction(item)
        if blocked and self.can_correct(item) and self.remaining(item):
            actions.append(self.button(item, "Править текст", "ask_replace"))
        if "waiting" in statuses and not blocked:
            actions.append(self.button(item, "Продолжить отправку", "resume"))
        if "failed" in statuses and not blocked:
            actions.append(self.button(item, "Повторить неудачные", "retry"))
        for i, target in enumerate(item.recipients):
            if target["status"] == "unknown":
                actions.append(self.button(item, "Проверить · " + destination(target), "resolve", i))
        if actions and "unknown" not in statuses:
            actions.append(self.button(item, "Закрыть без повтора", "cancel"))
        await self.ui.listing(delivery.report(item), actions, parent=item.reviewer_mid or item.preview_mid or None)
        if item.via_review and self.chief:
            await self.inform(item, "✅ Согласовано. " + delivery.report(item))
        if not actions:
            health.record(None, publication=item)
            self.book.discard(item)

    def remaining(self, item):
        return [t for t in item.recipients if t["status"] in {"failed", "waiting"}
                and delivery.can_retry(self.runtime, item, t)]

    async def act(self, pid, version, action, arg=None, *, entities=None):
        item = draft_state.begin(self.book, pid, version)
        if item.stage == REVIEW and action == "open" and not self.chief:
            if item.owner == self.ui.owner and self.visible(item):
                return await self.status_card(item)
            raise Unavailable("Заявка недоступна.")
        self.check_action(item, action)
        self.busy.add(pid)
        try:
            self.edits = {key: value for key, value in self.edits.items() if value[0] != pid}
            draft_state.advance(self.book, item, action)
            title = COMMANDS[item.mode].title if item.mode else "Готовая реплика"
            with track(self.runtime.bot, "/send · " + title, self.chief):
                await self.perform(item, action, arg, entities=entities)
        except TelegramBadRequest as exc:
            if not delivery.format_rejected(exc):
                raise
            await self.format_error(item, action)
        except Unavailable as exc:
            if not self.book.current(item) or item.stage != "draft":
                raise
            if item.selection and isinstance(exc, compose.HistoryChanged):
                return await self.outdated_selection(item)
            retry = self.button(item, "Обновить", "open")
            if not item.selection and (item.refs or item.boundary is not None):
                retry = self.button(item, "Обновить выбор", "refresh")
            await self.ui.post(str(exc), retry,
                               self.button(item, "Отменить черновик", "cancel"))
        finally:
            self.busy.discard(pid)

    async def perform(self, item, action, arg=None, *, entities=None):
        if action == "new_selection":
            await self.begin(item.recipients[0]["invite"])
            self.book.discard(item)
            return
        if action in {"count", "reset_counts", "counts_done"}:
            return await self.count_action(item, action, arg)
        if action == "start_selection":
            return await self.start_selection(item, arg)
        if action in {"ask_link", "link_back", *message_links.ACTIONS}:
            if (not self.link_buttons(item) or item.audience
                    or (item.selection and item.selection.phase != "audience")):
                raise Unavailable("Выбор адресата уже закрыт.")
            if action == "link_back":
                return await self.audience(item)
            if action == "ask_link":
                return await self.ask_link(item, arg)
            plain_poem = action == "link_plain"
            try:
                await message_links.resolve(self, item, arg)
            except message_links.InvalidLink as exc:
                return await self.ask_link(item, plain_poem, str(exc))
            if item.selection:
                return await self.start_selection(item, ("one", plain_poem))
            return await self.perform(item, "audience", "one")
        if action in {"pick", "address"}:
            return await self.change_result(item, action, arg)
        if action == "submit":
            return await self.submit(item)
        if action in {"return", "reject"}:
            return await self.decide(item, action, arg)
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
            if item.selection and item.stage == "draft":
                return await self.reopen_selection(item)
            await self.view(item)
            return
        if action == "masks":
            await self.masks(item)
            return
        if action == "mode":
            if arg == "war" and not self.chief:
                raise Unavailable("Нет доступа к /news.")
            draft_state.configure(item, action, arg)
            if arg == "war":
                self.book.save(item)
                await self.war.start(target=(item.id, item.version))
                return
            await self.context_menu(item)
            return
        if action == "occasion":
            draft_state.configure(item, action, arg)
            self.book.save(item)
            await self.context_menu(item)
            return
        if action == "news_view":
            if not self.chief or item.manual_text or item.mode != "war" or "line" not in item.war:
                raise Unavailable("Этот вид записи недоступен.")
            if arg not in news_format.available(item.war):
                raise Unavailable("Этот вид записи недоступен.")
            proposed = replace(item, war=dict(item.war, view=arg))
            proposed.text, proposed.entities = news_format.render(proposed.war)
            return await self.view(item, proposed=proposed)
        if action in {"period", "toggle", "continue"}:
            draft_state.configure(item, action, arg)
            await self.context_menu(item, update=True, confirm=action == "continue")
            return
        if action == "resolve":
            target = item.recipients[arg]
            actions = [self.button(item, "Уже отправлено", "seen", arg)]
            if not delivery.needs_correction(item) and delivery.can_retry(self.runtime, item, target):
                actions.append(self.button(item, "Повторить отправку", "again", arg))
            await self.ui.post(f"{destination(target)} · {delivery.identity(item)}. Доставка не подтверждена. "
                               "Повтор может создать дубликат.",
                               *actions, self.button(item, "Пропустить", "skip", arg),
                               parent=item.reviewer_mid or item.preview_mid or None)
            return
        if action in {"send", "retry", "resume", "again", "seen", "skip"}:
            if self.runtime.paused() and action not in {"seen", "skip"}:
                raise Unavailable("Идёт обслуживание. Публикацию можно продолжить позже.")
            if action == "send":
                if not publishable(item.text) or not item.frozen or item.stage not in {"draft", REVIEW}:
                    raise Unavailable("Подтверди текущий предпросмотр.")
                await compose.snapshot(self.runtime, item)
                if not self.book.current(item) or not self.visible(item):
                    raise Unavailable("Заявка отозвана.")
                if item.stage == REVIEW:
                    item.submitted.clear()
                item.stage = PUBLISHING
                self.book.save(item)
                self.book.stop_selection(item)
            await delivery.deliver(self.runtime, self.book, item, action, arg)
            await self.report(item)
            return
        if action in {"ask_edit", "ask_replace", "ask_return", "ask_custom"}:
            prompt = ("Ответь на это сообщение и опиши, что изменить." if action == "ask_edit" else
                      f"Пришли весь новый текст одним ответом до {LIMIT} знаков с пробелами и переносами.")
            if action == "ask_custom":
                prompt = f"Ответь своим текстом для «{destination(item.recipients[0])}» до {LIMIT} знаков. Затем покажу предпросмотр."
            elif action == "ask_return":
                prompt = "Ответь на это сообщение замечаниями для автора."
            if action in {"ask_replace", "ask_custom"}:
                prompt += " Сохраню текст, выделения и ссылки как в твоём сообщении."
            mid = await self.ui.post(prompt, reply=True)
            self.edits[mid] = (item.id, item.version, action.removeprefix("ask_"))
            return
        if action == "refresh":
            item.pending_wartime = None
            item.captured = False
            item.audience = ""
            item.context.clear()
            item.context_ready = False
            item.refs.clear()
            item.history_count = 0
            item.parent = item.thread = 0
            item.extra_reply = 0
            if item.selection:
                item.selection.parent = item.selection.thread = 0
            item.boundary = None
            item.declined = False
            item.entities = []
            item.manual_text = False
            item.text = item.mask = item.edit = item.edition = ""
            await self.context_menu(item)
            return
        if action == "audience":
            item.audience = arg
        quote_mid = proposed = None
        if action in {"replace", "custom"}:
            if not publishable(arg):
                if action == "custom":
                    return await self.ui.post("Текст должен содержать от 1 до 300 знаков. Пришли исправленный вариант.",
                                              self.button(item, "Прислать свой текст", "ask_custom"))
                if item.stage == REVIEW:
                    await self.ui.post("Замена должна содержать от 1 до 300 знаков.")
                    return await self.review_card(item)
                if item.stage == PUBLISHING:
                    await self.ui.post("Замена должна содержать от 1 до 300 знаков.")
                    return await self.report(item)
                return await self.too_long(item, len(arg))
            try:
                marks = formatting.manual_entities(arg, entities)
            except ValueError:
                return await self.format_error(item, action)
            await self.freeze(item)
            proposed = replace(item, text=arg, entities=marks, manual_text=True, edit="",
                               manual_mask=False, declined=False)
            if item.stage == PUBLISHING:
                proposed.recipients = self.remaining(item)
                if not proposed.recipients:
                    return await self.report(item)
                proposed.stage = REVIEW if item.via_review else "draft"
            if action == "custom":
                proposed.selection = replace(item.selection)
                apply_custom(proposed)
        else:
            if not self.chief and self.runtime.paused():
                raise Unavailable("Идёт обслуживание. Продолжи работу после возвращения Лизы.")
            if action != "repeat_edit":
                if item.text or action not in {"choose", "another"}:
                    item.pending_wartime = None
                item.edit = arg if action == "edit" else ""
            self.book.save(item)
            task = asyncio.create_task(compose.generate(
                self.runtime, self.book, item, choose=action == "choose",
                mask=arg if action == "another" else None,
                show_target=self.ui.post if action in {"audience", "choose"} else None,
                **({"reviewer": self.ui.owner} if item.stage == REVIEW else {}),
            ))
            self.book.generations[item.id] = task
            try:
                quote_mid, proposed = await task
            except asyncio.CancelledError:
                if asyncio.current_task().cancelling():
                    raise
                raise Unavailable("Доступ к переписке изменился. Черновик отменён.") from None
            finally:
                self.book.generations.pop(item.id, None)
                if item.war.get("first_mask") and not item.text and self.book.current(item):
                    # Первая попытка не дала черновика. Повод снова свободен.
                    item.war = {}
                    self.book.save(item)
            if not self.book.current(item):
                raise Unavailable("Черновик недоступен.")
            if not proposed:
                item.manual_mask = bool(action == "another" and arg)
                self.book.save(item)
        if proposed and not await self.view(item, proposed=proposed, quote_mid=quote_mid):
            return
        if self.runtime.admin:
            record = self.runtime.admin.book.event
            key = f"draft:{item.id}:{item.version}"
            kind = {"another": "variant", "repeat_edit": "edit"}.get(action, action)
            if item.declined:
                safe(record, key, "decline", own=int(self.chief))
            else:
                safe(record, key, "draft", own=int(self.chief))
                if kind in {"variant", "edit", "replace"}:
                    safe(record, key + ":change", kind, own=int(self.chief))
        if not proposed:
            await self.view(item, quote_mid=quote_mid)

    async def format_error(self, item, action):
        if not self.book.current(item):
            return
        retry = "ask_custom" if action == "custom" else "ask_replace"
        buttons = []
        if self.has(item, "edit") or (item.stage == REVIEW and self.chief) or self.can_correct(item):
            title = "Прислать свой текст" if action == "custom" else "Править текст"
            buttons.append(self.button(item, title, retry))
        if item.text:
            buttons.append(self.button(item, "Вернуться к предпросмотру", "open"))
        await self.ui.post("Не удалось показать текст с этим оформлением. Черновик сохранён. "
                           "Проверь ссылки и выделения и пришли исправленный текст вручную.", *buttons)
