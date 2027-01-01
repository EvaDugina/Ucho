"""Последовательные изменения в беседе, независимые генерации между беседами."""
from __future__ import annotations

import asyncio
import logging
import time
from collections import defaultdict

from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter

from .. import config, ratelimit
from ..callbacks import remove_buttons
from ..errors import LLMError
from ..owner.ledger import safe, track
from . import channels, consent, delivery, voice
from .state import Room
from .store import Store

log = logging.getLogger(__name__)
MAX_ATTEMPTS = 3


class Runtime:
    admin = None
    admin_unavailable = False

    def paused(self):
        return self.admin_unavailable or bool(self.admin and self.admin.book.epoch)

    def initiatives(self):
        return self.jobs_enabled and not self.paused() and not (self.admin and self.admin.book.stop)

    def __init__(self, bot, *, store=None, clock=time.time, jobs_enabled=None):
        self.bot = bot
        self.jobs_enabled = config.GROUP_JOBS_ENABLED if jobs_enabled is None else jobs_enabled
        self.store = store or Store(bot.id)
        self.clock = clock
        self.rooms = {}
        self.blocked = set()
        self.channels = channels.load(self.store, self.blocked)
        # В резервном образе прежний consent хранит запросы до остановки процесса.
        self.notices = {}
        self.locks = defaultdict(asyncio.Lock)
        self.tasks = {}
        self.cleanups = set()
        self.generating = {}
        self.replaying = True
        for chat in self.store.chats():
            try:
                self.rooms[chat] = self.store.load(chat)
            except Exception as exc:
                self.blocked.add(chat)
                log.error("group state unavailable: %s", type(exc).__name__)

    def now(self):
        return int(self.clock())

    def room_for(self, invite):
        return next((r for r in self.rooms.values() if r.invite == invite), None)

    async def check(self, room, *, writing=False):
        if isinstance(room, channels.Channel):
            return await channels.check(self, room, writing=writing)
        status = await self.bot.get_chat_member(room.chat, self.bot.id)
        if not delivery.member(status):
            self.close(room)
            return False
        admin = status.status == "administrator"
        if admin != room.admin:
            if not admin:
                consent.forget(self, room.chat)
            room.set_admin(admin, self.now())
            if self.admin:
                safe(self.admin.book.visibility, room, not admin)
            self.store.save(room)
        if not writing:
            return True
        chat = await self.bot.get_chat(room.chat)
        if room.rename(chat.title):
            self.store.save(room)
        if status.status in {"administrator", "creator"}:
            return True
        # У обычного участника ограничения заданы на уровне самой беседы.
        permissions = chat.permissions if status.status == "member" else status
        return getattr(permissions, "can_send_messages", None) is True

    def cleanup(self, work):
        # Telegram не должен задерживать отзыв согласия или выход из группы.
        task = asyncio.create_task(work)
        self.cleanups.add(task)
        task.add_done_callback(self.cleanups.discard)

    def close_panels(self, room, *, replaced=False):
        owner = config.OWNER_TELEGRAM_ID
        mids = [job.get("notice_id") for job in room.unconfirmed.values()]
        if room.stage in {"pending", "uncertain"}:
            mids.append(room.request_id if room.stage == "pending" else room.notice_id)
        for mid in mids:
            if mid:
                self.cleanup(remove_buttons(self.bot, owner, mid))
        for uid, panel in list(room.panels.items()):
            # После выхода остаётся возможность отозвать своё согласие.
            if not replaced and uid in room.grants and "revoke" in panel.get("actions", ["revoke"]):
                continue
            if panel.get("mid"):
                del room.panels[uid]
                self.cleanup(remove_buttons(self.bot, int(uid), panel["mid"]))

    def close(self, room):
        consent.forget(self, room.chat)
        self.close_panels(room)
        if self.admin:
            safe(self.admin.away.pause, room)
            safe(self.admin.book.event, "left:" + room.invite, "visibility", chat=room.chat,
                 own=2, available=False)
        self.interrupt(room)
        room.stage = "left"
        room.publication_epoch = ""
        room.replies.clear()
        room.unconfirmed.clear()
        room.set_admin(False, self.now())
        room.automatic = {}
        room.retry_at = 0
        self.store.save(room)

    def interrupt(self, room, *, automatic_only=False):
        """Остановить устаревшую генерацию, не отменяя отправку с неизвестным исходом."""
        current = self.generating.get(room.chat)
        if current and (not automatic_only or current[0]["kind"] != "reply"):
            current[1].cancel()

    def enqueue(self, room):
        chat = room.chat
        if self.replaying or chat in self.tasks or room.retry_at > self.now():
            return
        task = asyncio.create_task(self.run(chat))
        self.tasks[chat] = task

        def finished(_):
            self.tasks.pop(chat, None)
            latest = self.rooms[chat]
            if not self.paused() and (latest.replies or latest is not room or
                    (self.initiatives() and latest.automatic.get("resumed") and latest.due(self.now()))):
                self.enqueue(latest)

        task.add_done_callback(finished)

    def tick(self):
        for room in list(self.rooms.values()):
            if (room.stage == "leaving" or (room.stage == "approved" and not self.paused())
                    or (room.stage == "pending" and not room.request_id)
                    or (room.stage == "uncertain" and not room.notice_id)
                    or any(not job.get("notice_id") for job in room.unconfirmed.values())
                    or (room.replies and not self.paused()) or (self.initiatives() and room.due(self.now()))):
                self.enqueue(room)

    async def shutdown(self):
        self.replaying = True
        if self.notices:
            for chat in self.rooms:
                consent.forget(self, chat)
        tasks = list(self.tasks.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await asyncio.gather(*self.cleanups, return_exceptions=True)

    async def run(self, chat):
        try:
            await self._run(chat)
        except Exception as exc:
            # Ошибки API иногда содержат текст, адреса и значения кнопок.
            log.warning("group dispatch failed: %s", type(exc).__name__)
            room = self.rooms[chat]
            delay = exc.retry_after if isinstance(exc, TelegramRetryAfter) else 60
            room.retry_at = self.now() + max(1, delay)

    def _failed(self, room, job, exc):
        # Ошибки формата уже прошли один повтор внутри generate_json.
        permanent = isinstance(exc, (TelegramBadRequest, TelegramForbiddenError, ValueError)) or (
            isinstance(exc, LLMError) and not exc.retryable
        )
        failures = job.get("failures", 0) + 1
        if permanent or failures >= MAX_ATTEMPTS:
            room.last_failure = dict(kind=job["kind"], seq=job["seq"], at=self.now(),
                                     attempts=failures, reason=type(exc).__name__)
            room.finish_job(job, self.now())
        else:
            job["failures"] = failures
            delay = exc.retry_after if isinstance(exc, TelegramRetryAfter) else 60 * failures
            room.retry_at = self.now() + max(1, delay)
        self.store.save(room)
        log.warning("group job failed (%s/%s): %s", failures, MAX_ATTEMPTS, type(exc).__name__)

    async def _run(self, chat):
        async with self.locks[chat]:
            room = self.rooms[chat]
            if room.stage == "left":
                return
            if room.stage in {"pending", "uncertain"}:
                await delivery.notify(self.bot, self.store, room)
                return
            if room.stage != "active" and not await self.check(room):
                return
            if room.stage == "leaving":
                await self.bot.leave_chat(chat)
                self.close(room)
                return
            if room.stage == "approved":
                if self.paused():
                    return
                await delivery.welcome(self.bot, self.store, room, self.now())
                return
            if room.stage != "active":
                return
            if not room.replies and room.unconfirmed:
                await delivery.notify_delivery(self.bot, self.store, room)
            if not room.available or self.paused():
                return
            if room.replies:
                job = room.replies[0]
            elif self.initiatives() and (kind := room.due(self.now())):
                if room.automatic.get("kind") != kind:
                    room.automatic = {"kind": kind, "seq": room.seq}
                    self.store.save(room)
                job = room.automatic
            else:
                return
            try:
                if not await self.check(room):
                    return
            except Exception as exc:
                self._failed(room, job, exc)
                return

        def valid():
            if self.rooms.get(chat) is not room or not room.available or self.paused():
                return False
            if job["kind"] == "reply":
                return bool(room.replies) and room.replies[0] is job
            return self.initiatives() and room.automatic is job and room.due(self.now()) == job["kind"]

        # Пока модель отвечает, продолжаем принимать сообщения и отзывы согласий.
        text = job.get("text")
        if not valid():
            return
        if not text:
            generation = asyncio.create_task(self.generate(room, job, valid))
            self.generating[chat] = (job, generation)
            try:
                text = await generation
            except Exception as exc:
                async with self.locks[chat]:
                    if valid():
                        self._failed(room, job, exc)
                return
            except asyncio.CancelledError:
                if asyncio.current_task().cancelling():
                    raise
                return
            finally:
                self.generating.pop(chat, None)
        async with self.locks[chat]:
            try:
                if not valid() or not await self.check(room) or not valid():
                    return
                if text:
                    job["text"] = text
                    await delivery.send_job(self.bot, self.store, room, job, text, self.now())
                elif self.admin:
                    safe(self.admin.book.event, f"silent:{chat}:{job['seq']}:{job['kind']}",
                         "decline", own=2, chat=chat)
            except Exception as exc:
                if job.get("sending") and not valid():
                    await delivery.notify_delivery(self.bot, self.store, room)
                elif valid():
                    self._failed(room, job, exc)
                return
            room.finish_job(job, self.now())
            self.store.save(room)

    async def generate(self, room, job, valid):
        async with ratelimit.public(chat=room.chat, uid=job.get("uid")):
            with track(self.bot, job["kind"], job.get("uid") == config.OWNER_TELEGRAM_ID):
                return await voice.generate(self.store, room, job, self.now(), valid)

    async def membership(self, change, update_id):
        chat = change.chat.id
        if chat in self.blocked:
            return
        async with self.locks[chat]:
            room = self.rooms.get(chat)
            at = int(change.date.timestamp())
            if room and (at, update_id) <= (room.member_at, room.member_update):
                return
            if not delivery.member(change.new_chat_member):
                if room:
                    room.member_at = at
                    room.member_update = update_id
                    self.close(room)
                return
            if not room or room.stage == "left" or not delivery.member(change.old_chat_member):
                previous = room
                room = Room(chat, change.chat.title or str(chat), joined=at,
                            invited_by=change.from_user.full_name)
                if previous:
                    consent.forget(self, chat)
                    self.close_panels(previous, replaced=True)
                    self.interrupt(previous)
                    room.seq = room.reset = previous.seq
                    room.grants = previous.grants
                    room.last_service_mid = previous.last_service_mid
                self.rooms[chat] = room
                if self.admin:
                    safe(self.admin.directory.joined, chat)
            room.member_update = update_id
            room.member_at = at
            room.rename(change.chat.title)
            was_admin = room.admin
            room.set_admin(change.new_chat_member.status == "administrator", at)
            if self.admin and room.admin != was_admin:
                safe(self.admin.book.visibility, room, was_admin)
            if not room.admin:
                consent.forget(self, chat)
                self.interrupt(room, automatic_only=True)
            if not change.from_user.is_bot:
                room.know(change.from_user.id)
            self.store.save(room)
            if room.stage == "pending":
                self.enqueue(room)
