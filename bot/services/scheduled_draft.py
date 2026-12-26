"""Вход из расписания. Создаёт только черновик, не регистрирует фоновую задачу."""
from dataclasses import dataclass
from hashlib import sha256

from .. import command_catalog, config
from ..owner import draft_state
from ..owner.access import profile
from ..owner.compose import Unavailable
from ..owner.ledger import get, put
from ..owner.publications import eligible, recipient


@dataclass(frozen=True)
class Job:
    command: str
    initiator: int
    chat: int
    period: str


def prepare(service, job: Job):
    command = command_catalog.BY_NAME.get(job.command)
    runtime = service.runtime
    if (not command or "scheduled_draft" not in command.triggers or not job.period.strip()
            or not runtime or runtime.paused() or runtime.replaying):
        raise Unavailable("Задание недоступно.")
    room = runtime.rooms.get(job.chat)
    if not room or not eligible(runtime.store, room, recipient(room)):
        raise Unavailable("Беседа недоступна.")
    grant = profile(service.bot, job.initiator)
    if job.initiator != config.OWNER_TELEGRAM_ID and not (
        grant and grant.allows(job.command) and grant.allows("generate", job.chat)
        and grant.allows("publish", job.chat)
    ):
        raise Unavailable("Недостаточно прав.")
    key = "draft:" + sha256(repr(job).encode()).hexdigest()
    book = service.publisher.book
    # Резервирование переживает падение между записью в файловое хранилище и SQLite.
    with service.book.db() as db:
        db.execute("BEGIN IMMEDIATE")
        saved = get(db, key)
        if saved:
            item = book.items.get(saved)
            if (not item or not book.current(item) or item.owner != job.initiator
                    or item.identity != (grant.identity if grant else "")
                    or not eligible(runtime.store, room, item.recipients[0])):
                raise Unavailable("Задание закрыто или требует сверки.")
            return item
        put(db, key, "pending")
    item = book.create([room], grant=grant)
    draft_state.configure(item, "mode", command.modes[0].key)
    book.save(item)
    with service.book.db() as db:
        put(db, key, item.id)
    return item
