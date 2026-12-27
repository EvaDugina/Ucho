"""Один расчёт для экранов Telegram и плановых сводок."""

from __future__ import annotations

import json
from bisect import bisect_right
from collections import Counter, defaultdict

from .. import config
from ..services import apples
from .ledger import encode, get

LABELS = {
    "reply": "Ответы в беседе",
    "random": "После паузы",
    "sunday": "Воскресные",
    "burst": "После оживления",
    "reaction": "Разговор",
    "free": "/liza",
    "war": "/news",
    "weather": "/liza",
    "poem": "/poem",
    "question": "/ask",
    "thought": "/muse",
    "publication": "/send",
    "first": "Приветствия",
    "return": "Возвращения",
    "manual": "Приветствия",
    "ready": "Готовая реплика",
}
SCOPES = {-1: "🌍 Все", 0: "👥 Аудитория", 1: "👤 Владелец"}


def ratio(a, b):
    return f"{a} из {b} ({a / b:.0%})" if b else "нет данных"


def counts(counter):
    return " · ".join(f"{k} {n}" for k, n in counter.most_common()) or "—"


def update_marks(book, room, event, seq):
    if not room or not room.available or not room.admin:
        return
    uid = getattr(event, "user", None)
    anonymous = hasattr(event, "reactions")
    if not anonymous and (not uid or uid.is_bot or getattr(event, "actor_chat", None)):
        return
    tag = "" if anonymous else room.grants.get(str(uid.id))
    if tag is None:
        return
    at = int(event.date.timestamp())

    def emoji(item):
        return getattr(item, "emoji", None) or ("⭐" if item.type == "paid" else "🎨")

    with book.db() as db:
        row = db.execute(
            """SELECT e.* FROM parts p JOIN events e ON p.event=e.key
                            WHERE p.chat=? AND p.mid=?""",
            (room.chat, event.message_id),
        ).fetchone()
        if not row or at < row["at"] or json.loads(row["data"])["invite"] != room.invite:
            return
        if (at, seq) < tuple(get(db, f"grant:{tag}", [book.start, 0])):
            return
        key = (room.chat, event.message_id, tag)
        prev = db.execute("SELECT * FROM marks WHERE chat=? AND mid=? AND actor=?", key).fetchone()
        if prev and (prev["at"], prev["seq"]) >= (at, seq):
            return
        if anonymous:
            values = Counter()
            for item in event.reactions:
                values[emoji(item.type)] += item.total_count
        else:
            values = Counter(emoji(item) for item in event.new_reaction)
            if prev:
                # Не возвращать снятые или дорегистрационные эмодзи.
                values &= Counter(json.loads(prev["emojis"])) + (
                    values - Counter(emoji(i) for i in event.old_reaction)
                )
            else:
                values -= Counter(emoji(item) for item in event.old_reaction)
        db.execute(
            "INSERT OR REPLACE INTO marks VALUES(?,?,?,?,?,?,?)",
            (
                *key,
                at,
                seq,
                encode(values),
                2 if anonymous else int(uid.id == config.OWNER_TELEGRAM_ID),
            ),
        )


class Report:
    def __init__(self, book, start, end, scope=0, *, grant=None):
        self.show_dm = not grant or grant.allows("dm")
        self.show_behavior = not grant or grant.allows("behavior")
        self.scope = scope
        self.start = start
        self.end = end
        self.first = {}
        self.dm_first = {}
        self.commands = Counter()
        self.messages = []
        self.sent = []
        self.all_sent = []
        self.gaps = defaultdict(list)
        self.events = Counter()
        self.book = book
        ids = book.people_map()
        self.ids = ids
        with book.db() as db:
            for row in db.execute(
                """SELECT rowid,* FROM events
                                  WHERE (at>=? AND at<?) OR kind IN
                                  ('message','command','pebble','talk','direct','visibility')
                                  ORDER BY at,rowid""",
                (start, end),
            ):
                kind, chat, stamp = row["kind"], row["chat"], row["at"]
                if grant and ((not chat and not self.show_dm) or (row["own"] == 1 and not grant.allows("own"))):
                    continue
                if kind == "visibility":
                    if stamp >= start and not json.loads(row["data"])["available"]:
                        self.gaps[chat].append((stamp, row["rowid"]))
                    continue
                actor = row["actor"]
                if actor and actor not in ids:
                    continue
                uid = ids.get(actor)
                included = scope in (-1, row["own"]) or (scope == 0 and row["own"] == 2)
                if included and kind in {"message", "direct", "command", "pebble"}:
                    self.first.setdefault(uid, (stamp, row["rowid"]))
                    if not chat:
                        self.dm_first.setdefault(uid, (stamp, row["rowid"]))
                if stamp < start:
                    continue
                item = dict(row)
                item.update(json.loads(item.pop("data")))
                item["uid"] = uid
                within = start <= stamp < end
                if kind == "sent" and within and chat:
                    self.all_sent.append(item)
                if not included:
                    continue
                if kind in {"message", "talk", "direct", "pebble", "command"}:
                    self.messages.append(item)
                if within:
                    self.events[kind] += 1
                    if kind in {"pebble", "command"}:
                        command = item.get("command", "/pebble")
                        self.commands[LABELS.get(command, command)] += 1
                    if kind == "sent":
                        self.sent.append(item)
            self.marks = db.execute("SELECT * FROM marks m JOIN parts p USING(chat,mid)").fetchall()
        self.period = [item for item in self.messages if item["at"] < end]
        self.dm = {m["uid"] for m in self.period if not m["chat"]}
        replies = [m for m in self.period if m["kind"] == "direct"]
        self.group = {m["uid"] for m in replies}
        self.reached = self.group | self.dm
        self.active = {m["chat"] for m in self.period if m["chat"]}
        self.addressed = {m["chat"] for m in replies}
        self.new = {u for u in self.reached if self.first[u][0] >= start}
        self.fresh = {u for u in self.dm if self.dm_first[u][0] >= start}
        self.moved = sum(self.dm_first[u] > self.first[u] for u in self.fresh)
        self.rooms = (
            [r for r in book.runtime.rooms.values() if r.stage == "active"] if book.runtime else []
        )

    def audience(self, short=False):
        total = len({r.chat for r in self.rooms} | self.active)
        limited = sum(not r.admin or not r.available for r in self.rooms)
        lines = [
            f"🌍 Уникальных собеседников · {len(self.reached)}",
            (f"👤 В личке · {len(self.dm)}   " if self.show_dm else "") + f"👥 В группах · {len(self.group)}",
            f"💬 Писали участники · {len(self.active)} из {total} бесед",
            f"🍎 Ответили Лизе · {len(self.addressed)} из {total} бесед",
        ]
        if limited:
            lines.append(f"🔒 Общая переписка недоступна · {limited}")
        lines.append(f"🌱 Новых собеседников · {len(self.new)}   Вернулись · {len(self.reached - self.new)}")
        if self.show_dm:
            lines.append(f"✉️ Впервые в личке · {len(self.fresh)}   Из групп · {self.moved}")
            if not short:
                lines += [
                    f"↩️ Вернулись в личку · {len(self.dm - self.fresh)}",
                    f"👋 Первых /start · {self.events['start']}",
                    f"📝 Личных сообщений · {self.events['message']}",
                    f"🪨 /pebble · {self.events['pebble']}   Вариантов · {self.events['variant']}",
                    "📋 Личные команды · " + counts(self.commands),
                ]
        if not short:
            lines += [
                f"💬 В группах · {self.events['talk'] + self.events['direct']}   Ответов Лизе · {self.events['direct']}",
                f"📮 Черновиков /send · {self.events['draft']}   Согласованных публикаций · "
                f"{len({s['publication'] for s in self.sent if s.get('publication')})}",
            ]
        return "\n".join(lines)

    def card(self, room):
        rows = [m for m in self.period if m["chat"] == room.chat]
        direct = len({m["uid"] for m in rows if m["kind"] == "direct"})
        users = len({m["uid"] for m in rows})
        available = room.admin and room.available and not self.gaps[room.chat]
        share = (
            ratio(direct, users) if available else f"{direct} · общая переписка видна не полностью"
        )
        summary = (
            f"💬 Сегодня · без владельца\nПисали · {users}   Сообщений · {len(rows)}\n"
            f"Ответили Лизе · {share}"
        )
        if self.show_behavior:
            summary += f"\n🍎 Реплик Лизы · {sum(s['chat'] == room.chat for s in self.sent)}"
        return summary

    def behavior(self, short=False):
        auto = sum(s["command"] in ("sunday", "random", "burst") for s in self.sent)
        names = {key: entry[0] for key, entry in apples.active_edition().moods.items()}

        def distribution(rows):
            return Counter(names.get(s["mask"], s["mask"]) for s in rows if s.get("mask"))

        moods = distribution(self.sent)
        out = [
            f"✍️ Реплик Лизы · {len(self.sent)}   По инициативе · {auto}",
            "🎭 Настроения · " + counts(Counter(dict(moods.most_common(1))) if short else moods),
        ]
        if short:
            return "\n".join(out)
        groups = defaultdict(list)
        for s in self.sent:
            label = LABELS.get(s["command"], s["command"])
            if s.get("mode"):
                label += " · " + LABELS.get(s["mode"], s["mode"])
            groups[label].append(s)
        for name, rows in sorted(groups.items()):
            n = len(rows)
            out += [
                f"• {name} · {n}   В среднем {sum(r['size'] for r in rows) / n:.0f} зн.",
                "↳ " + counts(distribution(rows)),
            ]
            if any(r.get("mask") for r in rows):
                out.append(
                    "↳ Вручную · "
                    + ratio(
                        sum(bool(r.get("manual_mask")) for r in rows),
                        sum(bool(r.get("mask")) for r in rows),
                    )
                )
        ev = self.events
        publications = [r["publication"] for r in self.sent if r.get("publication")]
        out.extend(
            [
                f"📮 Публикаций · {len(set(publications))}   Доставок · {len(publications)}",
                f"🤫 Промолчала · {ev['decline']}   Заготовок · {ev['stub']}",
                f"🎛 Маска вручную · {ratio(sum(bool(r.get('manual_mask')) for r in self.sent), sum(moods.values()))}",
                f"🔁 Вариантов · {ev['variant']}   Правок словами · {ev['edit']}   Вручную · {ev['replace']}",
            ]
        )
        return "\n".join(out)

    def feedback(self):
        sent = {s["key"]: s for s in self.all_sent if s.get("ids")}
        answered = set()
        continued = set()
        observed = set()
        available = set()
        reacted = set()
        emojis = Counter()
        anon = Counter()
        now = self.book.now()
        replies = set()
        messages = defaultdict(list)
        for m in self.messages:
            if m["chat"]:
                stream = (m["chat"], m["invite"], m["thread"])
                messages[stream].append((m["at"], m["ids"][0]))
                if m["kind"] == "direct":
                    replies.add((*stream, m["parent"]))
        for series in messages.values():
            series.sort()
        for key, s in sent.items():
            end = s["at"] + 1200
            chat = s["chat"]
            gaps = self.gaps[chat]
            index = bisect_right(gaps, (s["at"], s["rowid"]))
            if s["admin"] and index == len(gaps):
                available.add(key)
            if s["admin"] and end <= now and (index == len(gaps) or gaps[index][0] > end):
                observed.add(key)
            stream = (chat, s["invite"], s["thread"])
            if any((*stream, mid) in replies for mid in s["ids"]):
                answered.add(key)
            series = messages[stream]
            index = bisect_right(series, (s["at"], max(s["ids"])))
            if index < len(series) and series[index][0] <= end:
                continued.add(key)
        for m in self.marks:
            if m["event"] not in sent:
                continue
            values = json.loads(m["emojis"])
            if not m["actor"]:
                anon.update(values)
            elif m["actor"] in self.ids and self.scope in (-1, m["own"]) and values:
                reacted.add(m["event"])
                emojis.update(values)
        available.update(reacted)
        text = [
            f"💬 Прямой ответ · {ratio(len(answered), len(sent))}",
            f"🗣 Разговор продолжился за 20 мин · {ratio(len(continued & observed), len(observed))}",
            f"❤️ С реакциями · {ratio(len(reacted), len(available))}",
            counts(emojis),
        ]
        if len(observed) < len(sent) or len(available) < len(sent):
            text.append(
                f"🔒 Неполное наблюдение · разговор {len(sent) - len(observed)}, реакции {len(sent) - len(available)}"
            )
        if self.scope == -1:
            text.append("🌍 Анонимные реакции · " + counts(anon))
        return "\n".join(text)
