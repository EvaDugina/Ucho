from __future__ import annotations

import json
from unittest.mock import AsyncMock

import pytest

from bot import about, books, diary, llm, session, session_log, userctx, vault
from bot.storage import layout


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
    assert books.list_books() == []
    root = userctx.user_root()
    assert sorted(path.name for path in root.iterdir() if path.is_dir()) == [
        "00_raw",
        "01_mood",
        "02_personality",
    ]


@pytest.mark.asyncio
async def test_existing_vault_keeps_book_sessions_and_profile(as_user, monkeypatch, tmp_path):
    monkeypatch.setattr(layout, "BOOKS_PATH", tmp_path / "books")
    vault.ensure_layout()
    book = books.ingest(("Осенью в сад приезжали гости. " * 20).encode(), "сад.txt", uploader_uid=as_user)
    old_state = {"last_q_num": 12, "next_daily_date": "2026-12-02",
                 "books": {"disabled": [book["id"]], "scores": {book["id"]: 3},
                           "pending_reminder": {"book_id": book["id"]}}}
    vault.state_file().write_text(json.dumps(old_state), "utf-8")
    for day, text in [(1, "Завтра попробую поговорить."), (2, "Разговор состоялся.")]:
        session_log.append_required(session_id=f"old-{day}", role="user", kind="answer",
                                    text=text, at=f"2026-12-0{day}T09:00:00+03:00")
    profile = "Предпочитает обдумать решение заранее."
    version = about.versions_dir() / "2026-12-01_10-00-00.md"
    version.write_text(profile, "utf-8")
    about.path().write_text(profile, "utf-8")

    monkeypatch.setattr(llm, "synthesize_communication", AsyncMock(return_value=[]))
    monkeypatch.setattr(llm, "classify_mood", AsyncMock(return_value={
        "sign": "+", "energy": "low", "direction": "auto", "quality": "радость", "dominance": "low",
    }))
    model = AsyncMock(side_effect=[{"facts": []}, {"facts": []}, {"text": "Для решения тебе важно время."}])
    monkeypatch.setattr(llm, "diary_json", model)
    assert await diary.mirror() == "Для решения тебе важно время."
    payload = model.await_args.args[1]
    assert payload["total_entries"] == 2 and profile in payload["profile"]
    assert about.path().read_text("utf-8") == version.read_text("utf-8") == profile
    assert books.choose_excerpt(book["id"]).text
    assert vault.next_q_num() == 13
    assert vault._load_state() == {**old_state, "last_q_num": 13}
