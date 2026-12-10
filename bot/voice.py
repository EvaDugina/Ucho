"""Проверка рекомендации маски и ограничение частоты переключений."""
from __future__ import annotations

from typing import Literal, get_args

from pydantic import BaseModel, ConfigDict, Field

Mask = Literal["solar", "lunar", "observer"]
MASKS = frozenset(get_args(Mask))
MIN_REPLIES = 3


class MaskProposal(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    mask: Mask
    reason: Literal["keep", "context", "explicit_request", "vulnerability", "insufficient_context"]
    evidence: str = Field(max_length=400)


def snapshot(events: list[dict]) -> tuple[str, int]:
    """Маска восстанавливается из отправленных реплик, старые записи — lunar."""
    for event in reversed(events):
        metadata = event.get("metadata")
        decision = metadata.get("voice") if isinstance(metadata, dict) else None
        if event.get("role") == "assistant" and valid_decision(decision):
            return decision["mask"], decision["replies"]
    return "lunar", 0


def valid_decision(value: object) -> bool:
    return (
        isinstance(value, dict) and isinstance(value.get("mask"), str) and value["mask"] in MASKS
        and isinstance(value.get("reason"), str)
        and type(value.get("replies")) is int and value["replies"] >= 1
    )


def resolve(
    proposal: MaskProposal | None, *, current: str | None, replies: int,
    message: str = "",
) -> dict:
    """Счётчик в результате относится к будущей успешной отправке."""
    current = current if isinstance(current, str) and current in MASKS else None
    replies = max(0, replies)
    if proposal is None:
        mask, reason = "lunar", "selector_unavailable"
    else:
        mask, reason = proposal.mask, proposal.reason
        supported = bool(proposal.evidence.strip() and proposal.evidence in message)
        urgent = supported and (
            reason == "explicit_request" or (reason == "vulnerability" and mask == "lunar")
        )
        # Модель не может обойти выдержку, сославшись на выдуманную цитату.
        if reason in {"explicit_request", "vulnerability"} and not urgent:
            reason = "context"
        if current and (reason == "keep" or (mask != current and replies < MIN_REPLIES and not urgent)):
            mask, reason = current, "keep"
    return {"mask": mask, "reason": reason, "replies": replies + 1 if mask == current else 1}
