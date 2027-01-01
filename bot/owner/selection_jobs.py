"""Запросы работают с копиями. Очередь сохраняет результаты по одному."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import replace

from .. import lisa_mode, ratelimit, request_runtime
from . import compose
from .compose import COMMANDS, Unavailable
from .ledger import safe, track

log = logging.getLogger(__name__)


def check(publisher, item, key):
    if (not publisher.book.current(item) or item.stage != "draft" or not item.selection
            or item.selection.key != key or item.selection.phase != "active"
            or item.owner != publisher.ui.owner or not publisher.ui.valid()
            or not publisher.has(item, "generate")):
        raise Unavailable("Подборка больше недоступна.")
    if not publisher.chief and publisher.runtime.paused():
        raise Unavailable("Идёт обслуживание. Продолжи работу после возвращения Лизы.")
    room = compose.group(publisher.runtime, item)
    if item.boundary is not None:
        compose.check(publisher.runtime, item, room)


class Queue:
    def __init__(self, publisher, item):
        self.publisher = publisher
        self.item = item
        self.selection = item.selection
        self.key = self.selection.key
        self.task = None
        self.pending = {}

    def cancel(self):
        if self.task:
            self.task.cancel()

    def check(self):
        check(self.publisher, self.item, self.key)

    async def choose(self, edition, modes):
        item, publisher = self.item, self.publisher
        runtime = publisher.runtime
        async with ratelimit.variant():
            self.check()
            rows = await compose.snapshot(runtime, replace(item, parent=0, thread=0))
            self.check()
            history = compose.numbered_history(runtime.store, item.recipients[0]["chat"], rows)
            with track(runtime.bot, "/send · Выбор адресата", publisher.chief):
                index = await compose.choose_message(edition, modes[0], history, also=modes[1:])
            self.check()
            if index is None:
                return False
            row = rows[index]
            self.selection.parent = row["ids"][0]
            self.selection.thread = row["thread"]
            publisher.book.save(item)
            return True

    async def generate(self, job):
        batch = self.selection
        addressed = job.audience == "one"
        original = batch.variants[job.previous - 1] if job.previous else None
        copy = replace(self.item, selection=None, mode=job.mode, audience=job.audience,
                       parent=batch.parent if addressed else 0, thread=batch.thread if addressed else 0,
                       text="", edit="", entities=[], mask=original.mask if original else "")
        runtime = self.publisher.runtime
        async with ratelimit.variant():
            self.check()
            rows = await compose.snapshot(runtime, copy)
            self.check()
            if job.wartime is None:
                job.wartime = compose.generation_mode(copy)
                self.publisher.book.save(self.item)
            with track(runtime.bot, "/send · " + COMMANDS[job.mode].title, self.publisher.chief), lisa_mode.generation(job.wartime):
                edition = compose.group_edition()
                compose.pin_edition(copy, edition)
                await compose.write(runtime, copy, edition, rows, job.requested_mask or None, self.check)
            self.check()
            await compose.snapshot(runtime, copy)
            self.check()
        return copy

    async def show(self, number):
        self.check()
        if number:
            try:
                await self.publisher.show_variant(self.item, number)
            except Unavailable:
                raise
            except Exception as exc:
                # Прогресс предложит открыть сохранённую реплику без новой генерации.
                log.warning("Не доставлен вариант подборки (%s)", type(exc).__name__)
        try:
            self.check()
            await self.publisher.progress(self.item)
        except Unavailable:
            raise
        except Exception as exc:
            log.warning("Не обновлён счётчик подборки (%s)", type(exc).__name__)

    async def process(self):
        item, batch, publisher = self.item, self.selection, self.publisher
        with lisa_mode.generation(compose.generation_mode(item)):
            edition = compose.group_edition()
        self.check()
        compose.pin_edition(item, edition)
        if not item.context_ready:
            await compose.prepare(publisher.runtime, item, edition)
            self.check()
            publisher.book.save(item)
        while True:
            self.check()
            # Повтор выбора может прийти, пока ещё пишется дневник.
            targets = list(dict.fromkeys(j.mode for j in batch.variants
                                         if j.state == "queued" and j.audience == "one"))
            if targets and not batch.parent:
                try:
                    found = await self.choose(edition, targets)
                    state = "declined"
                except Unavailable:
                    raise
                except Exception as exc:
                    log.warning("Не удалось выбрать адресата подборки (%s)", type(exc).__name__)
                    found, state = False, "choice_error"
                if not found:
                    self.check()
                    for job in batch.variants:
                        if job.audience == "one" and job.state == "queued":
                            job.state = state
                    publisher.book.save(item)
                    await self.show(0)
                    continue
            await publisher.show_target(item)
            for n, job in enumerate(batch.variants, 1):
                if len(self.pending) >= 2:
                    break
                if job.state == "queued":
                    job.state = "running"
                    self.pending[asyncio.create_task(self.generate(job))] = n
            if not self.pending:
                return
            done, _ = await asyncio.wait(self.pending, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                self.check()
                number = self.pending.pop(task)
                variant = batch.variants[number - 1]
                try:
                    result = task.result()
                except Exception as exc:
                    log.warning("Не получен вариант подборки (%s)", type(exc).__name__)
                    variant.state = "failed"
                else:
                    variant.state = "ready"
                    variant.wartime = result.wartime
                    variant.text, variant.mask, variant.entities = result.text, result.mask, result.entities
                    if item.identity and item.refs:
                        item.captured = True
                    if publisher.runtime.admin:
                        safe(publisher.runtime.admin.book.event, f"selection:{item.id}:{number}",
                             "variant" if variant.previous else "draft", own=int(publisher.chief))
                publisher.book.save(item)
                await self.show(number)

    async def run(self):
        item, publisher = self.item, self.publisher
        book = publisher.book
        if book.selections.get(item.id) is not self:
            return
        self.task = asyncio.current_task()
        try:
            async with ratelimit.public(uid=item.owner, chat=item.recipients[0]["chat"], batch=True):
                await self.process()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if book.current(item) and item.stage == "draft" and self.selection.key == self.key:
                for job in self.selection.variants:
                    if job.state in {"queued", "running"}:
                        job.state = "interrupted"
                book.save(item)
                if isinstance(exc, compose.HistoryChanged):
                    return await publisher.outdated_selection(item)
                message = str(exc) if isinstance(exc, Unavailable) else "Подборка прервана. Открой /admin → Требуют решения."
                log.warning("Подборка прервана (%s)", type(exc).__name__)
                await publisher.ui.post(message)
        finally:
            if book.selections.get(item.id) is self:
                book.selections.pop(item.id)
            for task in self.pending:
                task.cancel()
            if self.pending:
                await asyncio.gather(*self.pending, return_exceptions=True)


async def schedule(publisher, item):
    if item.id not in publisher.book.selections:
        runner = Queue(publisher, item)
        publisher.book.selections[item.id] = runner
        await request_runtime.after_admission(runner.run)
