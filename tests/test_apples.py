"""Новые точки входа. Транспорт подменён, маршрутизация и проверка JSON настоящие."""
import asyncio
import itertools
import json
from copy import deepcopy
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import pytest_asyncio
from aiogram import Bot, Dispatcher
from aiogram.methods import SendMessage, SendPhoto, SetMyCommands
from aiogram.types import Message, Update
from aiohttp.test_utils import TestClient, TestServer

from bot import apple_telegram, llm, request_runtime, session, session_log, users
from bot.devweb.apples import AppleDrafts, create_app
from bot.devweb.generation import preview
from bot.devweb.settings import DEFAULT_MODEL
from bot.errors import LLMFormatError
from bot.lisa_text import sentence_count
from bot.llm_schema import LisaEntry
from bot.services import (
    apples,
    garden_time,
    louvre,
    start_caption,
    waiting_messages,
)

CHOSEN = {"mask": "plain"}
DIARY_MODES = ("reaction", "free", "weather")
POEM = {"mood": "озорство", "text": "  ┌───┐\n  │ я │\n  └───┘\n\n      с̶т̶ы̶д̶н̶о̶ <>& 🍎"}
OBSOLETE = {"mood": "зависть", "form": "direct", "text": "Как тебе везёт!"}
REACTION = {"mood": "восторг", "text": "Надела бы корону."}
OLD_MASK = """О человеческих чувствах ты порой говоришь с нежной старомодной
деликатностью. В быту свободно пользуешься простонародным словцом.
Начинай хоть с середины. Можно назвать точный час венчания
и пропустить имя жениха. Доверь читателю остальное. Если смешно,
сохраняй полную серьёзность. Можешь закончить на самом происшествии."""
ENTRY = {"mood": "каприз", "text": "Нужен кардинал."}
LONG_ENTRY = {"mood": "досада", "text": "Нечего надеть!\nБедствую.\nОпять в одном и том же.\nТуфли протёрла."}


def test_reference_corpus_is_complete_in_every_mode_and_legacy_drafts():
    from bot.services.apples import EXAMPLES_FILE, MASK, MASK_FILE

    edition = apples.baseline()
    grouped = edition.prompts[EXAMPLES_FILE]
    entries = apples.reference_lines(grouped)
    assert len(entries) == len(set(entries)) == 105
    assert grouped.count("## ") == 14
    assert entries[-2:] == [
        "Надела парадные туфли и ходила по ковру на цыпочках. Стыдно сказать, до чего мне с собой весело!",
        "Нашла в подоле засохшую вишнёвую косточку. До самого обеда держала за щекой.",
    ]
    assert "Ревела белугой весь день!" in entries
    assert "Ревела белугой. Весь день!" in entries
    assert "Дождь кончился.\nПошли сухие плечи." in entries
    data = edition.model_dump()
    data["reaction_options"]["examples"] = False
    data["prompts"][EXAMPLES_FILE] = "\n\n".join(entries)
    data["masks"][MASK]["text"] = data["prompts"][MASK_FILE] = OLD_MASK
    restored = apples.AppleEdition.model_validate(data)
    for mode in DIARY_MODES:
        sections = restored.sections(mode)
        prompt = "\n\n".join(sections.values())
        corpus = sections["Эталоны речи"]
        assert prompt.count(corpus) == 1
        assert corpus.count("## ") == 14
        assert apples.reference_lines(corpus.split("\n\n", 1)[1]) == [" ".join(s.split()) for s in entries]
        assert "## Жажда близости и маленькие неприличия\nТолько интонация." in corpus
        assert "## На волю, в гости, на чужую свадьбу\nТолько интонация." in corpus
        assert "Её длину не повторяй" in corpus
        assert "Дождь кончился. Пошли сухие плечи." in corpus
        assert restored.prompts[EXAMPLES_FILE] == grouped
        assert "Все эталонные реплики ниже" in prompt
        assert "без прямого обращения к читателю" in prompt
        assert "Один абзац без переносов строк" in sections["Задача"]
        assert "нет встреч, взаимодействия с людьми и телесной близости" in sections["Задача"]
        assert "чтобы на мне кто-нибудь уснул" not in prompt and "трёх строк" not in prompt
        assert "Пиши, пока обида ещё свежа." not in prompt
        assert "видишь издали" in sections["Личность Лизы"]
        assert "ни одна оброненная вещь до тебя не докатится" in sections["Личность Лизы"]
        assert "## Будничность\n" in sections["Расположение духа"]
        assert "direct" not in prompt and '"form"' not in prompt
        for detail in (
            "неуёмное участие в чужих судьбах", "расточительная щедрость", "пристрастие к вещам",
            "художественное самодурство", "бесцеремонная нежность", "эмоциональная неумеренность",
            "страх перед свободой", "беспорядочность письма", "нежная антикварность", "дворянка",
            "привычки хозяйки", "заключённой", "тюрьмой", "без нарочитых архаизмов и деревенского говора",
            "противоречить себе", "чешутся лопатки", "а с пола видно море!", "сидела весь день.",
        ):
            assert detail in prompt.lower()
    data["prompts"][EXAMPLES_FILE] = data["prompts"][EXAMPLES_FILE].replace(entries[0], "Моя редакция.")
    data["masks"][MASK]["text"] = data["prompts"][MASK_FILE] = "Свой голос."
    custom = apples.AppleEdition.model_validate(data)
    assert custom.masks[MASK].text == "Свой голос."
    assert apples.reference_lines(custom.prompts[EXAMPLES_FILE]) == ["Моя редакция.", *entries[1:]]


def _nine_masks(data):
    data["mood_set"] = "house"
    for key in ("holiday", "gifts", "shade", "spite", "memory", "at_once"):
        del data["prompts"][apples.MOOD_FILES[key]]
        del data["mood_tags"][key]
    del data["prompts"][apples.LANGUAGE_FILE]
    return data


def test_archive_before_two_new_examples_keeps_its_own_selection(tmp_path):
    drafts = AppleDrafts(tmp_path / "trials.json")
    try:
        data = _nine_masks(drafts.data)
        del data["mood_tags"]
        original = apples.reference_lines(data["prompts"][apples.EXAMPLES_FILE])[:103]
        data["prompts"][apples.EXAMPLES_FILE] = "\n\n".join(original)
        drafts.commit(data, "До добавления двух эталонов")
        view = drafts.view()
        assert view["referenceCount"] == 103
        assert view["labels"][apples.EXAMPLES_FILE] == "Эталонные реплики · 103"
        assert view["prompts"][apples.EXAMPLES_FILE].count("## ") == 13
        for mood in ("happiness", "appetite"):
            indices = view["dispositions"][mood]["indices"]
            assert len(indices) == 8
            parts = drafts.edition.sections("free", disposition=mood)
            assert parts["Избранные эталоны"].split("\n\n")[1:] == [
                apples.paragraph(original[n - 1]) for n in indices]
    finally:
        drafts.db.close()


def test_poem_instruction_keeps_all_collections_and_isolated_from_diary():
    edition = apples.baseline()
    edition.speech.update(maximum=1, favorite=["Только для дневника."])
    parts = edition.sections("poem")
    instruction = parts["Визуальная поэзия"]
    original, files = instruction.split("### Папки и файлы")
    assert original.count("```text\n") == 40
    assert files.count("```text\n") == 70
    assert "C:\\ЛИЗА\\ВДВОЁМ\\\n├─ я.txt\n│\n└────────────── ты.txt" in files
    assert "ты.txt          я.txt\n      8 байт\n      тишины" in files
    assert "мне бы хоть маленькое\n\n             м о р е ." in instruction
    assert "и всё это моё!\n(                             )" in instruction
    assert "художественный сбой без заикания" in instruction.lower()
    assert "мне было с̶т̶ы̶д̶н̶о̶ хорошо." in instruction
    assert "я вернула ей весь жемчуг.\n\nоооооооооооооооо\n\n\n                       о" in instruction
    assert "он          я          она" in instruction
    assert "Речь" not in parts and "Один абзац" not in str(parts)
    for mode in DIARY_MODES:
        diary = str(edition.sections(mode))
        assert "Визуальная поэзия" not in diary and "8 байт" not in diary


@pytest.mark.parametrize("has_old_poem", [False, True])
def test_old_publication_adds_poem_without_overwriting_edits(tmp_path, has_old_poem):
    old = apples.baseline().model_dump()
    if has_old_poem:
        old["prompts"][apples.POEM_FILE] = old["prompts"][apples.POEM_FILE].split("### Папки и файлы")[0]
    else:
        del old["prompts"][apples.POEM_FILE]
    old["prompts"]["apples/free.md"] = "Моя прежняя инструкция."
    publication = tmp_path / "apples.json"
    publication.write_text(json.dumps(old), encoding="utf-8")
    upgraded = apples.load_project(publication)
    assert upgraded.prompts["apples/free.md"] == "Моя прежняя инструкция."
    assert upgraded.prompts[apples.POEM_FILE] == apples.baseline().prompts[apples.POEM_FILE]
    path = tmp_path / "drafts.json"
    drafts = AppleDrafts(path, publication)
    with drafts.db:
        drafts.db.execute("UPDATE versions SET data=? WHERE id=1", (json.dumps(old),))
    drafts.db.close()
    drafts = AppleDrafts(path, publication)
    try:
        assert drafts.revision == 2 and drafts.edition.prompts == upgraded.prompts
        drafts.save({"path": apples.POEM_FILE, "text": "Мой лист.\n\n      о", "temperature": 0.7})
        assert drafts.edition.sections("poem")["Визуальная поэзия"] == "Мой лист.\n\n      о"
        assert drafts.edition.temperature("poem", apples.MASK, 0.85) == 0.7
        assert "Мой лист." not in str(drafts.edition.sections("free"))
        with pytest.raises(ValueError):
            drafts.save({"path": apples.POEM_FILE, "text": "  ", "temperature": 0.8})
    finally:
        drafts.db.close()
    restored = AppleDrafts(path, publication)
    try:
        assert restored.revision == 3
        assert restored.edition.sections("poem")["Визуальная поэзия"] == "Мой лист.\n\n      о"
    finally:
        restored.db.close()


def test_mood_prompts_and_anchors():
    edition = apples.baseline()
    assert edition.mood_set == "letters"
    assert len(apples.MOODS) == 15
    assert [mood[0] for mood in edition.moods.values()] == [
        "Прихоть", "Искушение", "Озорство", "Тоска", "Счастье", "Зависть", "Жажда", "Вера",
        "Будничность", "Услада", "Щедрость", "Наваждение", "Злорадство", "Трепет", "Сумятица",
    ]
    assert sum(map(len, edition.mood_tags.values())) == 102
    assert len(set(edition.prompts[path] for path in apples.MOOD_FILES.values())) == 15
    assert {k: apples.MOODS[k][2] for k in list(apples.MOODS)[9:]} == {
        "holiday": (20, 23, 28, 60, 61, 64, 104, 105),
        "gifts": (23, 30, 62, 68, 70, 78, 85, 101),
        "shade": (9, 11, 15, 36, 39, 54, 69, 95),
        "spite": (1, 56, 67, 77, 79, 91, 93, 94),
        "memory": (10, 12, 41, 44, 49, 54, 55, 60, 63, 65, 105),
        "at_once": (35, 36, 39, 45, 53, 54, 55, 69, 73, 79),
    }
    entries = apples.reference_lines(edition.prompts[apples.EXAMPLES_FILE])
    for k, (name, _, chosen) in apples.MOODS.items():
        choices = tuple(edition.choices(k))
        schema = apples._choice_schema(choices).json_schema()["properties"]["mask"]
        assert set(schema["enum"]) == set(apples.MOODS) - {k}
        for mode in apples.MODES:
            listing = edition.chooser(mode)["Доступные маски"].splitlines()
            line, = [line for line in listing if line.startswith(f"{k} — {name}.")]
            assert ", ".join(edition.mood_tags[k]) in line
            assert edition.chooser(mode, k)["Доступные маски"].splitlines() == [s for s in listing if s != line]
            parts = edition.sections(mode, disposition=k)
            assert name in parts["Расположение духа"]
            system = "\n\n".join(parts.values())
            assert [p for p in apples.MOOD_FILES.values() if edition.prompts[p].strip() in system] == [
                apples.MOOD_FILES[k]]
            if mode == "poem":
                assert parts["Визуальная поэзия"] == edition.prompts[apples.POEM_FILE].strip()
                assert not {"Язык и пунктуация", "Эталоны речи", "Избранные эталоны"} & parts.keys()
                continue
            assert parts["Язык и пунктуация"] == edition.prompts[apples.LANGUAGE_FILE].strip()
            assert list(parts)[-2:] == ["Эталоны речи", "Избранные эталоны"]
            assert apples.reference_lines(parts["Эталоны речи"].split("\n\n", 1)[1]) == [
                apples.paragraph(entry) for entry in entries]
            assert parts["Избранные эталоны"].split("\n\n")[1:] == [
                apples.paragraph(entries[n-1]) for n in chosen]

    isolation = edition.sections("reaction", disposition="isolation")
    assert "Сегодня стекло запотело с моей стороны." in isolation["Эталоны речи"]
    assert "К обеду должна была черешня поспеть." in isolation["Избранные эталоны"]
    assert entries[58-1] in isolation["Избранные эталоны"]
    assert entries[66-1] in edition.sections("free", disposition="romance")["Избранные эталоны"]
    assert entries[37-1] in edition.sections("weather", disposition="happiness")["Избранные эталоны"]
    assert entries[104-1] in edition.sections("free", disposition="happiness")["Избранные эталоны"]
    assert entries[105-1] in edition.sections("free", disposition="appetite")["Избранные эталоны"]


def test_language_applies_even_without_optional_speech_rules():
    edition = apples.baseline()
    edition.speech.update(dash="часто", dots="часто", favorite=["Дорогая моя."])
    edition.masks[apples.MASK].speech.update(emoji="часто")
    for enabled in (True, False):
        edition.speech_enabled = enabled
        for mode in DIARY_MODES:
            parts = edition.sections(mode)
            rules = parts["Язык и пунктуация"]
            assert "без сокращений" in rules and "сленга" in rules
            assert "Запятую, точку, восклицательный и вопросительный знаки" in rules
            assert "Не пользуйся многоточиями" in rules
            assert ("Дорогая моя." in parts.get("Речь", "")) == enabled
            assert "часто" not in parts.get("Речь", "")
            assert "Живу в испуге и радости, что живу…" in parts["Эталоны речи"]


def test_diary_has_no_museum_description_outside_the_examples():
    edition = apples.baseline()
    for mode in apples.MODES:
        chooser = "\n".join(edition.chooser(mode).values())
        for key in apples.MOODS:
            parts = edition.sections(mode, disposition=key)
            parts.pop("Эталоны речи", None)
            parts.pop("Избранные эталоны", None)
            instructions = "\n".join([chooser, *parts.values()]).lower()
            for word in ("лувр", "джоконд", "музе", "пуленепробиваем", "веронезе", "простонародность"):
                assert word not in instructions


@pytest.mark.parametrize("mode", apples.MODES)
def test_tags_change_only_the_available_choice(mode):
    original = apples.baseline()
    changed = apples.baseline()
    changed.mood_tags["pride"].append("соперничество")
    assert "соперничество" in changed.chooser(mode)["Доступные маски"]
    assert changed.chooser(mode, "pride") == original.chooser(mode, "pride")
    for key in original.moods:
        assert changed.sections(mode, disposition=key) == original.sections(mode, disposition=key)


@pytest.mark.parametrize("tags", [{}, {"pride": []}, {"other": ["смятение"]},
                                   {"pride": ["   "]}, {"pride": ["зависть\nрадость"]}])
def test_invalid_tag_lists_are_rejected(tags):
    data = apples.baseline().model_dump()
    data["mood_tags"] = {**data["mood_tags"], **tags} if tags else {}
    with pytest.raises(ValueError, match="теги"):
        apples.AppleEdition.model_validate(data)


def test_old_publication_and_draft_get_tags_once(tmp_path):
    path = tmp_path / "trials.json"
    publication = tmp_path / "apples.json"
    drafts = AppleDrafts(path, publication)
    old = drafts.data
    del old["mood_tags"]
    old["prompts"][apples.MOOD_FILES["pride"]] = "Мой текст об уязвлённой гордости."
    old["prompts"][apples.CHOOSER] = "Собственная инструкция выбора."
    publication.write_text(json.dumps(old), encoding="utf-8")
    with drafts.db:
        drafts.db.execute("UPDATE versions SET data=? WHERE id=1", (json.dumps(old),))
    drafts.record("report", {"revision": 1, "status": "готово"})
    drafts.db.close()

    for _ in range(2):
        drafts = AppleDrafts(path, publication)
        try:
            assert drafts.revision == 2 and drafts.preview()["report"] is None
            assert drafts.data == drafts.project() == drafts.snapshot(1).edition.model_dump()
            assert drafts.edition.prompts == old["prompts"]
            assert "Зависть" in drafts.edition.chooser("free")["Доступные маски"]
            assert drafts.edition.mood_tags == apples.baseline().mood_tags
            assert json.loads(drafts.db.execute("SELECT data FROM versions WHERE id=1").fetchone()[0]) == old
        finally:
            drafts.db.close()
    assert json.loads(publication.read_text(encoding="utf-8")) == old


def test_place_upgrade_preserves_original_versions_and_edits(tmp_path):
    path = tmp_path / "trials.json"
    drafts = AppleDrafts(path)
    original = drafts.data
    original["prompts"].pop(apples.PLACE_FILE)
    original["prompts"]["apples/free.md"] = "Моя инструкция."
    with drafts.db:
        drafts.db.execute("UPDATE versions SET data=? WHERE id=1", (json.dumps(original),))
    drafts.db.close()
    drafts = AppleDrafts(path)
    assert drafts.revision == 2
    assert [item["id"] for item in drafts.prompt_history(apples.PLACE_FILE)] == [2]
    assert drafts.edition.prompts["apples/free.md"] == "Моя инструкция."
    edited = drafts.data
    edited["prompts"][apples.PLACE_FILE] = "Моя Венеция."
    drafts.commit(edited)
    drafts.db.close()
    drafts = AppleDrafts(path)
    try:
        assert drafts.revision == 3 and drafts.edition.prompts[apples.PLACE_FILE] == "Моя Венеция."
        assert [item["id"] for item in drafts.prompt_history(apples.PLACE_FILE)] == [3, 2]
        assert json.loads(drafts.db.execute("SELECT data FROM versions WHERE id=1").fetchone()[0]) == original
    finally:
        drafts.db.close()


def test_time_upgrade_keeps_custom_edits_and_old_report(tmp_path):
    path = tmp_path / "trials.json"
    drafts = AppleDrafts(path)
    original = drafts.data
    del original["mood_tags"]
    original["prompts"]["apples/weather.md"] = (
        "Дай времени года, местному часу, свету и погоде повлиять на то, чем ты сегодня занята. "
        "В дневнике от них может остаться одно ощущение или прихоть. Обойдись без прогнозов, "
        "сводок и догадок о месте жительства читателя."
    )
    original["prompts"][apples.CHOOSER] = "Выбор владельца."
    with drafts.db:
        drafts.db.execute("UPDATE versions SET data=? WHERE id=1", (json.dumps(original),))
    drafts.record("report", {"revision": 1, "status": "готово"})
    drafts.db.close()
    for _ in range(2):
        drafts = AppleDrafts(path)
        try:
            assert drafts.revision == 2 and drafts.preview()["report"] is None
            assert drafts.records("report")[0]["revision"] == 1
            assert drafts.edition.prompts[apples.CHOOSER] == "Выбор владельца."
            assert drafts.edition.mood_tags == apples.baseline().mood_tags
            assert "местному часу" not in drafts.edition.prompts["apples/weather.md"]
            assert json.loads(drafts.db.execute("SELECT data FROM versions WHERE id=1").fetchone()[0]) == original
        finally:
            drafts.db.close()


def test_mood_selection_and_examples_belong_to_the_saved_version(tmp_path):
    path = tmp_path / "trials.json"
    drafts = AppleDrafts(path)
    previous = _nine_masks(drafts.data)
    previous.pop("mood_set")
    previous.pop("mood_tags")
    previous["prompts"][apples.CHOOSER] = "Старая инструкция выбора."
    with drafts.db:
        drafts.db.execute("UPDATE versions SET data=? WHERE id=1", (json.dumps(previous),))
    drafts.db.close()

    drafts = AppleDrafts(path)
    old = drafts.edition
    assert old.mood_tags.keys() == old.moods.keys() and len(old.mood_tags) == 9
    assert old.moods["pride"][0] == "Зависть"
    assert drafts.view()["dispositions"]["romance"]["indices"][0] == 68
    assert "незаконченные дела" in old.chooser("free")["Доступные маски"]
    drafts.commit(drafts.project(), "Пятнадцать настроений")
    drafts.db.close()

    drafts = AppleDrafts(path)
    assert drafts.revision == 3
    assert drafts.view()["dispositions"]["romance"]["indices"][0] == 66
    assert "бессонница" in drafts.edition.chooser("free")["Доступные маски"]
    restored = drafts.snapshot(1).edition
    assert restored.chooser("free") == old.chooser("free")
    before = old.sections("reaction", disposition="romance")
    assert restored.sections("reaction", disposition="romance") == before
    after = drafts.edition.sections("reaction", disposition="romance")
    assert before["Эталоны речи"] == after["Эталоны речи"]
    assert "Как я жила!" in before["Избранные эталоны"] and "Как я жила!" not in after["Избранные эталоны"]
    drafts.db.close()


@pytest.mark.asyncio
async def test_house_snapshot_keeps_nine_choices_and_its_speech(tmp_path, stub_completion, monkeypatch):
    drafts = AppleDrafts(tmp_path / "trials.json")
    try:
        data = _nine_masks(drafts.data)
        data["speech"]["dots"] = "редко"
        drafts.commit(data, "Маленькие удовольствия")
        house = drafts.edition
        view = drafts.view()
        assert view["referenceCount"] == 105 and len(view["dispositions"]) == 9
        assert "dots" in view["fields"] and "Многоточия — редко" in house.sections("free")["Речь"]
        assert apples.LANGUAGE_FILE not in view["labels"]
        assert apples.MOOD_FILES["shade"] not in view["shared"]["Запись"]
        assert "Язык и пунктуация" not in house.sections("weather")
        assert "Наваждение" not in house.chooser("reaction")["Доступные маски"]
        with pytest.raises(ValueError):
            house.sections("free", disposition="shade")
        monkeypatch.setattr(apples, "published", lambda: house)
        rows = apple_telegram.variant_buttons("artist").inline_keyboard
        assert [len(row) for row in rows] == [1, 3, 3, 3]
        model = AsyncMock(side_effect=[{"mask": "shade"}, CHOSEN, ENTRY])
        stub_completion(model)
        assert (await apples.generate("free", day_part="утро"))["mask"] == "plain"
        assert model.await_count == 3
        drafts.commit(apples.baseline().model_dump(), "Письма")
        assert len(drafts.view()["dispositions"]) == 15
        assert drafts.snapshot(2).edition.model_dump() == data
        assert [v["id"] for v in drafts.prompt_history(apples.MOOD_FILES["shade"])] == [1]
    finally:
        drafts.db.close()


def test_upgrade_studio_keeps_edits_and_original_version(tmp_path):
    path = tmp_path / "trials.json"
    drafts = AppleDrafts(path)
    previous = _nine_masks(drafts.data)
    previous.pop("mood_set")
    for name in apples.MOOD_LABELS.keys() & previous["prompts"].keys():
        previous["prompts"].pop(name)
    previous["prompts"]["core/lisa.md"] = "Характер в моей редакции."
    previous["prompts"][apples.MASK_FILE] = previous["masks"]["apples"]["text"] = OLD_MASK
    previous["traits"]["challenge"] = 5
    previous["speech"]["advice"] = "допустимы"
    previous["speech"].update(minimum=4, maximum=8)
    previous["masks"]["apples"]["speech"] = {"maximum": 6}
    with drafts.db:
        drafts.db.execute("UPDATE versions SET data=? WHERE id=1", (json.dumps(previous),))
    drafts.db.close()

    for _ in range(2):
        drafts = AppleDrafts(path)
        assert drafts.revision == 2
        assert len(drafts.edition.moods) == 9 and apples.CHOOSER in drafts.edition.prompts
        assert json.loads(drafts.db.execute("SELECT data FROM versions WHERE id=1").fetchone()[0]) == previous
        assert drafts.edition.masks["apples"].text == apples.baseline().prompts[apples.MASK_FILE]
        assert drafts.edition.prompts["core/lisa.md"] == "Характер в моей редакции."
        assert drafts.edition.speech == {"advice": "допустимы", "minimum": 2, "maximum": 3}
        assert drafts.edition.masks["apples"].speech == {"maximum": 3}
        parts = drafts.edition.sections("reaction")
        assert "по-своему" in parts["Характер"] and "советы — допустимы" not in str(parts)
        drafts.db.close()


@pytest.mark.asyncio
async def test_all_examples_for_each_request_and_format_retry(stub_completion):
    apples.validate_prompts()
    model = AsyncMock(side_effect=[CHOSEN, OBSOLETE, REACTION, CHOSEN, {}, {}])
    stub_completion(model)
    result = await apples.generate("reaction", text="В парке", day_part="утро")
    assert result == {**REACTION, **CHOSEN}
    assert model.await_count == 3
    with pytest.raises(LLMFormatError):
        await apples.generate("free", day_part="ночь")
    assert model.await_count == 6
    for i, call in enumerate(model.await_args_list):
        system, data = call.args[1]
        contains_corpus = apples.reference_prompt(apples._source(apples.EXAMPLES_FILE)) in system["content"]
        assert contains_corpus == (i not in {0, 3})
        assert json.loads(data["content"]) == ({"message": "В парке", "day_part": "утро"}
                                               if i < 3 else {"day_part": "ночь"})
    for mode, kwargs in [("free", {"text": "ввод"}), ("reaction", {}), ("weather", {}), ("other", {})]:
        with pytest.raises(ValueError):
            await apples.generate(mode, day_part="день", **kwargs)


@pytest.mark.parametrize("raw,expected,count", [
    (" Бедствую! ", "Бедствую!", 1),
    ("Сегодня…\r\n\r\n  Кто?! \t Я.", "Сегодня… Кто?! Я.", 3),
    ("Слышала А. С. Пушкина.\nКаков!", "Слышала А. С. Пушкина. Каков!", 2),
    ("Я, т. е. моя тень.\u2028Какой нос!", "Я, т. е. моя тень. Какой нос!", 2),
    ("Уже 3.15.\nИ что?!", "Уже 3.15. И что?!", 2),
    ("Болит... и ладно.", "Болит... и ладно.", 1),
    ("Легла на пол. И уснула.", "Легла на пол. И уснула.", 2),
])
def test_diary_paragraph_and_preview(raw, expected, count):
    entry = {**ENTRY, "text": raw}
    assert LisaEntry.model_validate(entry).text == expected
    assert sentence_count(expected) == count
    for task in ("lisa_entry", "lisa_reaction"):
        assert preview(task, json.dumps(entry)) == expected
        assert preview(task, json.dumps(LONG_ENTRY)[:-2]) == ""
        assert preview(task, json.dumps(LONG_ENTRY)) == ""


@pytest.mark.parametrize("text", ["Села на пол. Уснула. Опять. Болит.", "Я. Я. Я. Я.", "Что? где? когда? зачем?"])
def test_four_short_sentences_never_reach_preview(text):
    assert sentence_count(text) == 4
    assert preview("lisa_reaction", json.dumps({**ENTRY, "text": text})) == ""


@pytest.mark.asyncio
@pytest.mark.parametrize("mode,kwargs", [
    ("reaction", {"text": "Не знаю, что надеть."}), ("free", {}), ("weather", {"weather": {"season": "зима"}}),
])
async def test_long_entry_retries_with_shorter_request(mode, kwargs, stub_completion):
    model = AsyncMock(side_effect=[CHOSEN, LONG_ENTRY, {**ENTRY, "text": "Опять в шёлке.\nДо чего надоело!"}])
    stub_completion(model)
    reply = await apples.generate(mode, day_part="вечер", **kwargs)
    assert reply == {**CHOSEN, **ENTRY, "text": "Опять в шёлке. До чего надоело!"}
    assert [c.args[0] for c in model.await_args_list].count(apples.CHOOSE_TASK) == 1
    first, retry = [call.args[1] for call in model.await_args_list[1:]]
    assert first[1:] == retry[1:]
    assert "Напиши короче" in retry[0]["content"] and LONG_ENTRY["text"] not in str(retry)


@pytest.mark.parametrize("lat,month,expected", [(59, 12, "зима"), (-33, 12, "лето"),
                                                (30, 3, "весна"), (-30, 3, "осень")])
def test_local_season_and_privacy(monkeypatch, lat, month, expected):
    monkeypatch.setattr(louvre, "CITY", louvre.City("Сад", lat, 42.123456, "UTC"))
    data = garden_time.snapshot(datetime(2026, month, 1, 0, 15, tzinfo=UTC))
    assert data["time"]["season"] == expected and data["time"]["minute"] == 15
    assert "longitude" not in str(data) and "latitude" not in str(data)


@pytest_asyncio.fixture
async def tg(as_user, monkeypatch):
    await request_runtime.shutdown()
    monkeypatch.setattr(users, "is_allowed", lambda uid: uid == as_user)
    calls = []
    counter = itertools.count(1)

    async def transport(bot, method, **kwargs):
        if isinstance(method, SendMessage):
            calls.append(method)
            return Message.model_validate({
                "message_id": 1000 + len(calls), "date": 10,
                "chat": {"id": as_user, "type": "private"}, "text": method.text,
            }).as_(bot)
        return True

    bot = Bot("1:local", session=AsyncMock(side_effect=transport))
    dp = apple_telegram.router.parent_router
    if not dp:
        dp = Dispatcher()
        dp.include_router(apple_telegram.router)

    async def feed(text, *, uid=as_user, tap=None):
        n = next(counter)
        author = {"id": uid, "first_name": "Читатель", "is_bot": False}
        msg = {"chat": {"id": uid, "type": "private"}, "message_id": tap or n, "date": 10}
        if tap:
            data = {"callback_query": {"id": str(n), "chat_instance": "demo", "data": text,
                                       "from": author, "message": {**msg, "text": "Ответ"}}}
        else:
            data = {"message": {**msg, "from": author, **({"text": text} if isinstance(text, str) else text)}}
        await dp.feed_update(bot, Update.model_validate({"update_id": n, **data}))

    yield SimpleNamespace(feed=feed, bot=bot, calls=calls, uid=as_user)
    await request_runtime.shutdown()


@pytest.mark.asyncio
async def test_poem_preserves_layout_and_allows_only_another(tg, stub_completion, weather_http):
    second = {"text": "Одна. Две. Три.\n\n    Четыре.", "mood": "радость"}
    model = AsyncMock(side_effect=[CHOSEN, {"text": "Нет настроения"}, POEM, {"mask": "faith"}, second])
    stub_completion(model)
    await tg.feed("/poem", uid=tg.uid + 1)
    assert not tg.calls
    await tg.feed("/poem жемчуг")
    assert "без дополнительного текста" in tg.calls[-1].text
    model.assert_not_awaited()
    await tg.feed("/poem")
    assert [call.args[0] for call in model.await_args_list] == ["lisa_choose", "lisa_poem", "lisa_poem"]
    for call in model.await_args_list:
        assert set(json.loads(call.args[1][1]["content"])) == {"day_part"}
    sent = tg.calls[-1]
    assert sent.text == POEM["text"] and sent.parse_mode is None
    entity, = sent.entities
    assert (entity.type, entity.offset, entity.length) == ("pre", 0, len(sent.text.encode("utf-16-le")) // 2)
    [[button]] = sent.reply_markup.inline_keyboard
    assert (button.text, button.callback_data) == ("Ещё", apples.ANOTHER)
    mid = 1000 + len(tg.calls)
    await tg.feed("apples:mood:faith", tap=mid)
    assert model.await_count == 3
    await tg.feed(apples.ANOTHER, tap=mid)
    assert model.await_count == 5 and tg.calls[-1].text == second["text"]
    assert tg.calls[-1].reply_markup == sent.reply_markup
    assert not weather_http.get.called
    events = session_log.session_events(session.get().id)
    assert [e["text"] for e in events] == [POEM["text"], second["text"]]
    assert all(e["metadata"]["mode"] == "poem" for e in events)
    assert events[-1]["metadata"]["variant_of"] == events[0]["event_id"]


@pytest.mark.asyncio
async def test_pebble_only_sends_text_to_private_owner(tg, stub_completion):
    model = AsyncMock()
    stub_completion(model)
    await tg.feed("/pebble", uid=tg.uid + 1)
    await tg.feed({"text": "/pebble", "chat": {"id": -1, "type": "group"}})
    tg.bot.session.assert_not_awaited()

    await tg.feed("/pebble")
    tg.bot.session.assert_awaited_once()
    reply, = tg.calls
    assert reply.chat_id == tg.uid and reply.text == "Больно." and reply.reply_markup is None
    model.assert_not_awaited()


@pytest.mark.asyncio
async def test_start_excludes_only_last_sent_caption(tg, stub_completion, monkeypatch):
    model = AsyncMock()
    stub_completion(model)
    sequence = [5, 11, 5, 1, 2, 3, 8, 1]
    draw = Mock(side_effect=sequence)
    monkeypatch.setattr(start_caption, "choice", draw)
    await tg.feed("/start", uid=tg.uid + 1)
    tg.bot.session.assert_not_awaited()

    previous = None
    for number in sequence:
        await tg.feed("/start")
        candidates, = draw.call_args.args
        assert sorted(candidates) == sorted({1, 2, 3, 5, 8, 11} - {previous})
        menu, photo = [call.args[1] for call in tg.bot.session.await_args_list]
        assert isinstance(menu, SetMyCommands) and menu.commands == apple_telegram.BOT_COMMANDS
        assert isinstance(photo, SendPhoto) and photo.chat_id == tg.uid
        assert photo.has_spoiler and photo.photo.filename == "start-mirror.jpg"
        assert photo.caption == start_caption.CAPTIONS[number]
        assert photo.parse_mode is None and photo.reply_markup is None
        entity, = photo.caption_entities
        assert (entity.type, entity.offset, entity.length) == ("pre", 0, len(photo.caption.encode("utf-16-le")) // 2)
        previous = number
        tg.bot.session.reset_mock()
    assert draw.call_count == len(sequence)
    assert not session_log.iter_events()
    model.assert_not_awaited()


@pytest.mark.asyncio
async def test_start_keeps_last_success_on_failure_and_cancellation(tg, monkeypatch):
    monkeypatch.setattr(start_caption, "choice", min)
    await tg.feed("/start")
    await request_runtime.shutdown()
    assert start_caption.choose(tg.bot.id)[0] == 2
    assert start_caption.choose(tg.bot.id + 1)[0] == 1

    started = asyncio.Event()
    photos = []

    async def transport(bot, method, **kwargs):
        if isinstance(method, SendPhoto):
            photos.append(method.caption)
            if len(photos) == 1:
                raise OSError("Ошибка отправки фото")
            if len(photos) == 2:
                started.set()
                await asyncio.Event().wait()
        return True

    tg.bot.session.side_effect = transport
    await tg.feed("/start")
    async with asyncio.timeout(3):
        pending = asyncio.create_task(tg.feed("/start"))
        await started.wait()
        await tg.feed("/start")
        await pending
    assert photos == [start_caption.CAPTIONS[2]] * 3
    assert start_caption.choose(tg.bot.id)[0] == 1


@pytest.mark.asyncio
async def test_start_superseded_during_menu_does_not_send_photo(tg):
    started = asyncio.Event()

    async def delayed(bot, method, **kwargs):
        if isinstance(method, SetMyCommands) and not started.is_set():
            started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                # Telegram успел подтвердить обновление меню после отмены команды.
                return True
        return True

    tg.bot.session.side_effect = delayed
    async with asyncio.timeout(3):
        pending = asyncio.create_task(tg.feed("/start"))
        await started.wait()
        await tg.feed("/start")
        await pending
    assert [type(c.args[1]) for c in tg.bot.session.await_args_list] == [SetMyCommands, SetMyCommands, SendPhoto]


@pytest.mark.asyncio
async def test_pebble_in_telegram_hints(tg):
    await tg.feed("/unknown")
    assert "/pebble" in tg.calls[-1].text


@pytest.mark.asyncio
async def test_owner_single_reaction_stale_buttons_and_no_history(tg, stub_completion, weather_http, monkeypatch):
    monkeypatch.setattr(garden_time, "current", lambda: "утро")
    steps = []

    async def answer(task, messages, **_):
        if task == apples.CHOOSE_TASK:
            assert session_log.session_events(session.get().id)[-1]["role"] == "user"
            return CHOSEN
        steps.append((task, json.loads(messages[1]["content"])))
        if task == "lisa_reaction":
            assert session_log.session_events(session.get().id)[-1]["text"] == steps[-1][1]["message"]
        return REACTION

    stub_completion(answer)
    await tg.feed("Посторонний", uid=tg.uid + 1)
    await tg.feed("/ask")
    await tg.feed("/dnevnik")
    await tg.feed("/mirror")
    assert not steps and not session_log.iter_events()
    await tg.feed("Первая")
    assert tg.calls[-1].text == REACTION["text"]
    mid = 1000 + len(tg.calls)
    assert tg.calls[-1].reply_markup.inline_keyboard[0][0].callback_data == apples.ANOTHER
    events = session_log.iter_events()
    assert events[-1]["metadata"]["answer_to"] == events[-2]["event_id"]
    assert "form" not in events[-1]["metadata"]
    for button in ("voice:lunar", "lisa:direct", "lisa:indirect"):
        await tg.feed(button, tap=mid, uid=tg.uid + 1)
        await tg.feed(button, tap=mid)
    assert session_log.iter_events() == events and len(steps) == 1
    await tg.feed("Вторая")
    assert steps == [("lisa_reaction", {"message": text, "day_part": "утро"}) for text in ("Первая", "Вторая")]
    assert len([e for e in session_log.iter_events() if e["role"] == "user"]) == 2
    assert not weather_http.get.called


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["Увидела море.", "liza:none", "liza:all", "/poem"])
async def test_another_keeps_input_and_previous_answers(tg, stub_completion, weather_http, source, monkeypatch):
    monkeypatch.setattr(garden_time, "current", lambda: "вечер")
    monkeypatch.setattr(waiting_messages.random, "random", lambda: 0.2)
    model = AsyncMock(side_effect=[CHOSEN, REACTION, CHOSEN, {"mask": "artist"}, ENTRY])
    stub_completion(model)
    if source in apples.CONTEXTS:
        await tg.feed("/liza")
        await tg.feed(source, tap=1000 + len(tg.calls))
    else:
        await tg.feed(source)
    initial = session_log.session_events(session.get().id)
    if source in apples.CONTEXTS:
        assert initial[-1]["metadata"]["choice"] == source
    else:
        assert initial[-1]["metadata"]["day_part"] == "вечер"
    monkeypatch.setattr(garden_time, "current", lambda: "ночь")
    mid = 1000 + len(tg.calls)
    await tg.feed(apples.ANOTHER, tap=mid, uid=tg.uid+1)
    assert model.await_count == 2
    weather_http.response.status = 503
    await tg.feed(apples.ANOTHER, tap=mid)
    assert model.await_count == 5
    mode = initial[-1]["metadata"]["mode"]
    pool = {f.text: f.entities() for f in waiting_messages.catalog()[mode]}
    shown = [m for m in tg.calls if m.disable_notification is True]
    assert len(shown) == 2 and shown[0].text != shown[1].text
    assert all(m.entities == pool[m.text] for m in shown)
    assert [c.args[0] for c in model.await_args_list[2:4]] == [apples.CHOOSE_TASK]*2
    assert all(call.args[1][1] == model.await_args_list[0].args[1][1] for call in model.await_args_list)
    assert "plain —" not in model.await_args_list[2].args[1][0]["content"]
    events = session_log.session_events(session.get().id)
    assert events[:-1] == initial
    assert events[-1]["metadata"]["lisa_mask"] == "artist"
    assert events[-1]["metadata"]["variant_of"] == initial[-1]["event_id"]
    assert events[-1]["metadata"].get("answer_to") == initial[-1]["metadata"].get("answer_to")
    assert events[-1]["text"] == ENTRY["text"]
    assert weather_http.get.call_count == int(source == "liza:all")
    await tg.feed(apples.ANOTHER, tap=mid)
    assert model.await_count == 5 and session_log.session_events(session.get().id) == events


@pytest.mark.asyncio
@pytest.mark.parametrize("source,key", [
    ("Увидела море.", "artist"), ("liza:none", "plain"), ("liza:all", "isolation"),
    ("Фарфор", "gifts"), ("liza:none", "holiday"), ("liza:all", "shade"),
    ("Передумала.", "spite"), ("liza:none", "memory"), ("liza:all", "at_once"),
])
async def test_manual_variant_skips_choice_and_preserves_input(tg, stub_completion, weather_http, source, key, monkeypatch):
    monkeypatch.setattr(waiting_messages.random, "random", lambda: 0.4)
    model = AsyncMock(side_effect=[CHOSEN, REACTION, ENTRY, {"mask": "faith"}, REACTION])
    stub_completion(model)
    if source in apples.CONTEXTS:
        await tg.feed("/liza")
        await tg.feed(source, tap=1000 + len(tg.calls))
    else:
        await tg.feed(source)
    initial = session_log.session_events(session.get().id)
    mid = 1000 + len(tg.calls)
    rows = tg.calls[-1].reply_markup.inline_keyboard
    buttons = {b.callback_data: b.text for row in rows for b in row}
    assert [len(row) for row in rows] == [1, 3, 3, 3, 3, 3]
    assert len(buttons) == 16 and buttons[apples.ANOTHER] == "Ещё вариант"
    for k, (name, _, _) in apples.MOODS.items():
        assert buttons[f"apples:mood:{k}"] == ("✓ " if k == "plain" else "") + name
    data = f"apples:mood:{key}"
    await tg.feed(data, tap=mid, uid=tg.uid+1)
    await tg.feed("apples:mood:solar", tap=mid)
    assert model.await_count == 2
    weather_http.response.status = 503
    await tg.feed(data, tap=mid)
    assert model.await_count == 3
    mode = initial[-1]["metadata"]["mode"]
    shown = [m.text for m in tg.calls if m.disable_notification is True]
    assert len(shown) == 2 and set(shown) <= {f.text for f in waiting_messages.catalog()[mode]}
    task, messages = model.await_args.args
    assert task == model.await_args_list[1].args[0]
    assert messages[1] == model.await_args_list[1].args[1][1]
    assert f"## {apples.MOODS[key][0]}\n" in messages[0]["content"]
    events = session_log.session_events(session.get().id)
    assert events[:-1] == initial and events[-1]["metadata"]["lisa_mask"] == key
    assert events[-1]["metadata"]["variant_of"] == initial[-1]["event_id"]
    await tg.feed(data, tap=mid)
    assert model.await_count == 3
    await tg.feed(apples.ANOTHER, tap=1000 + len(tg.calls))
    assert model.await_count == 5
    assert f"{key} —" not in model.await_args_list[3].args[1][0]["content"]
    assert session_log.session_events(session.get().id)[-1]["metadata"]["variant_of"] == initial[-1]["event_id"]
    assert weather_http.get.call_count == int(source == "liza:all")


@pytest.mark.asyncio
@pytest.mark.parametrize("choice,fields", [
    ("liza:none", set()), ("liza:weather", {"weather"}), ("liza:time", {"day_part", "time"}),
    ("liza:place", {"place"}), ("liza:weather_time", {"weather", "day_part", "time"}),
    ("liza:all", {"weather", "day_part", "time", "place"}),
])
async def test_liza_contexts(tg, stub_completion, weather_http, choice, fields):
    model = AsyncMock(side_effect=[CHOSEN, ENTRY])
    stub_completion(model)
    await tg.feed("/liza")
    menu = tg.calls[-1]
    assert "https://open-meteo.com/" in menu.text and "CC BY 4.0" in menu.text
    assert [[b.text for b in row] for row in menu.reply_markup.inline_keyboard] == [
        ["Без контекста"], ["Погода", "Время", "Место"], ["Погода + Время"], ["Всё"]]
    mid = 1000 + len(tg.calls)
    await tg.feed(choice, tap=mid, uid=tg.uid + 1)
    await tg.feed("liza:unknown", tap=mid)
    model.assert_not_called()
    weather_http.get.assert_not_called()
    await tg.feed(choice, tap=mid)
    await tg.feed(choice, tap=mid)
    assert model.await_count == 2 and tg.calls[-1].text == ENTRY["text"]
    assert weather_http.get.call_count == int("weather" in fields)
    first, second = [json.loads(call.args[1][1]["content"]) for call in model.await_args_list]
    assert first == second == session_log.iter_events()[-1]["metadata"]["context"]
    assert set(first) == fields
    if "weather" in fields:
        assert weather_http.get.call_args.kwargs["params"]["latitude"] == "45.44"
        assert set(first["weather"]) == {"temperature_c", "feels_like_c", "condition", "precipitation_mm", "wind_m_s"}
        assert first["weather"]["temperature_c"] == -2.4
    if "time" in fields:
        assert set(first["time"]) == {"season", "month", "day", "hour", "minute", "light"}
    if "place" in fields:
        assert "Венеции" in first["place"]
    assert "45.44" not in str(session_log.iter_events()) + str(model.await_args)


@pytest.mark.asyncio
@pytest.mark.parametrize("choice,remaining", [
    ("liza:weather", set()), ("liza:weather_time", {"time", "day_part"}),
    ("liza:all", {"time", "day_part", "place"}),
])
async def test_missing_weather_saves_actual_context(tg, stub_completion, weather_http, choice, remaining):
    weather_http.response.status = 503
    model = AsyncMock(side_effect=[CHOSEN, ENTRY, {"mask": "artist"}, ENTRY, ENTRY])
    stub_completion(model)
    await tg.feed("/liza")
    await tg.feed(choice, tap=1000 + len(tg.calls))
    weather_http.response.status = 200
    await tg.feed(apples.ANOTHER, tap=1000 + len(tg.calls))
    await tg.feed("apples:mood:faith", tap=1000 + len(tg.calls))
    assert model.await_count == 5 and weather_http.get.call_count == 1
    inputs = [json.loads(call.args[1][1]["content"]) for call in model.await_args_list]
    assert set(inputs[0]) == remaining and inputs == [inputs[0]] * 5


@pytest.mark.asyncio
async def test_stale_menu_removed_commands_and_location(tg, stub_completion, weather_http):
    model = AsyncMock()
    stub_completion(model)
    await tg.feed("/liza")
    old = 1000 + len(tg.calls)
    await tg.feed("/liza")
    await tg.feed("liza:all", tap=old)
    current = 1000 + len(tg.calls)
    await tg.feed("/pebble")
    await tg.feed("liza:all", tap=current)
    for command in ("/mylouvre", "/telo", "/whereismylouvre"):
        await tg.feed(command)
        assert tg.calls[-1].text == "Доступны /liza, /poem, /pebble."
    await tg.feed({"location": {"latitude": -33.44567, "longitude": 42.123456}})
    assert tg.calls[-1].text == "Я принимаю только текст."
    model.assert_not_called()
    weather_http.get.assert_not_called()
    assert not session_log.iter_events()


@pytest.mark.asyncio
async def test_recover_interrupted_liza_keeps_mask_time_and_weather(tg, stub_completion, weather_http, monkeypatch):
    started = asyncio.Event()

    async def generate(task, messages, **kwargs):
        if task == apples.CHOOSE_TASK:
            return CHOSEN
        started.set()
        await asyncio.Event().wait()

    model = AsyncMock(side_effect=generate)
    stub_completion(model)
    await tg.feed("/liza")
    mid = 1000 + len(tg.calls)
    task = asyncio.create_task(tg.feed("liza:all", tap=mid))
    await asyncio.wait_for(started.wait(), 3)
    await tg.feed("liza:time", tap=mid)
    assert model.await_count == 2
    await request_runtime.shutdown()
    await asyncio.gather(task, return_exceptions=True)
    session.restore_all(only_uid=tg.uid, restore_voice=False)
    monkeypatch.setattr(garden_time, "snapshot", lambda: pytest.fail("Время выбрано ранее"))
    model.side_effect = [ENTRY]
    await apple_telegram.restore_entry(tg.bot)
    await apple_telegram.restore_entry(tg.bot)
    assert model.await_count == 3 and weather_http.get.call_count == 1
    assert model.await_args.args[1] == model.await_args_list[1].args[1]
    assert session_log.iter_events()[-1]["metadata"]["lisa_mask"] == CHOSEN["mask"]


@pytest.mark.asyncio
async def test_recovery_before_choice_uses_part_from_raw(tg, stub_completion, monkeypatch):
    monkeypatch.setattr(garden_time, "current", lambda: "вечер")
    model = AsyncMock(side_effect=[{}, {}, CHOSEN, REACTION])
    stub_completion(model)
    text = "Завтра в семь я выхожу замуж"
    await tg.feed(text)
    assert session.get().pending_voice is None
    assert session_log.iter_events()[-1]["text"] == text
    monkeypatch.setattr(garden_time, "current", lambda: "ночь")
    session.restore_all(only_uid=tg.uid, restore_voice=False)
    await apple_telegram.restore_reaction(tg.bot)
    assert not session.get().pending_answer_event_id and model.await_count == 4
    for call in model.await_args_list:
        assert json.loads(call.args[1][1]["content"]) == {"message": text, "day_part": "вечер"}


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", [{}, LONG_ENTRY, {"mood": "злость", "text": "Что?!Я?Да.Ну и что!"}])
async def test_pending_uses_only_original_message(tg, stub_completion, bad, monkeypatch):
    monkeypatch.setattr(garden_time, "current", lambda: "вечер")
    model = AsyncMock(side_effect=[CHOSEN, bad, bad, REACTION])
    stub_completion(model)
    await tg.feed("Невеста")
    assert model.await_count == 3
    assert "дважды" in tg.calls[-1].text
    assert [e["text"] for e in session_log.iter_events()] == ["Невеста"]
    event_id = session.get().pending_answer_event_id
    assert event_id and request_runtime.can_recover(tg.bot.id, event_id)
    monkeypatch.setattr(garden_time, "current", lambda: "ночь")
    session.restore_all(only_uid=tg.uid, restore_voice=False)
    await apple_telegram.restore_reaction(tg.bot)
    assert not session.get().pending_answer_event_id
    assert model.await_count == 4
    assert model.await_args.args[0] == "lisa_reaction"
    assert json.loads(model.await_args.args[1][1]["content"]) == {"message": "Невеста", "day_part": "вечер"}
    assert tg.calls[-1].text == REACTION["text"]


@pytest.mark.asyncio
async def test_edit_tags_preview_compare_publish_and_reload(tmp_path):
    async with TestClient(TestServer(create_app("local", tmp_path))) as client:
        await client.post("/api/login", json={"key": "local"})
        original = (await (await client.get("/api/versions/1")).json())["edition"]
        edited = deepcopy(original)
        edited["mood_tags"]["pride"].remove("тщеславие")
        edited["mood_tags"]["pride"].append("соперничество")

        async def preview_request(data, choose):
            payload = {"edition": data, "task": "reaction", "mask": "apples",
                       "disposition": "pride", "chooser": choose}
            return await (await client.post("/api/sections", json=payload)).json()

        listing = await preview_request(edited, True)
        assert "соперничество" in listing["Доступные маски"]
        assert await preview_request(edited, False) == await preview_request(original, False)
        saved = await (await client.put("/api/settings", json={"revision": 1, "edition": edited})).json()
        assert saved["revision"] == 2 and saved["pending"]
        assert saved["mood_tags"] == edited["mood_tags"]
        versions = await (await client.get("/api/versions/1?other=2")).json()
        assert versions["edition"] == original
        assert "Зависть" in versions["diff"] and "соперничество" in versions["diff"]
        release = await (await client.get("/api/publication")).json()
        assert release["diff"] == versions["diff"]
        assert (await client.post("/api/publication", json={"token": release["token"]})).status == 200

    async with TestClient(TestServer(create_app("restart", tmp_path))) as client:
        await client.post("/api/login", json={"key": "restart"})
        settings = await (await client.get("/api/settings")).json()
        assert settings["revision"] == 2 and not settings["pending"]
        assert settings["published"] == edited
        assert (await (await client.get("/api/versions/1")).json())["edition"] == original
        assert (await (await client.get("/api/versions/2")).json())["edition"] == edited
        assert apples.load_project(tmp_path / "published" / "apples.json").chooser("reaction") == listing


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["files", "system"])
async def test_studio_findings_are_live_only(tmp_path, monkeypatch, kind):
    started, release = asyncio.Event(), asyncio.Event()

    async def complete(**kwargs):
        choosing = not started.is_set()
        if choosing:
            started.set()
            await release.wait()
        choice = SimpleNamespace(message=SimpleNamespace(content=json.dumps(CHOSEN if choosing else ENTRY)))
        return SimpleNamespace(choices=[choice], id="response")

    async def event(stream, name):
        async with asyncio.timeout(5):
            async for line in stream.content:
                if line == f"event: {name}\n".encode():
                    return json.loads((await stream.content.readline())[6:])
        pytest.fail(f"Нет события {name}")

    model = AsyncMock(side_effect=complete)
    monkeypatch.setattr(llm._client.chat.completions, "create", model)
    monkeypatch.setattr(waiting_messages, "next_delay", lambda: 0.025)
    sequence = itertools.cycle(f for f in waiting_messages.catalog()["free"] if f.kind == kind)
    monkeypatch.setattr(waiting_messages, "next_finding", lambda bot, uid, mode: next(sequence))
    async with TestClient(TestServer(create_app("local", tmp_path))) as client:
        font = await client.get("/lisa-gothic.woff")
        assert font.status == 200 and (await font.read()).startswith(b"wOFF")
        await client.post("/api/login", json={"key": "local"})
        chat = await (await client.post("/api/chats", json={})).json()
        url = "/api/chats/" + chat["id"]
        response = await client.post(url + "/messages", json={"model": DEFAULT_MODEL, "text": "/liza"})
        assert response.status == 202
        async with client.get(url + "/events", read_bufsize=2**20) as stream:
            turn = (await event(stream, "snapshot"))["turns"][-1]
            while turn["status"] != "готово":
                turn = await event(stream, "turn")
        action = {"menu": turn["messages"][0]["id"], "value": "liza:none"}
        response = await client.post(url + "/messages", json=action)
        number = (await response.json())["turn"]
        await asyncio.wait_for(started.wait(), 5)
        async with client.get(url + "/events", read_bufsize=1024 * 1024) as stream:
            snapshot = await event(stream, "snapshot")
            first = snapshot["waiting"]
            turn = snapshot["turns"][-1]
            assert turn["steps"][-1]["status"] == "выполняется" and not turn["messages"]
            assert "waiting" not in turn and not turn["preview"]
            second = await event(stream, "waiting")
            assert first["id"] == second["id"] == number
            assert first["message_id"] == second["message_id"]
            assert first["text"] != second["text"]
            kinds = {f.text: f.kind for f in waiting_messages.catalog()["free"]}
            for frame in (first, second):
                assert frame["kind"] == kinds[frame["text"]] == kind
            release.set()
            async with asyncio.timeout(5):
                while (await event(stream, "waiting"))["text"]:
                    pass
                while (done := await event(stream, "turn"))["status"] == "выполняется":
                    pass
            assert done["messages"][0]["text"] == ENTRY["text"]
            assert model.await_count == 2
        async with client.get(url + "/events", read_bufsize=1024 * 1024) as stream:
            final = await event(stream, "snapshot")
            assert final["waiting"] is None
            history = json.dumps(final["turns"], ensure_ascii=False)
            for frame in (first, second):
                assert json.dumps(frame["text"], ensure_ascii=False) not in history


@pytest.mark.asyncio
async def test_web_inspector_history_and_place(tmp_path, monkeypatch, weather_http):
    monkeypatch.setattr(garden_time, "current", lambda: "утро")
    class Stream:
        def __init__(self, result):
            self.data = json.dumps(result)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            pass

        async def __aiter__(self):
            yield SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content=self.data))])

    async def complete(**kwargs):
        task_input = json.loads(kwargs["messages"][1]["content"])
        system = kwargs["messages"][0]["content"]
        if "message" in task_input and kwargs.get("stream"):
            if not comparing:
                assert any(e["text"] == task_input["message"] for e in session_log.iter_events())
            return Stream({**REACTION, "text": "Сидела весь день.\n\nУстала."})
        answer = ENTRY
        if "Выбери одно преобладающее настроение" in system:
            answer = CHOSEN if "plain — " in system else {"mask": "faith"}
        elif "# Визуальная поэзия" in system:
            answer = POEM
        choice = SimpleNamespace(message=SimpleNamespace(content=json.dumps(answer)))
        return SimpleNamespace(choices=[choice], id="response")

    comparing = False
    model = AsyncMock(side_effect=complete)
    monkeypatch.setattr(llm._client.chat.completions, "create", model)
    async with TestClient(TestServer(create_app("key", tmp_path))) as client:
        assert (await client.get("/api/catalog")).status == 401
        assert (await client.post("/api/login", json={"key": "key"})).status == 200
        html = await (await client.get("/")).text()
        assert "Что обсудим?" in html and 'data-panel="masks"' in html and 'data-panel="arena"' in html
        catalog = await (await client.get("/api/catalog")).json()
        assert catalog["masks"] == {"apples": "Лиза в яблоках"}
        assert set(catalog["commands"]) == {"liza", "poem", "pebble"}
        assert catalog["commands"]["poem"] == "Визуальная поэзия"
        assert 'data-command="/poem"' in html
        assert catalog["commands"]["pebble"] == "Бросить камень"
        settings = await (await client.get("/api/settings")).json()
        assert settings["groups"]["/pebble"] == []
        assert settings["groups"]["/poem"] == ["poem"]
        assert apples.LANGUAGE_FILE not in settings["shared"]["/poem"]
        assert set(settings["masks"]) == {"apples"}
        assert settings["referenceCount"] == 105
        assert settings["labels"][apples.EXAMPLES_FILE] == "Эталонные реплики · 105"
        assert not settings["reaction_options"]["history"]
        assert set(settings["dispositions"]) == set(apples.MOODS)
        assert not {"dots", "dash", "emoji"} & settings["fields"].keys()
        assert apples.LANGUAGE_FILE in settings["shared"]["Запись"]
        assert settings["chooser"] in settings["shared"]["Запись"]
        for path in (apples.CHOOSER, apples.MOOD_FILES["faith"], apples.LANGUAGE_FILE, apples.MOOD_FILES["gifts"]):
            data = {"revision": settings["revision"], "path": path, "text": settings["prompts"][path]+"\nПравка."}
            settings = await (await client.put("/api/settings", json=data)).json()
            assert "Правка." in settings["prompts"][path]
        payload = {"revision": settings["revision"], "path": apples.MASK_FILE, "text": "Говори коротко."}
        settings = await (await client.put("/api/settings", json=payload)).json()
        assert settings["masks"]["apples"]["text"].strip() == payload["text"]
        chat = await (await client.post("/api/chats", json={})).json()
        url = "/api/chats/" + chat["id"]
        assert (await client.post(url + "/messages", json={"mask": "solar", "text": "Альбом"})).status == 400
        assert (await client.put(url + "/reaction-mask", json={"mask": "lunar"})).status == 400
        assert (await client.post(url + "/diary", json={})).status != 200

        async def send(**data):
            response = await client.post(url + "/messages", json={"model": DEFAULT_MODEL, **data})
            assert response.status == 202
            number = (await response.json())["turn"]
            # Первый SSE-снимок содержит все ходы с полными промптами инспектора.
            async with client.get(url + "/events", read_bufsize=1024 * 1024) as stream:
                async with asyncio.timeout(6):
                    async for line in stream.content:
                        if line.startswith(b"data: "):
                            value = json.loads(line[6:])
                            turn = value["turns"][-1] if "turns" in value else value
                            if turn.get("id") == number and turn.get("status") == "готово":
                                return turn

        pebble = await send(text="/pebble")
        assert [m["text"] for m in pebble["messages"]] == ["Больно."]
        assert pebble["steps"] == []
        model.assert_not_awaited()

        turn = await send(text="Альбом")
        assert turn["mood"] == REACTION["mood"] and "form" not in turn and turn["voice"] == "apples"
        assert [s["task"] for s in turn["steps"]] == ["lisa_choose", "reaction"]
        assert turn["disposition"] == "plain" and payload["text"] in turn["steps"][1]["system"]
        assert not weather_http.get.called
        msg = turn["messages"][-1]
        assert msg["text"] == turn["steps"][1]["result"]["text"] == "Сидела весь день. Устала."
        assert turn["checks"]["sentences"] == 2
        assert msg["buttons"][0]["value"] == apples.ANOTHER
        assert [(b["label"], b["value"]) for b in msg["buttons"][1:]] == [
            (info[0], f"apples:mood:{key}") for key, info in apples.MOODS.items()
        ]
        for button in ("lisa:direct", "lisa:indirect", "apples:mood:unknown", []):
            stale = await client.post(url + "/messages", json={"menu": msg["id"], "value": button})
            assert stale.status == 409
        assert model.await_count == 2
        other = await send(menu=msg["id"], value=apples.ANOTHER)
        assert all("Правка." in step["system"] for step in other["steps"])
        assert other["variant"] and other["disposition"] == "faith"
        assert other["input"] == turn["input"] and other["messages"][0]["text"] == msg["text"]
        assert other["steps"][-1]["input"] == turn["steps"][-1]["input"]
        manual = await send(menu=other["messages"][-1]["id"], value="apples:mood:gifts")
        assert manual["manualDisposition"] and manual["dispositionName"] == "Щедрость"
        assert len(manual["steps"]) == 1 and manual["steps"][0]["system"].count("Правка.") == 2
        assert model.await_count == 5
        current = (await (await client.get(f"/api/versions/{settings['revision']}")).json())["edition"]
        for old, expected in ((True, 10), (False, 16)):
            version = _nine_masks(deepcopy(current)) if old else current
            payload = {"revision": settings["revision"], "edition": version}
            settings = await (await client.put("/api/settings", json=payload)).json()
            async with client.get(url + "/events", read_bufsize=1024 * 1024) as stream:
                async with asyncio.timeout(6):
                    async for line in stream.content:
                        if line.startswith(b"data: "):
                            last = json.loads(line[6:])["turns"][-1]["messages"][-1]
                            break
            assert len(last["buttons"]) == expected and last["text"] == manual["messages"][-1]["text"]
            if old:
                action = {"menu": last["id"], "value": "apples:mood:holiday"}
                assert (await client.post(url + "/messages", json=action)).status == 409
        assert model.await_count == 5
        stale = await client.post(url + "/messages", json={"menu": msg["id"], "value": apples.ANOTHER})
        assert stale.status == 409
        assert (await client.put("/api/place", json={"latitude": 45, "longitude": 12})).status == 404
        assert apples.PLACE_FILE in settings["shared"]["/liza"]
        assert apples.PLACE_FILE not in settings["shared"]["Запись"]
        assert "/telo" not in html and "/mylouvre" not in html and "leaflet" not in html
        update = {"revision": settings["revision"], "path": apples.PLACE_FILE, "text": "Моя любимая дверь."}
        settings = await (await client.put("/api/settings", json=update)).json()
        assert settings["prompts"][apples.PLACE_FILE].strip() == update["text"]
        for key, (_, sources) in apples.CONTEXTS.items():
            menu = await send(text="/liza")
            assert not menu["steps"]
            mid = menu["messages"][0]["id"]
            assert [b["value"] for b in menu["messages"][0]["buttons"]] == list(apples.CONTEXTS)
            action = {"menu": mid, "value": apples.ANOTHER}
            assert (await client.post(url + "/messages", json=action)).status == 409
            entry = await send(menu=mid, value=key)
            assert (await client.post(url + "/messages", json={"menu": mid, "value": key})).status == 409
            assert len(entry["steps"]) == 2
            for step in entry["steps"]:
                data = json.loads(step["input"][0]["content"])
                assert set(data) == set(sources) | ({"day_part"} if "time" in sources else set())
                assert "latitude" not in str(step) and "Альбом" not in str(step)
                assert (update["text"] in str(step)) == ("place" in sources)
            assert entry["steps"][-1]["result"] == ENTRY
        weather_http.response.status = 503
        menu = await send(text="/liza")
        fallback = await send(menu=menu["messages"][0]["id"], value="liza:all")
        assert set(fallback["context"]) == {"place", "time", "day_part"}
        completed = model.await_count
        monkeypatch.setattr(start_caption, "choice", min)
        welcome = await send(text="/start")
        mirror, = welcome["messages"]
        assert not welcome["steps"] and mirror["photo"] == "/start-mirror.jpg"
        assert mirror["preformatted"] and mirror["text"] == start_caption.CAPTIONS[1]
        assert not (await send(text="/mirror"))["steps"]
        assert model.await_count == completed
        assert not (await send(text="/poem жемчуг"))["steps"]
        assert model.await_count == completed
        poem = await send(text="/poem")
        assert [s["task"] for s in poem["steps"]] == ["lisa_choose", "poem"]
        assert set(json.loads(poem["steps"][-1]["input"][0]["content"])) == {"day_part"}
        assert poem["steps"][-1]["sections"]["Визуальная поэзия"] == settings["prompts"][apples.POEM_FILE].strip()
        output, = poem["messages"]
        assert output["preformatted"] and output["text"] == POEM["text"]
        assert [b["mood"] for b in output["buttons"]] == [None, *apples.MOODS]
        chosen = await send(menu=output["id"], value="apples:mood:shade")
        assert chosen["manualDisposition"] and chosen["disposition"] == "shade"
        assert [s["task"] for s in chosen["steps"]] == ["poem"]
        again = await send(menu=chosen["messages"][0]["id"], value=apples.ANOTHER)
        assert again["input"] == "/poem" and again["messages"][0]["preformatted"]
        assert [s["task"] for s in again["steps"]] == ["lisa_choose", "poem"]
    async with TestClient(TestServer(create_app("fresh", tmp_path))) as client:
        await client.post("/api/login", json={"key": "fresh"})
        catalog = await (await client.get("/api/catalog")).json()
        assert len(catalog["chats"]) == 1 and catalog["chats"][0]["reactionMask"] == "apples"
        assert (await client.get("/api/place")).status == 404
        async with client.get(url + "/events", read_bufsize=2**20) as stream:
            async with asyncio.timeout(6):
                async for line in stream.content:
                    if line.startswith(b"data: "):
                        turns = json.loads(line[6:])["turns"]
                        assert next(t for t in turns if t["id"] == welcome["id"])["messages"] == welcome["messages"]
                        saved = turns[-3:]
                        break
        assert [t["id"] for t in saved] == [poem["id"], chosen["id"], again["id"]]
        for item in saved:
            message, = item["messages"]
            assert message["text"] == POEM["text"] and message["preformatted"]
        assert len(saved[-1]["messages"][0]["buttons"]) == 16
        welcome = await send(text="/start")
        mirror, = welcome["messages"]
        assert not welcome["steps"] and mirror["preformatted"]
        assert "sticker" not in mirror and mirror["photo"] == "/start-mirror.jpg"
        assert mirror["text"] == start_caption.CAPTIONS[2]
        # После смены времени и перезапуска сравниваем именно утреннюю реакцию.
        monkeypatch.setattr(garden_time, "current", lambda: "вечер")
        comparing = True
        response = await client.post("/api/jobs", json={
            "source": {"chat": chat["id"], "turn": turn["id"]},
            "variants": [{"mask": "apples", "model": DEFAULT_MODEL}],
        })
        assert response.status == 202
        job = await response.json()
        async with asyncio.timeout(5), client.get(f"/api/jobs/{job['id']}/events", read_bufsize=2**20) as stream:
            async for line in stream.content:
                if line.startswith(b"data: "):
                    job = json.loads(line[6:])
        comparison, = job["variants"]
        assert comparison["status"] == "готово"
        for step in comparison["steps"]:
            assert json.loads(step["input"][0]["content"]) == {"message": "Альбом", "day_part": "утро"}
        monkeypatch.setattr("bot.devweb.server.now_ms", lambda: chat["lastAt"] + 31 * 86_400_000)
        assert not (await (await client.get("/api/catalog")).json())["chats"]


@pytest.mark.asyncio
async def test_old_chat_keeps_text_without_controls_or_callback_retry(tmp_path):
    from bot.devweb.chat import now_ms
    from bot.devweb.history import History, _pack

    drafts = AppleDrafts(tmp_path / "settings.json")
    drafts.commit(_nine_masks(drafts.data))
    history = History(tmp_path / "chats.sqlite3")
    state = {"title": "Старая проба", "model": DEFAULT_MODEL, "next": 3, "renamed": False,
             "menus": {"2": ["apples", DEFAULT_MODEL]},
             "retry": {"update": {"callback_query": {"data": "lisa:direct"}}}}
    turn = {"id": 1, "mask": "apples", "status": "ошибка", "retryable": True,
            "disposition": "memory", "dispositionName": "Пока я помню", "mood": "радость",
            "steps": [{"system": "## Пока я помню", "hash": "старый"}],
            "messages": [{"id": 2, "text": "Старая реплика.", "buttons": [{"value": "lisa:direct"}]}]}
    with history.db:
        history.db.execute("INSERT INTO chats VALUES(?,?,?,NULL)", (87654, now_ms(), _pack(state)))
        history.db.execute("INSERT INTO turns VALUES(?,?,?,NULL)", (87654, 1, _pack(turn)))
    chat, = history.load(drafts)
    try:
        assert not chat.menus and chat.last_failure is None
        assert not chat.turns[0].get("retryable")
        assert chat.turns[0]["dispositionName"] == "Трепет" and chat.turns[0]["mood"] == "радость"
        assert chat.turns[0]["steps"] == turn["steps"]
        assert chat.turns[0]["messages"] == [{"id": 2, "text": "Старая реплика."}]
    finally:
        await chat.bot.session.close()
        history.db.close()
        drafts.db.close()


@pytest.mark.asyncio
async def test_apple_arena_isolated_and_old_masks_blocked(tmp_path, monkeypatch):
    from bot.devweb.lab import Job
    from bot.devweb.server import Studio

    drafts = AppleDrafts(tmp_path / "settings.json")
    (tmp_path / "_louvre.json").write_text('{"latitude": 40.74, "longitude": -74}', encoding="utf-8")
    instant = datetime(2026, 1, 15, 8, 0, tzinfo=UTC)
    clock = garden_time.local_time
    monkeypatch.setattr(garden_time, "local_time", lambda: clock(instant))
    studio = Studio("key", drafts)
    try:
        payload = {"task": "reaction", "input": "Новая запись", "context": "Запрещённая история",
                   "variants": [{"mask": "apples", "model": DEFAULT_MODEL, "traits": drafts.data["traits"]}]}
        with pytest.raises(ValueError):
            Job(studio, {**payload, "variants": [{"model": DEFAULT_MODEL, "mask": "solar"}]})

        edited = drafts.data
        edited["mood_tags"]["plain"].append("сосредоточенность")
        drafts.commit(edited)
        payload["variants"] = [dict(payload["variants"][0], revision=n) for n in (1, 2)]
        prompts = {}

        async def complete(self, client, task, messages, temp):
            from bot.devweb.generation import Prepared

            if not self.prepare_only:
                prompts[self.revision, task] = messages[0]["content"]
            if task == apples.CHOOSE_TASK:
                assert not self.prepare_only
                self.turn["steps"].append({})
                return SimpleNamespace(raw=json.dumps(CHOSEN), model="local")
            assert task == "lisa_reaction"
            assert json.loads(messages[1]["content"]) == {"message": payload["input"], "day_part": "утро"}
            assert apples.reference_prompt(apples._source(apples.EXAMPLES_FILE)) in messages[0]["content"]
            assert "direct" not in messages[0]["content"]
            if self.prepare_only:
                self.chat.replays[1] = {"text": payload["input"], "domain": None, "task": "reaction",
                                        "day_part": json.loads(messages[1]["content"])["day_part"]}
                monkeypatch.setattr(garden_time, "current", lambda: "день")
                raise Prepared()
            self.turn["steps"].append({})
            return SimpleNamespace(raw=json.dumps({**REACTION, "text": "Одна.\nИ хорошо!"}), model="local")

        monkeypatch.setattr("bot.devweb.generation.Experiment.generate", complete)
        job = Job(studio, payload)
        await job.task
        assert job.state["variants"][0]["answer"] == "Одна. И хорошо!"
        assert "сосредоточенность" not in prompts[1, apples.CHOOSE_TASK]
        assert "сосредоточенность" in prompts[2, apples.CHOOSE_TASK]
        assert prompts[1, "lisa_reaction"] == prompts[2, "lisa_reaction"]
    finally:
        await studio.shutdown(None)
