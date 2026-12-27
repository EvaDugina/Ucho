"""Полномочия в одном боте. Участие в группе проверяется отдельно от назначения."""

from __future__ import annotations

import json
import logging
import secrets
import sqlite3
from dataclasses import asdict, dataclass, field

from .. import config
from ..command_catalog import DELEGATED
from ..groups.state import token

ROLES = {
    "admin": "🛡 Администратор",
    "publisher": "📢 Издатель",
    "editor": "✍️ Редактор",
    "observer": "👁 Наблюдатель",
}
LOCAL = {
    "generate": "Генерация",
    "edit": "Правки",
    "submit": "На согласование",
    "publish": "Публикация",
    "broadcast": "Рассылка",
    "mode": "Режимы бесед",
    "rights": "События беседы",
}
GLOBAL = {
    "stats": "Статистика",
    "behavior": "Поведение Лизы",
    "dm": "Личные показатели",
    "own": "Активность владельца",
    "money": "Экономика",
    **{k: "/" + k for k in DELEGATED},
}
TOPICS = {
    "new": "Новые собеседники",
    "private": "Впервые в личке",
    "budget": "Пороги бюджета",
    "failure": "Сбой модели",
    "recovered": "Восстановление",
    "daily": "Итоги дня",
    "weekly": "Итоги недели",
}
PUBLICATION_RIGHTS = ("submit", "publish", "broadcast")
WRITING = {"generate", "edit", "submit"}
PRESETS = {
    "admin": set(LOCAL),
    "publisher": WRITING | {"publish"},
    "editor": WRITING,
    "observer": set(),
}
SCHEMA = """
CREATE TABLE IF NOT EXISTS delegates(uid INTEGER PRIMARY KEY, data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS nominations(id TEXT PRIMARY KEY, data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS migrations(old INTEGER PRIMARY KEY, new INTEGER UNIQUE);
"""


@dataclass
class Grant:
    uid: int
    name: str
    role: str = "observer"
    # Для уже известных групп решение сохраняется, даже когда бот временно вышел.
    rooms: dict[str, str] = field(default_factory=dict)
    future: bool = False
    options: dict[str, bool] = field(default_factory=dict)
    overrides: dict[str, dict] = field(default_factory=dict)
    muted: list[str] = field(default_factory=list)
    time: str = "09:00"
    command_versions: dict[str, str] = field(default_factory=dict)
    version: str = field(default_factory=token)
    identity: str = field(default_factory=token)
    publication_versions: dict[str, dict[str, str]] = field(default_factory=dict)

    def role_at(self, chat):
        role = self.rooms.get(str(chat), "")
        return self.role if role == "*" else role

    def allows(self, key, chat=None):
        if key in GLOBAL:
            return self.options.get(key, key != "war")
        if key in LOCAL:
            role = self.role_at(chat)
            if role not in PRESETS:
                return False
            return self.overrides.get(str(chat), {}).get(
                key, self.options.get(key, key in PRESETS[role])
            )
        if key in TOPICS:
            default = key not in {"failure", "recovered"} or "admin" in (
                {self.role} | set(self.rooms.values())
            )
            return self.options.get("alert:" + key, default)
        return False

    def revoke_publication_rights(self, previous):
        # Версии живут в той же транзакции, что и назначение. Возврат права
        # не отменяет отзыв, даже если карточки не успели обновиться.
        self.publication_versions = previous.publication_versions
        for chat in previous.rooms:
            for key in PUBLICATION_RIGHTS:
                if previous.allows(key, chat) and not self.allows(key, chat):
                    self.publication_versions.setdefault(chat, {})[key] = token()

    def publication_rights(self, chat):
        versions = self.publication_versions.get(str(chat), {})
        rights = {k: versions.get(k, "") for k in PUBLICATION_RIGHTS if self.allows(k, chat)}
        if self.allows("war"):
            rights["war"] = self.command_versions.get("war", "")
        return rights

    def permits_target(self, item, key, target):
        chat = target["chat"]
        if (self.identity != item.identity or target.get("revoked") or not self.allows(key, chat)
                or (item.mode == "war" and not self.allows("war"))):
            return False
        if not item.frozen and item.stage == "draft":
            return True
        # Для прежнего предпросмотра без снимка нужна новая публикация.
        rights = target.get("rights", {})
        if item.mode == "war" and rights.get("war") != self.command_versions.get("war", ""):
            return False
        return key not in PUBLICATION_RIGHTS or rights.get(key) == self.publication_versions.get(
            str(chat), {}
        ).get(key, "")

    def subscribed(self, topic, chat=None):
        if topic in self.muted or not self.allows(topic, chat):
            return False
        if topic == "budget":
            return self.allows("money")
        if topic in {"private", "new"}:
            return self.allows("stats") and self.allows("dm")
        if topic in {"daily", "weekly"}:
            return any(self.allows(k) for k in ("stats", "behavior", "money"))
        return True

    def can_send(self):
        keys = ("publish", "submit", "broadcast")
        return any(self.allows(k, chat) for chat in self.rooms for k in keys) or (
            self.future and any(self.options.get(k, k in PRESETS[self.role]) for k in keys)
        )

    def dump(self):
        data = asdict(self)
        # Номинации до обновления используют побайтовую сверку при назначении.
        if not self.publication_versions:
            data.pop("publication_versions")
        return json.dumps(data, ensure_ascii=False)


def profiles(db):
    return [Grant(**json.loads(row[0])) for row in db.execute("SELECT data FROM delegates")]


def save(db, grant):
    db.execute("INSERT OR REPLACE INTO delegates VALUES(?,?)", (grant.uid, grant.dump()))


def suspend_restored(db):
    """Старые ссылки недействительны. Связанные действия остаются со старой identity."""
    grants = profiles(db)
    db.execute("DELETE FROM nominations")
    db.execute("DELETE FROM delegates")
    for grant in grants:
        grant.identity, grant.version = token(), token()
        grant.command_versions = {}
        db.execute("INSERT INTO nominations VALUES(?,?)", ("restore-" + token(), grant.dump()))


class Directory:
    def __init__(self, book):
        self.book = book
        with book.db() as db:
            for grant in profiles(db):
                if self.fill(grant):
                    save(db, grant)

    def fill(self, grant):
        before = len(grant.rooms)
        if self.book.runtime:
            for chat in self.book.runtime.rooms:
                grant.rooms.setdefault(str(chat), "*" if grant.future else "")
        return before != len(grant.rooms)

    def all(self):
        with self.book.db() as db:
            return profiles(db)

    def get(self, uid):
        with self.book.db() as db:
            row = db.execute("SELECT data FROM delegates WHERE uid=?", (uid,)).fetchone()
        return Grant(**json.loads(row[0])) if row else None

    def pending(self):
        with self.book.db() as db:
            return {
                r[0]: Grant(**json.loads(r[1])) for r in db.execute("SELECT * FROM nominations")
            }

    def invite(self, grant):
        key = secrets.token_urlsafe(24)
        with self.book.db() as db:
            db.execute("INSERT INTO nominations VALUES(?,?)", (key, grant.dump()))
        return key

    def claim(self, key, uid, name):
        if not uid or uid == config.OWNER_TELEGRAM_ID or self.get(uid):
            return False
        with self.book.db() as db:
            row = db.execute("SELECT data FROM nominations WHERE id=?", (key,)).fetchone()
            if not row:
                return False
            grant = Grant(**json.loads(row[0]))
            if grant.uid:
                return False
            grant.uid, grant.name, grant.version = uid, name, token()
            return bool(
                db.execute(
                    "UPDATE nominations SET data=? WHERE id=? AND data=?",
                    (grant.dump(), key, row[0]),
                ).rowcount
            )

    def cancel(self, key, version):
        with self.book.db() as db:
            return bool(
                db.execute(
                    "DELETE FROM nominations WHERE id=? AND json_extract(data,'$.version')=?",
                    (key, version),
                ).rowcount
            )

    def change(self, grant, *, existing=False, invite=None, remove=False):
        """Подтверждаем только показанное назначение. Старые экраны не возвращают права."""
        if grant.uid <= 0 or grant.uid == config.OWNER_TELEGRAM_ID or grant.role not in ROLES:
            return False
        with self.book.db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT data FROM delegates WHERE uid=?", (grant.uid,)).fetchone()
            if bool(row) != existing:
                return False
            if row:
                old = Grant(**json.loads(row[0]))
                if old.version != grant.version:
                    return False
                grant.identity = old.identity
                grant.muted, grant.time = old.muted, old.time
                grant.command_versions = old.command_versions
                for command in DELEGATED:
                    if old.allows(command) and not grant.allows(command):
                        grant.command_versions[command] = token()
            if (
                invite
                and not db.execute(
                    "DELETE FROM nominations WHERE id=? AND data=?", (invite, grant.dump())
                ).rowcount
            ):
                return False
            db.execute("DELETE FROM nominations WHERE json_extract(data,'$.uid')=?", (grant.uid,))
            if remove:
                db.execute("DELETE FROM delegates WHERE uid=?", (grant.uid,))
            else:
                self.fill(grant)
                if row:
                    grant.revoke_publication_rights(old)
                else:
                    grant.identity = token()
                    grant.publication_versions = {}
                grant.version = token()
                save(db, grant)
            if remove:
                db.execute(
                    """UPDATE queue SET state='skipped' WHERE kind IN ('alert','digest')
                           AND state IN ('waiting','preparing') AND json_extract(data,'$.recipient')=?""",
                    (grant.uid,),
                )
        return True

    def preferences(self, uid, *, topic=None, clock=None):
        grant = self.get(uid)
        if not grant:
            return
        if clock:
            grant.time = clock
        if topic:
            muted = set(grant.muted)
            muted.symmetric_difference_update([topic])
            grant.muted = sorted(muted)
        with self.book.db() as db:
            save(db, grant)

    def joined(self, chat):
        with self.book.db() as db:
            for grant in profiles(db):
                if str(chat) not in grant.rooms:
                    grant.rooms[str(chat)] = "*" if grant.future else ""
                    grant.version = token()
                    save(db, grant)

    def migrate(self, old, new):
        if not old or not new or old == new or max(old, new) >= 0:
            return
        with self.book.db() as db:
            if not db.execute("INSERT OR IGNORE INTO migrations VALUES(?,?)", (old, new)).rowcount:
                return
            for grant in profiles(db):
                source, target = str(old), str(new)
                if source not in grant.rooms:
                    continue
                previous = Grant(**json.loads(grant.dump()))
                grant.rooms[target] = grant.rooms[source]
                grant.rooms[source] = ""
                grant.overrides[target] = grant.overrides.pop(source, {})
                grant.revoke_publication_rights(previous)
                grant.version = token()
                save(db, grant)


def profile(bot, uid):
    service = getattr(bot, "__dict__", {}).get("_apple_admin")
    if service and uid != config.OWNER_TELEGRAM_ID:
        try:
            return service.directory.get(uid)
        except (OSError, ValueError, TypeError, sqlite3.Error) as exc:
            logging.getLogger(__name__).warning("Права недоступны (%s)", type(exc).__name__)
    return None


def allowed(bot, uid, key, chat=None):
    if uid == config.OWNER_TELEGRAM_ID:
        return True
    grant = profile(bot, uid)
    return bool(grant and grant.allows(key, chat))
