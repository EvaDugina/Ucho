"""Текущая доставка и один открытый вопрос получателю, в том числе из прежней сессии."""
from __future__ import annotations

import asyncio
import logging
import secrets
import time

from aiogram.exceptions import TelegramAPIError, TelegramRetryAfter
from aiogram.types import InlineKeyboardMarkup, Message, ReplyKeyboardRemove

from .. import formatting, model_context, session, session_log, userctx
from .. import request_runtime as runtime
from ..callbacks import remove_buttons, remove_stale
from ..middleware import is_private_user_chat
from ..owner.ledger import office
from ..private_controls import _button
from ..repositories import request_state as journal
from ..validation import safe_chat_html
from . import dialogue_pause, reply_quote

log = logging.getLogger(__name__)
ASK = "Не уверена, дошло ли моё письмо. Прислать его ещё раз?"
MORE = "Не уверена, дошло ли продолжение. Дослать его?"
LEGACY_CHOICES = " Ответь на это сообщение «да», «дошло» или «нет»."
LEGACY_CLOSED = "Вопрос о доставке уже закрыт. Для разговора напиши мне отдельным сообщением."
LEGACY_RESET = "Убрала подсказку об ответе на старый вопрос о доставке."
DECISIONS = {"resend": "resend_requested", "received": "confirmed_by_user", "decline": "declined"}


def _keyboard(token, continuation):
    first = "Дослать" if continuation else "Прислать ещё раз"
    return InlineKeyboardMarkup(inline_keyboard=[
        [_button(first, f"delivery:resend:{token}")],
        [_button("Уже дошло", f"delivery:received:{token}"), _button("Не надо", f"delivery:decline:{token}")],
    ])


def _slot(record, request_id):
    if record["latest"].get("id") == request_id:
        return record["latest"]
    saved = record.get("open_delivery")
    if saved and saved["id"] == request_id:
        return saved


def current(bot_id, request_id=None):
    record = journal.bot_state(journal.load_state(), bot_id)
    slot = record["latest"] if request_id is None else _slot(record, request_id)
    return slot.get("delivery") if slot else None


def save(letter):
    state = journal.load_state()
    record = journal.bot_state(state, letter["bot"])
    slot = _slot(record, letter["request"])
    if slot is None or userctx.current_uid() != letter["uid"]:
        return False
    slot["delivery"] = letter
    if letter.get("prompt"):
        record["delivery_prompt"] = letter["prompt"]
    journal.save_state(state)
    return True


def begin(bot, uid, parts, metadata, kind, q_num, reply):
    request = runtime.current()
    if request is None or model_context.experiment.get() or not metadata.get("mode"):
        return None
    letter = dict(bot=bot.id, uid=uid, request=request.id, session=session.get().id,
                  status="sending", parts=parts, ids=[], metadata=dict(metadata), version=1,
                  kind=kind, q_num=q_num, reply=reply, index=0)
    if "entities" in metadata:
        letter["part_entities"] = list(formatting.per_part(parts, metadata["entities"]))
    if not save(letter):
        raise asyncio.CancelledError
    return letter


def omit_quote(letter):
    letter["metadata"].pop("reply_quote", None)
    if not save(letter):
        raise asyncio.CancelledError


def confirm(letter, mid):
    letter["ids"].append(mid)
    letter["index"] = len(letter["ids"])
    if letter["index"] == len(letter["parts"]):
        letter["status"] = "sent"
    try:
        stored = save(letter)
    except OSError:
        # replace мог пройти до ошибки fsync каталога. Повторяем только запись
        # журнала и только для той же попытки, никогда не вызываем sendMessage.
        disk = current(letter["bot"], letter["request"])
        if not disk or disk["request"] != letter["request"] or disk["session"] != letter["session"]:
            raise
        stored = disk == letter or (disk["ids"] == letter["ids"][:-1] and save(letter))
    if not stored:
        raise ValueError("delivery changed during confirmation")


def _record_prefix(letter):
    ids = letter["ids"]
    metadata = dict(letter["metadata"], delivery_request=letter["request"])
    metadata = formatting.prefix(metadata, "".join(letter["parts"][:len(ids)]))
    if len(ids) < len(letter["parts"]):
        metadata["partial"] = True
    session_log.append_required(
        session_id=letter["session"], role="assistant", kind=letter["kind"],
        text="".join(letter["parts"][:len(ids)]), message_ids=ids, message_id=ids[0],
        q_num=letter["q_num"], reply_to_message_id=letter["reply"], metadata=metadata,
    )


def confirmed_prefix(letter, events=None):
    """Сопоставляем префиксы, а не складываем частичную и полную строки."""
    sid = letter["session"]
    parts = letter["parts"]
    known = letter["ids"]
    complete = False
    source = letter["metadata"].get("answer_to")
    sessions = {sid}
    if source:
        sessions.add(source.rsplit(":", 1)[0])
    if events is None:
        events = session_log.iter_events(strict=True, sessions=sessions)
    if source:
        originals = [e for e in events if e["event_id"] == source]
        if (len(originals) != 1 or originals[0]["role"] != "user"
                or originals[0].get("telegram_bot_id") != letter["bot"]
                or originals[0]["session_id"] != source.rsplit(":", 1)[0]
                or (letter["reply"] is not None and originals[0].get("telegram_message_id") != letter["reply"])):
            raise ValueError("invalid delivery source")
    for row in events:
        if row["session_id"] not in sessions and not row["event_id"].startswith(sid + ":"):
            continue
        meta = row["metadata"]
        ids = row.get("telegram_message_ids", [row.get("telegram_message_id")])
        request = meta.get("delivery_request")
        if row["session_id"] != sid or row.get("telegram_bot_id") != letter["bot"] or row["role"] != "assistant":
            if request == letter["request"]:
                raise ValueError("invalid delivery address")
            continue
        matches = (row["kind"] == letter["kind"] and row.get("q_num") == letter["q_num"]
                   and row.get("reply_to_message_id") == letter["reply"]
                   and all(meta.get(k) == letter["metadata"].get(k) for k in ("mode", "answer_to", "variant_of")))
        # Старые события без ключа запроса узнаём по ID или исходному ходу.
        if request != letter["request"] and not set(known).intersection(ids):
            if request or not matches or not source or meta.get("variant_of"):
                continue
        count = len(ids)
        prefix = min(count, len(known))
        if (not matches or (request and request != letter["request"])
                or not 0 < count <= len(parts) or not all(type(mid) is int and mid > 0 for mid in ids)
                or len(set(ids)) != count or ids[:prefix] != known[:prefix]
                or ids[0] != row.get("telegram_message_id")
                or row["text"] != "".join(parts[:count])
                or meta.get("entities") != formatting.prefix(letter["metadata"], row["text"]).get("entities")
                or meta.get("reply_quote") != letter["metadata"].get("reply_quote")
                or bool(meta.get("partial")) != (count < len(parts))):
            raise ValueError("conflicting delivery")
        if count > len(known):
            known = ids
        if count == len(parts):
            if complete:
                raise ValueError("duplicate delivery")
            complete = True
    return known, complete


def reconcile(bot_id, latest):
    """Восстанавливаем обе стороны записи только по подтверждённым Telegram ID."""
    letter = latest.get("delivery")
    if not letter:
        return
    if (letter["bot"] != bot_id or letter["uid"] != userctx.current_uid()
            or latest["id"] != letter["request"]):
        raise ValueError("invalid confirmed delivery")
    ids, complete = confirmed_prefix(letter)
    changed = ids != letter["ids"]
    if changed:
        letter.update(ids=ids, index=len(ids))
    if len(ids) == len(letter["parts"]):
        if not complete:
            _record_prefix(letter)
        if not letter.get("recorded") or letter["status"] != "sent":
            # Восстановленные ID снимают и ранее запланированное уточнение.
            letter.pop("question_retry_at", None)
            letter.update(status="sent", recorded=True)
            changed = True
    if changed:
        save(letter)


def permitted(bot, letter):
    from .private_reply import _can_manage, _can_write

    meta = letter["metadata"]
    service = office(bot)
    # Только личное письмо, по которому уже был показан вопрос. Новую
    # генерацию и права автора публикации этот путь не открывает.
    saved_reply = (service and service.emergency and meta["mode"] == "reaction"
                   and letter.get("prompt") and letter["status"] in
                   {"unknown", "resend_requested", "resending"})
    return (bot.id == letter["bot"] and letter["uid"] == userctx.current_uid()
            and (not service or not service.book.epoch or _can_manage() or saved_reply)
            and (meta["mode"] == "reaction" or _can_write(bot, meta["mode"], meta)))


async def _schedule_question(bot, letter):
    due = letter["question_retry_at"]
    uid, key = letter["uid"], letter["request"]

    async def retry():
        await asyncio.sleep(max(0, due - time.time()))
        with userctx.user_scope(uid):
            if dialogue_pause.paused(bot.id, uid):
                return
            async with runtime.admission_lock(bot.id, uid):
                saved = current(bot.id, key)
                if saved and saved.get("question_retry_at") == due:
                    await clarify(bot)

    with runtime.defer():
        await runtime.after_admission(retry)


def _superseded(record, letter):
    # Своя незавершённая серия может ещё стоять в голове очереди. Любой
    # другой принятый текст уже заменил запрос, в том числе до первого вопроса.
    pending = [record.get("backlog", {}), *record.get("returns", [])]
    return any(b.get("messages") and b["sid"] != letter["session"] for b in pending)


async def clarify(bot):
    record = journal.bot_state(journal.load_state(), bot.id)
    if "legacy_reply_reset" in record:
        await reset_legacy_reply(bot)
        record = journal.bot_state(journal.load_state(), bot.id)
    latest = record["latest"]
    reconcile(bot.id, latest)
    letter = latest.get("delivery")
    if saved := record.get("open_delivery"):
        previous = saved["delivery"]
        reconcile(bot.id, saved)
        if letter and letter["status"] != "sent":
            # Новая спорная отправка закрывает предыдущий выбор до обращения
            # к Telegram. Отказ правки не даёт права повторить старое письмо.
            _forget(bot.id, saved["id"])
            if previous.get("prompt_token"):
                await remove_buttons(bot, previous["uid"], previous["prompt"])
        else:
            await _clarify(bot, record, previous, archived=True)
            if previous["status"] in ("sent", "declined", "confirmed_by_user"):
                _forget(bot.id, saved["id"])
            return
    if not letter:
        return
    await _clarify(bot, record, letter)


def _forget(bot_id, request_id):
    state = journal.load_state()
    record = journal.bot_state(state, bot_id)
    if record.get("open_delivery", {}).get("id") == request_id:
        del record["open_delivery"]
        journal.save_state(state)


async def _clarify(bot, record, letter, *, archived=False):
    shown = bool(letter.get("prompt_token"))
    if letter.get("prompt_token") and letter["status"] != "unknown":
        # Решение уже на диске. Сбой правки в Telegram не вернёт право на повтор.
        del letter["prompt_token"]
        if not save(letter):
            return
        await remove_buttons(bot, letter["uid"], letter["prompt"])
    if not (shown or archived) and _superseded(record, letter):
        return
    if letter["status"] == "resend_requested":
        await fulfill(bot, letter)
        return
    due = letter.get("question_retry_at")
    if due is not None:
        if due > time.time():
            return await _schedule_question(bot, letter)
        # Снимаем разрешение до сети. Даже два таймера могут отправить лишь один вопрос.
        del letter["question_retry_at"]
    elif letter["status"] not in {"sending", "resending", "resend_unknown", "ask_again"}:
        return
    # Даже при обрыве на самом вопросе второй вопрос автоматически не отправляется.
    letter.pop("prompt", None)
    letter["status"] = "unknown"
    if not save(letter) or not permitted(bot, letter):
        return
    uid = letter["uid"]
    prompt = MORE if letter["ids"] else ASK
    token = secrets.token_hex(8)
    try:
        sent = await bot.send_message(uid, prompt, reply_markup=_keyboard(token, bool(letter["ids"])))
    except TelegramRetryAfter as exc:
        if due is None:
            letter["question_retry_at"] = time.time() + max(1, exc.retry_after)
            if save(letter):
                await _schedule_question(bot, letter)
        else:
            log.warning("delivery clarification rate limited twice uid=%s", uid)
        return
    except Exception:
        log.warning("delivery clarification unavailable uid=%s", uid)
        return
    letter.update(prompt=sent.message_id, prompt_token=token)
    if not save(letter):
        await remove_buttons(bot, uid, sent.message_id)
        return
    if service := office(bot):
        service.ui.store.remember_service(uid, sent.message_id)


def is_choice(query):
    return (query.data or "").startswith("delivery:")


async def cleanup_stale(query):
    # После обновления бота в чате могут остаться вопросы, которых уже
    # нет в журнале. Ошибка ключа на текущем вопросе не закрывает его.
    parent = query.message
    uid = query.from_user.id
    if (not isinstance(parent, Message) or parent.text not in (ASK, MORE)
            or not is_private_user_chat(query, uid) or userctx.root_for(uid).is_symlink()
            or dialogue_pause.paused(query.bot.id, uid)):
        return
    with userctx.user_scope(uid):
        record = journal.bot_state(journal.load_state(), query.bot.id)
        letter = record.get("open_delivery", record["latest"]).get("delivery", {})
        if letter.get("prompt") != parent.message_id:
            await remove_stale(query)


def accept_choice(bot, query):
    """Сохраняем выбор до следующего offset. За простой досылка ждёт конца очереди."""
    uid, parent = query.from_user.id, query.message
    fields = (query.data or "").split(":")
    if (len(fields) != 3 or fields[0] != "delivery" or fields[1] not in DECISIONS
            or not isinstance(parent, Message) or not is_private_user_chat(query, uid)
            or query.from_user.is_bot or (parent.from_user and parent.from_user.id != bot.id)
            or userctx.root_for(uid).is_symlink() or dialogue_pause.paused(bot.id, uid)):
        return False
    with userctx.user_scope(uid):
        state = journal.load_state()
        record = journal.bot_state(state, bot.id)
        letter = record.get("open_delivery", record["latest"]).get("delivery")
        key = f"callback:{query.id}"
        if (not letter or letter["status"] != "unknown" or letter.get("prompt_token") != fields[2]
                or letter.get("prompt") != parent.message_id
                or journal._seen(record, bot.id, key) or not permitted(bot, letter)):
            return False
        letter["status"] = DECISIONS[fields[1]]
        record["seen"].append(key)
        journal.save_state(state)
        return True


def addressed(message):
    parent = message.reply_to_message
    if (not parent or parent.chat.id != message.chat.id or not message.from_user
            or dialogue_pause.paused(message.bot.id, message.chat.id)):
        return False
    if message.chat.type != "private" or message.chat.id != message.from_user.id or message.from_user.is_bot:
        return False
    with userctx.user_scope(message.chat.id):
        if userctx.user_root().is_symlink():
            return False
        record = journal.bot_state(journal.load_state(), message.bot.id)
        return record.get("delivery_prompt") == parent.message_id


def decide(message, letter):
    """Принимаем Reply только для вопросов, отправленных до появления кнопок."""
    parent = message.reply_to_message
    if (not letter or "prompt_token" in letter or not parent or parent.chat.id != message.chat.id
            or (parent.from_user and parent.from_user.id != message.bot.id)
            or message.chat.id != letter["uid"] or message.from_user.id != letter["uid"]
            or letter.get("prompt") != parent.message_id or letter["status"] != "unknown"
            or letter.get("decision") == message.message_id or not permitted(message.bot, letter)):
        return False
    answer = (message.text or "").strip().casefold().rstrip(".!")
    if answer in {"дошло", "получил", "получила", "уже дошло"}:
        letter["status"] = "confirmed_by_user"
    elif answer in {"нет", "не надо", "отмена"}:
        letter["status"] = "declined"
    elif answer in {"да", "пришли", "повтори", "дошли продолжение"}:
        letter["status"] = "resend_requested"
    else:
        letter["status"] = "ask_again"
    letter["decision"] = message.message_id
    return True


async def fulfill(bot, letter):
    if not permitted(bot, letter):
        return
    letter["status"] = "resending"
    if save(letter):
        await resend(bot, letter)


def accept_reply(message, record):
    """В старых клиентах ForceReply может возвращаться при каждом открытии лички."""
    parent, bot = message.reply_to_message, message.bot
    letter = record["latest"].get("delivery")
    decided = decide(message, letter)
    # После закрытия вопроса ключ inline-кнопок тоже исчезает. Отличить старую
    # клавиатуру можно по исходному тексту Лизы, а не по отсутствию ключа.
    if (parent and parent.message_id == record.get("delivery_prompt")
            and parent.chat.id == message.chat.id == userctx.current_uid()
            and parent.from_user and parent.from_user.is_bot and parent.from_user.id == bot.id
            and parent.text in (ASK + LEGACY_CHOICES, MORE + LEGACY_CHOICES)):
        if not decided and letter and letter.get("prompt") == parent.message_id and letter["status"] == "unknown":
            return False
        key = f"force-reply:{parent.message_id}"
        if not journal._seen(record, bot.id, key):
            record["seen"].append(key)
            record["legacy_reply_reset"] = "accepted" if decided else "closed"
    return decided


async def reset_legacy_reply(bot):
    state = journal.load_state()
    record = journal.bot_state(state, bot.id)
    reset = record.pop("legacy_reply_reset", None)
    if reset not in ("accepted", "closed"):
        return
    # Только одна попытка, в том числе при обрыве после отправки. Восстановление
    # самого письма не должно зависеть от доступности служебного уведомления.
    journal.save_state(state)
    uid = userctx.current_uid()
    try:
        sent = await bot.send_message(uid, LEGACY_RESET if reset == "accepted" else LEGACY_CLOSED,
                                      reply_markup=ReplyKeyboardRemove(), disable_notification=True)
    except (TelegramAPIError, OSError, TimeoutError):
        log.warning("Не удалось снять принудительный ответ на старый вопрос о доставке")
        return
    if service := office(bot):
        service.ui.store.remember_service(uid, sent.message_id)


async def respond(message):
    uid, bot = message.chat.id, message.bot
    with userctx.user_scope(uid):
        async with runtime.admission_lock(bot.id, uid):
            state = journal.load_state()
            record = journal.bot_state(state, bot.id)
            decided = accept_reply(message, record)
            if not decided and "legacy_reply_reset" not in record:
                return
            journal.save_state(state)
            if decided and record["latest"]["delivery"]["status"] in {"resend_requested", "ask_again"}:
                await clarify(bot)
            elif "legacy_reply_reset" in record:
                await reset_legacy_reply(bot)


async def resend(bot, letter):
    from .session_messages import pre_entity

    for part in letter["parts"][letter["index"]:]:
        if not permitted(bot, letter):
            return
        try:
            if letter["metadata"]["mode"] == "poem":
                sent = await bot.send_message(letter["uid"], part, entities=[pre_entity(part)])
            elif "part_entities" in letter:
                ranges = letter["part_entities"][letter["index"]]
                sent = await bot.send_message(letter["uid"], part, parse_mode=None, entities=formatting.telegram(ranges))
            else:
                quote = letter["metadata"].get("reply_quote") if not letter["index"] else None
                sent = await reply_quote.send(
                    bot, letter["uid"], safe_chat_html(part), parse_mode="HTML",
                    parent=letter["reply"] if quote else None, quote=quote, on_rejected=lambda: omit_quote(letter),
                )
        except (Exception, asyncio.CancelledError):
            letter["status"] = "resend_unknown"
            save(letter)
            raise
        try:
            confirm(letter, sent.message_id)
        except OSError:
            # Сеть уже подтвердила часть. Сохраняем подтверждение в raw даже
            # при повторном отказе хранилища журнала запросов.
            _record_prefix(letter)
            raise
    record = journal.bot_state(journal.load_state(), bot.id)
    if slot := _slot(record, letter["request"]):
        reconcile(bot.id, slot)
