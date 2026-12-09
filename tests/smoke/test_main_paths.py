from __future__ import annotations

import json
from unittest.mock import AsyncMock

import pytest

from bot import about, backup, diary, llm, session, session_log, telegram_ids, userctx, vault
from deploy.activate_vault import activate
from deploy.remove_legacy_library import remove_library


def test_clean_vault_smoke(as_user):
    vault.ensure_layout()
    current = session.start(domain="identity")
    session.set_question("Кто ты?", "identity", q_num=1)
    event = session_log.append_required(
        session_id=current.id,
        role="assistant",
        kind="question",
        text="Кто ты?",
        q_num=1,
        domain="identity",
        message_id=10,
    )
    assert event["telegram_message_id"] == 10
    assert session_log.find_session_by_message_id(10) == current.id
    assert not (userctx.system_root() / "books").exists()
    root = userctx.user_root()
    assert sorted(path.name for path in root.iterdir() if path.is_dir()) == [
        "00_raw",
        "01_mood",
        "02_personality",
    ]


@pytest.mark.asyncio
async def test_restored_diary_keeps_sessions_and_profile(as_user, monkeypatch, tmp_path):
    legacy = tmp_path / "legacy"
    snapshots = tmp_path / "snapshots"
    restored = tmp_path / "restored"
    monkeypatch.setattr(userctx, "VAULT_PATH", legacy)
    vault.ensure_layout()
    book = legacy / "books" / "old" / "source.txt"
    book.parent.mkdir(parents=True)
    book.write_text("Вымышленный текст", "utf-8")
    old_state = {"last_q_num": 12, "next_daily_date": "2026-12-02",
                 "books": {"disabled": ["old"], "pending_reminder": {"book_id": "old"}}}
    vault.state_file().write_text(json.dumps(old_state), "utf-8")
    for day, text in [(1, "Завтра попробую поговорить."), (2, "Разговор состоялся.")]:
        session_log.append_required(session_id=f"old-{day}", role="user", kind="answer",
                                    text=text, at=f"2026-12-0{day}T09:00:00+03:00")
    profile = "Предпочитает обдумать решение заранее."
    version = about.versions_dir() / "2026-12-01_10-00-00.md"
    version.write_text(profile, "utf-8")
    about.path().write_text(profile, "utf-8")

    snapshot = backup.create_backup(legacy, snapshots).path
    backup.restore_backup(snapshot, restored)
    mountinfo = f"1 0 8:1 /restored {restored} rw\n2 0 8:1 /snapshots {snapshots} rw"
    remove_library(restored, snapshots, mountinfo)
    remove_library(restored, snapshots, mountinfo)
    monkeypatch.setattr(userctx, "VAULT_PATH", restored)
    vault.ensure_layout()
    version = about.versions_dir() / version.name
    assert not (restored / "books").exists()
    assert backup.verify_backup(snapshot) and (snapshot / "data/books/old/source.txt").is_file()
    assert book.is_file()

    telegram_ids.bind_legacy(1)
    cutover = backup.create_backup(restored, snapshots / "cutover").path
    local = tmp_path / "local"
    activate(cutover, local)
    assert not (local / "books").exists()
    assert (local / ".ucho" / "legacy_telegram_bot.json").is_file()
    monkeypatch.setattr(telegram_ids, "TELEGRAM_BOT_TOKEN", "2:new")
    session_log.append_required(session_id="new-bot", role="user", kind="note", text="Теперь легче.",
                                at="2026-12-03T09:00:00+03:00", message_id=1)

    monkeypatch.setattr(llm, "synthesize_communication", AsyncMock(return_value=[]))
    monkeypatch.setattr(llm, "classify_mood", AsyncMock(return_value={
        "sign": "+", "energy": "low", "direction": "auto", "quality": "радость", "dominance": "low",
    }))
    model = AsyncMock(side_effect=[{"facts": []}, {"facts": []}, {"facts": []}, {"text": "Для решения тебе важно время."}])
    monkeypatch.setattr(llm, "diary_json", model)
    assert await diary.mirror() == "Для решения тебе важно время."
    payload = model.await_args.args[1]
    assert payload["total_entries"] == 3 and profile in payload["profile"]
    assert about.path().read_text("utf-8") == version.read_text("utf-8") == profile
    assert vault.next_q_num() == 13
    assert vault._load_state() == {**old_state, "last_q_num": 13}
