"""Одно тестовое действие в отдельном контейнере. Запуск через rehearse_cutover.ps1."""
import os
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from test_apples import CHOSEN, REACTION
from test_apples import tg as telegram

from bot import backup, config, request_runtime, session, session_log, userctx, users
from bot.groups.store import Store, _write
from bot.repositories import request_state

tg = telegram
ROOT = Path("/vault")
KEYS = Path("/group-keys")
BACKUPS = Path("/backups")


def check_file(path):
    info = path.stat()
    assert info.st_mode & 0o777 == 0o600
    assert info.st_uid == info.st_gid == 1000
    assert os.access(path, os.R_OK | os.W_OK)


def seed_files(tmp_path):
    rel = Path("groups/1/closed.bin")
    for version in (b"first", b"second", b"third"):
        _write(ROOT / rel, version)
        check_file(ROOT / rel)
    _write(KEYS / "unchanged", b"synthetic key")
    copy = backup.create_backup(ROOT, BACKUPS)
    assert backup.verify_backup(copy.path)
    check_file(copy.path / "data" / rel)
    restored = backup.restore_backup(copy.path, tmp_path / "restored")
    check_file(restored / rel)
    assert (restored / rel).read_bytes() == b"third"


def group_bot(tmp_path, monkeypatch, step):
    import test_groups
    from test_owner import mount

    from bot.owner.ledger import office

    monkeypatch.setattr(test_groups, "Store", lambda bot, **kw: Store(bot, root=ROOT, keys=KEYS))
    bot = test_groups.make_rig(tmp_path, monkeypatch)
    monkeypatch.setattr(users, "OWNER_TELEGRAM_ID", test_groups.OWNER)
    monkeypatch.setattr(users, "is_allowed", lambda uid: uid == test_groups.OWNER)
    bot.n = step * 10000
    bot.status[test_groups.CHAT] = "administrator"
    mount(bot)
    bot.service = office(bot.bot)
    bot.book = bot.service.book
    return bot


async def reserve_step(tg, stage, tmp_path, monkeypatch):
    from aiogram.types import Update
    from test_admin_expansion import flush
    from test_groups import CHAT
    from test_owner import click, private, saved

    from bot import apple_telegram
    from bot.services import apples

    bot = group_bot(tmp_path, monkeypatch, 2 if stage == "hold" else 3)
    await bot.service.enter_reserve("test-incident")
    assert bot.service.emergency and bot.book.epoch
    assert "2" not in bot.room.grants and "3" in bot.room.grants
    if stage == "hold":
        record = request_state.load_state()["bots"]["1"]
        letter = record["open_delivery"]["delivery"]
        assert letter["index"] == 1 and len(letter["parts"]) == 2
        tg.bot._apple_admin = bot.service
        query = Update.model_validate({
            "update_id": 8801, "callback_query": {
                "id": "8801", "chat_instance": "private",
                "data": "delivery:resend:" + letter["prompt_token"],
                "from": {"id": tg.uid, "first_name": "Читатель", "is_bot": False},
                "message": {"message_id": letter["prompt"], "date": 10,
                            "chat": {"id": tg.uid, "type": "private"},
                            "from": {"id": 1, "is_bot": True, "first_name": "Лиза"}},
            }
        }, context={"bot": tg.bot}).callback_query
        # ID нового исходящего сообщения не совпадает с уже записанной частью.
        tg.calls.extend([None] * 20)
        await apple_telegram.delivery_choice(query)
        await apple_telegram.delivery_choice(query)
        assert [c.text for c in tg.calls if c] == [letter["parts"][1]]
        after = request_state.load_state()["bots"]["1"]
        assert "open_delivery" not in after and after["latest"] == record["latest"]
        await bot.text("@lisa_test_bot ответишь?", uid=3,
                       entities=[dict(type="mention", offset=0, length=14)])
    with userctx.user_scope(35):
        message = await bot.text("Первое" if stage == "hold" else "Второе", uid=35, chat=35)
        await apple_telegram.react(message.as_(bot.bot))
    await flush(bot)
    assert sum(m.chat.id == 35 for m, _ in bot.sent) == int(stage == "hold")
    if stage == "hold":
        return
    await private(bot, "/admin")
    panel = await click(bot, "⚙️ Система")
    await click(bot, "🟢 Завершить", panel, uid=2)
    assert bot.book.epoch
    monkeypatch.setattr(apples, "generate", AsyncMock(return_value={"text": "Я здесь.", "mask": "plain"}))
    await click(bot, "🟢 Завершить", panel)
    await flush(bot)
    assert not bot.book.epoch
    for chat in (CHAT, 35):
        assert sum(m.chat.id == chat and m.text == "Я здесь." for m, _ in bot.sent) == 1
    await private(bot, "/send", saved(bot, "Проверенная публикация"))
    card = await click(bot, "Группа")
    for _ in range(2):
        await click(bot, "Отправить", card)
    assert sum(m.chat.id == CHAT and m.text == card.text for m, _ in bot.sent) == 1
    await flush(bot)


@pytest.mark.asyncio
async def test_transition(tg, stub_completion, monkeypatch, tmp_path):
    assert os.getuid() == os.getgid() == 1000
    stage, case = os.environ["TRIAL_STEP"], os.environ["TRIAL_CASE"]
    monkeypatch.setattr(userctx, "VAULT_PATH", ROOT)
    monkeypatch.setattr(session, "VAULT_PATH", ROOT)
    monkeypatch.setattr(config, "GROUP_KEYS_PATH", KEYS)
    monkeypatch.setattr(config, "BACKUP_PATH", BACKUPS)
    if stage == "seed":
        seed_files(tmp_path)
        stub_completion(AsyncMock(side_effect=[CHOSEN, REACTION]))
        await tg.feed({"message_id": 501, "text": "До переключения"}, uid=905)
        await request_runtime.shutdown()
        with userctx.user_scope(905):
            assert len(session_log.iter_events()) == 2
        return
    check_file(ROOT / "groups/1/closed.bin")
    assert (KEYS / "unchanged").read_bytes() == b"synthetic key"
    with userctx.user_scope(905):
        assert len(session_log.iter_events()) == 2
    if stage == "write":
        from test_reserve import write_letter, write_thought

        if case == "normal":
            stub_completion(AsyncMock(side_effect=[CHOSEN, REACTION]))
            await tg.feed("После переключения")
        elif case == "thought":
            from bot.services import news_format

            await write_thought(tg, stub_completion)
            sid = request_state.load_state()["bots"]["1"]["latest"]["entry"]["session_id"]
            war = dict(material={"url": "https://example.org/story"}, view="link", wartime=False)
            news_format.prepare(war, dict(heading="Опять без света.", dateline="Киев. Утро.", text="Пишу на ощупь.",
                                          lead="В городе нет света.", anchor="на ощупь"))
            text, entities = news_format.render(war)
            session_log.append_required(session_id=sid, role="assistant", kind="war", text=text, message_id=9555,
                                        metadata={"mode": "war", "war": war, "entities": entities, "wartime": False})
        elif case == "letter":
            from test_admin_expansion import flush

            bot = group_bot(tmp_path, monkeypatch, 1)
            await bot.active()
            await bot.agree()
            await bot.agree(3)
            bot.store.revoke(bot.room, 2)
            await flush(bot)
            await write_letter(tg, stub_completion, monkeypatch)
        await request_runtime.shutdown()
        assert request_state.load_state()["bots"]["1"]["latest"]["delivery"]["status"] == "sent"
        # Обрыв после подтверждённой записи без финализаторов pytest.
        print("CRASH_AFTER_WRITE", flush=True)
        os._exit(78)
    record = request_state.load_state()["bots"]["1"]
    if case == "normal":
        assert len(session_log.iter_events()) == 2 and record["latest"]["delivery"]["status"] == "sent"
        stub_completion(AsyncMock(return_value={"items": []}))
        from bot.services import apples

        monkeypatch.setattr(apples, "generate", AsyncMock(return_value={"text": "Продолжаю.", "mask": "plain"}))
        await tg.feed({"message_id": 456, "text": "Продолжим?"})
        assert tg.calls[-1].text == "Продолжаю."
    elif case == "thought":
        from test_lisa_thought import THOUGHT

        from bot.services import dialogue_memory, news_format

        bot = group_bot(tmp_path, monkeypatch, 1)
        await bot.service.enter_reserve("test-incident")
        assert bot.service.emergency
        assert record["latest"]["entry"]["snapshot"]["mode"] == "thought"
        assert any(e["text"] == THOUGHT["text"] for e in session_log.iter_events())
        mid = record["latest"]["delivery"]["ids"][0]
        assert dialogue_memory.reply_for(tg.bot.id, mid) == {"role": "assistant", "text": THOUGHT["text"]}
        news, = (e for e in session_log.iter_events() if e["kind"] == "war")
        rendered, marks = news_format.render(news["metadata"]["war"])
        assert news["text"] == rendered == "Киев. Утро.\nПишу на ощупь."
        assert marks == news["metadata"]["entities"] and [m["type"] for m in marks] == ["bold", "text_link"]
        assert rendered[marks[1]["offset"]:][:marks[1]["length"]] == "на ощупь"
    elif stage in {"hold", "release"}:
        await reserve_step(tg, stage, tmp_path, monkeypatch)
    else:
        bot = group_bot(tmp_path, monkeypatch, 4)
        if stage == "restart":
            await bot.service.enter_reserve("test-incident")
        assert not bot.book.epoch and not bot.service.emergency
        assert "2" not in bot.room.grants and "3" in bot.room.grants
        assert "open_delivery" not in record
        assert len([e for e in session_log.iter_events() if e["text"] == "Следующее письмо"]) == 2
        with userctx.user_scope(35):
            assert len([e for e in session_log.iter_events() if e["role"] == "assistant"]) == 1
        assert not bot.sent
