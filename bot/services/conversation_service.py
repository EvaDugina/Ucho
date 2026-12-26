"""Обработка ответа: raw → mood → personality delta → реакция."""
from __future__ import annotations

import logging
from dataclasses import dataclass, field

from .. import (
    about,
    model_context,
    mood_file,
    moods,
    request_runtime,
    session,
    session_log,
    telegram_ids,
    vault,
)
from ..config import DOMAINS
from ..errors import LLMUnavailable, VaultError
from ..llm import classify_mood, process_answer
from . import voice_service
from .answer_service import apply_processed

log = logging.getLogger(__name__)


@dataclass
class ReactionPayload:
    q_num: int
    domain: str
    text: str
    reply_to_user_message_id: int | None
    metadata: dict = field(default_factory=dict)
    raw_event_id: str | None = None


def real_domain(value: str | None) -> str | None:
    return value if value in DOMAINS else None


def prepare_probe_answer(
    text: str,
    *,
    message_id: int | None = None,
    at: object | None = None,
    reply_to_message_id: int | None = None,
    question: str | None = None,
    domain_hint: str | None = None,
    q_num: int | None = None,
    session_context_snapshot: str | None = None,
    event_kind: str = "answer",
    raw_event_id: str | None = None,
    metadata: dict | None = None,
) -> dict | None:
    request_runtime.check()
    current = session.get()
    if current is None:
        return None
    active_q_num = None if event_kind == "note" else (
        q_num if q_num is not None else current.current_q_num
    )
    if active_q_num is None and event_kind != "note":
        active_q_num = vault.next_q_num()
    active_question = question if question is not None else current.last_question
    active_domain = real_domain(domain_hint) or real_domain(current.last_domain) or "everyday"
    if raw_event_id:
        event = session_log.find_event(raw_event_id)
        if not event or event.get("session_id") != current.id or event.get("role") != "user" or event["text"] != text:
            raise VaultError("queued diary entry differs from its raw event")
    else:
        event = session_log.append_required(
            session_id=current.id,
            role="user",
            kind=event_kind,
            text=text,
            at=at,
            message_id=message_id,
            reply_to_message_id=reply_to_message_id,
            q_num=active_q_num,
            domain=active_domain,
            metadata=metadata or current.question_metadata,
        )
    current.pending_answer_event_id = event["event_id"]
    current.pending_answer = text
    # Завершение приёма синхронизирует общий каталог _session и _request.
    request = request_runtime.current()
    session.persist_required(sync_parent=not (request and request.admitting))
    request_runtime.mark_raw(event)
    return {
        "event": event, "question": active_question, "domain": active_domain,
        "q_num": active_q_num,
    }


async def process_probe_answer(
    text: str,
    *,
    message_id: int | None = None,
    at: object | None = None,
    reply_to_message_id: int | None = None,
    question: str | None = None,
    domain_hint: str | None = None,
    q_num: int | None = None,
    session_context_snapshot: str | None = None,
    event_kind: str = "answer",
    raw_event_id: str | None = None,
    metadata: dict | None = None,
) -> ReactionPayload | None:
    prepared = prepare_probe_answer(
        text, message_id=message_id, at=at, reply_to_message_id=reply_to_message_id,
        question=question, domain_hint=domain_hint, q_num=q_num,
        event_kind=event_kind, raw_event_id=raw_event_id, metadata=metadata,
    )
    if prepared is None:
        return None
    current = session.get()
    event = prepared["event"]
    active_question, active_domain, active_q_num = (
        prepared["question"], prepared["domain"], prepared["q_num"],
    )
    await request_runtime.start_waiting()

    edition = model_context.edition()
    options = edition.reaction
    experiment = model_context.experiment.get()
    if experiment and hasattr(experiment, "before_analysis"):
        experiment.before_analysis(session_context_snapshot)
    session_context = ""
    if options.history:
        session_context = session_context_snapshot or (
            session_log.transcript(current.id, before_answer=event["event_id"])
            if edition.reaction_options else current.render_transcript()
        )
    # Последняя реплика доступна классификатору и выборщику по тому же переключателю.
    recent = session_context
    if edition.reaction_options and options.previous and event_kind != "note" and active_question:
        recent = (recent + "\nassistant: " + active_question[:8000]).lstrip()
    per_message: dict | None = None
    if options.mood:
        cached = getattr(experiment, "saved_mood", None)
        try:
            per_message = cached if cached is not None else await classify_mood(
                text,
                about.render_for_prompt() if options.profile else "",
                session_context=recent,
            )
            request_runtime.check()
            if per_message is not None and cached is None:
                current.record_mood(per_message)
                mood_vec = moods.session_mood(current.mood_trajectory, mood_file.baseline())
                mood_file.set_current(mood_vec, source_at=event.get("ts"))
                moods.log_turn(
                    mood_vec,
                    raw_event_id=str(event["event_id"]),
                    session_id=current.id,
                    q_num=active_q_num,
                    at=event.get("ts"),
                )
                if experiment:
                    experiment.saved_mood = per_message
        except LLMUnavailable:
            raise
        except Exception:
            log.exception("mood detection failed (non-fatal)")

    decision = await voice_service.for_pending(
        message=text, transcript=recent, mood=per_message,
    )
    result = await process_answer(
        question=active_question,
        answer=text,
        domain_hint=active_domain,
        session_context=session_context,
        metadata=metadata or current.question_metadata,
        mood=per_message,
        mask=decision["mask"],
    )
    request_runtime.check()
    if options.process:
        apply_processed(result, raw_event_id=event["event_id"], at=at)

    reaction = result["reaction"]
    new_q_num = vault.next_q_num()
    reaction_metadata = reaction_details(event, decision, result)
    return ReactionPayload(
        q_num=new_q_num,
        domain=active_domain,
        text=reaction,
        reply_to_user_message_id=telegram_ids.ChatMessages.current().message_id(event),
        metadata=reaction_metadata,
        raw_event_id=event["event_id"],
    )


def reaction_details(event: dict, decision: dict, result: dict) -> dict:
    details = {"voice": decision}
    if model_context.minimal():
        details["answer_to"] = event["event_id"]
        if result.get("exhibit"):
            details["exhibit"] = result["exhibit"]
    return details
