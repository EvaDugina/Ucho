"""Совместимость состояния группы с обработчиком до появления /admin."""
from dataclasses import asdict

import pytest

from bot.groups.state import Room
from bot.groups.store import _decode_room, _encode_room

LEGACY_FIELDS = set(
    "chat title invite stage admin joined member_update member_at invited_by request_id "
    "attempt notice_id first known grants panels service seq reset last_mid last_at "
    "next_sunday target count window burst reached replies automatic retry_at".split()
)


def test_old_snapshot_and_roundtrip_after_legacy_write():
    room = Room(-1, "Беседа", stage="active", panels={"14": {"mid": 1}}, seq=10)
    old = {k: v for k, v in asdict(room).items() if k in LEGACY_FIELDS}
    assert _decode_room(old) == room
    room.publication_epoch = "test"
    room.last_service_mid = 23
    room.last_lisa = 7
    room.revision = 4
    data = _encode_room(room)
    assert data.keys() == LEGACY_FIELDS and data["stage"] == "active"
    assert room.panels == {"14": {"mid": 1}}
    data["seq"] += 1
    room.seq += 1
    assert _decode_room(data) == room
    assert _decode_room(asdict(room)) == room


@pytest.mark.parametrize("presence", ["paused", "quiet"])
def test_rollback_cannot_resume_restricted_room(presence):
    room = Room(-1, "Беседа", stage="active", presence=presence)
    data = _encode_room(room)
    assert data["stage"] != "active"
    assert _decode_room(data) == room


@pytest.mark.parametrize("change", ["none", "left", "revoked"])
def test_rollback_cannot_repeat_or_restore_withdrawn_jobs(change):
    room = Room(-1, "Беседа", stage="active", grants={"1": "period"},
                replies=[{"uid": 1}], automatic={"kind": "random"},
                unconfirmed={"notice": {"uid": 1}}, retry_at=100)
    data = _encode_room(room)
    assert data["stage"] != "active" and not data["replies"] and not data["automatic"]
    if change == "left":
        data["stage"] = "left"
    elif change == "revoked":
        data["grants"].clear()
    restored = _decode_room(data)
    if change == "none":
        assert restored == room
    else:
        assert not restored.replies and not restored.automatic and not restored.unconfirmed
        assert not restored.retry_at
        assert restored.stage == ("left" if change == "left" else "active")
