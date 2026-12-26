"""Защита входа, когда текущему состоянию личного диалога нельзя доверять."""

import json
from uuid import uuid4

from aiogram.types import Message

from .. import config, session_log, userctx
from ..atomic import atomic_write_json, sync_directory
from ..middleware import is_private_user_chat
from ..owner.compose import Unavailable
from ..owner.ledger import enqueue, office
from ..repositories import request_state as journal


def folder(bot_id, uid):
    root = userctx.root_for(uid)
    path = root / ".ucho" / f"paused-{bot_id}"
    if any(p.is_symlink() for p in (root, path.parent, path)):
        raise OSError("unsafe incident path")
    return path


def paused(bot_id, uid):
    return folder(bot_id, uid).is_dir()


def active(bot_id):
    for path in (userctx.system_root() / "users").glob(f"*/.ucho/paused-{bot_id}"):
        if path.parent.parent.name.isdecimal():
            uid = int(path.parent.parent.name)
            if not path.parent.parent.is_symlink() and not path.parent.is_symlink() and not path.is_symlink() and paused(bot_id, uid):
                yield uid


def hold(bot, uid, message=None):
    """Не трогаем повреждённый журнал. Ошибку записи передаём до polling."""
    path = folder(bot.id, uid)
    path.mkdir(parents=True, exist_ok=True)
    marker = path / "incident.json"
    if not marker.exists():
        atomic_write_json(marker, {"id": uuid4().hex})
    if (
        message
        and message.from_user
        and not message.from_user.is_bot
        and message.from_user.id == uid
    ):
        key = path / f"input-{message.message_id}.json"
        if not key.exists():
            # Сохраняем текст, его происхождение и привязку, без профиля отправителя.
            data = message.model_dump(
                mode="json",
                exclude_none=True,
                by_alias=True,
                include={"message_id", "date", "text", "caption", "forward_origin", "quote"},
            )
            data.update(chat={"id": uid, "type": "private"})
            data["from"] = {"id": uid, "first_name": "Автор", "is_bot": False}
            if parent := message.reply_to_message:
                ref = data["reply_to_message"] = dict(
                    message_id=parent.message_id,
                    date=int(parent.date.timestamp()),
                    chat={"id": parent.chat.id, "type": parent.chat.type},
                )
                if parent.from_user and parent.chat.id == uid and parent.from_user.id in (uid, bot.id):
                    ref["from"] = dict(id=parent.from_user.id, first_name="Автор", is_bot=parent.from_user.is_bot)
                    if parent.text:
                        ref["text"] = parent.text
            atomic_write_json(key, data)
    sync_directory(path.parent)
    if service := office(bot):
        incident = json.loads(marker.read_text("utf-8"))["id"]
        # Общая рассылка notice включает делегатов. Этот сигнал только для владельца.
        with service.book.db() as db:
            enqueue(db, f"pause:{incident}", "alert", topic="pause", uid=uid)


def intercept(bot, message, *, offline=False):
    from ..owner.war import pending_input

    uid = message.chat.id
    if (
        not message.from_user
        or message.from_user.is_bot
        or message.from_user.id != uid
        or not is_private_user_chat(message, uid)
        or userctx.root_for(uid).is_symlink()
    ):
        return False
    with userctx.user_scope(uid):
        if not paused(bot.id, uid):
            try:
                state = journal.load_state()
                validate_active(state, bot.id)
                pending_input(bot.id, uid)
                return False
            except (ValueError, TypeError, KeyError, OSError, Unavailable):
                pass
        if not offline and uid == config.OWNER_TELEGRAM_ID and message.text == "/admin":
            return False
        hold(bot, uid, message)
        return True


def validate_active(state, bot_id):
    """У входа, который ещё можно продолжить, проверяем только связанные с ним файлы."""
    record = state["bots"].get(str(bot_id), {})
    latest = record.get("latest", {})
    sessions = set()
    if batch := record.get("backlog"):
        sessions.add(batch["sid"])
    sessions.update(batch["sid"] for batch in record.get("returns", []))
    if latest.get("session_id"):
        sessions.add(latest["session_id"])
    if letter := latest.get("delivery"):
        sessions.add(letter["session"])
    if sessions:
        session_log.iter_events(strict=True, sessions=sessions)


async def reopen(bot, uid):
    """Только после явного решения владельца. Вход обрабатывается как при простое."""
    from ..owner.war import pending_input
    from . import returns

    path = folder(bot.id, uid)
    if not path.is_dir():
        return False
    with userctx.user_scope(uid):
        state = journal.load_state()
        if str(bot.id) not in state["bots"] and not (userctx.user_root() / "_request.json").exists():
            return False
        session_log.iter_events(strict=True)
        pending_input(bot.id, uid)
        # При повторном открытии после сбоя collect сверит seen каждого входа.
        for file in sorted(path.glob("input-*.json"), key=lambda f: int(f.stem.split("-")[1])):
            if file.is_symlink():
                return False
            msg = Message.model_validate_json(file.read_text("utf-8"), context={"bot": bot})
            if (msg.chat.id != uid or not msg.from_user or msg.from_user.id != uid or msg.from_user.is_bot
                    or file.name != f"input-{msg.message_id}.json" or not returns.collect(bot, msg, reviewed=True)):
                return False
        returns.seal_pending(bot.id)
        path.rename(path.with_name(f"reviewed-{bot.id}-{uuid4().hex}"))
        sync_directory(path.parent)
        await returns.finish_user(bot, uid)
    return True
