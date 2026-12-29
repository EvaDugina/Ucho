"""Регрессии проверки /send и /admin на изолированном транспорте."""
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram import Dispatcher, Router
from test_groups import CHAT, OWNER, channel, make_rig, user
from test_owner import ask_one, choose_model, click, mount, private, saved

from bot import backup, config, llm, session_log, userctx
from bot.groups.store import Store
from bot.llm_schema import Completion
from bot.owner import compose, health, publications
from bot.owner.publications import Publications
from bot.owner.router import make_router

pytestmark = pytest.mark.asyncio


@pytest.fixture
def rig(tmp_path, monkeypatch):
    rig = make_rig(tmp_path, monkeypatch)
    monkeypatch.setattr(userctx, "VAULT_PATH", tmp_path / "vault")
    monkeypatch.setattr(config, "GROUP_KEYS_PATH", tmp_path / "keys")
    mount(rig)
    return rig


def buttons(message):
    if message.reply_markup:
        return [b.text for row in message.reply_markup.inline_keyboard for b in row]
    return []


async def test_custom_selection_keeps_previous_preview_after_length_error(rig):
    await rig.active()
    await private(rig, "/send")
    menu = await click(rig, "Группа")
    await rig.press(menu, index=2)
    await click(rig, "Продолжить")
    result = await click(rig, "Продолжить")
    prompt = await click(rig, "Прислать свой", result)
    error = await private(rig, "я" * 301, prompt)
    assert "300" in error.text and not any("Отправить" in key for key in buttons(error))
    await click(rig, "Выбрать", result)
    await click(rig, "Отправить")
    assert rig.rows()[-1]["text"] == result.text
    assert llm._completion.await_count == 2


async def card(r):
    await private(r, "/admin")
    await click(r, "Беседы")
    return await click(r, "Группа")


@pytest.mark.parametrize("size", [299, 300, 301, 5200])
async def test_limit_for_source_and_manual_revision(rig, size):
    await rig.active()
    text = "Я" * (size - 3) + "\n я"
    await private(rig, "/send", saved(rig, text))
    panel = await click(rig, "Во все")
    if size > 300:
        assert "300" in panel.text and text not in panel.text
        assert not any(b.startswith("Отправить") for b in buttons(panel))
    else:
        assert panel.text == text
    prompt = await click(rig, "Править текст")
    notice = await private(rig, "А" * 301, prompt)
    assert "301" in notice.text and not any(b.startswith("Отправить") for b in buttons(notice))
    assert len(rig.rows()) == 1
    prompt = await click(rig, "Править текст")
    await private(rig, "Б" * 300, prompt)
    await click(rig, "Отправить")
    assert [row["text"] for row in rig.rows()[1:]] == ["Б" * 300]


async def test_private_quote_never_leaves_dialogue(rig):
    await rig.active()
    source = rig.send(OWNER, "Я тут.")
    with userctx.user_scope(OWNER):
        session_log.append_required(
            session_id="owner", role="assistant", kind="reaction", text=source.text,
            message_id=source.message_id, reply_to_message_id=72,
            metadata={"mode": "reaction", "lisa_mask": "plain",
                      "reply_quote": {"quote": "не для группы", "quote_position": 0}},
        )
    await private(rig, "/send", source)
    preview = await click(rig, "Во все")
    assert preview.text == source.text and "не для группы" not in str(rig.sent)
    await click(rig, "Отправить")
    row = rig.rows()[-1]
    assert row["text"] == source.text and not row["parent"] and "quote_range" not in row
    assert "не для группы" not in str(rig.sent)


@pytest.mark.parametrize("manual", [False, True])
async def test_publication_keeps_only_matching_formatting(rig, manual):
    await rig.active()
    source = rig.send(OWNER, "Мой секрет.")
    marks = [dict(type="spoiler", offset=4, length=6)]
    with userctx.user_scope(OWNER):
        session_log.append_required(session_id="owner", role="assistant", kind="reaction",
                                    text=source.text, message_id=source.message_id,
                                    metadata={"mode": "reaction", "entities": marks, "lisa_mask": "plain"})
    await private(rig, "/send", source)
    panel = await click(rig, "Во все")
    assert panel.text == source.text and rig.sent[-1][1]["entities"][0].type == "spoiler"
    if manual:
        prompt = await click(rig, "Править текст")
        await private(rig, "Уже без тайны.", prompt)
        assert not rig.sent[-1][1]["entities"]
    await click(rig, "Отправить")
    row = rig.rows()[-1]
    assert row["text"] == ("Уже без тайны." if manual else source.text)
    assert row.get("entities", []) == ([] if manual else marks)


async def test_limit_for_generation_and_verbal_correction(rig, monkeypatch):
    await rig.active()
    texts = iter(["Щ" * 301, "Коротко", "И" * 301])

    async def answer(task, messages, temperature):
        if task == "lisa_choose":
            return Completion('{"mask":"plain"}', "stub")
        assert "300" in messages[0]["content"]
        return Completion(json.dumps(dict(text=next(texts), mood="тихо")), "stub")

    monkeypatch.setattr(llm, "_completion", AsyncMock(side_effect=answer))
    await private(rig, "/send")
    await click(rig, "Группа")
    await click(rig, "Стихотворение")
    await click(rig, "Продолжить")
    blocked = await click(rig, "Без адресата")
    assert "301" in blocked.text and not any(b.startswith("Отправить") for b in buttons(blocked))
    await click(rig, "Ещё вариант")
    good = await click(rig, "Щедрость")
    assert good.text == "Коротко"
    prompt = await click(rig, "Сказать")
    blocked = await private(rig, "Расширь", prompt)
    assert "301" in blocked.text and not any(b.startswith("Отправить") for b in buttons(blocked))
    await click(rig, "Отправить", good)
    assert len(rig.rows()) == 1


async def test_disabled_groups_still_isolate_previews_and_owner_edits(rig):
    await rig.active()
    await private(rig, "/send", saved(rig))
    preview = await click(rig, "Группа")
    prompt = await click(rig, "Править текст")
    edit = await rig.text("Личная правка", uid=OWNER, chat=OWNER, parent=prompt)
    for enabled in (True, False):
        rig.dp = Dispatcher()
        rig.dp.include_router(make_router(rig.bot, rig.runtime if enabled else None))
        fallback = Router()
        seen = []

        @fallback.message()
        async def diary(message):
            seen.append(message.text)

        rig.dp.include_router(fallback)
        for parent in (preview, prompt, edit):
            await private(rig, "Не для личной памяти", parent)
        await private(rig, "Обычный разговор")
        assert seen == ["Обычный разговор"]


async def test_earlier_mode_and_exit_buttons_never_regain_authority(rig):
    await rig.active()
    leave = await click(rig, "Покинуть", await card(rig))
    before = await card(rig)
    await click(rig, "Без инициативы", await card(rig))
    await click(rig, "Выйти", leave)
    assert rig.room.stage == "active"
    await click(rig, "Активна", await card(rig))
    await click(rig, "На паузе", before)
    assert rig.room.presence == "active"


async def test_pause_resume_edit_and_restart_keep_other_recipients_only(rig):
    await rig.active()
    await rig.join(chat=-701)
    await rig.press(rig.sent[-1][0])
    await private(rig, "/send", saved(rig))
    preview = await click(rig, "Во все")
    await click(rig, "На паузе", await card(rig))
    await click(rig, "Активна")
    prompt = await click(rig, "Править текст", preview)
    await private(rig, "Новая версия", prompt)
    rig.start()
    mount(rig)
    await private(rig, "/admin")
    await click(rig, "Требуют")
    await click(rig, "Вернуться")
    report = await click(rig, "Отправить во все (1)")
    assert "на паузе" in report.text
    assert [m.chat.id for m, _ in rig.sent if m.chat.id < 0 and m.text == "Новая версия"] == [-701]


@pytest.mark.parametrize("transition", ["pause", "reinvite"])
async def test_rollback_cannot_revive_previously_approved_room(rig, tmp_path, transition):
    await rig.active()
    await rig.agree()
    await private(rig, "/send", saved(rig))
    await click(rig, "Группа")
    snap = backup.create_backup(tmp_path / "vault", tmp_path / "copies")
    if transition == "pause":
        await click(rig, "На паузе", await card(rig))
        await click(rig, "Активна")
    else:
        await rig.join("left")
        await rig.active()
    restored = backup.restore_backup(snap.path, tmp_path / "restored")
    rig.store = Store(1, root=restored, keys=tmp_path / "keys")
    rig.start()
    mount(rig)
    assert "2" in rig.room.grants
    await private(rig, "/admin")
    await click(rig, "Требуют")
    panel = await click(rig, "Вернуться")
    assert not any(b.startswith("Отправить") for b in buttons(panel))
    assert not any(row.get("publication") for row in rig.rows())


async def test_confirm_unknown_during_pause_does_not_send_again(rig):
    await rig.active()
    await private(rig, "/send", saved(rig, "Опубликовано"))
    await click(rig, "Группа")
    rig.fail = True
    panel = await click(rig, "Отправить")
    assert "Закрыть без повтора" not in buttons(panel)
    resolve = await click(rig, "Проверить ·")
    await click(rig, "На паузе", await card(rig))
    report = await click(rig, "Повторить отправку", resolve)
    assert "не подтверждена" in report.text
    check = await click(rig, "Проверить ·")
    assert "Повторить отправку" not in buttons(check)
    assert "доставлено" in (await click(rig, "Уже отправлено")).text
    assert sum(m.chat.id == CHAT and m.text == "Опубликовано" for m, _ in rig.sent) == 1
    assert not Publications(rig.store).items


async def test_commit_failure_preserves_accepted_id_on_restart(rig, monkeypatch):
    await rig.active()
    await rig.agree()
    await rig.text("До Лизы")
    await private(rig, "/send", saved(rig, "Есть подтверждение"))
    await click(rig, "Группа")
    write = publications._write

    def stop_after_confirmed_id(path, data):
        if path.suffix == ".key" and rig.sent[-1][0].chat.id == CHAT:
            raise OSError("остановка после записи ID")
        write(path, data)

    with monkeypatch.context() as patch:
        patch.setattr(publications, "_write", stop_after_confirmed_id)
        await click(rig, "Отправить")
    rig.start()
    mount(rig)
    assert compose.recent(rig.runtime, rig.room, 4096) == []
    assert rig.rows()[-1]["text"] == "Есть подтверждение"
    await private(rig, "/admin")
    await click(rig, "Требуют")
    report = await click(rig, "Проверить доставку")
    assert "доставлено" in report.text and not buttons(report)
    assert sum(m.chat.id == CHAT and m.text == "Есть подтверждение" for m, _ in rig.sent) == 1


async def test_history_choice_is_fixed_until_explicit_refresh(rig):
    await rig.active()
    await rig.agree()
    await rig.text("Скрытая реплика")
    await private(rig, "/send")
    await click(rig, "Группа")
    rig.bot.get_chat_member.side_effect = TimeoutError
    assert "без истории" in (await click(rig, "Задать вопрос")).text
    rig.bot.get_chat_member.side_effect = rig.member
    await click(rig, "Продолжить")
    await click(rig, "Всей компании")
    assert "Скрытая реплика" not in str(llm._completion.await_args_list)


async def test_targets_use_all_topics_but_keep_number_and_reply_thread(rig, monkeypatch):
    await rig.active()
    await rig.agree()
    await rig.agree(3)
    await rig.text("Тоже хочу", is_topic_message=True, message_thread_id=61)
    await rig.text("Тоже хочу", uid=3, is_topic_message=True, message_thread_id=62)
    target = rig.rows()[-1]["ids"][0]
    choose_model(monkeypatch, iter([2]))
    await ask_one(rig)
    await click(rig, "Ещё вариант")
    await click(rig, "Трепет")
    await private(rig, "Короче", await click(rig, "Сказать"))
    original = json.loads(llm._completion.await_args_list[0].args[1][1]["content"])["history"]
    assert original[1]["author"] != original[2]["author"]
    for call in llm._completion.await_args_list:
        data = json.loads(call.args[1][1]["content"])
        assert data["history"] == original
        assert data["history"][0]["role"] == "assistant"
        assert [row.get("number") for row in data["history"]] == [None, 1, 2]
        if call.args[0] != "group_choice":
            assert data["reply_number"] == 2 and data["reply"] == "Тоже хочу"
    await click(rig, "Отправить")
    assert (rig.rows()[-1]["parent"], rig.rows()[-1]["thread"]) == (target, 62)


async def test_late_incoming_event_and_revoke_after_reinvite(rig, monkeypatch):
    await rig.active()
    await rig.agree()
    await rig.text("Доступна")
    choose_model(monkeypatch, iter([1]))
    await ask_one(rig)
    await rig.join("left")
    await rig.active()
    await rig.text("/start g_mine", chat=2)
    await rig.press(rig.sent[-1][0], uid=2)
    assert not list((rig.store.root / "_publications").glob("*.bin"))
    assert not list((rig.store.keys / "_publications" / str(OWNER)).glob("*.key"))
    await rig.agree()
    mid = rig.rows()[-1]["ids"][0]
    for n, stamp in [(mid-1, rig.now), (mid+1, rig.now-2), (mid+2, rig.now+1)]:
        rig.store.append(rig.room, uid=2, at=stamp, ids=[n], text=str(n))
    assert [row["text"] for row in compose.recent(rig.runtime, rig.room, 1000)] == [str(mid+2)]


async def test_history_and_billing_are_separate_by_provider_and_unit(tmp_path, monkeypatch):
    monkeypatch.setattr(userctx, "VAULT_PATH", tmp_path)
    for name, unit in [("Первый", "RUB"), ("Первый", "USD"), ("Второй", "USD")]:
        monkeypatch.setattr(config, "LLM_PROVIDER_NAME", name)
        health.record("same", SimpleNamespace(usage=SimpleNamespace(cost=0.12, currency=unit)))
    monkeypatch.setattr(llm, "_models_for", lambda task: ["same"])
    monkeypatch.setattr(llm._client.chat.completions, "create", AsyncMock(side_effect=asyncio.CancelledError))
    with pytest.raises(asyncio.CancelledError):
        await llm._completion("lisa_question", [], 0.1)
    state = health.summary(None, None)
    assert "прервано 1" in state and state.count("0.120000") == 3
    assert "Первый · same · RUB" in state and "Второй · same · USD" in state


async def test_chat_permission_and_rename_before_confirmation(rig):
    await rig.active("member")
    permissions = SimpleNamespace(can_send_messages=False)
    chat = SimpleNamespace(title=rig.room.title, permissions=permissions)
    rig.bot.get_chat.side_effect = lambda _: chat
    poem = saved(rig)
    await private(rig, "/send", poem)
    assert "Нет бесед" in (await click(rig, "Группа")).text
    permissions.can_send_messages = True
    preview = await click(rig, "Обновить")
    assert preview.text.startswith("  дождь")
    chat.title = "Соседи"
    result = await click(rig, "Отправить")
    assert "название изменилось" in result.text and len(rig.rows()) == 1
    await rig.feed({"message": {"date": rig.now, "message_id": rig.n+1, "chat": channel(CHAT),
                                "from": user(2), "new_chat_title": "Переулок"}})
    assert rig.room.title == "Переулок"
    assert "Переулок" in str(buttons(await private(rig, "/send")))


async def test_same_title_and_simultaneous_previews_and_queue(rig):
    await rig.active()
    await rig.join(chat=-701)
    await rig.press(rig.sent[-1][0])
    for room in rig.runtime.rooms.values():
        room.rename("Друзья")
        rig.store.save(room)
    rig.bot.get_chat.side_effect = lambda _: SimpleNamespace(title="Друзья")
    first = await private(rig, "/send", saved(rig, "Первая"))
    second = await private(rig, "/send", saved(rig, "Вторая"))
    assert len(set(buttons(first))) == 4
    started, resume = asyncio.Event(), asyncio.Event()

    async def delayed(chat, text, **options):
        if text.startswith("Предпросмотр") and "-700" in text:
            started.set()
            await resume.wait()
        return rig.send(chat, text, **options)

    rig.bot.send_message.side_effect = delayed
    task = asyncio.create_task(click(rig, "Друзья · -700", first))
    await asyncio.wait_for(started.wait(), 3)
    await click(rig, "Друзья · -701", second)
    resume.set()
    await asyncio.wait_for(task, 3)
    messages = {m.message_id: m for m, _ in rig.sent}
    for text, chat in [("Первая", CHAT), ("Вторая", -701)]:
        msg, opts = next((m, kw) for m, kw in rig.sent if m.text == text)
        header = messages[opts["reply_parameters"].message_id]
        assert str(chat) in header.text and str(chat) in buttons(msg)[0]
        assert buttons(msg)[0].split("№")[1].split()[0] in header.text
        rig.fail = True
        await click(rig, "Отправить", msg)
    await private(rig, "/admin")
    queue = await click(rig, "Требуют")
    checks = [label for label in buttons(queue) if label.startswith("Проверить доставку")]
    assert len(checks) == len(set(checks)) == 2
    assert all("№" in label and "Готовый ответ" in label for label in checks)


async def test_legacy_partial_delivery_cannot_continue(rig):
    await rig.active()
    book = Publications(rig.store)
    item = book.create([rig.room])
    item.stage = publications.PUBLISHING
    item.text = "У" * 5000
    item.recipients[0].update(ids=[201], status="failed")
    book.save(item)
    rig.start()
    mount(rig)
    await private(rig, "/admin")
    await click(rig, "Требуют")
    report = await click(rig, "Проверить доставку")
    assert "частично доставлено" in report.text and not buttons(report)
    assert len(rig.rows()) == 1 and not any(m.text.startswith("УУУ") for m, _ in rig.sent)
