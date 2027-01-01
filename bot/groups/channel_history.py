"""Журнал канала использует тот же формат raw, но не создаёт участников и групповых заданий."""
from __future__ import annotations

import json
import os

from cryptography.fernet import Fernet

from .. import config
from .state import token
from .store import _seal, _write


def enable(store, channel, now):
    owner = str(config.OWNER_TELEGRAM_ID)
    if owner in channel.grants:
        return
    tag = token()
    _write(store._key(channel.chat, tag), Fernet.generate_key())
    channel.grants[owner] = tag
    channel.history_since = now
    channel.revision += 1
    channel.save(store)


def revoke(store, channel):
    # Отзыв действует и для старых снимков. Сначала закрываем ключ, затем удаляем записи.
    for tag in list(channel.grants.values()):
        path = store._key(channel.chat, tag)
        path.unlink(missing_ok=True)
        fd = os.open(path.parent, os.O_DIRECTORY | os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
        if store.on_revoke:
            store.on_revoke(channel.chat, tag)
        for raw in store._raw(channel).glob(f"*.{tag}.bin"):
            raw.unlink()
    channel.grants.clear()
    channel.history_since = 0
    channel.revision += 1
    channel.save(store)


def recover(store, channel):
    if any(uid != str(config.OWNER_TELEGRAM_ID) or not store._key(channel.chat, tag).is_file()
           for uid, tag in channel.grants.items()):
        revoke(store, channel)
    # Сбой после fsync записи, но до сохранения счётчика. В этот момент возможна одна запись.
    for path in store._raw(channel).glob(f"{channel.seq + 1:016d}.*.bin"):
        tag = path.name.split(".")[1]
        if tag != "room" and tag not in channel.grants.values():
            continue
        key = store._key(channel.chat, tag).read_bytes()
        row = json.loads(Fernet(key).decrypt(path.read_bytes()))
        if row["invite"] == channel.invite:
            channel.seq = row["seq"]
            channel.last_mid = max([channel.last_mid, *row["ids"]])
            channel.save(store)
            break


def _write_row(store, channel, tag, row):
    path = store._raw(channel) / f"{row['seq']:016d}.{tag}.bin"
    _write(path, _seal(store._key(channel.chat, tag).read_bytes(), row))
    channel.seq = max(channel.seq, row["seq"])
    channel.last_mid = max([channel.last_mid, *row["ids"]])
    channel.save(store)


def delivered(store, channel, item, target):
    # При восстановлении уже полученный Telegram ID не является новой доставкой.
    if any(row.get("publication") == item.id for row in store.events(
        channel, after=target["attempt_seq"], outgoing_only=True
    )):
        return
    key = store._key(channel.chat)
    if not key.exists():
        _write(key, Fernet.generate_key())
    row = dict(seq=channel.seq + 1, uid=0, invite=channel.invite, at=target["at"],
               ids=target["ids"], text=item.text, kind="publication", publication=item.id,
               boundary=target["attempt_seq"], parent=0, thread=0, wartime=item.wartime,
               mode=item.mode, entities=item.entities)
    _write_row(store, channel, "room", row)


def _original(message):
    if message.forward_origin or message.is_automatic_forward or message.via_bot:
        return False
    if message.from_user and message.from_user.id != config.OWNER_TELEGRAM_ID:
        return False
    return not message.sender_chat or message.sender_chat.id == message.chat.id


def receive(store, channel, message, update_id, *, edited=False):
    uid = config.OWNER_TELEGRAM_ID
    tag = channel.grants.get(str(uid))
    mid = message.message_id
    at = int(message.date.timestamp())
    if not channel.available or not tag or not mid or at < channel.history_since:
        return
    text = (message.text or message.caption or "") if _original(message) else ""
    if edited:
        # Изменение старой записи не импортирует историю до подключения или во время паузы.
        row = next((r for r in store.events(channel) if mid in r["ids"]), None)
        if not row or row["uid"] != uid:
            return
        edited_at = message.edit_date or message.date
        version = [edited_at if isinstance(edited_at, int) else int(edited_at.timestamp()), update_id]
        if version <= row["version"]:
            return
        if row["text"] == text:
            row["version"] = version
            _write_row(store, channel, tag, row)
            return
        if store.on_revoke:
            store.on_revoke(channel.chat, tag, seq=row["seq"])
        if not text.strip():
            (store._raw(channel) / f"{row['seq']:016d}.{tag}.bin").unlink(missing_ok=True)
            return
        row.update(text=text, version=version)
    else:
        if mid <= channel.last_mid or not text.strip():
            return
        row = dict(seq=channel.seq + 1, uid=uid, invite=channel.invite, at=at, ids=[mid],
                   text=text, kind="channel_post", parent=0, thread=0, version=[at, update_id])
    _write_row(store, channel, tag, row)
