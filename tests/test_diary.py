from __future__ import annotations

import json
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot import diary, handlers, llm, session, session_log, userctx, vault
from bot.errors import LLMError
from bot.services import deletion_service, diary_delivery
from bot.services.session_messages import TG_MSG_LIMIT

SUNDAY = datetime(2026, 12, 13, 10, tzinfo=diary.MOSCOW)


def write(day, text, *, role="user", kind="note", metadata=None):
    return session_log.append_required(
        session_id=f"day-{day}", role=role, kind=kind, text=text, metadata=metadata,
        at=datetime(2026, 12, day, 12, tzinfo=diary.MOSCOW),
    )


@pytest.mark.asyncio
async def test_telo_uses_latest_authored_words(as_user, monkeypatch):
    scene = "Я открыла форточку. Занавеска чуть приподнялась."
    chat = AsyncMock(return_value={"text": scene})
    monkeypatch.setattr(llm, "_chat_json", chat)
    write(1, "«Он нервничал»")
    assert "Расскажи" in await diary_delivery.body_reply()
    chat.assert_not_awaited()
    write(2, "Вчера устала.")
    write(3, "«Он нервничал». Сегодня мне легко.")
    write(4, "Реплика бота", role="assistant", kind="reaction")
    write(5, "/telo")
    assert await diary_delivery.body_reply() == scene
    route, messages = chat.await_args.args
    assert route == "telo" and "Ты — Лиза" in messages[0]["content"]
    assert "Отклик Лизы через образ места" in messages[0]["content"]
    assert "Сегодня мне легко." in messages[1]["content"]
    assert all(s not in messages[1]["content"] for s in ("Он нервничал", "Вчера устала", "Реплика бота", "/telo"))
    chat.return_value = {"text": None}
    assert "не уловила" in await diary_delivery.body_reply()
    chat.return_value = {"text": "я" * 161}
    with pytest.raises(LLMError):
        await diary_delivery.body_reply()


@pytest.mark.asyncio
async def test_migration_links_days_preserves_exception_and_resumes(as_user, monkeypatch):
    write(1, "Хочу отказаться от встречи.")
    write(2, "Я написала об отказе.")
    write(3, "На встрече клуба выбирали книги.")
    write(4, "Прогулка после встречи помогла.")
    write(5, "Прогулка после встречи снова помогла.")
    write(6, "Даже после прогулки тревога осталась.")
    write(7, "Цитата старой Лизы.", role="assistant", kind="reaction")
    write(8, "Слова автора книги.", metadata={"excerpt": "Слова автора книги."})
    write(9, "Хочу переехать к морю.")
    facts = [
        ("намерение", "отказ", "Планирует отклонить приглашение."),
        ("действие", "отказ", "Сообщила о своём решении."),
        ("обстоятельство", "клуб", "Обсуждали книжную программу."),
        ("способ", "прогулки", "Ходьба принесла облегчение."),
        ("результат", "прогулки", "Ходьба вновь принесла облегчение."),
        ("результат", "прогулки", "В этот раз облегчения не последовало."),
        ("намерение", "переезд", "Рассматривает жизнь у моря."),
    ]
    read = []

    async def model(prompt, data, **kwargs):
        if prompt == "diary-entry":
            kind, topic, detail = facts[len(read)]
            read.append(data["entry"])
            return {"facts": [{"kind": kind, "topic": topic, "detail": detail, "quote": data["entry"]}]}
        new = data["new"][0]
        match = next((s for s in data["stories"] if s["topic"] == new["topic"]), None)
        if not match:
            return {"links": []}
        relation = {"действие": "от намерения к действию", "результат": "повторение"}[new["kind"]]
        if "не последовало" in new["detail"]:
            relation = "противоречие"
        return {"links": [{"number": 0, "story": match["story"], "relation": relation}]}

    monkeypatch.setattr(llm, "diary_json", model)
    first, complete = await diary.index(diary.entries(), limit=2)
    assert len(first) == 2 and not complete
    linked, complete = await diary.index(diary.entries())
    assert complete
    assert len(read) == 7
    assert [f["relation"] for f in linked] == [
        "начало", "от намерения к действию", "начало", "начало", "повторение", "противоречие", "начало",
    ]
    assert linked[0]["story"] == linked[1]["story"] != linked[2]["story"]
    assert linked[3]["story"] == linked[4]["story"] == linked[5]["story"]
    assert linked[-1]["kind"] == "намерение"
    assert all(session_log.find_event(f["event"])["ts"] == f["date"] for f in linked)
    assert await diary.index(diary.entries()) == (linked, True)
    assert len(read) == 7
    deletion_service.delete_current_user_data()
    assert diary.entries() == []
    assert not (userctx.user_root() / "02_personality" / "diary").exists()


@pytest.mark.asyncio
async def test_invalid_evidence_is_retried_without_losing_raw(as_user, monkeypatch):
    write(1, "Трудный разговор состоялся.")
    model = AsyncMock(return_value={"facts": [{"kind": "результат", "topic": "разговор",
                                               "detail": "Помирились.", "quote": "мы помирились"}]})
    monkeypatch.setattr(llm, "diary_json", model)
    with pytest.raises(LLMError, match="unsupported"):
        await diary.index(diary.entries())
    model.return_value = {"facts": []}
    assert await diary.index(diary.entries()) == ([], True)
    assert len(diary.entries()) == 1 and model.await_count == 2


@pytest.mark.asyncio
async def test_single_entry_mirror_rephrases_unquoted_copy_and_uses_profile(as_user, monkeypatch):
    original = "Я медленно дошла до дома."
    write(7, original)
    model = AsyncMock(side_effect=[
        {"facts": [{"kind": "действие", "topic": "дорога", "detail": "Вернулась домой пешком.", "quote": original}]},
        {"text": "За неделю ты обнаружила: МЕДЛЕННО дошла, до дома."},
        {"text": "В одной записи виден выбранный темп прогулки. Для сравнения нужны другие дни."},
    ])
    monkeypatch.setattr(llm, "diary_json", model)
    monkeypatch.setattr(diary.communication, "refresh_for_report", AsyncMock())
    monkeypatch.setattr(diary.about_service, "refresh_profile", AsyncMock(return_value=("", "Нейтральный профиль.", None)))
    result = await diary.mirror()
    assert result.startswith("В одной записи")
    request = model.await_args.args[1]
    assert request["total_entries"] == 1 and request["profile"] == "Нейтральный профиль."
    assert "quote" not in request["facts"][0]
    assert not diary.QuoteCheck([original]).copies(result)


@pytest.mark.asyncio
async def test_week_requires_new_evidence_and_rejects_quoted_copy(as_user, monkeypatch):
    older = write(4, "Я заранее готовлю этот разговор.")
    newer = write(10, "Я наконец позвонила сестре.")
    write(13, "Это написано уже после разбора.")
    seen = []

    async def model(name, data, **kwargs):
        if name == "diary-entry":
            return {"facts": [{"kind": "действие", "topic": "звонок", "detail": "Описывает разговор.",
                               "quote": data["entry"]}]}
        if name == "diary-links":
            return {"links": [{"number": 0, "story": data["stories"][0]["story"],
                               "relation": "от намерения к действию"}]}
        seen.append(data)
        text = "Заранее готовлю этот разговор." if len(seen) == 1 else "Подготовка сменилась поступком."
        return {"observations": [{"text": text, "sources": [f["id"] for f in data["history"]]}]}

    monkeypatch.setattr(llm, "diary_json", model)
    monkeypatch.setattr(diary.communication, "refresh_for_report", AsyncMock())
    result = await diary.weekly(SUNDAY, [])
    assert len(seen) == 2
    assert result == [{"story": older["event_id"] + "/0", "text": "Подготовка сменилась поступком.",
                       "sources": [older["event_id"] + "/0", newer["event_id"] + "/0"]}]
    assert seen[0]["from"].startswith("2026-12-06T10:00")
    assert all(f["date"] < SUNDAY.isoformat() for f in seen[0]["history"])


@pytest.mark.asyncio
async def test_margins_receive_only_their_recent_replies(as_user, monkeypatch):
    write(9, "Секрет дневника для проверки.")
    session.start(domain="ethics")
    initial = session.get().to_dict()
    sent = ["Пыль.", "У дверей чёрные туфли. Каблук натёрт только у левой.", "Тонко звякнул фарфор."]
    model = AsyncMock(side_effect=[{"text": "Мне все равно."}, *({"text": t} for t in sent)])
    monkeypatch.setattr(llm, "_chat_json", model)
    recent = []
    for expected in sent:
        assert await diary_delivery.margin(recent) == expected
        recent.append(expected)
    for call in model.await_args_list:
        route, messages = call.args
        assert route == "margins" and "На блюдце осталась вишнёвая косточка" in messages[0]["content"]
        assert "Секрет дневника" not in str(messages)
        assert "Маска Lunar" not in str(messages)
    assert session.get().to_dict() == initial


@pytest.mark.asyncio
async def test_plain_reaction_suppresses_model_question(monkeypatch, as_user):
    replies = [{"personality_delta": []}, {"reaction": "Я поняла. Что было дальше?"}]
    monkeypatch.setattr(llm, "_chat_json", AsyncMock(side_effect=replies))
    assert (await llm.process_answer("", "Запись.", None))["reaction"] == "Я поняла."


@pytest.mark.asyncio
async def test_old_pending_book_does_not_consume_new_note(as_user, monkeypatch):
    legacy = {"pending_reminder": {"book_id": "old", "raw_event_id": "legacy"}, "scores": {"old": 2}, "disabled": ["old"]}
    vault.state_file().write_text(json.dumps({"books": legacy}), encoding="utf-8")
    service = handlers.conversation_service
    monkeypatch.setattr(service, "classify_mood", AsyncMock(return_value={
        "sign": "+", "energy": "low", "direction": "auto", "quality": "радость", "dominance": "low",
    }))
    monkeypatch.setattr(service, "process_answer", AsyncMock(return_value={"reaction": "Я поняла.", "personality_delta": []}))
    monkeypatch.setattr(handlers, "_send_payload", AsyncMock())
    message = SimpleNamespace(text="Самостоятельная запись", reply_to_message=None, message_id=19,
                              date=SUNDAY, bot=None, chat=SimpleNamespace(id=as_user))
    await handlers.on_text(message)
    entry, = diary.entries()
    assert (entry["kind"], entry["text"], entry["metadata"]["source"]) == ("note", message.text, "plain_text")
    assert vault._load_state()["books"] == legacy


def test_queue_retains_separate_dates_and_original_anchor(as_user):
    session.start(domain="ethics")
    session.set_question("Ручной вопрос", "ethics", q_num=1)
    for day in (7, 8):
        session.enqueue_answer(f"Запись {day}", at=datetime(2026, 12, day, tzinfo=diary.MOSCOW))
    assert [row["text"] for row in diary.entries()] == ["Запись 7", "Запись 8"]
    for day in (7, 8):
        item = session.pop_queued_answer()
        assert diary.entries()[day - 7]["event_id"] == session.get().pending_answer_event_id
        assert item["text"] == f"Запись {day}"
        assert item["fragments"][0]["at"].startswith(f"2026-12-{day:02d}")
        assert item["question"] == "Ручной вопрос"

@pytest.mark.asyncio
async def test_backfill_skips_unchanged_files_and_picks_up_late_entry(as_user, monkeypatch):
    monkeypatch.setattr(diary_delivery, "OWNER_TELEGRAM_ID", as_user)
    model = AsyncMock(return_value={"facts": []})
    monkeypatch.setattr(llm, "diary_json", model)
    write(10, "Во вторник вышла раньше.")
    await diary_delivery.backfill()
    await diary_delivery.backfill()
    assert model.await_count == 1
    write(7, "На прошлой неделе согласилась.")
    await diary_delivery.backfill()
    assert model.await_count == 3
    await diary_delivery.backfill()
    assert model.await_count == 3


def test_book_fragment_is_removed_even_without_quotes():
    from bot.validation import authored_text

    excerpt = "Однажды на рассвете белая калитка открылась сама."
    assert authored_text("Белая калитка открылась. Мне стало тревожно.", {"excerpt": excerpt}).lstrip(". ") == (
        "Мне стало тревожно."
    )


def test_restore_only_loads_owner_without_reading_old_sessions(as_user):
    old_id = as_user + 1
    userctx.set_user(old_id)
    old = session.start()
    session.persist_required()
    userctx.set_user(as_user)
    own = session.start()
    session.persist_required()
    session._active.pop(old_id)
    restored = session.restore_all(only_uid=as_user)
    assert [(uid, current.id) for uid, current in restored] == [(as_user, own.id)]
    assert old_id not in session._active
    assert old.id in (userctx.root_for(old_id) / "_session.json").read_text(encoding="utf-8")

@pytest.mark.asyncio
async def test_queue_reuses_raw_and_preserves_book_and_note_context(as_user, monkeypatch):
    from bot.services import conversation_service

    session.start(domain="ethics")
    book = {"source": "sea", "excerpt": "Слова из книги."}
    session.set_question("Ручной вопрос по книге", "ethics", q_num=4, metadata=book)
    session.enqueue_answer("Моё отношение к эпизоду.", message_id=10)
    session.enqueue_answer("Отдельная заметка.", source="note", metadata={"source": "ucho"}, message_id=11)
    original = diary.entries()
    classify = AsyncMock(return_value={"sign": "+", "energy": "low", "direction": "auto",
                                       "quality": "радость", "dominance": "low"})
    process = AsyncMock(return_value={"reaction": "Я поняла.", "personality_delta": []})
    monkeypatch.setattr(conversation_service, "classify_mood", classify)
    monkeypatch.setattr(conversation_service, "process_answer", process)
    monkeypatch.setattr(handlers, "_send_payload", AsyncMock())
    await handlers._drain_queued(SimpleNamespace(bot=None, chat=SimpleNamespace(id=as_user)))
    assert len(original) == 2 and diary.entries() == original
    assert [call.kwargs["metadata"] for call in process.await_args_list] == [book, {"source": "ucho"}]
    assert [e["kind"] for e in original] == ["answer", "note"]
    assert not session.has_unfinished_answer()


@pytest.mark.asyncio
async def test_mirror_rewrites_uninvited_question(as_user, monkeypatch):
    write(8, "День прошёл.")
    model = AsyncMock(side_effect=[{"facts": []}, {"text": "О чём ты думаешь?"},
                                  {"text": "По одной короткой записи перемен пока не видно."}])
    monkeypatch.setattr(llm, "diary_json", model)
    monkeypatch.setattr(diary.communication, "refresh_for_report", AsyncMock())
    monkeypatch.setattr(diary.about_service, "refresh_profile", AsyncMock(return_value=("", "", None)))
    assert "?" not in await diary.mirror()
    assert model.await_args.args[1]["draft_to_rewrite"] == "О чём ты думаешь?"


@pytest.mark.asyncio
@pytest.mark.parametrize("report", [
    "В начале недели было принято решение.",
    "В начале недели. " * 190 + "\n\n" + "Позже появились новые обстоятельства. " * 145,
])
async def test_mirror_sends_complete_report(as_user, monkeypatch, report):
    monkeypatch.setattr(diary, "mirror", AsyncMock(return_value=report))
    send = AsyncMock()
    await handlers.cmd_mirror(SimpleNamespace(answer=send))
    chunks = [call.args[0] for call in send.await_args_list]
    assert "".join(chunks) == report
    assert all(0 < len(chunk) <= TG_MSG_LIMIT for chunk in chunks)
    assert (len(chunks) > 1) == (len(report) > TG_MSG_LIMIT)
