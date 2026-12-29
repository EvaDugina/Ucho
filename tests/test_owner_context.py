"""Контекст публикации от меню Telegram до фактического входа модели."""
import json
from unittest.mock import AsyncMock

import pytest
from test_groups import CHAT, FIRST, OWNER, at, make_rig
from test_owner import choose_model, click, mount, private
from test_owner_review import buttons, card

from bot import config, lisa_mode, llm, userctx
from bot.groups import authors, voice
from bot.groups.store import Store
from bot.owner import compose, preferences
from bot.repositories import request_state
from bot.services import apples, garden_weather

pytestmark = pytest.mark.asyncio


@pytest.fixture
def rig(tmp_path, monkeypatch):
    rig = make_rig(tmp_path, monkeypatch)
    monkeypatch.setattr(userctx, "VAULT_PATH", tmp_path / "vault")
    monkeypatch.setattr(config, "GROUP_KEYS_PATH", tmp_path / "keys")
    mount(rig)
    return rig


async def menu(rig, mode="Дневник", target="Группа"):
    await private(rig, "/send")
    await click(rig, target)
    return await click(rig, mode)


def inputs():
    return [json.loads(call.args[1][1]["content"]) for call in llm._completion.await_args_list]


def history():
    return [row["text"] for row in inputs()[-1].get("history", [])]


async def test_quiet_after_visit_still_can_reply_to_morning_message(rig, monkeypatch):
    welcome = await rig.active()
    await rig.agree()
    await rig.text("Утренний поезд", parent=welcome)
    target = rig.rows()[1]["ids"][0]
    choose_model(monkeypatch, iter([1]))
    day = await menu(rig, "Задать вопрос")
    assert "За весь день  ●" in buttons(day)
    assert "Участники · 1, Лиза · 2" in day.text
    visit = await click(rig, "После визита")
    assert day.message_id == visit.message_id and "нет доступных" in visit.text
    assert await click(rig, "Продолжить", day) == visit
    assert "Одному участнику" not in buttons(await click(rig, "Продолжить"))
    await click(rig, "Изменить контекст")
    await click(rig, "За весь день")
    await click(rig, "Продолжить")
    llm._completion.assert_not_awaited()
    await click(rig, "Одному")
    assert history() == [FIRST, "Утренний поезд", "Ответ Лизы"]
    for data in inputs():
        assert [r.get("number") for r in data["history"]] == [None, 1, None]
        assert authors.CODE.fullmatch(data["history"][1]["author"])
        assert data["history"][1]["author"] == inputs()[0]["history"][1]["author"]
    assert inputs()[-1]["reply_number"] == 1 and "Участник 1" in rig.sent[-2][0].text
    await click(rig, "Отправить")
    assert rig.rows()[-1]["parent"] == target


async def test_same_speaker_across_history_order_restart_and_regrant(rig, tmp_path):
    first = await rig.active()
    panel = await rig.agree()
    await rig.agree(3)
    raw = "  Маша, позови @ivan.\nПора!  "
    await rig.text(raw, parent=first)
    direct = inputs()[-1]["history"][-1]
    a = direct["author"]
    assert authors.CODE.fullmatch(a) and a != rig.room.grants["2"]
    assert direct == {"role": "user", "author": a, "text": raw}
    assert all(authors.RULE in c.args[1][0]["content"] for c in llm._completion.await_args_list)
    llm._completion.reset_mock()
    await rig.text("Останусь", uid=3)
    await rig.text("Я всё же поеду")
    job = {"kind": "random", "seq": rig.room.seq}
    await voice.generate(rig.store, rig.room, job, rig.now, lambda: True)
    speakers = [r for r in inputs()[-1]["history"] if r["role"] == "user"]
    b = speakers[1]["author"]
    assert b != a and [r["author"] for r in speakers] == [a, b, a]
    assert speakers[0] == direct
    assert inputs()[0] == inputs()[1]
    await menu(rig)
    await click(rig, "После визита")
    await click(rig, "Продолжить")
    assert [r["author"] for r in inputs()[-1]["history"]] == [b, a]
    await click(rig, "Отмена")

    # Новый Store читает ключ с диска. Старое согласие и его записи удалены.
    await rig.press(panel, uid=2)
    await rig.text("Без согласия")
    assert not any(r["uid"] == 2 for r in rig.rows())
    rig.now += 86400
    rig.store = Store(1, root=tmp_path / "vault", keys=tmp_path / "keys")
    rig.start()
    mount(rig)
    await rig.agree()
    await rig.text("Вернулся")
    await menu(rig)
    await click(rig, "За неделю")
    await click(rig, "Продолжить")
    assert history() == [FIRST, "Ответ Лизы", "Останусь", "Вернулся"]
    assert [r["author"] for r in inputs()[-1]["history"] if "author" in r] == [b, a]
    assert not list((tmp_path / "vault").rglob("authors.key"))
    assert (tmp_path / "keys" / "1" / "authors.key").stat().st_mode & 0o077 == 0


async def test_day_and_week_roll_at_five_and_draft_keeps_its_window(rig):
    rig.now = at("2026-04-05 04:59")
    await rig.active()
    await rig.agree()
    await rig.text("Вне недели")
    rig.now += 60
    await rig.text("Начало недели")
    rig.now = at("2026-04-11 04:59")
    await rig.text("До пяти")
    await menu(rig)
    await click(rig, "Продолжить")
    assert history() == ["До пяти"]
    await click(rig, "Отмена")
    rig.now += 60
    await rig.text("Ровно в пять")
    day = await menu(rig)
    assert "Участники · 1" in day.text
    await click(rig, "За неделю")
    await click(rig, "Продолжить")
    assert history() == ["Начало недели", "До пяти", "Ровно в пять"]
    original = inputs()[-1]
    rig.now += 86400
    await rig.text("Новый день")
    rig.start()
    mount(rig)
    await private(rig, "/admin")
    await click(rig, "Требуют")
    await click(rig, "Вернуться")
    assert "За неделю" in rig.sent[-2][0].text
    await click(rig, "Ещё вариант")
    await click(rig, "Тоска")
    assert inputs()[-1] == original
    assert "За весь день  ●" in buttons(await menu(rig))


async def test_day_changed_before_continue_offers_week_instead_of_empty_generation(rig):
    rig.now = at("2026-04-11 04:59")
    await rig.active()
    await rig.agree()
    await rig.text("Вчерашняя новость")
    await menu(rig)
    rig.now += 60
    panel = await click(rig, "Продолжить")
    assert "история изменилась" in panel.text and "нет доступных" in panel.text
    llm._completion.assert_not_awaited()
    await click(rig, "За неделю")
    await click(rig, "Продолжить")
    assert history() == [FIRST, "Вчерашняя новость"]


async def test_per_mode_settings_are_shared_by_admin_and_send(rig):
    await rig.active()
    await rig.agree()
    rig.bot.delete_message = AsyncMock()
    await rig.text("Что-то о поездах")
    await click(rig, "Отправить сообщение", await card(rig))
    first = await click(rig, "Стихотворение")
    assert sum(label.endswith("✅") for label in buttons(first)) == 6
    await click(rig, "За неделю")
    await click(rig, "Погода")
    await click(rig, "Реплики Лизы")
    await click(rig, "Продолжить")
    await click(rig, "Без адресата")
    assert history() == ["Что-то о поездах"]
    rig.bot.delete_message.assert_awaited_with(chat_id=OWNER, message_id=rig.findings[-1][0].message_id)
    garden_weather.current.assert_not_awaited()
    await click(rig, "Отмена")
    rig.start()
    mount(rig)
    panel = await menu(rig, "Стихотворение")
    assert {"За весь день  ●", "Реплики Лизы  ⬜", "Погода  ⬜"} <= set(buttons(panel))
    await click(rig, "Погода")
    await click(rig, "Отмена")
    assert "Погода  ⬜" in buttons(await menu(rig, "Стихотворение"))
    for mode in ("Дневник", "Задать вопрос"):
        assert sum(label.endswith("✅") for label in buttons(await menu(rig, mode))) == (7 if mode == "Дневник" else 6)
    with userctx.user_scope(OWNER):
        # Блок ожидания черновика оставляет пустой журнал без личного запроса.
        record = request_state.bot_state(request_state.load_state(), rig.bot.id)
        assert not record["latest"] and not record["seen"] and not record.get("waiting")
        assert not record.get("sources") and not record.get("source_overrides")
        assert preferences.load(2, "poem") == preferences.defaults("poem")


async def test_send_preserves_private_turn(rig, monkeypatch):
    from test_mvp_telegram import attach

    attach(rig, monkeypatch)
    await rig.active()
    rig.bot.delete_message = AsyncMock()
    await private(rig, "Обычный разговор")
    with userctx.user_scope(OWNER):
        before = request_state.load_state()
        assert request_state.bot_state(before, rig.bot.id)["latest"]["delivery"]["status"] == "sent"
    await menu(rig, target="Во все")
    await click(rig, "Продолжить")
    assert len({m.message_id for m, _ in rig.findings}) == 2
    rig.bot.delete_message.assert_awaited_with(chat_id=OWNER, message_id=rig.findings[-1][0].message_id)
    with userctx.user_scope(OWNER):
        assert request_state.load_state() == before


async def test_lisa_alone_is_not_a_candidate_and_broadcast_keeps_hidden_switches(rig, monkeypatch):
    await rig.active()
    await rig.agree()
    await rig.text("Только для одной группы")
    choose_model(monkeypatch, iter([]))
    await menu(rig, "Задать вопрос")
    await click(rig, "Переписка участников")
    assert "Одному участнику" not in buttons(await click(rig, "Продолжить"))
    await click(rig, "Всей компании")
    assert history() == [FIRST] and "reply" not in inputs()[-1]
    await click(rig, "Отмена")
    broadcast = await menu(rig, "Задать вопрос", "Во все")
    assert not any("Лизы" in b or "Переписка" in b or "день" in b for b in buttons(broadcast))
    await click(rig, "Место")
    await click(rig, "Продолжить")
    assert "history" not in inputs()[-1] and "place" not in inputs()[-1]
    await click(rig, "Отмена")
    panel = await menu(rig, "Задать вопрос")
    assert {"Переписка участников  ⬜", "Реплики Лизы  ✅", "Место  ⬜"} <= set(buttons(panel))


async def test_deselected_sources_stay_empty_for_repeats_and_corrections(rig):
    await rig.active()
    await rig.agree()
    await rig.text("Лишняя подробность")
    await menu(rig)
    for label in preferences.SWITCHES.values():
        await click(rig, label)
    await click(rig, "Продолжить")
    await rig.text("Поздняя реплика")
    await click(rig, "Ещё вариант")
    await click(rig, "Прихоть")
    await private(rig, "Короче", await click(rig, "Сказать"))
    assert [call.args[0] for call in llm._completion.await_args_list] == [
        "lisa_choose", "lisa_entry", "lisa_entry", "lisa_choose", "lisa_entry",
    ]
    for data in inputs():
        assert not {"history", "time", "day_part", "weather", "place", "reply", "circumstances", "dreams"} & data.keys()
    garden_weather.current.assert_not_awaited()


async def test_selection_empty_context_and_mode_survive_repeats(rig):
    await rig.active()
    await rig.agree()
    await rig.text("Скрыто")
    await private(rig, "/send")
    await click(rig, "Группа")
    await rig.press(rig.sent[-1][0], index=2)
    await rig.press(rig.sent[-1][0], index=2, row=2)
    await click(rig, "Продолжить")
    for label in preferences.SWITCHES.values():
        await click(rig, label)
    assert lisa_mode.change(True, 0)
    updated = await click(rig, "Продолжить")
    assert "Военное положение" in updated.text
    llm._completion.assert_not_awaited()
    await click(rig, "Продолжить")
    entry = next(m for m, _ in rig.sent if "Ещё вариант" in buttons(m))
    assert lisa_mode.change(False, 1)
    await click(rig, "Ещё вариант", entry)
    await click(rig, "✓")
    assert len(inputs()) == 5
    for data in inputs():
        assert not preferences.SWITCHES.keys() & data.keys()
    garden_weather.current.assert_not_awaited()
    with userctx.user_scope(OWNER):
        assert all(preferences.load(rig.bot.id, "free").values())


@pytest.mark.parametrize("available", [True, False])
async def test_weather_without_time_or_place_does_not_refresh(rig, available):
    await rig.active()
    await rig.agree()
    await rig.text("Ветер")
    weather = dict.fromkeys(apples.WEATHER_FIELDS, 1)
    garden_weather.current.return_value = dict(weather, local_time="лишнее", is_day=True) if available else None
    await menu(rig, "Стихотворение")
    await click(rig, "Время суток")
    await click(rig, "Место")
    await click(rig, "Продолжить")
    await click(rig, "Без адресата")
    await rig.text("Новый текст")
    await click(rig, "Ещё вариант")
    await click(rig, "Зависть")
    assert "Настроение · Зависть" in rig.sent[-2][0].text
    garden_weather.current.assert_awaited_once()
    assert history() == [FIRST, "Ветер"]
    for data in inputs():
        assert not {"time", "day_part", "place"} & data.keys()
        assert data.get("weather") == (weather if available else None)


async def test_week_limit_keeps_whole_tail_and_counts_it(rig, monkeypatch):
    await rig.active()
    await rig.agree()
    for text in ("Старая", "Новая", "Последняя"):
        await rig.text(text * 20)
    monkeypatch.setattr(compose, "_budget", lambda *_: 500)
    await menu(rig)
    panel = await click(rig, "За неделю")
    assert "1 из 4" in panel.text
    await click(rig, "Продолжить")
    assert history() == ["Последняя" * 20]
    assert "1 из 4" in rig.sent[-2][0].text
    assert len(rig.rows()) == 4


async def test_consent_revocation_invalidates_diary_without_addressee(rig):
    await rig.active()
    consent = await rig.agree()
    await rig.text("Личная деталь")
    await menu(rig)
    preview = await click(rig, "Продолжить")
    assert history() == [FIRST, "Личная деталь"]
    await rig.press(consent, uid=2)
    await click(rig, "Отправить", preview)
    assert not any(m.chat.id == CHAT and m.text == preview.text for m, _ in rig.sent)
