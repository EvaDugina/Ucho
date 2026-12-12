"""Повтор только сбойного шага, с сохранением принятых данных целиком."""
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot import about, diary, handlers, llm
from bot.errors import LLMFormatError
from bot.llm_schema import Completion


@pytest.mark.asyncio
@pytest.mark.parametrize("raw", ['{"text":', '[]', '{}', '{"text":5}', '{"text":" \\n"}', '{"text":"x","a":NaN}'])
async def test_format_retry_only_changes_instructions(monkeypatch, caplog, raw):
    provider = AsyncMock(side_effect=[
        Completion(raw, "model", "bad-id"),
        Completion('{"text":"  Дословно?\\nЕщё?  ","extra":true}', "model", "ok-id"),
    ])
    monkeypatch.setattr(llm, "_completion", provider)
    result = await llm.diary_json("diary-mirror", {"previous": "Личное"}, page=2)
    assert result == {"text": "  Дословно?\nЕщё?  "}
    first, retry = provider.await_args_list
    assert first.args[0] == retry.args[0] == "diary-mirror"
    assert first.args[1][1:] == retry.args[1][1:]
    assert retry.args[1][0]["content"].startswith(first.args[1][0]["content"])
    assert '"required"' in retry.args[1][0]["content"]
    assert "request_id=bad-id page=2 attempt=1" in caplog.text
    assert "Личное" not in caplog.text


@pytest.mark.asyncio
async def test_bad_format_does_not_start_provider_fallback(monkeypatch, caplog):
    message = SimpleNamespace(content='{"text":"Секретная запись"')
    create = AsyncMock(return_value=SimpleNamespace(choices=[SimpleNamespace(message=message)]))
    monkeypatch.setattr(llm._client.chat.completions, "create", create)
    monkeypatch.setitem(llm._TASK_ROUTES, "mirror", ("first", ("second",)))
    with pytest.raises(LLMFormatError) as caught:
        await llm.diary_json("diary-mirror", {}, page=4)
    assert [call.kwargs["model"] for call in create.await_args_list] == ["first", "first"]
    assert "page=4 attempt=2" in caplog.text
    assert "Секретная" not in caplog.text + caught.value.user_message
    assert not caught.value.billing


@pytest.mark.asyncio
@pytest.mark.parametrize("broken_page", [False, True])
async def test_four_page_mirror_only_retries_bad_page(as_user, monkeypatch, stub_completion, broken_page):
    facts = [{"id": str(n), "topic": "дорога", "detail": "д" * 500, "quote": "Основание"} for n in range(100)]
    assert len(list(diary.chunks([diary.public_fact(f) for f in facts]))) == 4
    monkeypatch.setattr(diary, "entries", lambda: [{"text": "Я медленно дошла до дома."}])
    index = AsyncMock(return_value=(facts, True))
    monkeypatch.setattr(diary, "index", index)
    monkeypatch.setattr(diary.communication, "refresh_for_report", AsyncMock())
    monkeypatch.setattr(diary.about_service, "refresh_profile", AsyncMock(return_value=("", "Профиль", None)))
    draft = {"text": "Я медленно дошла до дома. А дальше?"}
    report = "Я медленно дошла до дома.\n" * 500
    responses = [draft, *([{"text": None}] if broken_page else []), draft, draft, {"text": report}]
    provider = AsyncMock(side_effect=responses)
    stub_completion(provider)
    send = AsyncMock(side_effect=[SimpleNamespace(message_id=n) for n in range(11, 20)])
    message = SimpleNamespace(bot=SimpleNamespace(send_message=send), chat=SimpleNamespace(id=as_user), message_id=10)
    await handlers.cmd_manual_reply(message, SimpleNamespace(command="mirror"))
    index.assert_awaited_once()
    assert provider.await_count == len(responses)
    inputs = [call.args[1][-1]["content"] for call in provider.await_args_list]
    assert len(set(inputs)) == 4
    assert all("Основание" not in user for user in inputs)
    if broken_page:
        assert inputs[1] == inputs[2]
    sent = [call.args[1] for call in send.await_args_list]
    assert all(0 < len(chunk) <= 4000 for chunk in sent)
    assert "".join(sent) == report


@pytest.mark.asyncio
async def test_store_all_deltas_but_bound_reaction_context(as_user, stub_completion):
    deltas = [{"aspect": "values", "summary": "с" * 900, "quote": f"слова {n}" + "ц" * 910,
               "confidence": 1} for n in range(10)]
    provider = AsyncMock(side_effect=[{"personality_delta": deltas}, {"reaction": ""}, {"reaction": "Да?"}])
    stub_completion(provider)
    result = await llm.process_answer("", "Другая запись.", None)
    assert [call.args[0] for call in provider.await_args_list] == ["process", "reaction", "reaction"]
    context = provider.await_args.args[1][-1]["content"]
    assert "слова 0" in context and "слова 9" not in context and "ц" * 801 not in context
    assert result["reaction"] == "Да?"
    about.record_deltas(result["personality_delta"], raw_event_id="row")
    assert [item["quote"] for item in about.pending_deltas()] == [item["quote"] for item in deltas]


@pytest.mark.asyncio
async def test_fact_sizes_and_ids_are_not_checked_against_input(as_user, stub_completion):
    fact = {"kind": "способ", "topic": "т" * 200, "detail": "д" * 1200, "quote": "ц" * 1500}
    link = {"number": 0, "story": "неизвестная", "relation": "изменение"}
    provider = AsyncMock(side_effect=[
        {"facts": [{**fact, "id": "подмена"}] * 10},
        {"links": [{**link, "relation": "вне схемы"}]},
        {"links": [link, {**link, "number": 400}]},
    ])
    stub_completion(provider)
    event = {"text": "Другая запись", "event_id": "row", "ts": "2026-12-10T00:00:00"}
    facts = await diary.extract(event, [{**fact, "story": "история"}])
    assert [call.args[0] for call in provider.await_args_list] == ["diary-entry", "diary-links", "diary-links"]
    assert len(facts) == 10 and facts[0]["story"] == link["story"]
    assert facts[0]["id"] == "row/0" and facts[-1]["quote"] == fact["quote"]
    assert facts[0]["detail"] == fact["detail"]
    context = provider.await_args.args[1][-1]["content"]
    assert json.dumps(fact["detail"], ensure_ascii=False) not in context and "ц" * 1500 not in context
