"""Мысль вслух не открывает ожидание ответа и не становится фактом о собеседнике."""
import json

import pytest
from pydantic import ValidationError
from test_apples import CHOSEN, QUESTION, REACTION
from test_apples import tg as telegram
from test_owner import bot as owner_bot
from test_owner import click, private

from bot import llm, request_runtime, session, session_log
from bot.devweb.apples import AppleDrafts
from bot.llm_schema import GROUP_SCHEMAS, SCHEMAS
from bot.services import apples, dialogue_memory

tg = telegram
bot = owner_bot
THOUGHT = {"text": "Я уже износила в мечтах две пары туфель.", "mood": "озорство"}
SECOND = {"text": "Я сегодня примерила чужую фамилию. К моему имени она ужасно идёт.", "mood": "радость"}


def test_thought_form_and_voice():
    for table in (SCHEMAS, GROUP_SCHEMAS):
        schema = table["lisa_thought"]
        for item in (THOUGHT, SECOND):
            assert schema.validate_python(item).text == item["text"]
        for bad in (QUESTION, {"text": "Опять？"}, {"text": "Первая. Вторая. Третья."},
                    {"text": "Я\nмечтаю."}, {"text": " "}, {"text": "Я" * 181},
                    {"spans": []}, {"quote": {"text": "туфель"}}):
            with pytest.raises(ValidationError):
                schema.validate_python({**THOUGHT, **bad})
    edition = apples.baseline()
    for voice in (edition, edition.in_wartime()):
        parts = voice.sections("thought")
        assert "Мысль Лизы" in parts and "Вопрос Лизы" not in parts
        assert "без вопросов" in parts["Формат ответа"]
        assert "Эталоны речи" not in parts
    assert THOUGHT["text"] in edition.prompts[apples.THOUGHT_FILE]
    assert edition.prompts[apples.QUESTION_FILE] not in "\n".join(edition.sections("thought").values())


def test_old_studio_adds_thought_once_and_keeps_other_settings(tmp_path):
    path = tmp_path / "trials.json"
    drafts = AppleDrafts(path)
    old = drafts.data
    del old["prompts"][apples.THOUGHT_FILE], old["context_defaults"]["thought"]
    old["context_defaults"]["question"] = []
    old["prompts"][apples.DIALOGUE] = "Моя редакция."
    with drafts.db:
        drafts.db.execute("UPDATE versions SET data=? WHERE id=1", (json.dumps(old),))
    drafts.db.close()
    for _ in range(2):
        drafts = AppleDrafts(path)
        try:
            assert drafts.revision == 2
            assert drafts.edition.defaults("thought") == ["history", "memory", "time", "circumstances"]
            assert drafts.edition.defaults("question") == []
            assert drafts.edition.sections("thought")["Маска"] == "Моя редакция."
            assert [v["id"] for v in drafts.prompt_history(apples.THOUGHT_FILE)] == [2]
        finally:
            drafts.db.close()


@pytest.mark.asyncio
async def test_thought_variants_history_and_question_boundary(tg, stub_completion):
    calls = []
    answers = iter([QUESTION, THOUGHT, SECOND])

    async def generate(task, messages, **kwargs):
        calls.append((task, json.loads(messages[1]["content"])))
        if task == "lisa_choose":
            return CHOSEN
        if task == "lisa_thought":
            return next(answers)
        if task == "lisa_memory":
            return {"items": []}
        return QUESTION if task == "lisa_question" else REACTION

    stub_completion(generate)
    await tg.feed("/muse", uid=tg.uid + 1)
    assert not tg.calls
    await tg.feed("/muse ещё")
    assert "Пришли мне /muse отдельно" in tg.calls[-1].text and not calls
    await tg.feed("/ask")
    await tg.feed(tg.button("write"), tap=1000 + len(tg.calls))
    await tg.feed("/muse")
    assert dialogue_memory.question_for(tg.bot.id)["text"] == QUESTION["text"]
    assert len(calls) == 2
    await tg.feed(tg.button("write"), tap=1000 + len(tg.calls))
    assert [task for task, _ in calls[2:]] == ["lisa_choose", "lisa_thought", "lisa_thought"]
    data = calls[2][1]
    assert data == calls[3][1] == calls[4][1]
    assert "message" not in data and "reply" not in data
    assert data["history"] == [{"role": "assistant", "text": QUESTION["text"]}]
    assert tg.calls[-1].text == THOUGHT["text"]
    mid = 1000 + len(tg.calls)
    await tg.feed("apples:mood:faith", tap=mid)
    await tg.feed("apples:mood:plain", tap=mid)
    assert len(calls) == 6 and calls[-1] == ("lisa_thought", data)
    session.restore_all(only_uid=tg.uid, restore_voice=False)
    assert dialogue_memory.question_for(tg.bot.id) is None
    await tg.feed("Красиво")
    assert calls[-1][1]["history"] == [*data["history"], {"role": "assistant", "text": SECOND["text"]}]
    assert "reply" not in calls[-1][1]
    await tg.feed({"text": "Про туфли", "reply_to_message": {
        "message_id": mid, "date": 10, "chat": {"id": tg.uid, "type": "private"},
    }})
    assert calls[-1][1]["reply"] == {"role": "assistant", "text": THOUGHT["text"]}
    assert [data for task, data in calls if task == "lisa_memory"] == [
        [{"turn": 0, "user": "Красиво", "assistant": REACTION["text"]}]]
    assert not any(e["metadata"].get("ask_event_id") for e in session_log.iter_events())


@pytest.mark.asyncio
async def test_thought_empty_context_and_new_mood(tg, stub_completion):
    results = iter([CHOSEN, THOUGHT, {"mask": "artist"}, SECOND])
    calls = []

    async def generate(task, messages, **kwargs):
        calls.append((task, json.loads(messages[1]["content"])))
        return next(results)

    stub_completion(generate)
    state = request_runtime.load_state()
    request_runtime.bot_state(state, tg.bot.id)["source_overrides"] = {
        "thought": dict.fromkeys(apples.SOURCES, False)}
    request_runtime.save_state(state)
    await tg.feed("/muse")
    await tg.feed(apples.ANOTHER, tap=1000 + len(tg.calls))
    assert calls == [("lisa_choose", {}), ("lisa_thought", {})] * 2
    assert tg.calls[-1].text == SECOND["text"]


@pytest.mark.asyncio
async def test_send_thought_has_no_recipient_and_keeps_form_on_edit(bot):
    await bot.active()
    await bot.agree()
    await bot.text("Гуляю")
    await private(bot, "/send")
    await click(bot, "Группа")
    await click(bot, "Мысль вслух")
    await click(bot, "Продолжить")
    assert [c.args[0] for c in llm._completion.await_args_list] == ["lisa_choose", "lisa_thought"]
    data = json.loads(llm._completion.await_args.args[1][1]["content"])
    assert data["audience"] == "Без адресата" and "reply" not in data
    prompt = await click(bot, "Сказать")
    await private(bot, "Сделай короче", prompt)
    task, messages, _ = llm._completion.await_args.args
    assert task == "lisa_thought" and "без вопросов" in messages[0]["content"]
    assert not any(row.get("publication") for row in bot.rows())
    await click(bot, "Отправить")
    assert bot.rows()[-1]["mode"] == "thought" and not bot.rows()[-1]["parent"]
