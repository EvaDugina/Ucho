"""Закрытые рабочие копии. Источники переписки остаются в журналах чатов."""
from __future__ import annotations

import json
import os
import re
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken

from .. import config, lisa_mode
from ..groups.channels import Channel
from ..groups.state import token
from ..groups.store import _seal, _write

PUBLISHING = "delivery"
REVIEW = "review"
LIMIT = 300


def publishable(text):
    return bool(text.strip()) and len(text) <= LIMIT


def destination(target):
    prefix = "📢 " if target.get("channel") else ""
    return f"{prefix}{target['title'][:32]} · {target['chat']}"


def target_room(runtime, target):
    registry = runtime.channels if target.get("channel") else runtime.rooms
    return registry.get(target["chat"])


@dataclass
class Variant:
    mode: str
    audience: str
    previous: int = 0
    requested_mask: str = ""
    state: str = "queued"
    text: str = ""
    mask: str = ""
    entities: list[dict] = field(default_factory=list)
    mid: int = 0
    # До первого обращения к модели вариант ещё может сменить образ.
    wartime: bool | None = None


@dataclass
class Selection:
    counts: dict[str, int] = field(default_factory=dict)
    phase: str = "counts"
    key: str = field(default_factory=token)
    mid: int = 0
    variants: list[Variant] = field(default_factory=list)
    quote_mid: int = 0
    selected: int = 0
    custom: bool = False
    parent: int = 0
    thread: int = 0
    seen: list[str] = field(default_factory=list)

    def reopen(self):
        # Новая сессия не должна принять нажатие со старой клавиатуры.
        self.key = token()
        self.mid = 0
        self.quote_mid = 0
        self.seen.clear()
        for variant in self.variants:
            variant.mid = 0
            if variant.state in {"queued", "running"}:
                variant.state = "interrupted"


@dataclass
class Publication:
    owner: int
    recipients: list[dict]
    id: str = field(default_factory=token)
    version: int = 0
    stage: str = "draft"
    mode: str = ""
    audience: str = ""
    text: str = ""
    source: str = ""
    source_mode: str = ""
    wartime: bool = False
    pending_wartime: bool | None = None
    entities: list[dict] = field(default_factory=list)
    edit: str = ""
    mask: str = ""
    manual_mask: bool = False
    # Только ссылки. Даже после восстановления нельзя читать слова из прежнего периода согласия.
    refs: list[list] = field(default_factory=list)
    # Цель вне выбранной истории нужна только адресованным вариантам.
    extra_reply: int = 0
    boundary: int | None = None
    parent: int = 0
    thread: int = 0
    context: dict = field(default_factory=dict)
    # Выбранный повод переживает смену адресата, правки и повторное открытие.
    war: dict = field(default_factory=dict)
    edition: str = ""
    everyone: bool = False
    frozen: bool = False
    declined: bool = False
    checkpoint: str = ""
    created: int = field(default_factory=lambda: int(time.time()))
    history_allowed: bool = False
    preview_mid: int = 0
    period: str = "day"
    flags: dict[str, bool] = field(default_factory=dict)
    history_count: int = 0
    context_ready: bool = False
    context_mid: int = 0
    # Ключи всех заявок принадлежат боту владельца, автор у каждой свой.
    identity: str = ""
    via_review: bool = False
    review_id: str = ""
    submitted: dict = field(default_factory=dict)
    captured: bool = False
    reviewer_mid: int = 0
    comment: str = ""
    selection: Selection | None = None
    manual_text: bool = False

    @property
    def permission(self):
        return "submit" if self.via_review else "broadcast" if self.everyone else "publish"

    @property
    def poem(self):
        return self.mode == "poem" and not self.manual_text

    @property
    def is_channel(self):
        # Тип сохраняется с получателем, включая ещё не зафиксированную рассылку.
        return bool(self.recipients and self.recipients[0].get("channel"))

    @property
    def has_people(self):
        return not self.is_channel and any(tag != "room" for _, tag in self.refs)

    def active_mode(self):
        """Готовый текст разрешено переносить сразу в беседы с разными образами."""
        modes = lisa_mode.modes(t["chat"] for t in self.recipients if not t.get("revoked"))
        values = set(modes.values())
        return values.pop() if len(values) == 1 else None

    def depends_on(self, chat, tag):
        return (self.recipients[0]["chat"] == chat
                and any(ref[1] == tag for ref in self.refs))


def recipient(room):
    target = dict(chat=room.chat, invite=room.invite, title=room.title,
                  epoch=room.publication_epoch, status="waiting", ids=[], manual=[])
    if isinstance(room, Channel):
        target["channel"] = True
    return target


def eligible(store, room, target):
    return (room and room.available and target["invite"] == room.invite
            and isinstance(room, Channel) == bool(target.get("channel"))
            and target.get("epoch") == room.publication_epoch and store.permits(room))


def _remove_key(path):
    if path.exists():
        path.unlink()
        fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def forget_owner(uid):
    # Активный процесс тоже проверяет наличие ключа перед каждым обновлением.
    root = Path(config.GROUP_KEYS_PATH)
    for key in root.glob(f"*/_publications/{int(uid)}/*.key"):
        if not key.is_symlink() and key.resolve().is_relative_to(root.resolve()):
            _remove_key(key)
            _remove_key(key.with_suffix(".pending"))


class Publications:
    def __init__(self, store):
        self.root = store.root / "_publications"
        self.owner = config.OWNER_TELEGRAM_ID
        self.keys = store.keys / "_publications" / str(self.owner)
        self.items = {}
        self.generations = {}
        self.selections = {}
        self.busy = set()
        self.unavailable = 0
        self._check_paths()
        for path in self.root.glob("*.bin"):
            if not re.fullmatch(r"[\w-]{16}", path.stem) or path.is_symlink():
                continue
            try:
                key_path = self._key(path.stem)
                key, *checkpoints = key_path.read_bytes().splitlines()
                data = json.loads(Fernet(key).decrypt(path.read_bytes()))
                if "context_ready" not in data:
                    # У прежних черновиков до первого вызова всегда добавлялись время и место.
                    data.update(context_ready=bool(data.get("context")), period="visit",
                                history_count=len(data.get("refs", [])))
                if data.get("selection"):
                    selection = Selection(**data["selection"])
                    # В прежних карточках все варианты писались в одном режиме.
                    selection.variants = [Variant(**{"wartime": data.get("wartime", False), **v})
                                          for v in selection.variants]
                    selection.reopen()
                    data["selection"] = selection
                item = Publication(**data)
                # Старая незавершённая замена могла ждать выбора ссылки без текста
                # предпросмотра. Сохраняем исходную реплику даже при длинной помете.
                if (item.mode == "war" and not item.text and item.war.get("view") == "link"
                        and item.war.get("line") and not item.war.get("anchor") and "heading" in item.war):
                    item.text, item.entities, item.manual_text = item.war["line"], [], True
                if item.submitted:
                    item.submitted.setdefault("manual_text", False)
                    item.submitted.setdefault("wartime", item.wartime)
                if (item.owner != self.owner and not item.identity) or item.id != path.stem:
                    continue
                # Снимок мог быть сделан ДО реально состоявшейся доставки.
                pending = key_path.with_suffix(".pending")
                if pending.exists() and pending.read_bytes() == item.checkpoint.encode():
                    # Запись текста завершилась, а фиксация отметки была прервана.
                    _write(key_path, key + b"\n" + item.checkpoint.encode())
                elif checkpoints != [item.checkpoint.encode()]:
                    self.unavailable += 1
                    continue
                _remove_key(pending)
                tags = {tag for _, tag in item.refs}
                if any(not store._key(item.recipients[0]["chat"], tag).is_file() for tag in tags):
                    self.discard(item)
                    continue
                for target in item.recipients:
                    if target.get("sending"):
                        target.update(status="unknown", sending=False)
                self.items[item.id] = item
            except (ValueError, OSError, TypeError, KeyError, InvalidToken):
                self.unavailable += 1
        store.on_revoke = self.invalidate
        store.publication_pending = self.uncertain

    def uncertain(self, invite, exclude):
        for item in self.items.values():
            if item.id == exclude or item.stage != PUBLISHING or not self.current(item):
                continue
            for target in item.recipients:
                if target["invite"] != invite:
                    continue
                unfinished = target["status"] == "waiting" and (target["ids"] or target["manual"])
                if target["status"] == "unknown" or target.get("sending") or unfinished:
                    return True
        return False

    def _check_paths(self):
        if any(p.is_symlink() for p in (self.root, self.root.parent, self.keys, self.keys.parent,
                                       self.keys.parent.parent)):
            raise ValueError("Недопустимый каталог публикаций")

    def _key(self, pid):
        return self.keys / (pid + ".key")

    def _path(self, pid):
        return self.root / (pid + ".bin")

    def current(self, item):
        return (self.items.get(item.id) is item and self.owner == config.OWNER_TELEGRAM_ID
                and self._key(item.id).is_file())

    def create(self, rooms, everyone=False, grant=None, via_review=False, broadcast_mode=None):
        item = Publication(grant.uid if grant else self.owner, [recipient(room) for room in rooms],
                           wartime=lisa_mode.state(rooms[0].chat)[0], everyone=everyone,
                           identity=grant.identity if grant else "", via_review=via_review)
        # При первом предпросмотре новые адресаты заменят этот предварительный список.
        if broadcast_mode is not None:
            for target in item.recipients:
                target["broadcast_mode"] = broadcast_mode
        self._check_paths()
        _write(self._key(item.id), Fernet.generate_key())
        self.items[item.id] = item
        self.save(item)
        return item

    def save(self, item):
        self._check_paths()
        if not self.current(item):
            raise ValueError("Публикация недоступна")
        path = self._key(item.id)
        key = path.read_bytes().splitlines()[0]
        item.checkpoint = token()
        try:
            # Отметка следующей версии вне снимка позволяет распознать оба
            # исхода атомарной замены .bin. В ней нет ключа или текста.
            pending = path.with_suffix(".pending")
            _write(pending, item.checkpoint.encode())
            data = asdict(item)
            if item.pending_wartime is None:
                data.pop("pending_wartime")
            if not item.manual_text:
                data.pop("manual_text")
            if not item.extra_reply:
                data.pop("extra_reply")
            if item.selection:
                # Служебная цитата привязана к текущему экрану подборки.
                data["selection"].pop("quote_mid")
            _write(self._path(item.id), _seal(key, data))
            _write(path, key + b"\n" + item.checkpoint.encode())
            _remove_key(pending)
        except OSError:
            self.items.pop(item.id, None)
            self.unavailable += 1
            raise

    def stop_selection(self, item):
        if runner := self.selections.pop(item.id, None):
            runner.cancel()

    def discard(self, item):
        self.stop_selection(item)
        if task := self.generations.pop(item.id, None):
            task.cancel()
        self.items.pop(item.id, None)
        _remove_key(self._key(item.id))
        _remove_key(self._key(item.id).with_suffix(".pending"))
        self._path(item.id).unlink(missing_ok=True)

    def invalidate(self, chat, tag, *, seq=None):
        for item in list(self.items.values()):
            if item.depends_on(chat, tag) and (seq is None or [seq, tag] in item.refs):
                self.discard(item)
