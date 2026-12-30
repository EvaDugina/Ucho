"""Сквозная проверка меню владельца. События проходят через aiogram и файловые журналы."""
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram import Dispatcher
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import SendMessage
from test_groups import CHAT, OWNER, make_rig, user

from bot import config, llm, session_log, userctx
from bot.groups.router import make_router as group_router
from bot.llm_schema import Completion
from bot.owner import compose, health
from bot.owner.publications import Publications, forget_owner
from bot.owner.router import make_router
from bot.services import apples, dialogue_memory

pytestmark = pytest.mark.asyncio


def mount(r):
    async def edit(text, *, chat_id, message_id, **kwargs):
        index = next(i for i, (msg, _) in enumerate(r.sent)
                     if msg.chat.id == chat_id and msg.message_id == message_id)
        msg, _ = r.sent[index]
        updated = msg.model_copy(update={"text": text, "reply_markup": kwargs["reply_markup"]})
        r.sent[index] = updated, kwargs
        return updated

    r.bot.edit_message_text = AsyncMock(side_effect=edit)
    r.dp = Dispatcher()
    r.dp.include_router(make_router(r.bot, r.runtime))
    r.dp.include_router(group_router(r.runtime))


@pytest.fixture
def bot(tmp_path, monkeypatch):
    rig = make_rig(tmp_path, monkeypatch)
    monkeypatch.setattr(userctx, "VAULT_PATH", tmp_path / "vault")
    monkeypatch.setattr(config, "GROUP_KEYS_PATH", tmp_path / "keys")
    mount(rig)
    return rig


async def private(r, text, parent=None):
    await r.text(text, uid=OWNER, chat=OWNER, parent=parent)
    return r.sent[-1][0]


async def click(r, title, msg=None, uid=OWNER):
    msg = msg or r.sent[-1][0]
    keys = [b for row in msg.reply_markup.inline_keyboard for b in row] if msg.reply_markup else []
    key = next((b for b in keys if b.text.startswith(title)), None)
    assert key, (title, msg.text, [b.text for b in keys])
    await r.feed({"callback_query": {"id": str(r.n), "from": user(uid), "chat_instance": "a",
                                      "message": msg, "data": key.callback_data}})
    return r.sent[-1][0]


def saved(r, text="  дождь\n    ещё", *, partial=False):
    msg = r.send(OWNER, "ещё")
    with userctx.user_scope(OWNER):
        session_log.append_required(session_id="owner", role="assistant", kind="miniature",
                                    text=text, message_id=msg.message_id - 1,
                                    message_ids=[msg.message_id - 1, msg.message_id],
                                    metadata={"mode": "poem", "partial": partial, "lisa_mask": "plain"})
    return msg


async def test_access_and_stale_buttons(bot):
    await bot.active()
    count = len(bot.sent)
    await bot.text("/admin", uid=3, chat=3)
    await bot.text("/send", uid=OWNER, chat=CHAT)
    assert len(bot.sent) == count
    home = await private(bot, "/admin")
    await click(bot, "Беседы", home, 2)
    assert bot.sent[-1][0] == home
    panel = await click(bot, "Беседы")
    await click(bot, "Беседы", home)
    assert bot.sent[-1][0] == panel
    card = await click(bot, "Группа")
    await bot.join("left")
    await bot.active()
    await click(bot, "На паузе", card)
    assert bot.room.presence == "active"


async def test_admin_queue_and_modes(bot):
    await bot.join()
    first = bot.sent[-1][0]
    await private(bot, "/admin")
    await click(bot, "Требуют")
    panel = await click(bot, "Приглашение")
    await bot.press(first)
    assert bot.room.stage == "pending"
    await bot.press(panel)
    welcome = bot.sent[-1][0]
    await bot.agree()
    await private(bot, "/admin")
    await click(bot, "Режимы")
    await click(bot, "Группа")
    await click(bot, "Без инициативы")
    assert bot.room.presence == "quiet"
    await bot.text("Мы на пристани", parent=welcome)
    assert bot.rows()[-1]["text"] == "Ответ Лизы"
    assert bot.room.due(bot.now + 900000) is None
    await private(bot, "/admin")
    await click(bot, "Беседы")
    await click(bot, "Группа")
    await click(bot, "На паузе")
    before = bot.rows()
    await bot.text("Пропусти меня", parent=welcome)
    assert before == bot.rows()
    bot.start()
    mount(bot)
    assert bot.room.presence == "paused"
    assert "Нет доступных" in (await private(bot, "/send")).text
    await private(bot, "/admin")
    await click(bot, "Беседы")
    await click(bot, "Группа")
    await click(bot, "Активна")
    assert bot.room.available
    await click(bot, "Покинуть")
    assert bot.room.stage == "active"
    await click(bot, "Выйти")
    assert bot.room.stage == "left"


async def test_ready_text_and_correction_do_not_consume_question(bot):
    await bot.active()
    assert "Выбери полностью" in (await private(bot, "/send", saved(bot, partial=True))).text
    poem = saved(bot)
    with userctx.user_scope(OWNER):
        question = session_log.append_required(session_id="owner", role="assistant", kind="question",
                                               text="Куда?", message_id=poem.message_id + 1,
                                               metadata={"mode": "question", "lisa_mask": "plain"})
        assert dialogue_memory.question_for(1) == question
    await private(bot, "/send", poem)
    preview = await click(bot, "Группа")
    assert preview.text == "  дождь\n    ещё"
    assert not any(b.text == "Ещё вариант" for row in preview.reply_markup.inline_keyboard for b in row)
    assert bot.sent[-1][1]["entities"][0].type == "pre"
    prompt = await click(bot, "Править текст")
    new = await private(bot, "  Море\n         спит", prompt)
    assert not bot.sent[-1][1]["entities"]
    await click(bot, "Отправить", preview)
    assert len(bot.rows()) == 1
    await click(bot, "Отправить", new)
    await click(bot, "Отправить", new)
    assert len(bot.rows()) == 2
    assert bot.rows()[-1]["text"] == new.text == "  Море\n         спит"
    assert bot.rows()[-1]["parent"] == 0
    assert not next(opts["entities"] for m, opts in bot.sent if m.chat.id == CHAT and m.text == new.text)
    with userctx.user_scope(OWNER):
        assert dialogue_memory.question_for(1)["event_id"] == question["event_id"]
        assert len(list(session_log.iter_events())) == 3
    llm._completion.assert_not_awaited()


async def test_broadcast_keeps_initial_invites(bot):
    await bot.active()
    for chat in (-701, -702):
        await bot.join(chat=chat)
        await bot.press(bot.sent[-1][0])
    await private(bot, "/send", saved(bot))
    card = await click(bot, "Во все")
    await bot.join("left", chat=-701)
    await bot.join(chat=-701)
    await bot.press(bot.sent[-1][0])
    bot.runtime.rooms[-702].change_presence("paused", bot.now)
    await bot.join(chat=-703)
    await bot.press(bot.sent[-1][0])
    result = await click(bot, "Отправить", card)
    assert "на паузе" in result.text and "приглашение" in result.text
    assert "-703" not in result.text
    assert [m.chat.id for m, _ in bot.sent if m.chat.id < 0 and m.text == card.text] == [CHAT]
    llm._completion.assert_not_awaited()


async def test_recovery_after_uncertain_publication(bot):
    await bot.active()
    await private(bot, "/send", saved(bot, "Ф" * 300))
    await click(bot, "Группа")
    bot.fail = True
    result = await click(bot, "Отправить")
    assert "не подтверждена" in result.text
    bot.start()
    mount(bot)
    await private(bot, "/admin")
    await click(bot, "Требуют")
    await click(bot, "Проверить доставку")
    await click(bot, "Проверить ·")
    await click(bot, "Уже отправлено")
    assert [len(m.text) for m, _ in bot.sent if m.chat.id == CHAT and m.text.startswith("Ф")] == [300]
    assert bot.rows()[-1]["text"] == "Ф" * 300


def choose_model(monkeypatch, choices):
    async def answer(task, data, temperature):
        if task == "group_choice":
            return Completion(json.dumps({"choice": next(choices)}), "stub")
        if task == apples.CHOOSE_TASK:
            return Completion('{"mask":"plain"}', "stub")
        return Completion('{"text":"А обратный?","mood":"тихо"}', "stub")
    monkeypatch.setattr(llm, "_completion", AsyncMock(side_effect=answer))


async def ask_one(r):
    await private(r, "/send")
    await click(r, "Группа")
    await click(r, "Задать вопрос")
    await click(r, "Продолжить")
    return await click(r, "Одному участнику")


async def test_choice_decline_repeat_same_input_and_edit(bot, monkeypatch):
    await bot.active()
    await bot.agree()
    await bot.text("Купил билет", is_topic_message=True, message_thread_id=77)
    first_id = bot.rows()[-1]["ids"][0]
    await bot.text("Иду домой")
    choose_model(monkeypatch, iter([None, 1, 2]))
    assert "не нашла" in (await ask_one(bot)).text
    await click(bot, "Попробовать")
    assert "Купил билет" in bot.sent[-2][0].text
    system = llm._completion.await_args.args[1][0]["content"]
    assert "Третьи взять красные?" not in system
    assert "откликнись именно на него, на «ты»" in system
    await bot.text("Не в первой пробе")
    await click(bot, "Ещё вариант")
    await click(bot, "Озорство")
    prompt = await click(bot, "Сказать")
    await private(bot, "Сделай короче", prompt)
    assert "Сделай короче" in llm._completion.await_args.args[1][1]["content"]
    await click(bot, "Выбрать заново")
    calls = [c.args[1][1]["content"] for c in llm._completion.await_args_list if c.args[0] == "group_choice"]
    assert len(calls) == 3 and len(set(calls)) == 1
    assert "Не в первой пробе" not in calls[-1]
    assert "Иду домой" in bot.sent[-2][0].text
    await click(bot, "Отправить")
    assert bot.rows()[-1]["parent"] != first_id and bot.rows()[-1]["parent"] == bot.rows()[2]["ids"][0]
    assert compose.recent(bot.runtime, bot.room, 10000) == []


async def test_send_mask_menu_keeps_question_and_reply_until_confirmation(bot, monkeypatch):
    await bot.active()
    await bot.agree()
    await bot.text("Купил билет", is_topic_message=True, message_thread_id=77)
    target = bot.rows()[-1]["ids"][0]
    choose_model(monkeypatch, iter([1]))
    first = await ask_one(bot)
    assert len(bot.findings) == 1
    original = llm._completion.await_args.args[1][1]
    llm._completion.reset_mock()
    menu = await click(bot, "Ещё вариант")
    rows = menu.reply_markup.inline_keyboard
    assert [len(row) for row in rows] == [1, 3, 3, 3, 3, 3, 1]
    assert [b.text for row in rows[1:-1] for b in row] == [
        ("✓ " if key == "plain" else "") + name for key, (name, _, _) in apples.MOODS.items()
    ]
    assert bot.sent[-1][1]["reply_parameters"].message_id == first.message_id
    assert (await click(bot, "Назад")).text == first.text
    await click(bot, "Озорство", menu)
    llm._completion.assert_not_awaited()

    await bot.text("А теперь ещё один")
    menu = await click(bot, "Ещё вариант")
    await click(bot, "Озорство", menu, uid=2)
    llm._completion.assert_not_awaited()
    assert len(bot.findings) == 1
    preview = await click(bot, "Озорство", menu)
    llm._completion.assert_awaited_once()
    task, messages, _ = llm._completion.await_args.args
    assert task == "lisa_question" and messages[1] == original
    assert "## Озорство" in messages[0]["content"]
    assert "Настроение · Озорство" in bot.sent[-2][0].text
    await click(bot, "Отправить", first)
    assert not any(r.get("publication") for r in bot.rows())
    await click(bot, "Отправить", preview)
    assert len(bot.findings) == 2
    assert all(msg.chat.id == OWNER and kw["entities"][0].type == "pre" for msg, kw in bot.findings)
    row = bot.rows()[-1]
    assert (row["mask"], row["parent"], row["thread"]) == ("mischief", target, 77)


async def test_send_auto_variant_excludes_last_manual_mask_from_prompt_and_schema(bot):
    await bot.active()
    await private(bot, "/send")
    await click(bot, "Во все")
    await click(bot, "Дневник")
    await click(bot, "Продолжить")
    original = llm._completion.await_args.args[1][1]
    await click(bot, "Ещё вариант")
    await click(bot, "Трепет")
    await click(bot, "Ещё вариант")
    llm._completion.reset_mock()
    llm._completion.side_effect = [
        Completion('{"mask":"memory"}', "stub"),
        Completion('{"mask":"plain"}', "stub"),
        Completion('{"text":"Шумит дождь.","mood":"тихо"}', "stub"),
    ]
    preview = await click(bot, "Пусть Лиза выберет другую")
    assert [c.args[0] for c in llm._completion.await_args_list] == ["lisa_choose", "lisa_choose", "lisa_entry"]
    for call in llm._completion.await_args_list[:2]:
        system = call.args[1][0]["content"]
        assert "memory — Трепет" not in system and "plain — Будничность" in system
    assert preview.text == "Шумит дождь." and "Настроение · Будничность" in bot.sent[-2][0].text
    assert llm._completion.await_args.args[1][1] == original


async def test_revoke_invalidates_even_other_participants_selection(bot, monkeypatch):
    await bot.active()
    panel = await bot.agree()
    await bot.agree(3)
    await bot.text("Не выбран")
    await bot.text("Выбран", uid=3)
    choose_model(monkeypatch, iter([2]))
    msg = await ask_one(bot)
    await bot.press(panel, uid=2)
    await click(bot, "Отправить", msg)
    assert not any(row.get("publication") for row in bot.rows())
    assert not Publications(bot.store).items


async def test_without_membership_no_history_or_target(bot):
    await bot.active()
    await bot.agree()
    await bot.text("Конфиденциально")
    bot.bot.get_chat_member.side_effect = lambda chat, uid: SimpleNamespace(
        status="administrator" if uid == 1 else "left")
    await private(bot, "/send")
    await click(bot, "Группа")
    panel = await click(bot, "Стихотворение")
    assert "не подтверждено" in panel.text
    await click(bot, "Продолжить")
    await click(bot, "Всей компании")
    assert "Конфиденциально" not in str(llm._completion.await_args_list)
    await click(bot, "Отправить")
    assert bot.rows()[-1]["text"] == "Ответ Лизы"


async def test_send_edits_latest_question_with_new_mood_and_same_recipient(bot, monkeypatch):
    await bot.active()
    await bot.agree()
    await bot.text("Купил билет", is_topic_message=True, message_thread_id=77)
    parent = bot.rows()[-1]["ids"][0]
    choose_model(monkeypatch, iter([1]))
    first = await ask_one(bot)
    assert first.text == "А обратный?"
    before = bot.rows()
    llm._completion.reset_mock()
    llm._completion.side_effect = [
        Completion('{"mask":"mischief"}', "stub"),
        Completion('{"text":"А обратный билет?","mood":"тихо"}', "stub"),
        Completion('{"mask":"mischief"}', "stub"),
        Completion('{"text":"Обратный билет?","mood":"тихо"}', "stub"),
    ]
    for previous_mask, draft, correction, expected in [
        ("plain", first.text, "Выбери «Озорство» и добавь слово «билет»", "А обратный билет?"),
        ("mischief", "А обратный билет?", "Убери только «А» в начале", "Обратный билет?"),
    ]:
        prompt = await click(bot, "Сказать, что изменить")
        markup = bot.sent[-1][1]["reply_markup"]
        assert markup.force_reply and not markup.selective
        preview = await private(bot, correction, prompt)
        step, choice, _ = llm._completion.await_args_list[-2].args
        assert step == apples.CHOOSE_TASK and compose.EDIT_CHOICE in choice[0]["content"]
        assert "mischief — Озорство" in choice[0]["content"]
        task, messages, _ = llm._completion.await_args.args
        assert task == "lisa_question"
        assert "## Озорство" in messages[0]["content"] and "## Будничность" not in messages[0]["content"]
        assert "Настроение · Озорство" in bot.sent[-2][0].text
        data = json.loads(messages[1]["content"])
        assert "current_mask" not in data
        assert json.loads(choice[1]["content"]) == dict(data, current_mask=previous_mask)
        assert (data["draft"], data["correction"]) == (draft, correction)
        assert data["reply"] == "Купил билет" and data["reply_number"] == 1
        assert correction not in messages[0]["content"]
        assert preview.text == expected
    assert llm._completion.await_count == 4
    await click(bot, "Отправить", first)
    assert bot.rows() == before
    await click(bot, "Отправить", preview)
    row = bot.rows()[-1]
    assert (row["text"], row["parent"], row["thread"]) == ("Обратный билет?", parent, 77)


async def test_send_diary_edit_is_separate_from_another_variant(bot):
    await bot.active()
    await private(bot, "/send")
    await click(bot, "Группа")
    await click(bot, "Дневник")
    draft = await click(bot, "Продолжить")
    original = llm._completion.await_args.args[1]
    prompt = await click(bot, "Сказать, что изменить")
    await private(bot, "Напиши спокойнее", prompt)
    assert [c.args[0] for c in llm._completion.await_args_list] == ["lisa_choose", "lisa_entry"] * 2
    _, messages, _ = llm._completion.await_args.args
    system = messages[0]["content"]
    assert "correction" in system and "draft" in system and "300" in system
    assert "Эталоны речи Лизы" not in system
    data = json.loads(messages[1]["content"])
    assert data["draft"] == draft.text and data["behavior"] != compose.COMMANDS["free"].behavior
    await click(bot, "Ещё вариант")
    await click(bot, "✓ Будничность")
    assert llm._completion.await_count == 5
    assert llm._completion.await_args.args[1] == original


async def test_send_saved_poem_edit_survives_format_failure_and_restart(bot):
    await bot.active()
    await private(bot, "/send", saved(bot))
    original = await click(bot, "Группа")
    prompt = await click(bot, "Сказать, что изменить")
    llm._completion.side_effect = [
        Completion('{"mask":"artist"}', "stub"),
        Completion("{}", "stub"), Completion("{}", "stub"),
        Completion('{"mask":"plain"}', "stub"),
        Completion('{"text":"  снег\\n    ещё","mood":"тихо"}', "stub"),
    ]
    correction = "Замени только «дождь» на «снег»"
    await private(bot, correction, prompt)
    bot.start()
    mount(bot)
    await private(bot, "/admin")
    await click(bot, "Требуют")
    previous = await click(bot, "Вернуться")
    assert previous.text == original.text
    assert "Настроение ·" not in bot.sent[-2][0].text
    edited = await click(bot, "Повторить правку")
    assert edited.text == "  снег\n    ещё" and bot.sent[-1][1]["entities"][0].type == "pre"
    assert len(bot.rows()) == 1 and "Настроение · Будничность" in bot.sent[-2][0].text
    assert [c.args[0] for c in llm._completion.await_args_list] == [
        "lisa_choose", "lisa_poem", "lisa_poem", "lisa_choose", "lisa_poem",
    ]
    for call in llm._completion.await_args_list:
        messages = call.args[1]
        data = json.loads(messages[1]["content"])
        assert (data["draft"], data["correction"]) == (original.text, correction)
        assert "history" not in data and "Сочини одно маленькое произведение" not in messages[0]["content"]


async def test_editor_cleanup_and_rollback(bot):
    await bot.active()
    book = Publications(bot.store)
    draft = book.create([bot.room])
    draft.text = "Текст черновика"
    book.save(draft)
    path = book._path(draft.id)
    data = path.read_bytes()
    assert draft.text.encode() not in data
    book.save(draft)
    path.write_bytes(data)
    restored = Publications(bot.store)
    assert not restored.items and restored.unavailable == 1
    forget_owner(OWNER)
    assert not book.current(draft)


async def test_diagnostics_use_actual_cost(bot):
    health.record("test", SimpleNamespace(usage=SimpleNamespace(cost=0.25)))
    health.record("test", failure=True)
    health.record("test", SimpleNamespace(usage=SimpleNamespace(cost=0)))
    await private(bot, "/admin")
    state = await click(bot, "Состояние бота")
    assert "0.250000" in state.text and "без цены 1" in state.text and "вызовов 3" in state.text
    llm._completion.assert_not_awaited()


async def test_concurrent_confirmation(bot):
    await bot.active()
    await private(bot, "/send", saved(bot))
    card = await click(bot, "Группа")
    await asyncio.gather(click(bot, "Отправить", card), click(bot, "Отправить", card))
    assert len(bot.rows()) == 2


async def test_retry_only_failed_group(bot):
    await bot.active()
    await bot.join(chat=-701)
    await bot.press(bot.sent[-1][0])
    poem = "Я" * 300
    await private(bot, "/send", saved(bot, poem))
    await click(bot, "Во все")

    def reject_once(chat, text, **values):
        if chat == -701 and text.startswith("Я"):
            bot.bot.send_message.side_effect = bot.send
            raise TelegramBadRequest(method=SendMessage(chat_id=chat, text=text), message="denied")
        return bot.send(chat, text, **values)

    bot.bot.send_message.side_effect = reject_once
    report = await click(bot, "Отправить")
    assert "доставлено" in report.text and "не отправлено" in report.text
    await click(bot, "Повторить неудачные")
    for chat in (CHAT, -701):
        assert "".join(m.text for m, _ in bot.sent if m.chat.id == chat and m.text[0] in "МЯ") == poem
        assert sum("publication" in r for r in bot.store.events(bot.runtime.rooms[chat])) == 1


async def test_broadcast_freezes_on_preview_and_generates_once(bot):
    await bot.active()
    await bot.agree()
    await bot.text("Не для рассылки")
    await private(bot, "/send")
    modes = await click(bot, "Во все")
    await bot.join(chat=-701)
    await bot.press(bot.sent[-1][0])
    await click(bot, "Дневник", modes)
    await click(bot, "Продолжить")
    assert "-701" in bot.sent[-2][0].text
    assert llm._completion.await_count == 2 and "Не для рассылки" not in str(llm._completion.await_args_list)
    await click(bot, "Отправить во все (2)")
    assert [m.chat.id for m, _ in bot.sent if m.chat.id < 0 and m.text == "Ответ Лизы"] == [CHAT, -701]


async def test_topic_choice_across_midnight_and_demotion(bot, monkeypatch):
    await bot.active()
    await bot.agree()
    await bot.text("До полуночи", is_topic_message=True, message_thread_id=83)
    mid = bot.rows()[-1]["ids"][0]
    bot.now += 86400
    await bot.join("member")
    choose_model(monkeypatch, iter([12, 1]))
    await private(bot, "/send")
    await click(bot, "Группа")
    await click(bot, "Стихотворение")
    await click(bot, "После визита")
    await click(bot, "Продолжить")
    await click(bot, "Одному")
    assert llm._completion.await_count == 4
    await click(bot, "Отправить")
    options = next(kw for m, kw in bot.sent if m.chat.id == CHAT and m.text == "А обратный?")
    assert options["reply_parameters"].message_id == mid and options["message_thread_id"] == 83
    assert options["entities"][0].type == "pre"


async def test_invalid_choice_is_not_a_decline(bot, monkeypatch):
    await bot.active()
    await bot.agree()
    await bot.text("Прогулка")
    choose_model(monkeypatch, iter([False, 9876]))
    assert "неверного формата" in (await ask_one(bot)).text
    assert llm._completion.await_count == 2
    await click(bot, "Требуют")
    assert "не готов" in (await click(bot, "Вернуться")).text
    await click(bot, "Отмена")
    assert not Publications(bot.store).items


async def test_owner_leaves_or_lisa_already_spoke(bot, monkeypatch):
    welcome = await bot.active()
    await bot.agree()
    await bot.text("Прогулка")
    choose_model(monkeypatch, iter([1, 1]))
    await ask_one(bot)
    bot.bot.get_chat_member.side_effect = lambda chat, uid: SimpleNamespace(status="left")
    notice = await click(bot, "Ещё вариант")
    assert "не подтверждено" in notice.text
    assert llm._completion.await_count == 3
    await click(bot, "Отменить")
    bot.bot.get_chat_member.side_effect = bot.member
    preview = await ask_one(bot)
    await bot.text("Вторая ветка", parent=welcome)
    assert "уже выступила" in (await click(bot, "Отправить", preview)).text
    assert not any("publication" in row for row in bot.rows())


async def test_recovery_reuses_publication_when_state_lagged(bot):
    await bot.active()
    await private(bot, "/send", saved(bot))
    await click(bot, "Группа")
    save = bot.store.save

    def stop_after_fsync(room):
        if room.seq > 1:
            raise OSError("process stopped")
        save(room)

    bot.store.save = stop_after_fsync
    await click(bot, "Отправить")
    bot.store.save = save
    bot.start()
    mount(bot)
    await private(bot, "/admin")
    await click(bot, "Требуют")
    await click(bot, "Проверить доставку")
    assert "доставлено" in bot.sent[-1][0].text
    assert len(bot.rows()) == bot.room.seq == 2
    assert bot.room.last_lisa == 1
    assert len([m for m, _ in bot.sent if m.chat.id == CHAT]) == 2


async def test_revocation_interrupts_choice_without_second_call(bot, monkeypatch):
    await bot.active()
    consent = await bot.agree()
    await bot.text("Секрет")
    started = asyncio.Event()

    async def delayed(*args):
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(llm, "_completion", AsyncMock(side_effect=delayed))
    task = asyncio.create_task(ask_one(bot))
    await asyncio.wait_for(started.wait(), 2)
    await bot.press(consent, uid=2)
    notice = await asyncio.wait_for(task, 2)
    assert "отменён" in notice.text and "Секрет" not in notice.text
    assert llm._completion.await_count == 1 and not Publications(bot.store).items


async def test_revoke_stops_both_selection_workers(bot, monkeypatch):
    from bot import request_runtime
    from bot.owner.ledger import office

    await bot.active()
    consent = await bot.agree()
    await bot.text("Текст для отмены")
    await private(bot, "/send")
    await click(bot, "Группа")
    for _ in range(3):
        await bot.press(bot.sent[-1][0], index=2)
    menu = await click(bot, "Продолжить")
    entered = asyncio.Event()

    async def blocked(*args):
        if llm._completion.await_count == 2:
            entered.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(llm, "_completion", AsyncMock(side_effect=blocked))
    with request_runtime.defer():
        await click(bot, "Продолжить", menu)
    try:
        await asyncio.wait_for(entered.wait(), 5)
        book = office(bot.bot).publisher.book
        runner, = book.selections.values()
        await bot.press(consent, uid=2)
        await asyncio.gather(runner.task, return_exceptions=True)
        assert not book.items and not book.selections and not Publications(bot.store).items
        assert llm._completion.await_count == 2
    finally:
        await request_runtime.shutdown()


async def test_restart_draft_needs_fresh_preview(bot):
    await bot.active()
    await private(bot, "/send", saved(bot))
    old = await click(bot, "Группа")
    bot.start()
    mount(bot)
    await click(bot, "Отправить", old)
    await private(bot, "/admin")
    await click(bot, "Требуют")
    preview = await click(bot, "Вернуться")
    assert preview.text == old.text and len(bot.rows()) == 1
    await click(bot, "Отправить")
    assert bot.rows()[-1]["text"] == old.text and not Publications(bot.store).items
