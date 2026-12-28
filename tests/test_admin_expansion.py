"""Проверка отчётов и очереди без настоящего Telegram и платных моделей."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from test_groups import CHAT, OWNER, channel, make_rig, user
from test_owner import click, mount, private, saved

from bot import apple_telegram, backup, config, llm, userctx, users
from bot.groups import authors
from bot.llm import _completion as request_model
from bot.llm_schema import Completion
from bot.owner import economy
from bot.owner.ledger import Ledger, office, span, track
from bot.owner.maintenance import compact, group_history
from bot.owner.reports import Report
from bot.services import apples

pytestmark = pytest.mark.asyncio


@pytest.fixture
def rig(tmp_path, monkeypatch):
    r = make_rig(tmp_path, monkeypatch)
    monkeypatch.setattr(userctx, "VAULT_PATH", tmp_path / "vault")
    monkeypatch.setattr(config, "GROUP_KEYS_PATH", tmp_path / "keys")
    monkeypatch.setattr(users, "OWNER_TELEGRAM_ID", OWNER)
    mount(r)
    r.service = office(r.bot)
    r.book = r.service.book
    return r


async def flush(rig):
    for _ in range(12):
        rig.service.dispatch()
        if not rig.service.tasks:
            break
        await asyncio.gather(*list(rig.service.tasks))


def today(rig, scope=0):
    return Report(rig.book, *span(rig.now), scope)


async def test_menu_and_scopes(rig):
    rig.book.private(2, 1, "pebble")
    rig.book.private(2, 1, "pebble")
    rig.book.private(OWNER, 1, "message")
    home = await private(rig, "/admin")
    assert "Уникальных собеседников · 1" in home.text
    assert rig.sent[-1][1]["entities"]
    await click(rig, "📊 Статистика")
    everyone = await click(rig, "🌍 Все")
    assert "Уникальных собеседников · 2" in everyone.text
    await click(rig, "📅 Период")
    await click(rig, "🗓 Свои даты")
    await click(rig, "11")
    custom = await click(rig, "11")
    assert "11.04.2026" in custom.text and "🌍 Все" in custom.text
    refreshed = await click(rig, "🔄 Обновить")
    assert refreshed.text == custom.text
    assert home.message_id == everyone.message_id == custom.message_id == refreshed.message_id
    assert (await click(rig, "📅 Период")).message_id == home.message_id
    assert (await click(rig, "Назад")).message_id == home.message_id
    await click(rig, "💰 Экономика")
    assert "11.04.2026" in rig.sent[-1][0].text
    await click(rig, "⚙️ Тарифы")
    prompt = await click(rig, "Лимиты")
    await private(rig, "USD 1 20", prompt)
    assert rig.book.setting("limits") == ["USD", "1", "20"]
    assert not llm._completion.await_count


async def test_new_count_backup_restore(rig, tmp_path, monkeypatch):
    from bot.owner.ledger import forget_user

    rig.book.private(2, 1, "pebble")
    restored = Ledger(1, rig.runtime, rig.runtime.clock)
    assert Report(restored, *span(rig.now)).events["pebble"] == 1
    assert not Report(Ledger(3, clock=rig.runtime.clock), *span(rig.now)).reached
    snapshot = backup.create_backup(userctx.system_root(), tmp_path / "copies")
    target = backup.restore_backup(snapshot.path, tmp_path / "restored")
    with userctx.user_scope(2):
        forget_user(2)
    assert not today(rig).reached
    monkeypatch.setattr(userctx, "VAULT_PATH", target)
    book = Ledger(1, clock=rig.runtime.clock)
    assert book.setting("gap")
    with book.db() as db:
        assert db.execute("PRAGMA quick_check").fetchone()[0] == "ok"
        assert db.execute("SELECT state FROM queue").fetchone()[0] == "unknown"
    assert Report(book, *span(rig.now)).events["pebble"] == 1


async def test_cost_rates_estimates_and_alerts(rig):
    b = rig.book
    economy.configure(b, "rate", "demo USD 1 2")
    economy.configure(b, "limits", "USD 1 1")
    with track(rig.bot, "/poem", True):
        for usage in (
            dict(cost=0, currency="USD"),
            dict(cost=0.75, currency="USD"),
            dict(prompt_tokens=50000, completion_tokens=100000),
            {},
        ):
            economy.charge("demo", SimpleNamespace(usage=SimpleNamespace(**usage)))
    rows = economy.costs(b, *span(b.now()))
    assert [r["origin"] for r in rows] == ["provider", "provider", "rate", "unknown"]
    assert economy.totals(rows)[1] == 1
    assert "100%" in economy.budget(b, b.now())
    assert not economy.costs(b, *span(b.now()), 0)
    await flush(rig)
    assert len(rig.sent) == 1 and "За месяц" in rig.sent[0][0].text
    mount(rig)
    rig.service = office(rig.bot)
    await flush(rig)
    assert len(rig.sent) == 1


async def test_reactions_and_consent(rig):
    original = await rig.active()
    await rig.agree()
    baseline = (rig.room.last_mid, rig.room.last_at, rig.room.count)

    def change(before, after):
        def em(items):
            return [dict(type="emoji", emoji=x) for x in items]

        return {
            "message_reaction": {
                "chat": channel(CHAT),
                "message_id": original.message_id,
                "date": rig.now,
                "user": user(2),
                "old_reaction": em(before),
                "new_reaction": em(after),
            }
        }

    await rig.feed(change([], ["👍"]))
    await rig.feed(change(["👍"], ["❤️"]))
    await rig.feed(change(["👍"], ["❤️"]))
    assert "❤️ 1" in today(rig).feedback()
    assert not today(rig).reached
    counts = {
        "message_reaction_count": {
            "chat": channel(CHAT),
            "message_id": original.message_id,
            "date": rig.now,
            "reactions": [{"type": {"type": "emoji", "emoji": "🔥"}, "total_count": 4}],
        }
    }
    await rig.feed(counts)
    await rig.feed(counts)
    assert "🔥 4" in today(rig, -1).feedback()
    assert "🔥" not in today(rig).feedback()
    assert (rig.room.last_mid, rig.room.last_at, rig.room.count) == baseline
    await rig.feed(change(["❤️"], []))
    assert "❤️ 1" not in today(rig).feedback()
    await rig.feed(change([], ["👍"]))
    rig.store.revoke(rig.room, 2)
    assert "👍" not in today(rig).feedback()


async def test_same_account_and_response_window(rig):
    original = await rig.active()
    await rig.agree()
    await rig.text("Ответ", parent=original)
    rig.now += 1201
    rig.book.private(2, 1, "message")
    report = today(rig)
    assert report.moved == 1 and report.dm == report.group == report.reached == {2}
    assert "Прямой ответ · 1 из" in report.feedback()
    assert "20 мин · 1 из" in report.feedback()
    await flush(rig)
    notices = [m.text for m, _ in rig.sent if m.chat.id == OWNER]
    assert sum("Новый собеседник" in t for t in notices) == 1
    assert sum("Впервые в личке" in t for t in notices) == 1


async def test_maintenance_single_response_per_person_and_chat(rig, monkeypatch):
    first = await rig.active()
    await rig.agree()
    await rig.agree(3)
    await rig.service.toggle("maintenance", True)

    def delivered():
        return sum(m.chat.id == CHAT for m, _ in rig.sent)

    before = delivered()
    for uid in [2, 2, 3]:
        await rig.text("О платье", uid=uid, parent=first)
    await flush(rig)
    assert delivered() == before + 2
    assert not rig.room.replies
    assert llm._completion.await_count == 0
    mount(rig)
    rig.service = office(rig.bot)
    await rig.text("Ещё вопрос", parent=first)
    await flush(rig)
    assert delivered() == before + 2
    generate = AsyncMock(return_value={"text": "Я вернулась", "mask": "plain"})
    monkeypatch.setattr(apples, "generate", generate)
    await rig.service.toggle("maintenance", False)
    await flush(rig)
    assert delivered() == before + 3
    assert generate.await_count == 1
    history = generate.await_args.kwargs["context"]["history"]
    assert [item["text"] for item in history] == ["О платье"] * 3 + ["Ещё вопрос"]
    a, b, c, d = [item["author"] for item in history]
    assert a == b == d and a != c
    assert rig.sent[-1][0].text == "Я вернулась"
    await flush(rig)
    assert delivered() == before + 3


async def test_mention_and_revoke(rig):
    await rig.active()
    await rig.agree()
    await rig.service.toggle("maintenance", True)
    await rig.text("@lisa_test_bot ответишь?", entities=[dict(type="mention", offset=0, length=14)])
    with rig.book.db() as db:
        assert db.execute("SELECT kind FROM queue WHERE state='held'").fetchone()[0] == "group"
    rig.store.revoke(rig.room, 2)
    await rig.service.toggle("maintenance", False)
    await flush(rig)
    assert not llm._completion.await_count


async def test_private_maintenance(rig, monkeypatch):
    await rig.service.toggle("maintenance", True)
    with userctx.user_scope(35):
        for i in range(25):
            message = await rig.text(f"Текст {i}", uid=35, chat=35)
            await apple_telegram.react(message.as_(rig.bot))
    await flush(rig)
    assert len([m for m, k in rig.sent if m.chat.id == 35]) == 1
    generate = AsyncMock(return_value={"text": "Я вернулась", "mask": "plain"})
    monkeypatch.setattr(apples, "generate", generate)
    await rig.service.toggle("maintenance", False)
    await flush(rig)
    assert generate.await_count == 1
    assert "Текст 0" in generate.await_args.kwargs["text"]
    assert "Текст 24" in generate.await_args.kwargs["text"]
    assert rig.sent[-1][0].text == "Я вернулась"


async def test_long_context(monkeypatch):
    stub = AsyncMock(return_value={"summary": "Суть разговора"})
    monkeypatch.setattr(llm, "generate_json", stub)
    assert (await compact(["а" * 24001])).count("Суть") == 3
    assert stub.await_count == 3


async def test_group_summary_restores_authors_by_message_number_and_keeps_last_correction(rig):
    rows = [
        {"uid": 2, "text": "А" * 4000}, {"uid": 3, "text": "Б" * 4000},
        {"uid": 2, "text": "В" * 4000}, {"uid": 3, "text": "Уточнение"},
    ]
    llm._completion.side_effect = [
        Completion('{"summary":[{"number":3,"text":"Нет такой реплики"}]}', "stub"),
        Completion('{"summary":[{"number":2,"text":"Второй"},{"number":1,"text":"Первый"}]}', "stub"),
        Completion('{"summary":[{"number":1,"text":"Третий"},{"number":2,"text":"Уточнение"}]}', "stub"),
    ]
    history = await group_history(rig.store, CHAT, rows)
    assert llm._completion.await_count == 3
    assert [item["text"] for item in history] == ["Первый", "Второй", "Третий", "Уточнение"]
    for call in llm._completion.await_args_list:
        assert call.args[0] == "lisa_memory"
        batch = json.loads(call.args[1][1]["content"])
        assert [item["number"] for item in batch] == [1, 2]
        assert all(set(item) == {"number", "text", "role", "author"} for item in batch)
        assert [item["author"] for item in batch] == [item["author"] for item in history[:2]]
    assert [item["author"] for item in history] == [
        authors.message(rig.store, CHAT, row)["author"] for row in rows
    ]


@pytest.mark.parametrize("response", ['{"mask":"plain"}', 'broken'])
async def test_group_return_rechecks_grant_after_mask_choice(rig, response):
    first = await rig.active()
    await rig.agree()
    await rig.service.toggle("maintenance", True)
    await rig.text("Реплика перед отзывом", parent=first)
    await flush(rig)

    async def revoke(task, messages, temperature):
        assert task == apples.CHOOSE_TASK
        rig.store.revoke(rig.room, 2)
        return Completion(response, "stub")

    llm._completion.side_effect = revoke
    await rig.service.toggle("maintenance", False)
    await flush(rig)
    llm._completion.assert_awaited_once()
    assert not any(row["kind"] == "return" for row in rig.rows())


async def test_weekly_digest_once(rig):
    rig.now += 2 * 86400
    await flush(rig)
    await flush(rig)
    assert len(rig.sent) == 1 and "Итоги дня" in rig.sent[-1][0].text
    assert "Итоги недели" in rig.sent[-1][0].text


async def test_regrant_keeps_limit_and_removes_content(rig, monkeypatch):
    first = await rig.active()
    await rig.agree()
    await rig.service.toggle("maintenance", True)
    await rig.text("Забудь этот вопрос", parent=first)
    await flush(rig)
    rig.store.revoke(rig.room, 2)
    await rig.agree()
    await rig.text("Новый вопрос", parent=first)
    await flush(rig)
    assert len([m for m, _ in rig.sent if m.chat.id == CHAT]) == 2
    generate = AsyncMock(return_value={"text": "Я вернулась", "mask": "plain"})
    monkeypatch.setattr(apples, "generate", generate)
    await rig.service.toggle("maintenance", False)
    await flush(rig)
    assert [item["text"] for item in generate.await_args.kwargs["context"]["history"]] == ["Новый вопрос"]


async def test_isolation_of_rooms_and_topics(rig, monkeypatch):
    one = await rig.active()
    await rig.agree()
    await rig.agree(3)
    await rig.join(chat=-701)
    await rig.press(rig.sent[-1][0])
    two = rig.sent[-1][0]
    rig.store.grant(rig.runtime.rooms[-701], 2)
    await rig.service.toggle("maintenance", True)
    for uid, topic in [(2, 71), (2, 72), (3, 71)]:
        original = one.model_copy(update={"message_thread_id": topic})
        await rig.text(
            f"Сад {topic}", uid=uid, parent=original, message_thread_id=topic, is_topic_message=True
        )
    await rig.text("Поезд", parent=two, chat=-701)
    with userctx.user_scope(2):
        msg = await rig.text("Письмо", chat=2)
        await apple_telegram.react(msg.as_(rig.bot))
    await flush(rig)
    answers = [
        m.chat.id for m, _ in rig.sent if m.chat.id < 0 and m.text not in {one.text, two.text}
    ]
    assert answers.count(CHAT) == 2 and answers.count(-701) == 1
    assert len([m for m, _ in rig.sent if m.chat.id == 2 and not m.reply_markup]) == 1
    generate = AsyncMock(return_value={"text": "Я тут", "mask": "plain"})
    monkeypatch.setattr(apples, "generate", generate)
    await rig.service.toggle("maintenance", False)
    await flush(rig)
    calls = [call.kwargs for call in generate.await_args_list]
    assert [c["text"] for c in calls if c["returning"] == "dm"] == ["Письмо"]
    groups = {c["context"]["history"][0]["text"]: c["context"]["history"]
              for c in calls if c["returning"] == "group"}
    assert set(groups) == {"Сад 71", "Поезд"}
    assert [item["text"] for item in groups["Сад 71"]] == ["Сад 71", "Сад 72", "Сад 71"]
    assert len(groups["Поезд"]) == 1
    a, b, c = [item["author"] for item in groups["Сад 71"]]
    assert a == b and a != c and groups["Поезд"][0]["author"] != a
    assert sorted(m.chat.id for m, _ in rig.sent if m.text == "Я тут") == sorted([CHAT, -701, 2])


async def test_recover_after_raw_before_enqueue(rig):
    first = await rig.active()
    await rig.agree()
    await rig.service.toggle("maintenance", True)
    rig.store.append(
        rig.room,
        uid=2,
        at=rig.now,
        text="Вопрос",
        ids=[999],
        kind="away_direct",
        parent=first.message_id,
        maintenance=rig.book.epoch,
    )
    rig.start()
    mount(rig)
    rig.service = office(rig.bot)
    assert not rig.room.replies
    await flush(rig)
    assert sum(m.chat.id == CHAT for m, _ in rig.sent) == 2
    await rig.service.toggle("maintenance", False)
    await flush(rig)
    assert rig.sent[-1][0].text == "Ответ Лизы"


async def test_uncertain_stub_no_second_send(rig):
    first = await rig.active()
    await rig.agree()
    await rig.service.toggle("maintenance", True)
    rig.fail = True
    await rig.text("Как ты?", parent=first)
    await flush(rig)
    assert len(rig.service.uncertain()) == 1
    mount(rig)
    rig.service = office(rig.bot)
    await rig.text("Ты здесь?", parent=first)
    await flush(rig)
    assert sum(m.chat.id == CHAT for m, _ in rig.sent) == 2


async def test_stop_during_generation_keeps_direct_replies(rig, monkeypatch):
    from bot.groups import voice

    first = await rig.active()
    await rig.agree()
    rig.room.target = 1
    await rig.text("Беседуем")
    rig.now += 1300
    entered = asyncio.Event()

    async def generate(*args, **kwargs):
        entered.set()
        await asyncio.Event().wait()

    with monkeypatch.context() as m:
        m.setattr(voice, "generate", generate)
        rig.runtime.tick()
        await asyncio.wait_for(entered.wait(), 2)
        await rig.service.toggle("stop", True)
        await rig.drain()
    assert sum(m.chat.id == CHAT for m, _ in rig.sent) == 1
    await rig.text("Ответишь?", parent=first)
    assert rig.sent[-1][0].text == "Ответ Лизы"
    await rig.service.toggle("maintenance", True)
    await rig.service.toggle("maintenance", False)
    assert not rig.runtime.initiatives()
    await rig.service.toggle("stop", False)
    assert rig.runtime.initiatives() and not rig.room.due(rig.now)


async def test_send_pause_then_resume_remaining(rig):
    await rig.active()
    await rig.join(chat=-701)
    await rig.press(rig.sent[-1][0])
    await private(rig, "/send", saved(rig))
    preview = await click(rig, "Во все")
    pause = None

    async def on_send(chat_id, text, **kw):
        nonlocal pause
        if chat_id == CHAT:
            pause = asyncio.create_task(rig.service.toggle("maintenance", True))
            await asyncio.sleep(0)
        return rig.send(chat_id, text, **kw)

    rig.bot.send_message.side_effect = on_send
    report = await click(rig, "Отправить", preview)
    await pause
    assert "ожидает отправки" in report.text
    await rig.service.toggle("maintenance", False)
    await click(rig, "Продолжить отправку", report)
    assert [m.chat.id for m, _ in rig.sent if m.chat.id < 0 and m.text == preview.text] == [
        CHAT,
        -701,
    ]
    assert "Публикаций · 1   Доставок · 2" in today(rig, 1).behavior()
    assert "Публикаций · 0" in today(rig).behavior()


async def test_real_completion_retry_metering(rig, monkeypatch):
    monkeypatch.setattr(llm, "_completion", request_model)
    monkeypatch.setattr(llm, "_models_for", lambda _: ["demo"])

    def reply(text):
        return SimpleNamespace(
            model="actual",
            usage=SimpleNamespace(
                prompt_tokens=200, completion_tokens=5, cost=0.01, currency="USD"
            ),
            choices=[SimpleNamespace(message=SimpleNamespace(content=text))],
        )

    fake = AsyncMock(side_effect=[reply("broken"), reply('{"text":"Вернулась","mood":"тихо"}')])
    monkeypatch.setattr(llm._client.chat.completions, "create", fake)
    with track(rig.bot, "Возвращение в беседу"):
        result = await apples.generate(
            "reaction", text="Тут?", context={}, returning="group", chosen="plain"
        )
    assert result["text"] == "Вернулась"
    rows = economy.costs(rig.book, *span(rig.now))
    assert [r["status"] for r in rows] == ["malformed", "ok"]
    assert len({r["op"] for r in rows}) == 1
    assert all(r["requested"] == "demo" and r["model"] == "actual" for r in rows)
    assert economy.amounts(rows) == "0,02 USD"


async def test_group_return_limit_and_error_instead_of_truncation(rig):
    from bot.errors import LLMFormatError

    llm._completion.side_effect = None
    llm._completion.return_value = Completion('{"mood":"тихо","text":"' + "А" * 301 + '"}', "stub")
    with pytest.raises(LLMFormatError):
        await apples.generate(
            "reaction", text="Тут?", context={}, returning="group", chosen="plain"
        )
    assert llm._completion.await_count == 2


async def test_down_and_recovery_messages(rig):
    for failed in (True, True, False, False):
        rig.service.outage(failed)
    await flush(rig)
    assert len(rig.sent) == 2
    assert "недоступны" in rig.sent[0][0].text and "восстановлена" in rig.sent[1][0].text
    await private(rig, "Спасибо", rig.sent[0][0])
    assert not llm._completion.await_count


async def test_manual_copy_and_failure_notice(rig, tmp_path, monkeypatch):
    from bot import scheduler

    monkeypatch.setattr(scheduler, "VAULT_PATH", userctx.system_root())
    monkeypatch.setattr(scheduler, "BACKUP_PATH", tmp_path / "copies")
    monkeypatch.setattr(config, "BACKUP_PATH", tmp_path / "copies")
    await private(rig, "/admin")
    await click(rig, "⚙️ Система")
    await click(rig, "💾 Создать")
    assert "Копия проверена" in rig.sent[-1][0].text
    assert len(list((tmp_path / "copies").glob("backup-*"))) == 1

    def fail(*args, **kwargs):
        raise OSError

    monkeypatch.setattr(backup, "_freeze", fail)
    await click(rig, "💾 Создать")
    await flush(rig)
    assert "Не удалось создать проверенную" in rig.sent[-1][0].text


async def test_db_failure_no_reset(rig):
    rig.book.path.write_bytes(b"corrupted")
    mount(rig)
    msg = await private(rig, "/admin")
    assert "недоступно" in msg.text
    assert rig.runtime.paused()
    assert rig.book.path.read_bytes() == b"corrupted"


async def test_merge_new_message_before_return(rig, monkeypatch):
    await rig.service.toggle("maintenance", True)
    generate = AsyncMock(return_value={"text": "Поняла исправление", "mask": "plain"})
    monkeypatch.setattr(apples, "generate", generate)
    with userctx.user_scope(2):
        msg = await rig.text("Синий", chat=2)
        await apple_telegram.react(msg.as_(rig.bot))
        await flush(rig)
        await rig.service.toggle("maintenance", False)
        msg = await rig.text("Исправление — зелёный", chat=2)
        await apple_telegram.react(msg.as_(rig.bot))
    await flush(rig)
    assert generate.await_count == 1
    assert generate.await_args.kwargs["text"] == "Синий\nИсправление — зелёный"
    assert not rig.service.uncertain()
    assert sum(m.text == "Поняла исправление" for m, _ in rig.sent) == 1


async def test_visibility_loss_and_late_reply(rig):
    first = await rig.active()
    await rig.agree()
    rig.now += 60
    await rig.join("member")
    rig.now += 3600
    await rig.text("Я только сейчас прочитал", parent=first)
    result = today(rig).feedback()
    assert "Прямой ответ · 1 из" in result
    assert "20 мин · нет данных" in result
    await flush(rig)
    assert sum("Потеря прав" in m.text for m, _ in rig.sent) == 1


async def test_contact_same_second_and_delayed_reaction(rig):
    original = await rig.active()
    await rig.agree()
    await rig.text("Привет", parent=original)
    rig.book.private(2, 12, "message")
    assert today(rig).moved == 1
    at = rig.now
    rig.store.revoke(rig.room, 2)
    rig.now += 10
    await rig.agree()
    await rig.feed(
        {
            "message_reaction": {
                "chat": channel(CHAT),
                "message_id": original.message_id,
                "date": at,
                "user": user(2),
                "old_reaction": [],
                "new_reaction": [{"type": "emoji", "emoji": "👍"}],
            }
        }
    )
    assert "👍" not in today(rig).feedback()
    assert today(rig).moved == 0 and today(rig).reached == {2}


async def test_scoped_price_history_and_unpriced_calls(rig):
    economy.configure(rig.book, "rate", "demo USD 1 1")
    with track(rig.bot, "Разговор"):
        for n in range(100):
            if n < 90:
                usage = dict(cost="0.004" if n < 89 else "0.064", currency="USD")
            elif n < 97:
                usage = dict(prompt_tokens=2000, completion_tokens=2000 if n < 96 else 4000)
            else:
                usage = {}
            economy.charge("demo", SimpleNamespace(usage=SimpleNamespace(**usage)))
    rig.now += 1
    economy.configure(rig.book, "rate", "demo USD 100 100")
    with track(rig.bot, "/poem", True):
        economy.charge("other", SimpleNamespace(usage=SimpleNamespace(cost=2, currency="EUR")))
    report = economy.report(rig.book, *span(rig.now), 0)
    assert "97 из 100" in report and "≈ 0,45 USD" in report
    assert "без оценки 3" in report and "2 EUR" in economy.budget(rig.book, rig.now)
    assert "2,45" not in report


async def test_tariff_calendar_and_total_tokens(rig):
    response = SimpleNamespace(usage=SimpleNamespace(total_tokens=250000))
    economy.configure(rig.book, "rate", f"{config.LLM_PROVIDER_NAME} demo USD 2 2 12.04.2026")
    with track(rig.bot, "Разговор"):
        economy.charge("demo", response)
        rig.now += 86400
        economy.charge("demo", response)
        rig.now += 1
        economy.configure(rig.book, "rate", "demo USD 1 2")
        economy.charge("demo", response)
    rows = economy.costs(rig.book, *span(rig.now, "all"))
    assert [r["origin"] for r in rows] == ["unknown", "rate", "unknown"]
    assert economy.amounts(rows) == "≈ 0,5 USD · ❔ без оценки 2"


async def test_report_without_groups_and_before_start(rig):
    from aiogram import Dispatcher

    from bot.owner.router import make_router

    rig.dp = Dispatcher()
    rig.dp.include_router(make_router(rig.bot, None))
    office(rig.bot).book.clock = rig.runtime.clock
    home = await private(rig, "/admin")
    assert "Работа с беседами отключена" in home.text
    await click(rig, "📊 Статистика")
    await click(rig, "📅 Период")
    report = await click(rig, "Вчера")
    assert "До начала учёта" in report.text
    await click(rig, "💰 Экономика")
    llm._completion.assert_not_awaited()


async def test_manual_edit_and_telegram_bold_utf16(rig):
    ui = rig.service.ui
    text = "🍎 Реплики · 4\n💬 Тема <a> & *"
    mid = await ui.post(text, formatted=True)
    entities = rig.sent[-1][1]["entities"]
    assert [(e.type, e.extract_from(text)) for e in entities] == [
        ("bold", "🍎 Реплики"), ("bold", "4"), ("bold", "💬 Тема <a> & *"),
    ]
    assert entities[1].offset == len("🍎 Реплики · ".encode("utf-16-le")) // 2
    assert entities[2].offset == len("🍎 Реплики · 4\n".encode("utf-16-le")) // 2
    await ui.post(text, formatted=True, replace=mid)
    assert rig.bot.edit_message_text.await_args.kwargs["entities"] == entities


async def test_admin_marks_chat_and_exit_warning(rig):
    text = "🚪 Беседа · -700 · На паузе\nДля возврата нужно новое приглашение."
    await rig.service.ui.post(text, formatted=True)
    assert [(e.type, e.extract_from(text)) for e in rig.sent[-1][1]["entities"]] == [
        ("bold", "🚪 Беседа"), ("code", "-700"), ("bold", "На паузе"),
        ("blockquote", "Для возврата нужно новое приглашение."),
    ]


async def test_late_personal_return_recovery(rig, monkeypatch):
    await rig.service.toggle("maintenance", True)
    with userctx.user_scope(2):
        msg = await rig.text("Это для Лизы", chat=2)
        with monkeypatch.context() as m:
            m.setattr(rig.service.away, "collect_private", lambda message: None)
            await apple_telegram.react(msg.as_(rig.bot))
    mount(rig)
    rig.service = office(rig.bot)
    await flush(rig)
    assert len([m for m, _ in rig.sent if m.chat.id == 2]) == 1
    await rig.service.toggle("maintenance", False)
    await flush(rig)
    assert rig.sent[-1][0].text == "Ответ Лизы"
    assert not rig.service.uncertain()
