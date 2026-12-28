"""Управление ботом и доставка уведомлений независимо от активного диалога."""

from __future__ import annotations

import asyncio
import json
import logging
import secrets
import time
from contextvars import ContextVar
from datetime import timedelta

from .. import lisa_mode, userctx
from ..groups.state import sunday
from . import contacts
from .access import Directory, profiles
from .compose import Unavailable
from .ledger import Ledger, encode, enqueue, get, local, notice, put, safe, span
from .ui import Panels

log = logging.getLogger(__name__)
ALERTS = {
    "new": "Новые собеседники",
    "private": "Впервые в личке",
    "rights": "Потеря прав",
    "budget": "Пороги бюджета",
    "failure": "Сбой модели",
    "recovered": "Восстановление",
    "backup": "Ошибка копирования",
    "daily": "Итоги дня",
    "weekly": "Итоги недели",
}


class Service:
    def __init__(self, ui, runtime):
        self.ui, self.runtime = ui, runtime
        self.bot = ui.bot
        self.publisher = None
        self.book = Ledger(ui.bot.id, runtime, runtime.clock if runtime else time.time)
        self.emergency = False
        self.directory = Directory(self.book)
        self.step = ContextVar("model_step", default="generation")
        self.attempt = ContextVar("model_attempt", default=None)
        self.copying = False
        self.tasks = set()
        self.active = False
        self.last_minute = None
        self.mode_lock = asyncio.Lock()
        self.bot._apple_admin = self
        if runtime:
            runtime.admin = self
            runtime.store.ledger = self.book
        from .maintenance import Maintenance

        self.away = Maintenance(self)
        safe(self.book.recover_groups)
        safe(self.away.recover)

    def changed(self, uid):
        if self.publisher:
            self.publisher.restrict(uid)
        return self.invalidate_session(uid)

    def uncertain(self):
        with self.book.db() as db:
            return db.execute(
                "SELECT rowid AS id,* FROM queue WHERE state IN ('unknown','failed')"
            ).fetchall()

    def issue(self, topic, **data):
        with self.book.db() as db:
            notice(db, secrets.token_hex(16), topic, **data)

    def outage(self, failed, billing=False):
        with self.book.db() as db:
            if get(db, "down", False) == failed:
                return
            put(db, "down", failed)
            if not billing:
                notice(db, secrets.token_hex(16), "failure" if failed else "recovered")

    async def enter_reserve(self, incident):
        """Один период на контейнер. После выхода владельца restart его не открывает."""
        if not incident:
            raise Unavailable("Не определён аварийный запуск.")
        async with self.mode_lock:
            book = self.book
            if book.setting("reserve_incident") != incident:
                if not book.epoch:
                    await self._change_mode("maintenance", True)
                with book.db() as db:
                    put(db, "reserve_incident", incident)
                    put(db, "reserve_epoch", book.epoch)
            self.emergency = bool(book.epoch and book.setting("reserve_epoch") == book.epoch)

    async def toggle(self, name, enabled, *, expected_epoch=None):
        async with self.mode_lock:
            if expected_epoch is not None and expected_epoch != self.book.epoch:
                raise Unavailable("Период обслуживания изменился. Открой /admin заново.")
            await self._change_mode(name, enabled)

    async def _change_mode(self, name, enabled):
        book = self.book
        value = enabled if name == "stop" else (secrets.token_hex(12) if enabled else "")
        with book.db() as db:
            if bool(get(db, name)) == enabled:
                return
            if name == "maintenance" and enabled:
                # У чата одна очередь возвращения. Не заменяем её, пока готовится
                # ответ за предыдущий перерыв. Сбои остаются на сверку в /admin.
                if db.execute(
                    """SELECT 1 FROM queue WHERE kind IN ('group','dm')
                       AND state IN ('waiting','preparing','merging','sending') LIMIT 1"""
                ).fetchone():
                    raise Unavailable(
                        "Лиза ещё отвечает за прошлый перерыв. Дождись окончания ответов "
                        "и снова включи обслуживание."
                    )
            put(db, name, value)
            if name == "maintenance":
                if enabled:
                    wartime = lisa_mode.state()[0]
                    put(db, "maintenance_wartime", wartime)
                    if self.runtime:
                        for room in self.runtime.rooms.values():
                            put(db, f"floor:{room.chat}", [value, room.seq])
                else:
                    db.execute(
                        "UPDATE queue SET state='waiting' WHERE state='held' AND kind IN ('dm','group')"
                    )
                    db.execute("DELETE FROM settings WHERE name LIKE 'away:%'")
                    db.execute(
                        "DELETE FROM queue WHERE kind='stub' AND state NOT IN ('unknown','sending')"
                    )
        if name == "maintenance":
            book.epoch = value
            self.emergency = False
            if enabled:
                book.maintenance_wartime = wartime
        else:
            book.stop = value
        if self.runtime:
            for room in list(self.runtime.rooms.values()):
                async with self.runtime.locks[room.chat]:
                    self.runtime.interrupt(room, automatic_only=not book.epoch)
                    room.clear_activity()
                    room.reset = room.seq
                    if room.admin:
                        room.next_sunday = sunday(self.runtime.now() + 1)
                    if book.epoch:
                        from ..groups.consent import forget
                        forget(self.runtime, room.chat)
                        room.replies.clear()
                    self.runtime.store.save(room)
        self.start_tasks()

    def schedule(self):
        now = self.book.now()
        stamp = local(now)
        with self.book.db() as db:
            for grant in [None, *profiles(db)]:
                clock = grant.time if grant else get(db, "time", "09:00")
                hour, minute = map(int, clock.split(":"))
                due = stamp.replace(hour=hour, minute=minute, second=0, microsecond=0)
                if due > stamp:
                    due -= timedelta(days=1)
                for weekly, topic in [(False, "daily"), (True, "weekly")]:
                    delivery = due - timedelta(days=due.weekday() if weekly else 0)
                    day = delivery.date()
                    if self.book.start >= span(now, (day, day))[0]:
                        continue
                    if not (grant.subscribed(topic) if grant else get(db, "alert:" + topic, True)):
                        continue
                    prefix = f"to:{grant.identity}:" if grant else ""
                    key = f"{prefix}{topic}:{day}"
                    if not get(db, key):
                        put(db, key, True)
                        period = (day - timedelta(days=7 if weekly else 1), day - timedelta(days=1))
                        pack = f"{prefix}digest:{due.date()}"
                        extra = dict(recipient=grant.uid, identity=grant.identity) if grant else {}
                        enqueue(db, pack, "digest", **extra)
                        db.execute(
                            "UPDATE queue SET data=json_set(data,?,json(?)) WHERE key=? AND state='waiting'",
                            ("$." + topic, encode(span(now, period)), pack),
                        )

    def digest(self, data, grant=None):
        from .economy import amounts, costs
        from .reports import Report

        lines = []
        for topic, (start, end) in data.items():
            report = Report(self.book, start, end, grant=grant)
            lines.append(f"📊 {ALERTS[topic]} · {local(start):%d.%m} — {local(end - 1):%d.%m}")
            if not grant or grant.allows("stats"):
                lines.append(report.audience(True))
            if not grant or grant.allows("behavior"):
                lines.extend([report.behavior(True), report.feedback()])
            if not grant or grant.allows("money"):
                rows = costs(self.book, start, end)
                lines.extend(["💰 Все расходы · " + amounts(rows),
                              f"⚠️ Неудачных попыток модели · {sum(r['status'] in ('failed', 'malformed') for r in rows)}"])
        if grant:
            return "\n\n".join(lines)
        count = len(self.uncertain())
        if self.publisher:
            count += len(self.publisher.pending())
        if self.runtime:
            count += sum(
                len(r.unconfirmed) + (r.stage in {"pending", "uncertain"})
                for r in self.runtime.rooms.values()
            )
        return "\n\n".join(lines) + f"\n⚠️ Требуют решения · {count}"

    def alert(self, data):
        topic = data["topic"]
        if topic == "pause":
            return f"⚠️ Диалог {data['uid']} приостановлен. Входящие сохраняются. Открой «Требуют решения» в /admin."
        if topic == "new":
            if data.get("start"):
                return "🌱 Новый собеседник · /start в личке"
            return "🌱 Новый собеседник · " + (
                "впервые в личке" if data["private"] else "впервые ответил Лизе в группе"
            )
        if topic == "private":
            if data.get("first"):
                return "✉️ Первое обращение в личке"
            return "✉️ Впервые в личке · раньше отвечал Лизе в группе"
        if topic == "budget":
            return "💰 Бюджет Лизы\n" + "\n".join(data["lines"]) + "\nЛиза продолжает работать."
        if topic == "rights":
            room = self.runtime.rooms.get(data["chat"]) if self.runtime else None
            return "🔑 Потеря прав администратора · " + (
                room.title if room else "беседа недоступна"
            )
        return {
            "failure": "🔴 Модели недоступны. Лиза не смогла ответить.",
            "recovered": "🟢 Работа модели восстановлена.",
            "backup": "⚠️ Не удалось создать проверенную резервную копию.",
        }[topic]

    def start_tasks(self):
        if not self.active or (self.runtime and self.runtime.replaying):
            return
        try:
            self.dispatch()
        except Exception as exc:
            log.error("Очередь администратора недоступна: %s", type(exc).__name__)

    def dispatch(self):
        if self.last_minute != self.book.now() // 60:
            self.schedule()
            self.last_minute = self.book.now() // 60
        with self.book.db() as db:
            rows = db.execute(
                """SELECT * FROM queue WHERE state='waiting'
                ORDER BY kind NOT IN ('alert','digest'),rowid LIMIT ?""",
                (max(0, 5 - len(self.tasks)),),
            ).fetchall()
            for row in rows:
                db.execute("UPDATE queue SET state='preparing' WHERE key=?", (row["key"],))
        for row in rows:
            task = asyncio.create_task(self.deliver(row))
            self.tasks.add(task)
            task.add_done_callback(self.tasks.discard)

    async def deliver(self, row):
        key, kind = row["key"], row["kind"]
        data = json.loads(row["data"])
        try:
            if kind in {"alert", "digest"}:
                recipient = data.pop("recipient", self.ui.owner)
                identity = data.pop("identity", None)
                grant = None
                ui = self.ui
                if recipient != self.ui.owner:
                    grant = self.directory.get(recipient)
                    if not grant or grant.identity != identity:
                        return self.book.status(key, "skipped")
                    if kind == "alert":
                        if not grant.subscribed(data["topic"], data.get("chat")):
                            return self.book.status(key, "skipped")
                    else:
                        data = {k: v for k, v in data.items() if grant.subscribed(k)}
                        if not data:
                            return self.book.status(key, "skipped")
                    ui = Panels(self.bot, self.ui.store, recipient)
                with userctx.user_scope(recipient):
                    text = self.alert(data) if kind == "alert" else self.digest(data, grant)
                    if not grant and kind == "alert" and data["topic"] in {"new", "private"}:
                        if label := await contacts.alert_label(self.bot, self.book, key):
                            text += "\n" + label
                    if not self.away.state(key, "preparing", "sending"):
                        return
                    mid = await ui.post(text, formatted=True)
                    self.book.status(key, "done", mid)
            elif kind == "stub":
                await self.away.send_stub(key, data)
            else:
                await self.away.finish(key, kind, data)
        except (Exception, asyncio.CancelledError) as exc:
            with self.book.db() as db:
                db.execute(
                    """UPDATE queue SET state=CASE WHEN state='sending' THEN 'unknown' ELSE 'failed' END
                       WHERE key=? AND state IN ('sending','preparing')""",
                    (key,),
                )
            log.warning("Доставка не завершена (%s): %s", kind, type(exc).__name__)

    async def close(self):
        self.active = False
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
