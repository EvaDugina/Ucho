"""Состояние одной беседы. Время событий — секунды UTC, расписание — Москва."""
from __future__ import annotations

import secrets
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

MOSCOW = ZoneInfo("Europe/Moscow")
QUIET = 20 * 60


def token():
    return secrets.token_urlsafe(12)


def threshold():
    return 15 + secrets.randbelow(26)


def day_start(at):
    local = datetime.fromtimestamp(at, MOSCOW) - timedelta(hours=5)
    return int(local.replace(hour=5, minute=0, second=0, microsecond=0).timestamp())


def sunday(at):
    local = datetime.fromtimestamp(at, MOSCOW)
    start = local.replace(hour=7, minute=0, second=0, microsecond=0)
    start += timedelta(days=(6 - local.weekday()) % 7)
    if start < local:
        start += timedelta(days=7)
    return int(start.timestamp())


@dataclass
class Room:
    chat: int
    title: str
    invite: str = field(default_factory=token)
    stage: str = "pending"
    admin: bool = False
    joined: int = 0
    member_update: int = 0
    member_at: int = 0
    invited_by: str = ""
    request_id: int = 0
    attempt: str = field(default_factory=token)
    notice_id: int = 0
    first: dict = field(default_factory=dict)
    known: list[int] = field(default_factory=list)
    grants: dict[str, str] = field(default_factory=dict)
    panels: dict[str, dict] = field(default_factory=dict)
    service: list[list[int]] = field(default_factory=list)
    last_service_mid: int = 0
    # Позиции журнала сохраняются и после удаления отдельных сообщений.
    seq: int = 0
    reset: int = 0
    last_mid: int = 0
    last_at: int = 0
    next_sunday: int = 0
    target: int = field(default_factory=threshold)
    count: int = 0
    window: list[list[int]] = field(default_factory=list)
    burst: bool = False
    reached: int = 0
    replies: list[dict] = field(default_factory=list)
    automatic: dict = field(default_factory=dict)
    unconfirmed: dict[str, dict] = field(default_factory=dict)
    missing_ids: int = 0
    last_failure: dict = field(default_factory=dict)
    retry_at: int = 0
    presence: str = "active"
    revision: int = 0
    # Пауза навсегда отзывает разрешение на старые публикации.
    publication_epoch: str = ""
    # Смена прав сбрасывает активность, но не является выходом Лизы в беседу.
    last_lisa: int | None = None

    @property
    def available(self):
        return self.stage == "active" and self.presence != "paused"

    def change_presence(self, mode, now):
        if mode not in {"active", "quiet", "paused"}:
            raise ValueError("Неизвестный режим присутствия")
        self.revision += 1
        self.presence = mode
        self.reset = self.seq
        self.clear_activity()
        self.last_at = max(now, self.last_at)
        self.next_sunday = sunday(now + 1) if self.admin else 0
        if mode == "paused":
            self.publication_epoch = ""
            self.replies.clear()
            self.retry_at = 0

    def know(self, uid):
        if uid not in self.known:
            self.known.append(uid)

    def rename(self, title):
        if not title or self.title == title:
            return False
        self.title = title
        self.revision += 1
        return True

    def needs_button(self):
        return any(str(uid) not in self.grants for uid in self.known)

    def clear_activity(self):
        self.count = self.reached = 0
        self.window = []
        self.burst = False
        if self.automatic:
            self.retry_at = 0
            self.automatic = {}

    def finish_job(self, job, now):
        self.retry_at = 0
        if self.replies and self.replies[0] is job:
            self.replies.pop(0)
        elif self.automatic is job:
            self.automatic = {}
            if job["kind"] == "sunday":
                self.next_sunday = sunday(now + 1)
            elif job["kind"] == "burst":
                self.burst = False
            else:
                self.reached = 0

    def hold_delivery(self, job, now):
        """Отделяем неподтверждённую часть от очереди до решения владельца."""
        self.finish_job(job, now)
        self.unconfirmed[token()] = job

    def set_admin(self, enabled, at):
        if enabled == self.admin:
            return
        self.admin = enabled
        self.revision += 1
        self.reset = self.seq
        self.clear_activity()
        self.last_at = max(at, self.last_at)
        self.next_sunday = sunday(at) if enabled else 0

    def appearance(self, at):
        self.reset = self.seq
        self.clear_activity()
        self.target = threshold()
        self.last_at = max(at, self.last_at)
        # Даже приоритетный Reply снимает остальные уже наступившие поводы.
        if self.admin and self.next_sunday <= at:
            self.next_sunday = sunday(at + 1)

    def activity(self, uid, at):
        self.count += 1
        if self.count >= self.target and not self.reached:
            self.reached = at
        if self.burst:
            return
        self.window = [item for item in self.window if item[0] >= at - QUIET]
        self.window.append([at, uid])
        if len(self.window) >= 12 and len({x[1] for x in self.window}) >= 2:
            self.burst = True
            self.window = []

    def due(self, now):
        if self.presence != "active" or self.stage != "active" or not self.admin or self.replies or now < self.last_at + QUIET:
            return None
        if self.automatic.get("resumed"):
            return self.automatic["kind"]
        if self.unconfirmed:
            return None
        if self.next_sunday and now >= self.next_sunday:
            return "sunday"
        if self.burst:
            return "burst"
        if self.reached:
            return "random"
        return None

    def arrived(self, mid, at):
        self.last_mid = max(mid, self.last_mid)
        self.last_at = max(at, self.last_at)
        if self.automatic:
            self.retry_at = 0
            self.automatic = {}

    def accept(self, row):
        """Применение уже записанного текста одинаково в обработчике и после сбоя."""
        mid = row["ids"][0]
        self.seq = row["seq"]
        if self.admin and self.presence == "active":
            self.activity(row["uid"], row["at"])
        if row["kind"] == "direct":
            self.replies.append(dict(kind="reply", mid=mid, seq=self.seq, uid=row["uid"],
                                     thread=row["thread"]))
        # Время тишины уже учтено при получении вопроса без согласия.
        if mid > self.last_mid:
            self.arrived(mid, row["at"])
