"""Выбор по доступным репликам одной беседы. Номера действуют только внутри пробы."""
from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256

from pydantic import ConfigDict, Field, TypeAdapter, create_model

from .. import config, llm, ratelimit
from ..groups.delivery import member
from ..groups.state import MOSCOW
from ..groups.voice import group_edition
from ..services import apples, garden_time, garden_weather
from .publications import LIMIT, eligible


@dataclass(frozen=True)
class Command:
    title: str
    behavior: str
    form: str
    audiences: tuple[str, ...]


COMMANDS = {
    "free": Command("Дневник", "Сделать дневниковую запись", "текст", ("none",)),
    "question": Command("Задать вопрос", "Задать вопрос", "текст", ("company", "one")),
    "poem": Command("Стихотворение", "Сочинить стихотворение", "текст с сохранением вёрстки",
                    ("none", "company", "one")),
}
AUDIENCES = {"none": "Без адресата", "company": "Всей компании", "one": "Одному участнику"}


class Unavailable(Exception):
    """Сообщение безопасно для владельца."""


async def participates(runtime, room, uid):
    try:
        return member(await runtime.bot.get_chat_member(room.chat, uid))
    except Exception:
        # Список знакомых участников и согласие не доказывают членство.
        return False


def boundary(runtime, room):
    if room.last_lisa is not None:
        return room.last_lisa
    # Старый state.bin не хранит отдельную позицию последней доставки.
    for row in runtime.store.events(room, outgoing_only=True):
        return row.get("boundary", row["seq"] - 1)
    return 0


def _data(rows):
    names = {}
    return [dict(number=i, author=names.setdefault(r["uid"], f"Участник {len(names) + 1}"),
                 text=r["text"]) for i, r in enumerate(rows, 1)]


def _json(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def candidates(runtime, room, edition, mode):
    # Бюджет оставляет место для инструкций всех масок, как при автономном ответе.
    reserve = max(len("\n\n".join(edition.sections(mode, disposition=k).values()).encode())
                  for k in edition.choices()) + len(edition.prompts[apples.GROUP_PUBLICATION].encode())
    reserve = max(reserve, len(edition.prompts[apples.GROUP_CHOICE].encode()),
                  len("\n\n".join(edition.chooser(mode).values()).encode()))
    return recent(runtime, room, config.GROUP_CONTEXT_BYTES - reserve - 8192)


async def choose_message(edition, mode, rows):
    if not rows:
        return None
    command = COMMANDS[mode]
    data = dict(behavior=command.behavior, form=command.form, history=_data(rows))
    schema = TypeAdapter(create_model(
        "GroupChoice", choice=(int | None, Field(..., ge=1, le=len(rows))),
        __config__=ConfigDict(extra="forbid", strict=True)))
    result = await llm.generate_json("group_choice", [
        {"role": "system", "content": edition.prompts[apples.GROUP_CHOICE]},
        {"role": "user", "content": _json(data)},
    ], 0.8, schema=schema)
    return rows[result["choice"] - 1] if result["choice"] is not None else None


def recent(runtime, room, limit):
    result = []
    start = boundary(runtime, room)
    # Сообщение могло ждать блокировку во время отправки Лизы. Порядок
    # записи в журнал в этом случае отличается от порядка в Telegram.
    delivered = list(runtime.store.events(room, after=start, outgoing_only=True))
    last_mid = max((mid for r in delivered for mid in r["ids"]), default=0)
    last_at = max((r["at"] for r in delivered), default=0)
    for row in runtime.store.events(room, after=start):
        if not row["uid"] or not row["ids"]:
            continue
        if row["ids"][0] <= last_mid or row["at"] < last_at:
            continue
        limit -= len(_json(row["text"]).encode()) + 96
        if limit < 0:
            break
        result.append(row)
    return result[::-1]


def current_refs(room, rows):
    return [[r["seq"], room.grants[str(r["uid"])]] for r in rows]


def group(runtime, item):
    first = item.recipients[0]
    room = runtime.rooms.get(first["chat"])
    if not eligible(runtime.store, room, first):
        raise Unavailable("Беседа больше недоступна. Начни новую публикацию.")
    return room


def uncertain(runtime, room, exclude=None):
    pending = runtime.store.publication_pending
    return room.unconfirmed or (pending and pending(room.invite, exclude))


def check(runtime, item, room):
    if group(runtime, item) is not room or uncertain(runtime, room, item.id):
        raise Unavailable("Сначала проверь доставку в /admin.")
    if item.boundary != boundary(runtime, room):
        raise Unavailable("Лиза уже выступила в беседе. Обнови выбор, чтобы учесть новые сообщения.")
    tags = set(room.grants.values())
    if any(tag not in tags for _, tag in item.refs):
        raise Unavailable("Доступ к переписке изменился. Подготовь публикацию заново.")


async def snapshot(runtime, item):
    """Повтор читает те же события с диска, не закрепляя в черновике чужие слова."""
    if not item.refs:
        return []
    room = group(runtime, item)
    check(runtime, item, room)
    if not await participates(runtime, room, item.owner):
        raise Unavailable("Участие в беседе не подтверждено. Публикация с перепиской недоступна.")
    check(runtime, item, room)
    chosen = {seq for seq, _ in item.refs}
    rows = [r for r in runtime.store.events(room, after=item.refs[0][0] - 1, until=item.refs[-1][0])
            if r["seq"] in chosen and r["uid"] and r["ids"]][::-1]
    if current_refs(room, rows) != item.refs:
        raise Unavailable("Состав разрешённых сообщений изменился.")
    if item.parent:
        row = selected(item, rows)
        if not await participates(runtime, room, row["uid"]):
            raise Unavailable("Не удалось подтвердить участие собеседника.")
        check(runtime, item, room)
    return rows


def selected(item, rows):
    for row in rows:
        if item.parent in row["ids"] and row["thread"] == item.thread:
            return row
    raise Unavailable("Исходное сообщение недоступно.")


async def prepare(runtime, item, edition):
    item.context = garden_time.snapshot(datetime.fromtimestamp(runtime.now(), MOSCOW))
    item.context["place"] = edition.prompts[apples.PLACE_FILE].strip()
    if item.mode == "free":
        weather = await garden_weather.current()
        if weather:
            item.context["weather"] = {k: weather[k] for k in apples.WEATHER_FIELDS}
    if item.everyone or item.audience == "none" or not item.history_allowed:
        return
    room = group(runtime, item)
    if not await participates(runtime, room, item.owner):
        if item.audience == "one":
            raise Unavailable("Без подтверждённого участия доступна только публикация без истории.")
        return
    item.boundary = boundary(runtime, room)
    check(runtime, item, room)
    rows = candidates(runtime, room, edition, item.mode)
    item.refs = current_refs(room, rows)
    if not rows and item.audience == "one":
        raise Unavailable("После последней реплики Лизы нет доступных сообщений для ответа.")


async def generate(runtime, book, item, *, choose=False):
    edition = group_edition()
    revision = sha256(edition.model_dump_json().encode()).hexdigest()
    if item.edition and item.edition != revision:
        raise Unavailable("Инструкции изменились. Начни новый предпросмотр через /send.")
    item.edition = revision
    if not item.context and not item.source:
        try:
            await prepare(runtime, item, edition)
        except Exception:
            item.context.clear()
            item.audience = ""
            book.save(item)
            raise
    if choose:
        item.parent = item.thread = 0
        item.text = item.mask = ""
    item.declined = False
    book.save(item)
    data = dict(item.context, behavior=COMMANDS[item.mode].behavior,
                audience=AUDIENCES[item.audience], form=COMMANDS[item.mode].form)
    mode = "weather" if "weather" in data and item.mode == "free" else item.mode
    if item.edit:
        data.update(draft=item.text, correction=item.edit)
    if item.source and item.edit:
        # У готового текста может не быть жанра вопроса или дневника.
        mode = "poem" if item.poem else "reaction"
        data["behavior"] = "Отредактировать готовый текст, сохранив жанр и авторский голос"
    task = {"question": "lisa_question", "poem": "lisa_poem", "reaction": "lisa_dialogue"}.get(mode, "lisa_entry")

    async def call(name, parts, temperature, schema=None):
        if not book.current(item):
            raise Unavailable("Черновик устарел.")
        if rows:
            check(runtime, item, group(runtime, item))
        system = "\n\n".join(parts.values())
        payload = _json(data)
        if len(system.encode()) + len(payload.encode()) > config.GROUP_CONTEXT_BYTES:
            raise Unavailable("Текст с контекстом слишком длинный. Сократи правку или измени текст вручную.")
        return await llm.generate_json(name, [
            {"role": "system", "content": system},
            {"role": "user", "content": payload},
        ], temperature, schema=schema)

    async with ratelimit.public(uid=item.owner, chat=None if item.everyone else item.recipients[0]["chat"]):
        rows = await snapshot(runtime, item)
        if rows:
            data["history"] = _data(rows)
        if not book.current(item):
            raise Unavailable("Черновик устарел.")
        if item.audience == "one":
            if not rows:
                raise Unavailable("Нет доступных реплик для выбора.")
            if choose or not item.parent:
                row = await choose_message(edition, item.mode, rows)
                if row is None:
                    item.text = item.mask = ""
                    item.declined = True
                    book.save(item)
                    return
                item.parent, item.thread = row["ids"][0], row["thread"]
                book.save(item)
                await snapshot(runtime, item)
            row = selected(item, rows)
            data["reply"] = row["text"]
            data["reply_number"] = rows.index(row) + 1
        mood = await call(apples.CHOOSE_TASK, edition.chooser(mode, dialogue=mode == "reaction"), 1.0,
                          apples.choice_schema(edition))
        mask = mood["mask"]
        sections = edition.sections(mode, disposition=mask, dialogue=mode == "reaction")
        # Личный вопрос на «ты» заменён инструкцией конкретной беседы.
        sections.pop("Вопрос Лизы", None)
        if mode == "poem" and item.audience != "none":
            sections["Маска"] = edition.prompts[apples.DIALOGUE].strip()
        if mode == "reaction":
            sections["Формат ответа"] = "Верни JSON с полями text и mood."
        sections["Публикация"] = edition.prompts[apples.GROUP_PUBLICATION]
        sections["Длина публикации"] = (
            f"Не более {LIMIT} знаков в text, включая пробелы и переносы строк. "
            "Одно короткое сообщение. Не добавляй подпись."
        )
        result = await call(task, sections, edition.temperature(mode, apples.MASK, 0.85))
        item.text, item.mask, item.edit = result["text"], mask, ""
        book.save(item)
