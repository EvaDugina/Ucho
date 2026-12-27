"""События одного бота. Переписка остаётся в исходных журналах."""

from __future__ import annotations

import json
import logging
import secrets
import sqlite3
import time
from contextlib import closing, contextmanager
from contextvars import ContextVar
from datetime import datetime, timedelta

from .. import config, lisa_mode, userctx
from ..atomic import atomic_write_text
from ..groups.state import MOSCOW
from . import access, contacts

log = logging.getLogger(__name__)
operation = ContextVar("admin_operation", default=None)

SCHEMA = access.SCHEMA + """
CREATE TABLE IF NOT EXISTS settings(name TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS events(
 key TEXT PRIMARY KEY, at INTEGER, kind TEXT, actor TEXT, chat INTEGER, own INTEGER, data TEXT);
CREATE INDEX IF NOT EXISTS by_date ON events(at,kind);
CREATE INDEX IF NOT EXISTS by_actor ON events(chat,actor,kind);
CREATE INDEX IF NOT EXISTS by_contact ON events(actor,kind,at);
CREATE TABLE IF NOT EXISTS queue(
 key TEXT PRIMARY KEY, kind TEXT, state TEXT, data TEXT, mid INTEGER DEFAULT 0);
CREATE INDEX IF NOT EXISTS waiting ON queue(state,kind);
CREATE TABLE IF NOT EXISTS parts(chat INTEGER, mid INTEGER, event TEXT, PRIMARY KEY(chat,mid));
CREATE TABLE IF NOT EXISTS marks(
 chat INTEGER, mid INTEGER, actor TEXT, at INTEGER, seq INTEGER, emojis TEXT, own INTEGER,
 PRIMARY KEY(chat,mid,actor));
CREATE TABLE IF NOT EXISTS charges(
 id INTEGER PRIMARY KEY, at INTEGER, op TEXT, own INTEGER, command TEXT, task TEXT,
 provider TEXT, requested TEXT, model TEXT, inputs INTEGER, outputs INTEGER,
 amount TEXT, unit TEXT, origin TEXT, status TEXT, tariff TEXT);
CREATE INDEX IF NOT EXISTS charges_by_date ON charges(at);
CREATE TABLE IF NOT EXISTS rates(
 provider TEXT, model TEXT, since INTEGER, unit TEXT, incoming TEXT, outgoing TEXT,
 PRIMARY KEY(provider,model,since));
"""


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def get(db, key, default=None):
    row = db.execute("SELECT value FROM settings WHERE name=?", (key,)).fetchone()
    return json.loads(row[0]) if row else default


def put(db, key, value):
    db.execute("INSERT OR REPLACE INTO settings VALUES(?,?)", (key, encode(value)))


def enqueue(db, key, kind, **data):
    return bool(
        db.execute(
            "INSERT OR IGNORE INTO queue VALUES(?,?,'waiting',?,0)", (key, kind, encode(data))
        ).rowcount
    )


def notice(db, key, topic, **data):
    if get(db, "alert:" + topic, True):
        enqueue(db, key, "alert", topic=topic, **data)
    for grant in access.profiles(db):
        name = topic
        if topic == "new" and data.get("private") and not grant.subscribed("new"):
            name = "private"
        if grant.subscribed(name, data.get("chat")):
            enqueue(db, f"to:{grant.uid}:{key}", "alert", topic=name, recipient=grant.uid,
                    identity=grant.identity, **data)


def local(stamp):
    return datetime.fromtimestamp(stamp, MOSCOW)


def span(now, period="today"):
    day = local(now).date()
    end = day
    match period:
        case "all":
            return 0, now + 1
        case "yesterday":
            start = end = day - timedelta(days=1)
        case "month":
            start = day.replace(day=1)
        case "today":
            start = day
        case "7" | "30":
            start = day - timedelta(days=int(period) - 1)
        case _:
            start, end = period

    def midnight(date):
        return int(datetime.combine(date, datetime.min.time(), tzinfo=MOSCOW).timestamp())

    return midnight(start), min(now + 1, midnight(end + timedelta(days=1)))


def office(bot):
    return getattr(bot, "__dict__", {}).get("_apple_admin")


@contextmanager
def track(bot, command, own=False, identifier=None):
    service = office(bot)
    token = operation.set(
        (service, command, int(own), identifier or secrets.token_hex(12)) if service else None
    )
    try:
        yield
    finally:
        operation.reset(token)


class Ledger:
    def __init__(self, bot_id, runtime=None, clock=time.time):
        self.bot_id = bot_id
        self.runtime = runtime
        self.clock = clock
        self.root = userctx.system_root()
        self.path = self.root / ".ucho" / f"admin-{bot_id}.sqlite3"
        self.people = {}
        self.started = self.now()
        self.restoring = False
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with self.db() as db:
            if db.execute("PRAGMA user_version").fetchone()[0] > 1:
                raise ValueError("Версия базы статистики новее приложения")
            db.executescript(SCHEMA)
            db.execute("PRAGMA user_version=1")
            if get(db, "start") is None:
                put(db, "start", self.started)
                if runtime:
                    for room in runtime.rooms.values():
                        put(db, "cursor:" + room.invite, room.seq)
            self.start = get(db, "start")
            self.epoch = get(db, "maintenance", "")
            self.stop = get(db, "stop", False)
            db.execute("UPDATE queue SET state='unknown' WHERE state IN ('sending','merging')")
            db.execute("UPDATE queue SET state='waiting' WHERE state='preparing'")
            marker = self.restore_id() if (self.root / ".ucho" / "restored").exists() else None
            # Старый процесс мог уже отметить общее восстановление, не сняв назначения.
            if marker is not None and get(db, "rights_restored") != marker:
                self.restoring = True
                access.suspend_restored(db)
                put(db, "rights_restored", marker)
            if marker is not None and get(db, "restored") != marker:
                self.restoring = True
                db.execute("UPDATE queue SET state='unknown' WHERE state IN ('waiting','held')")
                db.execute("DELETE FROM settings WHERE name LIKE 'away:%'")
                if self.epoch:
                    self.epoch = secrets.token_hex(12)
                    put(db, "maintenance", self.epoch)
                put(db, "restored", marker)
                put(db, "gap", True)
            # Выбор для уже принятой серии переживает и окончание перерыва, и перезапуск.
            self.maintenance_wartime = get(db, "maintenance_wartime")
            if self.maintenance_wartime is None and self.epoch:
                self.maintenance_wartime = lisa_mode.state()[0]
                put(db, "maintenance_wartime", self.maintenance_wartime)
        if (self.root / "users").is_symlink():
            raise ValueError("Недопустимый каталог пользователей")
        for path in (self.root / "users").glob(f"*/.ucho/actor-{bot_id}"):
            home = path.parent.parent
            if home.name.isdecimal() and not any(x.is_symlink() for x in (path, path.parent, home)):
                with userctx.user_scope(int(home.name)):
                    self.people[path.read_text("ascii")] = int(home.name)

    def restore_id(self):
        return (self.root / ".ucho" / "restored").read_text("ascii")

    def now(self):
        return int(self.clock())

    @contextmanager
    def db(self):
        if self.path.is_symlink() or self.path.parent.is_symlink() or self.root.is_symlink():
            raise ValueError("Недопустимый путь статистики")
        # Во время штатного снимка ни транзакция, ни соединение не остаются открытыми.
        with closing(sqlite3.connect(self.path)) as db, db:
            db.row_factory = sqlite3.Row
            yield db

    def setting(self, key, default=None):
        with self.db() as db:
            return get(db, key, default)

    def set(self, key, value):
        with self.db() as db:
            put(db, key, value)

    def people_map(self):
        ids = dict(self.people)
        if self.runtime:
            for room in self.runtime.rooms.values():
                for uid, tag in room.grants.items():
                    if self.runtime.store._key(room.chat, tag).is_file():
                        ids[tag] = int(uid)
        return ids

    def person(self, uid):
        with userctx.user_scope(uid):
            path = userctx.user_root() / ".ucho" / f"actor-{self.bot_id}"
            if any(p.is_symlink() for p in (path, path.parent, path.parent.parent)):
                raise ValueError("Недопустимый путь участника")
            if not path.exists():
                atomic_write_text(path, secrets.token_hex(16))
            ref = path.read_text("ascii")
            self.people[ref] = uid
            return ref

    def status(self, key, state, mid=0):
        with self.db() as db:
            db.execute("UPDATE queue SET state=?,mid=? WHERE key=?", (state, mid, key))

    def event(self, key, kind, *, actor="", chat=0, own=0, at=None, sender=None, **data):
        at = self.now() if at is None else int(at)
        if at < self.start:
            return False
        ids = self.people_map() if kind in contacts.CONTACTS and not own else {}
        if sender and not sender.is_bot and ids.get(actor) == sender.id:
            # Повторный /start обновляет профиль при прежнем ключе знакомства.
            safe(contacts.remember, self, sender, actor, chat, at)
        with self.db() as db:
            inserted = db.execute(
                "INSERT OR IGNORE INTO events VALUES(?,?,?,?,?,?,?)",
                (key, at, kind, actor, chat, int(own), encode(data)),
            ).rowcount
            if kind == "sent" and chat:
                if not inserted:
                    db.execute(
                        "UPDATE events SET data=json_set(data,'$.ids',json(?)) WHERE key=?",
                        (encode(data["ids"]), key),
                    )
                db.executemany(
                    "INSERT OR IGNORE INTO parts VALUES(?,?,?)",
                    [(chat, m, key) for m in data.get("ids", [])],
                )
            if not inserted:
                return False
            if chat and data.get("seq"):
                cursor = "cursor:" + data["invite"]
                put(db, cursor, max(get(db, cursor, 0), data["seq"]))
            if actor in ids:
                refs = [ref for ref, uid in ids.items() if uid == ids[actor]]
                args = ",".join("?" for _ in refs)
                prior = db.execute(
                    f"""SELECT min(at), max(chat=0), count(*) FROM events
                    WHERE actor IN ({args}) AND kind IN ({contacts.KINDS}) AND key<>?""",
                    (*refs, *contacts.CONTACTS, key),
                ).fetchone()
                if not prior[2]:
                    if not chat and not get(db, "alert:new", True) and get(db, "alert:private", True):
                        enqueue(db, "dm:" + key, "alert", topic="private", first=True)
                    notice(db, "new:" + key, "new", private=not chat, first=True, start=kind == "start")
                elif not chat and not prior[1]:
                    notice(db, "dm:" + key, "private", first=prior[0] > at)
            return True

    def private(self, uid, mid, kind, **data):
        actor = self.person(uid)
        self.event(
            f"p:{actor}:{mid}:{kind}",
            kind,
            actor=actor,
            own=uid == config.OWNER_TELEGRAM_ID,
            **data,
        )
        return actor

    def group(self, room, row, *, sender=None):
        actor = room.grants.get(str(row["uid"]), "")
        kind = row["kind"]
        incoming = bool(row["uid"])
        key = f"g:{room.chat}:{row['invite']}:{row['seq']}"
        self.event(
            key,
            ("direct" if kind in {"direct", "away_direct", "away_tag"} else "talk") if incoming else "sent",
            sender=sender,
            chat=room.chat,
            at=row["at"],
            actor=actor,
            own=(
                int(row["uid"] == config.OWNER_TELEGRAM_ID)
                if incoming
                else 1
                if row.get("own", kind == "publication")
                else 2
            ),
            ids=row["ids"],
            parent=row["parent"],
            thread=row["thread"],
            invite=row["invite"],
            seq=row["seq"],
            mask=row.get("mask"),
            size=len(row["text"]),
            command=kind,
            mode=row.get("mode"),
            manual_mask=row.get("manual_mask", False),
            admin=room.admin,
            publication=row.get("publication"),
        )

    def recover_groups(self):
        """Дочитать новые fsync-записи после сбоя между журналом и счётчиком."""
        if self.runtime and not self.restoring:
            for room in self.runtime.rooms.values():
                after = self.setting("cursor:" + room.invite, 0)
                if after < room.seq:
                    for row in reversed(list(self.runtime.store.events(room, after=after))):
                        self.group(room, row)

    def revoke(self, chat, tag):
        with self.db() as db:
            forget(db, chat, tag)

    def visibility(self, room, was_admin):
        key = secrets.token_hex(12)
        self.event(
            key, "visibility", chat=room.chat, own=2, available=room.admin and room.available
        )
        if was_admin and not room.admin:
            with self.db() as db:
                notice(db, key, "rights", chat=room.chat)


def forget(db, chat, tag):
    db.execute(
        "DELETE FROM settings WHERE name IN (?,?,?)",
        ("grant:" + tag, "deck:" + tag, "deck:" + tag + ":last"),
    )
    db.execute("DELETE FROM settings WHERE name=?", ("away:" + tag,))
    # После повторного согласия сохраняется только признак уже отправленной заготовки.
    if chat:
        db.execute(
            """UPDATE queue SET data='{}',
                      state=CASE WHEN state='sending' THEN 'unknown' ELSE state END
                      WHERE kind='stub' AND state IN ('done','unknown','sending')
                      AND json_extract(data,'$.actor')=?""",
            (tag,),
        )
    db.execute(
        "DELETE FROM queue WHERE key IN (SELECT 'new:'||key FROM events WHERE actor=?) "
        "OR key IN (SELECT 'dm:'||key FROM events WHERE actor=?)",
        (tag, tag),
    )
    db.execute("""DELETE FROM queue WHERE kind='alert' AND EXISTS
               (SELECT 1 FROM events WHERE actor=? AND
                (queue.key='to:'||json_extract(queue.data,'$.recipient')||':new:'||events.key OR
                 queue.key='to:'||json_extract(queue.data,'$.recipient')||':dm:'||events.key))""", (tag,))
    db.execute("DELETE FROM events WHERE actor=? AND chat=?", (tag, chat))
    db.execute("DELETE FROM marks WHERE actor=? AND chat=?", (tag, chat))
    db.execute("DELETE FROM queue WHERE json_extract(data,'$.actor')=?", (tag,))


def forget_user(uid):
    home = userctx.user_root()
    if userctx.current_uid() != uid or (home / ".ucho").is_symlink():
        raise ValueError("Недопустимый каталог участника")
    for path in (home / ".ucho").glob("actor-*"):
        num = path.name.removeprefix("actor-")
        dbpath = userctx.system_root() / ".ucho" / f"admin-{num}.sqlite3"
        if (
            num.isdecimal()
            and dbpath.is_file()
            and not dbpath.is_symlink()
            and not dbpath.parent.is_symlink()
            and not path.is_symlink()
        ):
            with closing(sqlite3.connect(dbpath)) as db, db:
                forget(db, 0, path.read_text("ascii"))


def safe(fn, *args, **kwargs):
    # Ошибка независимого счётчика не должна повторно запускать генерацию.
    try:
        return fn(*args, **kwargs)
    except Exception as exc:
        log.warning("Ошибка учёта %s: %s", fn.__name__, type(exc).__name__)
