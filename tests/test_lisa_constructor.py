"""Сопоставляем именно два входа модели. Формулировку ответа Лизы не фиксируем."""
import json
from itertools import product
from unittest.mock import AsyncMock, Mock

import pytest
from aiohttp.test_utils import TestClient, TestServer

from bot import llm
from bot.devweb.apples import AppleDrafts, create_app
from bot.groups import voice
from bot.groups.state import Room
from bot.services import answer_context, apples
from bot.services.lisa_library import BLOCKS, Line, Use


@pytest.fixture
def edition(monkeypatch):
    current = apples.baseline()
    monkeypatch.setattr(apples, "published", lambda: current)
    return current


@pytest.mark.asyncio
@pytest.mark.parametrize("flags", product((True, False), repeat=3))
async def test_constructor_both_steps_and_manual_choice(edition, flags, monkeypatch):
    enabled = {k for k, on in zip(BLOCKS, flags, strict=True) if on}
    fixed = {"time": {"hour": 9}, "weather": {"condition": "ясно"},
             "history": [{"role": "user", "text": "Сегодня у нас пирог."}]}
    data = {**fixed, **edition.surroundings(enabled)}
    answer = {"text": "Откусила крошечный уголок.", "mood": "Радость"}
    model = AsyncMock(side_effect=[{"mask": "pride"}, answer, answer, {"mask": "isolation"}, answer])
    monkeypatch.setattr(llm, "generate_json", model)
    await apples.generate("weather", context=data)
    await apples.generate("weather", context=data, chosen="pride")
    await apples.generate("reaction", context=data, text="Вчера приходили посетители.")
    assert len(edition.choices()) == 15
    inputs = [call.args[1] for call in model.await_args_list]
    assert inputs[1] == inputs[2]
    for i, (system, user) in enumerate(inputs):
        request = json.loads(user["content"])
        assert request == (data if i < 3 else {**data, "message": "Вчера приходили посетители."})
        assert request.keys() & BLOCKS.keys() == enabled
        for key, prompt in edition.surroundings(BLOCKS).items():
            assert (prompt in user["content"].replace("\\n", "\n")) == (key in enabled)
            assert prompt not in system["content"]
        if "circumstances" not in enabled:
            assert not any(w in system["content"].lower() for w in ("неволя", "неволе", "на волю", "тюрьм", "дирекцией"))
        if i in (1, 2, 4):
            assert "сон, выдумка" in system["content"]
            assert "Не называй города" in system["content"]
    diary = inputs[1][0]["content"]
    assert diary.count(edition.library.items["d:56"].text) == (2 if {"place", "circumstances"} <= enabled else 0)
    assert ("глицинией" in diary) == ("dreams" in enabled)
    assert ("Пошли сухие плечи" in diary) == ("place" in enabled)
    assert ("какая я на ощупь" in diary) == ("circumstances" in enabled)


def test_chat_inherits_each_flag_independently(edition):
    old = {"sources": {"free": ["weather", "time"], "reaction": ["history", "memory", "time", "place"],
                       "poem": [], "question": list(apples.LEGACY_SOURCES["question"])}}
    assert answer_context.overrides(old, "free") == {"place": False}
    assert answer_context.overrides(old, "reaction") == {"place": True}
    assert answer_context.overrides(old, "poem") == {"time": False}
    assert answer_context.overrides(old, "question") == {}
    fresh = {}
    menu = answer_context.editor_state(fresh, "weather")
    answer_context.remember(fresh, menu)
    assert fresh == {"source_overrides": {"free": {}}}
    for expected in (False, True, None):
        answer_context.toggle(menu, "place")
        assert menu["overrides"].get("place") is expected
    edition.context_defaults["free"] = ["place", "dreams"]
    assert answer_context.selected(fresh, "free") == ["place", "dreams"]
    assert answer_context.selected(old, "weather") == ["dreams"]
    answer_context.remember(old, answer_context.editor_state(old, "free"))
    assert "free" not in old["sources"] and "poem" in old["sources"]
    edition.context_defaults["free"] = ["place", "time"]
    assert answer_context.selected(old, "free") == ["time"]
    assert "place" in answer_context.selected(old, "reaction")


def test_selected_feedback_and_its_variant_follow_the_same_switch(edition):
    data = edition.model_dump()
    data["examples"] = [dict(id="feedback-3", task="reaction", mask="apples", input="Ужин?", answer="Устриц!")]
    imported = apples.AppleEdition.model_validate(data)
    assert "Устриц!" in imported.sections("reaction", dialogue=True)["Дополнительные примеры"]
    line = imported.library.items["x:feedback-3"]
    usage = line.uses.pop("extra")
    usage.replaces = "x:feedback-3"
    imported.library.items["v:3"] = Line(text="Одна раковина.", requires=["place"], uses={"extra": usage})
    saved = apples.AppleEdition.model_validate(imported.model_dump())
    assert "Одна раковина." in saved.sections("reaction", dialogue=True)["Дополнительные примеры"]
    assert "Дополнительные примеры" not in saved.sections("reaction", dialogue=True, sources=[])
    data = saved.model_dump()
    data["examples"] = []
    removed = apples.AppleEdition.model_validate(data)
    assert "Дополнительные примеры" not in removed.sections("reaction", dialogue=True)


def test_shared_line_and_local_cue(edition):
    line = edition.library.items["d:10"]
    line.text = "Я сегодня уже дважды ходила за персиками."
    line.uses["dialogue"] = Use(order=31, cue="Пойдём гулять?")
    edition.library.items["s:1"].requires = ["place"]
    diary = edition.sections("free", sources=[])["Эталоны речи"]
    conversation = edition.sections("reaction", dialogue=True, sources=[])["Примеры"]
    assert line.text in diary and "Пойдём гулять?" not in diary
    assert "Пойдём гулять?\n" + line.text in conversation
    assert "Как увлечься одной подробностью" in conversation
    assert edition.library.items["s:1"].text not in conversation
    edition.library.items["s:2"].requires = ["place"]
    assert "Как увлечься одной подробностью" not in edition.sections(
        "reaction", dialogue=True, sources=[])["Примеры"]
    line.uses.pop("diary")
    assert line.text not in edition.sections("free", sources=[])["Эталоны речи"]
    assert line.text in edition.sections("reaction", dialogue=True, sources=[])["Примеры"]


@pytest.mark.asyncio
async def test_variant_preview_publication_and_recovery(tmp_path, edition):
    line = edition.library.items["d:56"]
    original = line.text
    use = line.uses.pop("spite")
    use.replaces = "d:56"
    variant = "Ушла нарядная. Ну хоть бы дождь."
    edition.library.items["v:spite"] = Line(text=variant, requires=[*line.requires, "dreams"], uses={"spite": use})
    line.text = "Уходящим я желаю дождя."
    edition.context_defaults["free"] = list(BLOCKS)
    edited = edition.model_dump()
    async with TestClient(TestServer(create_app("local", tmp_path))) as client:
        await client.post("/api/login", json={"key": "local"})

        async def preview(mood, **kwargs):
            body = dict(edition=edited, task="free", mask="apples", disposition=mood, **kwargs)
            response = await client.post("/api/sections", json=body)
            assert response.status == 200
            return await response.json()

        parts = await preview("spite")
        assert variant in parts["Избранные эталоны"] and variant not in parts["Эталоны речи"]
        assert line.text not in str(parts) and original not in str(parts)
        for sources in ([], ["place"], ["circumstances"], ["place", "circumstances"]):
            parts = await preview("spite", sources=sources)
            assert variant not in str(parts) and line.text not in str(parts)
        parts = await preview("pride")
        assert str(parts).count(line.text) == 2 and variant not in str(parts)
        for key, prompt in edition.surroundings(BLOCKS).items():
            assert (await preview("pride", chooser=True))["Контекст · " + BLOCKS[key]] == prompt
            assert parts.pop("Контекст · " + BLOCKS[key]) == prompt
        assert parts == edition.sections("free", disposition="pride", sources=BLOCKS)
        assert (await client.put("/api/settings", json={"revision": 1, "edition": edited})).status == 200
        release = await (await client.get("/api/publication")).json()
        assert (await client.post("/api/publication", json={"token": release["token"]})).status == 200
    assert apples.load_project(tmp_path / "published" / "apples.json").model_dump() == edited
    async with TestClient(TestServer(create_app("new", tmp_path))) as client:
        await client.post("/api/login", json={"key": "new"})
        previous = (await (await client.get("/api/versions/1")).json())["edition"]
        assert (await (await client.get("/api/versions/2")).json())["edition"] == edited
        assert previous["library"]["items"]["d:56"]["text"] == original
        assert (await client.put("/api/settings", json={"revision": 2, "edition": previous})).status == 200
        restored = await (await client.get("/api/settings")).json()
        assert restored["library"] == previous["library"] and restored["published"] == edited


def test_legacy_library_import_does_not_overwrite_author(tmp_path, edition):
    path = tmp_path / "trial.json"
    drafts = AppleDrafts(path)
    legacy = edition.model_dump(exclude={"library", "context_defaults"})
    legacy["prompts"][apples.PLACE_FILE] = "Авторское место."
    del legacy["prompts"][apples.FILES["dreams"]]
    with drafts.db:
        drafts.db.execute("UPDATE versions SET data=? WHERE id=1", (json.dumps(legacy),))
    drafts.db.close()
    for _ in range(2):
        drafts = AppleDrafts(path)
        assert drafts.revision == 2
        assert drafts.edition.surroundings(["place"]) == {"place": "Авторское место."}
        assert len(drafts.edition.library.selected("diary", BLOCKS)) == 105
        assert drafts.snapshot(1).edition.library == drafts.edition.library
        drafts.db.close()
    drafts = AppleDrafts(path)
    data = drafts.data
    one = data["library"]["items"]["d:56"]["text"]
    two = data["library"]["items"]["d:57"]["text"]
    raw = data["prompts"][apples.EXAMPLES_FILE]
    data["prompts"][apples.EXAMPLES_FILE] = raw.replace(one, "%%%").replace(two, one).replace("%%%", two)
    data["temperatures"]["free"] = 0.7
    drafts.commit(data)
    line = drafts.edition.library.items["d:56"]
    assert line.uses["diary"].order == 57 and "pride" in line.uses and line.text == one
    assert drafts.snapshot(2).edition.library.items["d:56"].uses["diary"].order == 56
    drafts.db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("sources", [[], ["history", "memory", "dreams"], ["history", "time", "place", "weather"]])
async def test_sunday_uses_studio_diary_only(edition, monkeypatch, sources):
    edition.context_defaults["free"] = sources
    private = {"source_overrides": {"free": {"place": False}}}
    assert "place" not in answer_context.selected(private, "free")
    model = AsyncMock(side_effect=[{"mask": "pride"}, {"text": "Муки.", "mood": "Тоска"}])
    weather = AsyncMock(return_value=None)
    monkeypatch.setattr(voice.garden_weather, "current", weather)
    monkeypatch.setattr(llm, "generate_json", model)
    room = Room(-701, "Воскресная беседа", stage="active")
    job = {"kind": "sunday"}
    assert await voice.generate(Mock(), room, job, 1700000000, lambda: True) == "Муки."
    assert job["wartime"] is False
    assert weather.await_count == int("weather" in sources)
    assert model.await_count == 2
    for call in model.await_args_list:
        data = json.loads(call.args[1][1]["content"])
        assert not data.keys() & {"history", "memory", "memories", "reply", "weather"}
        assert data.keys() & BLOCKS.keys() == set(sources) & BLOCKS.keys()
        assert ("time" in data) == ("time" in sources)
