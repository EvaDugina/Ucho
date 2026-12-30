"""Recovery незавершённых raw-first ответов и офлайн-бэклога."""
from __future__ import annotations

import hashlib
import logging

from aiogram import Bot, Dispatcher
from aiogram.types import Message

from . import (
    about,
    model_context,
    mood_file,
    moods,
    request_runtime,
    session,
    session_log,
    telegram_ids,
    userctx,
    users,
    vault,
)
from .errors import LLMError
from .llm import classify_mood, process_answer
from .middleware import is_private_user_chat
from .services import conversation_service, note_service, session_messages, voice_service
from .services.answer_service import apply_processed
from .validation import safe_user_text

log = logging.getLogger(__name__)


async def _reply_billing_failure(bot: Bot, uid: int, exc: LLMError) -> None:
    if not exc.billing:
        return
    try:
        await bot.send_message(uid, exc.lisa_reply)
    except Exception:
        log.exception("failed to send billing failure to uid=%s", uid)


async def process_pending_on_startup(bot: Bot, uid: int) -> None:
    """Дожать текст, который уже попал в session-log до сбоя LLM."""
    if not users.is_allowed(uid):
        log.info("pending recovery skipped: uid=%s is not allowed", uid)
        return
    userctx.set_user(uid)
    current = session.get()
    if current is None or not session.has_pending(current):
        return
    text = session.pending_answer_text(current)
    raw_event_id = current.pending_answer_event_id
    if not request_runtime.can_recover(telegram_ids.current_bot_id(), raw_event_id):
        current.pending_answer = None
        current.pending_answer_event_id = None
        current.pending_voice = None
        session.persist_required()
        return
    if not text or not raw_event_id:
        current.pending_answer = None
        current.pending_answer_event_id = None
        session.persist()
        return
    event = session_log.find_event(raw_event_id)
    if event is None:
        log.error("pending raw event missing uid=%s event=%s", uid, raw_event_id)
        return
    request_runtime.mark_raw(event)
    await request_runtime.start_waiting()
    is_note = event.get("kind") == "note"
    question = (
        "(свободная заметка)"
        if is_note else current.last_question or current.main_question or ""
    )
    domain = conversation_service.real_domain(
        str(event.get("domain") or current.last_domain)
    ) or "everyday"
    q_num = None if is_note else int(
        event.get("q_num") or current.current_q_num or vault.next_q_num()
    )
    transcript = (session_log.transcript(current.id, before_answer=raw_event_id)
                  if model_context.minimal() else current.render_transcript())
    classified: dict | None = None
    if model_context.edition().mood_enabled:
        try:
            if moods.event_already_logged(raw_event_id):
                if current.mood_trajectory:
                    classified = moods.normalize_per_msg(current.mood_trajectory[-1])
            else:
                classified = await classify_mood(
                    text,
                    about.render_for_prompt(),
                    session_context=transcript,
                )
                request_runtime.check()
                if classified is not None:
                    current.record_mood(classified)
                    mood_vector = moods.session_mood(current.mood_trajectory, mood_file.baseline())
                    mood_file.set_current(mood_vector, source_at=event.get("ts"))
                    moods.log_turn(
                        mood_vector,
                        raw_event_id=raw_event_id,
                        session_id=current.id,
                        q_num=q_num,
                        at=event.get("ts"),
                    )
        except Exception:
            log.warning("mood recovery unavailable uid=%s; previous mood retained", uid)
    try:
        decision = await voice_service.for_pending(
            message=text, transcript=transcript, mood=classified,
        )
        result = await process_answer(
            question=question,
            answer=text,
            domain_hint=domain,
            session_context=transcript,
            metadata=event.get("metadata") if isinstance(event.get("metadata"), dict) else None,
            mood=classified,
            mask=decision["mask"],
        )
        request_runtime.check()
        apply_processed(
            result,
            raw_event_id=raw_event_id,
            at=event.get("ts"),
        )
    except LLMError as exc:
        log.warning("pending recovery LLM unavailable uid=%s event=%s", uid, raw_event_id)
        await request_runtime.finish_waiting()
        if request_runtime.current() is not None:
            await bot.send_message(uid, exc.lisa_reply)
        else:
            await _reply_billing_failure(bot, uid, exc)
        return
    except Exception:
        log.exception("pending recovery failed uid=%s event=%s", uid, raw_event_id)
        return

    reaction = result["reaction"]
    reaction_q_num = vault.next_q_num()
    metadata = conversation_service.reaction_details(event, decision, result)
    try:
        await request_runtime.finish_waiting()
        await session_messages.send_question(
            bot,
            uid,
            q_num=reaction_q_num,
            domain=domain,
            text=reaction,
            plain=True,
            reply_to_message_id=telegram_ids.ChatMessages.current().message_id(event),
            metadata=metadata,
        )
        current.pending_answer = None
        current.pending_answer_event_id = None
        session.persist_required()
    except Exception:
        log.exception("failed to send recovered reaction uid=%s", uid)


def migrate_queued() -> None:
    """Старый merge-slot сохраняем в raw, восстанавливаем только последний фрагмент."""
    current = session.get()
    if current is None or not session.has_queued(current):
        return
    queued = current.queued_answer
    fragments = queued.get("fragments") or [{"text": queued.get("text", "")}]
    if not isinstance(fragments, list) or queued.get("session_id", current.id) != current.id:
        raise ValueError("invalid legacy queue")
    # Сначала сверяем всю очередь. Нельзя дописывать ранние фрагменты,
    # пока неизвестно, сохранился ли исходник последнего.
    events = {row["event_id"]: row for row in session_log.iter_events(strict=True, sessions={current.id})}
    for fragment in fragments:
        if not isinstance(fragment, dict):
            raise ValueError("invalid legacy fragment")
        if key := fragment.get("event_id"):
            row = events.get(key)
            if (not row or row.get("session_id") != current.id or row.get("role") != "user"
                    or not isinstance(row.get("text"), str)
                    or fragment.get("telegram_bot_id", row.get("telegram_bot_id")) != row.get("telegram_bot_id")):
                raise ValueError("legacy queued raw event missing")
        elif not isinstance(fragment.get("text", queued.get("text")), str):
            raise ValueError("invalid legacy text")
    last = None
    for index, fragment in enumerate(fragments):
        if fragment.get("event_id"):
            last = events[fragment["event_id"]]
            continue
        # Маркер позволяет повторить миграцию после сбоя между raw fsync и runtime.
        marker = f"{current.id}:{index}:{fragment.get('at', '')}:{fragment.get('text', queued.get('text', ''))}"
        marker = hashlib.sha256(marker.encode()).hexdigest()
        last = next((e for e in session_log.session_events(current.id)
                     if e.get("metadata", {}).get("legacy_queue_fragment") == marker), None)
        if last is None:
            own = telegram_ids.ChatMessages.current().owns(fragment)
            metadata = dict(fragment.get("metadata") or queued.get("metadata") or {})
            metadata["legacy_queue_fragment"] = marker
            last = session_log.append_required(
                session_id=current.id, role="user",
                kind="note" if fragment.get("source") == "note" else "answer",
                text=str(fragment.get("text", queued.get("text", ""))), at=fragment.get("at"),
                message_id=fragment.get("message_id") if own else None,
                q_num=fragment.get("origin_q_num", queued.get("origin_q_num")),
                domain=fragment.get("domain", queued.get("domain")), metadata=metadata,
            )
    if last:
        current.pending_answer = last["text"]
        current.pending_answer_event_id = last["event_id"]
        current.pending_voice = None
        current.queued_answer = None
        session.persist_required()

async def process_queued_on_startup(bot: Bot, uid: int) -> None:
    if not users.is_allowed(uid):
        return
    userctx.set_user(uid)
    migrate_queued()
    await process_pending_on_startup(bot, uid)

async def _send_payload(
    bot: Bot,
    uid: int,
    payload: conversation_service.ReactionPayload,
) -> None:
    await session_messages.send_question(
        bot,
        uid,
        q_num=payload.q_num,
        domain=payload.domain,
        text=payload.text,
        plain=True,
        reply_to_message_id=payload.reply_to_user_message_id,
        metadata=payload.metadata,
    )


async def process_offline_backlog(bot: Bot, dispatcher: Dispatcher, *, allowed_updates=None) -> bool:
    """Принять накопленные updates без ожидания генерации каждого старого ответа."""
    from uuid import uuid4

    from .groups.router import consent_choice, consent_link, is_revocation
    from .intake import DurableDispatcher
    from .owner.ledger import office
    from .services import dialogue_pause, private_delivery, returns

    service = office(bot)
    active = isinstance(dispatcher, DurableDispatcher) or service is not None
    if service and service.runtime and not service.book.epoch:
        epoch = service.book.setting("offline") or uuid4().hex
        service.book.set("offline", epoch)
        service.runtime.offline = epoch
    offset: int | None = None
    with request_runtime.defer():
        while True:
            try:
                updates = await bot.get_updates(offset=offset, timeout=0, limit=100,
                                                allowed_updates=allowed_updates)
            except Exception as exc:
                log.warning("offline backlog unavailable reason=%s", type(exc).__name__)
                return False
            if not updates:
                if active:
                    await returns.finish(bot)
                    if service and service.runtime:
                        service.book.set("offline", "")
                        service.runtime.offline = None
                return True
            for update in updates:
                dispatch = True
                if active and (query := update.callback_query):
                    dispatch = is_revocation(query)
                    if consent_choice(query):
                        dispatch = not dialogue_pause.intercept_callback(bot, query)
                    if private_delivery.is_choice(query) and not dialogue_pause.intercept_callback(bot, query):
                        # Решение пишем до offset. Досылку проверит returns.finish после всех новых сообщений.
                        private_delivery.accept_choice(bot, query)
                if active and (msg := update.message) and msg.chat.type == "private":
                    if consent_link(msg.text):
                        dispatch = not dialogue_pause.intercept(bot, msg, offline=True)
                    else:
                        dispatch = not returns.collect(bot, msg.as_(bot))
                if dispatch:
                    await dispatcher.feed_update(bot, update)
                offset = update.update_id + 1

async def _process_offline_user(bot: Bot, uid: int, messages: list[Message]) -> None:
    if not users.is_allowed(uid) or any(
        not is_private_user_chat(message, uid) for message in messages
    ):
        return
    userctx.set_user(uid)
    vault.ensure_layout()
    for carrier in messages:
        clean, _ = safe_user_text(carrier.text or "")
        if not clean:
            continue
        try:
            reply_id = carrier.reply_to_message.message_id if carrier.reply_to_message else None
            current = await session.for_reply(reply_id)
            if current is not None and current.last_question:
                payload = await conversation_service.process_probe_answer(
                    clean, message_id=carrier.message_id, at=carrier.date,
                    reply_to_message_id=reply_id,
                )
            else:
                payload = await note_service.ingest_note(
                    clean, at=carrier.date, message_id=carrier.message_id, metadata={"source": "offline"},
                )
            if payload is not None:
                await _send_payload(bot, uid, payload)
        except LLMError as exc:
            await _reply_billing_failure(bot, uid, exc)
