"""Единственный журнал беседы. У каждого периода согласия собственный ключ вне снимков."""
from __future__ import annotations

import hmac
import json
import os
import re
from dataclasses import asdict
from functools import cached_property
from pathlib import Path

from cryptography.fernet import Fernet

from .. import config, lisa_mode, userctx
from ..id_index import IdIndex
from .state import Room, token


def _write(path: Path, data: bytes):
    # Не подавлять ошибку fsync: вызов модели допустим только после записи raw.
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.unlink(missing_ok=True)
    with open(tmp, "xb", opener=lambda name, flags: os.open(name, flags, 0o600)) as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)
    fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _seal(key, obj):
    return Fernet(key).encrypt(json.dumps(obj, ensure_ascii=False).encode())


# Версия 71e25c1 передаёт все верхние поля в Room(**data). В panels она
# обращается только к десятичным UID и сохраняет остальные записи как есть.
# Так расширение переживает откат и пишется атомарно вместе с согласиями.
_EXTENSION = "_ucho_group_v2"
_EXTRA_FIELDS = (
    "last_service_mid", "unconfirmed", "missing_ids", "last_failure",
    "presence", "revision", "publication_epoch", "last_lisa",
)


def _encode_room(room: Room) -> dict:
    data = asdict(room)
    extra = {name: data.pop(name) for name in _EXTRA_FIELDS}
    if room.stage == "active" and (
        room.presence != "active" or room.unconfirmed or room.replies or room.automatic
    ):
        # Старый обработчик не знает о паузе и ручном подтверждении доставки.
        # До возврата новой версии он не должен запускать эти задачи.
        data["stage"] = "suspended_v2"
        extra["held"] = {
            "replies": data["replies"], "automatic": data["automatic"],
            "grants": data["grants"].copy(),
        }
        data["replies"], data["automatic"] = [], {}
    data["panels"][_EXTENSION] = extra
    return data


def _decode_room(data: dict) -> Room:
    extra = data.get("panels", {}).pop(_EXTENSION, None)
    if extra is not None:
        held = extra.pop("held", None)
        if set(extra) != set(_EXTRA_FIELDS) or data.keys() & extra.keys():
            raise ValueError("Неизвестный формат состояния беседы")
        data.update(extra)
        if held is not None:
            # Выход или отзыв согласия во время отката важнее прежней очереди.
            if data["stage"] == "suspended_v2" and held["grants"] == data["grants"]:
                data["replies"], data["automatic"] = held["replies"], held["automatic"]
            else:
                data["unconfirmed"] = {}
                data["retry_at"] = 0
            if data["stage"] == "suspended_v2":
                data["stage"] = "active"
    return Room(**data)


class Store:
    ledger = None
    on_revoke = None
    publication_pending = None

    def __init__(self, bot_id, *, root=None, keys=None):
        vault = Path(root or userctx.system_root()).resolve()
        keys = Path(keys or config.GROUP_KEYS_PATH).resolve()
        if keys.is_relative_to(vault) or keys.is_relative_to(config.BACKUP_PATH.resolve()):
            raise ValueError("Ключи групп должны находиться вне архива и резервных копий")
        self.root = vault / "groups" / str(int(bot_id))
        self.keys = keys / str(int(bot_id))
        self.service = IdIndex(self.root / "service.sqlite3")
        self.service_key = self.keys / "service.key"

    @cached_property
    def author_key(self):
        # Отдельный ключ бота позволяет удалить период согласия вместе с его
        # текстами, сохранив способ обозначать участника при новом согласии.
        path = self.keys / "authors.key"
        if not path.exists():
            _write(path, os.urandom(32))
        key = path.read_bytes()
        if len(key) != 32:
            raise ValueError("Повреждён ключ обозначений участников")
        return key

    @staticmethod
    def _service_id(key, uid, mid):
        # В общий индекс не попадают открытые идентификаторы участников.
        return hmac.digest(key, f"{uid}:{mid}".encode(), "sha256")

    def is_service(self, uid, mid):
        if not self.service.path.exists() and not self.service_key.exists():
            return False
        return self.service.contains(self._service_id(self.service_key.read_bytes(), uid, mid))

    def remember_service(self, uid, mid):
        if not self.service_key.exists() and not self.service.path.exists():
            _write(self.service_key, os.urandom(32))
        self.service.add([self._service_id(self.service_key.read_bytes(), uid, mid)])

    def _dir(self, chat):
        folder = self.root / str(int(chat))
        if folder.is_symlink() or self.root.is_symlink() or self.root.parent.is_symlink():
            raise ValueError("Недопустимое расположение группы")
        return folder

    def _key(self, chat, tag="room"):
        if not re.fullmatch(r"[a-zA-Z0-9_-]+", tag):
            raise ValueError("Неизвестный ключ")
        return self.keys / str(int(chat)) / (tag + ".key")

    def _raw(self, room):
        folder = self._dir(room.chat) / "00_raw" / "sessions"
        if folder.is_symlink() or folder.parent.is_symlink():
            raise ValueError("Недопустимое расположение журнала")
        return folder

    def write_contact(self, chat, tag, profile):
        # Профиль недоступен в том числе из старого снимка после отзыва согласия.
        key = self._key(chat, tag).read_bytes()
        _write(self._dir(chat) / f"contact-{tag}.bin", _seal(key, profile))

    def read_contact(self, chat, tag):
        key = self._key(chat, tag).read_bytes()
        path = self._dir(chat) / f"contact-{tag}.bin"
        if path.is_file() and not path.is_symlink():
            return json.loads(Fernet(key).decrypt(path.read_bytes()))

    def _permit(self, room):
        return self._key(room.chat).with_name("publication.epoch")

    def permits(self, room):
        try:
            return bool(room.publication_epoch and self._permit(room).read_text("ascii")
                        == room.invite + ":" + room.publication_epoch)
        except OSError:
            return False

    def save(self, room):
        path = self._dir(room.chat) / "state.bin"
        if room.service:
            if not self.service_key.exists() and not self.service.path.exists():
                _write(self.service_key, os.urandom(32))
            key_bytes = self.service_key.read_bytes()
            self.service.add(self._service_id(key_bytes, uid, mid) for uid, mid in room.service)
            room.last_service_mid = max(room.last_service_mid, max(mid for _, mid in room.service))
            room.service.clear()
        key = self._key(room.chat)
        if not key.exists() and not path.exists():
            _write(key, Fernet.generate_key())
        if not room.publication_epoch:
            # Выход, новое приглашение и пауза отзывают старые рассылки даже
            # при восстановлении state.bin вместе с самим предпросмотром.
            epoch = token()
            _write(self._permit(room), f"{room.invite}:{epoch}".encode())
            room.publication_epoch = epoch
        _write(path, _seal(key.read_bytes(), _encode_room(room)))

    def chats(self):
        for folder in self.root.glob("*/state.bin"):
            if re.fullmatch(r"-[0-9]+", folder.parent.name):
                yield int(folder.parent.name)

    def load(self, chat):
        path = self._dir(chat) / "state.bin"
        key = self._key(chat).read_bytes()
        room = _decode_room(json.loads(Fernet(key).decrypt(path.read_bytes())))
        if room.chat != chat:
            raise ValueError("Чужая беседа")
        if not room.publication_epoch and not self._permit(room).exists():
            self.save(room)  # Первое открытие старого архива с прежними согласиями.
        elif not self.permits(room):
            # Не перезаписываем более новое разрешение из откатившегося снимка.
            # Собственные согласия по-прежнему можно отозвать через g_mine.
            room.publication_epoch = "expired"
            room.stage = "left"
            room.replies.clear()
            room.automatic.clear()
            room.panels.clear()
        if room.service:
            self.save(room)
        # Процесс мог оборваться прямо в sendMessage. Сохраняем неопределённость
        # до применения новых событий, которые сбрасывают автоматический повод.
        for job in [*room.replies[:1], room.automatic]:
            if job.get("sending"):
                room.hold_delivery(job, job.get("attempt_at", room.last_at))
                self.save(room)
        for uid, tag in list(room.grants.items()):
            # Снимок может быть старше отзыва. Новый период имеет другой ключ.
            if not self._key(chat, tag).exists():
                self.revoke(room, int(uid))
        # Процесс мог завершиться между fsync входящего события и обновлением
        # счётчиков. Исходящая доставка восстанавливается по подтверждённым ID.
        for raw in self._raw(room).glob(f"{room.seq + 1:016d}.*.bin"):
            tag = raw.name.split(".")[1]
            if tag == "room":
                row = json.loads(Fernet(key).decrypt(raw.read_bytes()))
                if (row.get("publication") or row["kind"] == "return") and row["invite"] == room.invite:
                    room.seq, room.last_lisa = row["seq"], row["boundary"]
                    room.missing_ids += len(row.get("missing", []))
                    if row["at"] >= room.last_at and row["boundary"] == room.seq - 1:
                        room.appearance(row["at"])
                    self.save(room)
                    break
                continue
            if tag not in room.grants.values():
                continue
            row = json.loads(Fernet(self._key(chat, tag).read_bytes()).decrypt(raw.read_bytes()))
            if row["invite"] == room.invite and room.grants.get(str(row["uid"])) == tag:
                room.accept(row)
                self.save(room)
                break
        self._finish_grant(room)
        return room

    def _finish_grant(self, room, sender=None):
        # Только после явного согласия. Временная запись зашифрована ключом
        # периода согласия и исчезает при фиксации очереди вместе с новым seq.
        pending = room.panels.get("_accepted")
        if not pending:
            return
        tag = room.grants.get(str(pending["uid"]))
        if (room.available and pending["invite"] == room.invite and tag == pending["tag"]
                and room.seq == pending["after"]):
            key = self._key(room.chat, tag).read_bytes()
            question = json.loads(Fernet(key).decrypt(pending["data"].encode("ascii")))
            self.append(room, **question, sender=sender)
        room.panels.pop("_accepted")
        self.save(room)

    def grant(self, room, uid, update_id=0, *, question=None, sender=None):
        if str(uid) not in room.grants:
            tag = token()
            _write(self._key(room.chat, tag), Fernet.generate_key())
            room.grants[str(uid)] = tag
            if self.ledger:
                self.ledger.set("grant:" + tag, [self.ledger.now(), update_id])
        room.know(uid)
        if question is not None:
            tag = room.grants[str(uid)]
            key = self._key(room.chat, tag).read_bytes()
            room.panels["_accepted"] = dict(uid=uid, tag=tag, after=room.seq, invite=room.invite,
                                            data=_seal(key, question).decode("ascii"))
        self.save(room)
        if question is not None:
            self._finish_grant(room, sender)

    def revoke(self, room, uid):
        tag = room.grants.get(str(uid))
        if not tag:
            return
        # Сначала закрываем доступ в старых снимках. До удаления ключа и после
        # него сбой безопасен: при следующей загрузке очистка повторится.
        key = self._key(room.chat, tag)
        key.unlink(missing_ok=True)
        fd = os.open(key.parent, os.O_DIRECTORY | os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
        for path in self._raw(room).glob(f"*.{tag}.bin"):
            path.unlink()
        (self._dir(room.chat) / f"contact-{tag}.bin").unlink(missing_ok=True)
        if room.panels.get("_accepted", {}).get("uid") == uid:
            room.panels.pop("_accepted")
        del room.grants[str(uid)]
        if self.ledger:
            from ..owner.ledger import safe
            safe(self.ledger.revoke, room.chat, tag)
        if self.on_revoke:
            self.on_revoke(room.chat, tag)
        room.panels.pop(str(uid), None)
        room.clear_activity()
        room.unconfirmed.clear()
        room.retry_at = 0
        room.replies = [{k: job[k] for k in ("kind", "mid", "uid", "seq", "thread", "failures") if k in job}
                        for job in room.replies if job["uid"] != uid and not job.get("ids")
                        and not job.get("manual_parts")]
        if room.admin:
            for row in reversed(list(self.events(room, after=room.reset))):
                if row["uid"]:
                    room.activity(row["uid"], row["at"])
        self.save(room)

    def append(self, room, *, uid, at, text, ids, parent=0, thread=0, kind="message", mask=None,
               missing=None, boundary=None, publication=None, maintenance=None, mode=None, own=False,
               manual_mask=False, entities=None, quote_range=None, wartime=None, sender=None):
        tag = room.grants[str(uid)] if uid else "room"
        seq = room.seq + 1
        row = dict(seq=seq, uid=uid, at=at, text=text, ids=ids, parent=parent,
                   thread=thread, kind=kind, mask=mask, invite=room.invite)
        # Старый роутер резерва передаёт образ на начало обслуживания. У нового
        # входящего сообщения свой образ беседы. У готового ответа сохраняем исходный.
        if wartime is None or (uid and sender is not None and maintenance):
            wartime = lisa_mode.state(room.chat)[0]
        if wartime:
            row["wartime"] = True
        if entities:
            row["entities"] = entities
        if quote_range:
            # После отзыва согласия не должно остаться копии чужих слов у бота.
            row["quote_range"] = quote_range
        if missing:
            row["missing"] = missing
        if publication:
            row["publication"] = publication
            row["mode"] = mode
            row["manual_mask"] = manual_mask
            row["own"] = own
        if own:
            row["own"] = True
        if maintenance:
            row["maintenance"] = maintenance
        if not uid:
            row["boundary"] = max(room.last_lisa or 0, room.seq if boundary is None else boundary)
        path = self._raw(room) / f"{seq:016d}.{tag}.bin"
        _write(path, _seal(self._key(room.chat, tag).read_bytes(), row))
        if uid:
            room.accept(row)
        else:
            room.last_lisa = row["boundary"]
            room.seq = seq
            room.missing_ids += len(missing or [])
        if self.ledger:
            from ..owner.ledger import safe
            safe(self.ledger.group, room, row, sender=sender)
        return row

    def bind_reply(self, room, original, thread):
        """Подтверждённый вручную ответ впервые получает ID из Reply самого Telegram."""
        from ..services.session_messages import split_for_telegram

        if not room.missing_ids or not original.text:
            return
        at = int(original.date.timestamp())
        match = None
        for row in self.events(room):
            if original.message_id in row["ids"]:
                return
            if row["uid"] or row["thread"] != thread:
                continue
            for item in row.get("missing", []):
                index, start, end = item
                if start <= at <= end and split_for_telegram(row["text"])[index] == original.text:
                    if match:
                        return  # Нельзя склеить две ветки с одинаковым ответом.
                    match = row, item
        if match:
            row, item = match
            row["ids"].append(original.message_id)
            row["missing"].remove(item)
            path = self._raw(room) / f"{row['seq']:016d}.room.bin"
            _write(path, _seal(self._key(room.chat).read_bytes(), row))
            room.missing_ids -= 1
            if self.ledger:
                from ..owner.ledger import safe
                safe(self.ledger.group, room, row)

    def events(self, room, *, after=0, until=None, outgoing_only=False):
        """С конца журнала. Не расшифровываем начало для короткого контекста."""
        keys = {}
        for path in sorted(self._raw(room).glob("*.bin"), reverse=True):
            number, tag, _ = path.name.split(".")
            seq = int(number)
            if seq <= after:
                break
            if seq > room.seq or (until is not None and seq > until):
                continue
            if outgoing_only and tag != "room":
                continue
            if tag not in keys:
                path_key = self._key(room.chat, tag)
                if tag != "room" and not path_key.exists():
                    continue
                keys[tag] = Fernet(path_key.read_bytes())
            row = json.loads(keys[tag].decrypt(path.read_bytes()))
            if row["invite"] != room.invite:
                continue
            if row["uid"] and room.grants.get(str(row["uid"])) != tag:
                continue
            yield row
