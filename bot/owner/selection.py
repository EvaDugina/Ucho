"""Счётчики, выбор версий и единая публикация в одной беседе."""

from __future__ import annotations

from dataclasses import replace

from aiogram.utils.keyboard import InlineKeyboardBuilder

from .. import lisa_mode
from ..services import apples
from . import compose, selection_jobs
from .compose import AUDIENCES, COMMANDS, Unavailable
from .publications import Selection, Variant, destination, publishable

MODES = ("free", "question", "thought", "poem")
MAX_VARIANTS = 12


def keyboard(item, number, buttons):
    builder = InlineKeyboardBuilder()
    for label, action in buttons:
        builder.button(text=label, callback_data=f"pick:{item.id}:{item.selection.key}:{number}:{action}")
    return builder.adjust(1).as_markup()


def address(item, audience):
    item.audience = audience
    item.parent = item.selection.parent if audience == "one" else 0
    item.thread = item.selection.thread if audience == "one" else 0


def use_variant(item, number):
    job = item.selection.variants[number - 1]
    if job.state != "ready":
        raise Unavailable("Вариант ещё не готов.")
    item.selection.selected = number
    item.selection.custom = False
    item.mode, item.text, item.entities = job.mode, job.text, list(job.entities)
    item.mask, item.manual_mask, item.edit = job.mask, bool(job.requested_mask), ""
    address(item, job.audience)


def apply_custom(item, text):
    item.selection.selected = 0
    item.selection.custom = True
    item.mode, item.text, item.entities = "free", text, []
    item.mask, item.manual_mask, item.edit = "", False, ""
    address(item, "none")


class SelectionFlow:
    async def outdated_selection(self, item):
        await self.ui.post("Лиза уже выступила в беседе. Начни новую подборку с актуальной перепиской.",
                           self.button(item, "Новая подборка", "new_selection"),
                           self.button(item, "Отменить черновик", "cancel"))

    async def counters(self, item, *, update=False):
        batch = item.selection
        counts = batch.counts if batch else {}
        total = sum(counts.values())
        actions = []
        for mode in MODES:
            amount = counts.get(mode, 0)
            title = COMMANDS[mode].title
            actions.append(self.button(item, "−" if amount else "·", "count", (mode, -1 if amount else 0)))
            if total:
                actions.append(self.button(item, f"{title} · {amount}", "count",
                                           (mode, 1 if total < MAX_VARIANTS else 0)))
            else:
                # Быстрый одиночный путь сохраняет существующие меню команды.
                actions.append(self.button(item, title + " · 0", "mode", mode))
            actions.append(self.button(item, "+" if total < MAX_VARIANTS else "·", "count",
                                       (mode, 1 if total < MAX_VARIANTS else 0)))
        if total:
            actions.extend([self.button(item, "Сбросить", "reset_counts"),
                            self.button(item, f"Продолжить · {total}", "counts_done")])
        if self.chief and not total:
            actions.append(self.button(item, COMMANDS["war"].title, "mode", "war"))
        actions.append(self.button(item, "Отмена", "cancel"))
        text = (f"{destination(item.recipients[0])}\nРежим Лизы · {lisa_mode.label(item.wartime)}\n"
                f"Выбрано {total} из {MAX_VARIANTS}\n"
                "Собери подборку кнопками − и +." + ("" if total else " Для одной реплики нажми на название."))
        item.context_mid = await self.ui.post(text, *actions, widths=(3, 3, 3, 3, 1),
                                              replace=item.context_mid if update else None)

    async def count_action(self, item, action, arg):
        if item.source or item.everyone or item.mode:
            raise Unavailable("Этот выбор закрыт.")
        if action == "reset_counts":
            item.selection = None
        elif action == "count":
            mode, direction = arg
            if mode not in MODES or direction not in {-1, 0, 1}:
                raise Unavailable("Неизвестная команда.")
            batch = item.selection or Selection()
            count = batch.counts.get(mode, 0) + direction
            if count < 0 or sum(batch.counts.values()) + direction > MAX_VARIANTS:
                raise Unavailable("Проверь число вариантов.")
            if count:
                batch.counts[mode] = count
            else:
                batch.counts.pop(mode, None)
            item.selection = batch if batch.counts else None
        else:
            if not item.selection or not 1 <= sum(item.selection.counts.values()) <= MAX_VARIANTS:
                raise Unavailable("Выбери от 1 до 12 вариантов.")
            item.mode = next(iter(item.selection.counts))
            item.selection.phase = "context"
            item.context_mid = 0
            item.wartime = lisa_mode.state()[0]
            with lisa_mode.using(item.wartime):
                return await self.context_menu(item)
        self.book.save(item)
        await self.counters(item, update=True)

    async def selection_audience(self, item):
        batch = item.selection
        batch.phase = "audience"
        self.book.save(item)
        modes = batch.counts
        if "question" not in modes and "poem" not in modes:
            return await self.start_selection(item, ("none", False))
        audiences = COMMANDS["question" if "question" in modes else "poem"].audiences
        actions = []
        mixed = "question" in modes and "poem" in modes
        for audience in audiences:
            if audience == "one" and not item.has_people:
                continue
            label = AUDIENCES[audience]
            actions.append(self.button(item, label, "start_selection", (audience, False)))
            if mixed:
                actions.append(self.button(item, label + " · стих без адресата", "start_selection", (audience, True)))
        title = "Кому адресовать вопрос и стихотворение?" if mixed else "Кому адресовать реплику?"
        await self.ui.post(title, *actions, *self.link_buttons(item),
                           self.button(item, "Изменить контекст", "refresh"),
                           self.button(item, "Отмена", "cancel"))

    async def start_selection(self, item, choice):
        batch = item.selection
        if not batch or batch.phase != "audience":
            raise Unavailable("Подборка уже запущена.")
        active_mode = lisa_mode.state()[0]
        if active_mode != item.wartime:
            item.wartime = active_mode
            await self.ui.post("Режим Лизы изменился. Проверь контекст ещё раз.")
            with lisa_mode.using(item.wartime):
                return await self.perform(item, "refresh")
        audience, plain_poem = choice
        if audience == "one" and not item.has_people:
            raise Unavailable("Нет доступных реплик участников.")
        await self.freeze(item)
        await compose.snapshot(self.runtime, item)
        if not self.book.current(item) or not self.has(item, "generate"):
            raise Unavailable("Подборка недоступна.")
        compose.pin_edition(item, compose.group_edition())
        for mode, count in batch.counts.items():
            target = "none" if mode in {"free", "thought"} or (plain_poem and mode == "poem") else audience
            if target not in COMMANDS[mode].audiences:
                raise Unavailable("Проверь адресата.")
            batch.variants.extend(Variant(mode, target) for _ in range(count))
        batch.phase = "active"
        self.book.save(item)
        try:
            await self.progress(item)
        except Exception:
            for job in batch.variants:
                job.state = "interrupted"
            if self.book.current(item):
                self.book.save(item)
            raise
        await selection_jobs.schedule(self, item)

    async def show_target(self, item):
        batch = item.selection
        if not batch.parent or batch.quote_mid:
            return
        target = replace(item, parent=batch.parent, thread=batch.thread)
        rows = await compose.snapshot(self.runtime, target)
        selection_jobs.check(self, item, batch.key)
        batch.quote_mid = await self.ui.post(compose.reply_preview(target, rows), parent=batch.mid or None)
        selection_jobs.check(self, item, batch.key)

    async def progress(self, item, *, reopening=False):
        batch = item.selection
        selection_jobs.check(self, item, batch.key)
        jobs = batch.variants
        ready = sum(j.state == "ready" for j in jobs)
        lines = [f"Подборка · {destination(item.recipients[0])}", lisa_mode.label(item.wartime),
                 f"Готово {ready} из {len(jobs)}"]
        buttons = []
        if self.has(item, "edit"):
            buttons.append(("Прислать свой текст", "custom"))
        if failed := sum(j.state == "failed" for j in jobs):
            lines.append(f"Не удалось подготовить · {failed}")
        if any(j.state in {"declined", "choice_error"} for j in jobs):
            declined = any(j.state == "declined" for j in jobs)
            lines.append("Лиза не нашла подходящей реплики." if declined else "Не удалось выбрать адресата.")
            buttons.extend([("Повторить выбор адресата", "choose"), ("Всей компании", "company")])
        if any(j.state == "interrupted" for j in jobs):
            buttons.append(("Продолжить незавершённые", "resume"))
        if not reopening and any(j.state == "ready" and not j.mid for j in jobs):
            buttons.append(("Показать готовые варианты", "show"))
        buttons.append(("Отменить подборку", "cancel"))
        mid = await self.ui.post("\n".join(lines), markup=keyboard(item, 0, buttons), replace=batch.mid or None)
        selection_jobs.check(self, item, batch.key)
        batch.mid = mid
        self.book.save(item)
        await self.show_target(item)

    async def show_variant(self, item, number):
        batch = item.selection
        selection_jobs.check(self, item, batch.key)
        job = batch.variants[number - 1]
        label = f"№{number} · {COMMANDS[job.mode].title}"
        if job.state == "ready":
            mood = compose.group_edition().moods.get(job.mask)
            if mood:
                label += " · " + mood[0]
            text = job.text
            buttons = [("Выбрать · " + label, "pick"), (apples.ANOTHER_LABEL, "more")]
            if self.has(item, "edit"):
                buttons.append(("Прислать свой текст", "custom"))
        elif job.state == "failed":
            text = label + "\nНе удалось получить текст."
            buttons = [("Повторить этот вариант", "retry")]
        else:
            return
        parent = batch.quote_mid if job.audience == "one" else batch.mid
        mid = await self.ui.post(text, parent=parent, markup=keyboard(item, number, buttons),
                                 poem=job.mode == "poem" and bool(job.text), entities=job.entities)
        selection_jobs.check(self, item, batch.key)
        job.mid = mid
        self.book.save(item)

    async def reopen_selection(self, item):
        batch = item.selection
        if batch.phase == "counts":
            return await self.counters(item)
        if batch.phase != "active":
            return await self.perform(item, "refresh")
        await compose.snapshot(self.runtime, item)
        await self.progress(item, reopening=True)
        for n, job in enumerate(batch.variants, 1):
            if not job.mid:
                await self.show_variant(item, n)
        if item.text:
            await self.view(item)

    async def selection_click(self, query):
        fields = query.data.split(":")
        if len(fields) != 5 or not fields[3].isascii() or not fields[3].isdecimal() or len(fields[3]) > 8:
            return
        _, pid, key, index, action = fields
        item = self.book.items.get(pid)
        if not item or not item.selection or item.owner != self.ui.owner or item.id in self.busy:
            return
        batch = item.selection
        if (batch.key != key or item.stage != "draft" or batch.phase != "active"
                or int(index) > len(batch.variants) or query.id in batch.seen):
            return
        n = int(index)
        job = batch.variants[n - 1] if n else None
        if query.message.message_id != (job.mid if job else batch.mid):
            return
        if query.data != f"pick:{pid}:{key}:{n}:{action}":
            return
        if not job and action == "cancel":
            return await self.act(pid, item.version, "cancel")
        with lisa_mode.using(item.wartime):
            try:
                selection_jobs.check(self, item, key)
            except compose.HistoryChanged:
                return await self.outdated_selection(item)
            batch.seen.append(query.id)
            self.book.save(item)
            if not job or action == "custom":
                return await self.selection_control(item, action)
            if action == "retry" and job.state == "failed":
                job.state, job.mid = "queued", 0
                self.book.save(item)
                return await selection_jobs.schedule(self, item)
            if job.state != "ready":
                return
            if action == "pick":
                await compose.snapshot(self.runtime, replace(item, parent=batch.parent if job.audience == "one" else 0,
                                                             thread=batch.thread if job.audience == "one" else 0))
                selection_jobs.check(self, item, key)
                return await self.act(pid, item.version, "pick", n)
            if action == "more":
                choices = [
                    (("✓ " if mask == job.mask else "") + mood[0], self.extra, pid, key, n, mask)
                    for mask, mood in compose.group_edition().moods.items()
                ]
                await self.ui.post(f"Вариант №{n} · Выбери настроение.",
                                   ("Пусть Лиза выберет другую", self.extra, pid, key, n, ""),
                                   *choices, ("Назад", self.ui.post, "Варианты остались в подборке."),
                                   widths=(1, 3), parent=job.mid, scope=key)

    async def selection_control(self, item, action):
        batch = item.selection
        if action == "custom":
            return await self.act(item.id, item.version, "ask_custom")
        if action == "show":
            await compose.snapshot(self.runtime, item)
            for n, job in enumerate(batch.variants, 1):
                if job.state == "ready" and not job.mid:
                    await self.show_variant(item, n)
            return
        if action not in {"choose", "company", "resume"}:
            return
        states = {"interrupted"} if action == "resume" else {"declined", "choice_error"}
        jobs = [job for job in batch.variants if job.state in states]
        if not jobs:
            return
        for job in jobs:
            if action == "company":
                job.audience = "company"
            job.state = "queued"
        self.book.save(item)
        await selection_jobs.schedule(self, item)

    async def extra(self, pid, key, number, mask):
        item = self.book.items.get(pid)
        if not item:
            return
        with lisa_mode.using(item.wartime):
            selection_jobs.check(self, item, key)
            if mask and mask not in compose.group_edition().moods:
                raise Unavailable("Настроение недоступно.")
            batch = item.selection
            original = batch.variants[number - 1]
            batch.variants.append(Variant(original.mode, original.audience, number, mask))
            self.book.save(item)
            await selection_jobs.schedule(self, item)

    async def change_result(self, item, action, arg):
        batch = item.selection
        if action == "pick":
            use_variant(item, arg)
        elif action == "address":
            if not batch.custom or not batch.parent or arg not in {"none", "one"}:
                raise Unavailable("Ответ участнику недоступен.")
            await compose.snapshot(self.runtime, replace(item, parent=batch.parent if arg == "one" else 0,
                                                         thread=batch.thread if arg == "one" else 0))
            address(item, arg)
        elif action == "custom":
            if not publishable(arg):
                await self.ui.post("Текст должен содержать от 1 до 300 знаков. Пришли исправленный вариант.",
                                   self.button(item, "Прислать свой текст", "ask_custom"))
                return
            apply_custom(item, arg)
        self.book.save(item)
        await self.view(item)
