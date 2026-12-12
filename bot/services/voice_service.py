"""Нейросетевой выбор голоса с сохранением решения для pending recovery."""
from __future__ import annotations

import logging

from .. import communication, model_context, request_runtime, session, voice
from ..llm import select_mask

log = logging.getLogger(__name__)


async def choose(
    mode: str, *, message: str = "", transcript: str = "",
    current: str | None = None, replies: int = 0, mood: dict | None = None,
    task_context: dict | None = None,
) -> dict:
    active = model_context.experiment.get()
    if active and active.mask:
        return active.manual_voice(current, replies)
    try:
        proposal = await select_mask(
            mode=mode, current=current, message=message, transcript=transcript,
            guidance=communication.current_guidance(), mood=mood,
            task_context=task_context,
        )
        # Проверка нужна и на границе сервиса: неподдержанная схема не идёт в policy.
        proposal = voice.MaskProposal.model_validate(proposal)
    except Exception:
        log.warning("mask selection unavailable; using lunar")
        proposal = None
    decision = voice.resolve(proposal, current=current, replies=replies, message=message)
    if active:
        active.turn["decision"] = decision
    return decision


async def for_pending(
    *, message: str, transcript: str, mood: dict | None = None,
) -> dict:
    current = session.get()
    if current is None or not current.pending_answer_event_id:
        raise ValueError("mask selection requires a saved raw event")
    event_id = current.pending_answer_event_id
    previous = current.pending_voice
    if (isinstance(previous, dict) and previous.get("event_id") == event_id
            and voice.valid_decision(previous.get("decision"))):
        return dict(previous["decision"])
    decision = await choose(
        "reaction", message=message, transcript=transcript, mood=mood,
        current=current.voice_mask, replies=current.voice_replies,
    )
    request_runtime.check()
    current.pending_voice = {"event_id": event_id, "decision": decision}
    try:
        # Ошибка записи прерывает обработку; иначе после рестарта маска могла бы смениться.
        session.persist_required()
    except Exception:
        current.pending_voice = previous
        raise
    return decision
