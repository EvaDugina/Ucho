"""Оформление одной версии на всём пути через /send, включая частичные отказы."""

import pytest
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import SendMessage
from test_admin_expansion import rig as admin_rig
from test_delegates import EDITOR, buttons, draft, grant, last, tap
from test_groups import CHAT, OWNER
from test_owner import click, mount, private, saved

from bot import formatting
from bot.owner.ledger import office
from bot.owner.publications import Publications

rig = admin_rig
pytestmark = pytest.mark.asyncio
TEXT = "  Утро.\n\n🍎 Налей ещё чаю.  "
MARKS = [
    dict(type="italic", offset=2, length=5),
    dict(type="text_link", offset=12, length=5, url="https://example.org/tea#cup"),
]


def check(rig, uid, marks=MARKS):
    message, options = next((m, o) for m, o in reversed(rig.sent) if m.chat.id == uid)
    assert message.text == TEXT and options["entities"] == formatting.telegram(marks)
    return message


def restart(rig):
    del rig.bot._apple_admin
    mount(rig)
    rig.service = office(rig.bot)


async def test_manual_poem_preserves_nested_and_special_entities(rig):
    await rig.active()
    await private(rig, "/send", saved(rig))
    await click(rig, "Группа")
    prompt = await click(rig, "Править текст")
    marks = [dict(type="pre", offset=2, length=5, language="text"),
             dict(type="custom_emoji", offset=9, length=2, custom_emoji_id="1234567"),
             dict(type="bold", offset=12, length=9), MARKS[1]]
    await rig.text(TEXT, uid=OWNER, chat=OWNER, parent=prompt, entities=marks)
    await click(rig, "Отправить", check(rig, OWNER, marks))
    check(rig, CHAT, marks)
    assert rig.rows()[-1]["entities"] == marks


async def test_author_and_reviewer_keep_independent_formatted_versions(rig):
    await rig.active()
    grant(rig)
    await draft(rig)
    prompt = await tap(rig, "Править текст")
    await rig.text(TEXT, uid=EDITOR, chat=EDITOR, parent=prompt, entities=MARKS)
    await tap(rig, "📩", msg=check(rig, EDITOR))
    prompt = await click(rig, "✏️", check(rig, OWNER))
    await private(rig, "Только текст", prompt)
    await tap(rig, "Отозвать")
    await tap(rig, "📩", msg=check(rig, EDITOR))
    prompt = await click(rig, "✏️", check(rig, OWNER))
    marks = [dict(type="underline", offset=2, length=5), MARKS[1]]
    await rig.text(TEXT, uid=OWNER, chat=OWNER, parent=prompt, entities=marks)
    check(rig, OWNER, marks)
    restart(rig)
    await private(rig, "/admin")
    await click(rig, "Требуют")
    await click(rig, "📩 На согласовании")
    await click(rig, "✅", check(rig, OWNER, marks))
    check(rig, CHAT, marks)
    assert rig.rows()[-1]["entities"] == marks


async def test_review_card_rejected_returns_to_manual_edit(rig):
    await rig.active()
    grant(rig)
    await draft(rig)
    prompt = await tap(rig, "Править текст")
    await rig.text(TEXT, uid=EDITOR, chat=EDITOR, parent=prompt, entities=MARKS)

    def reject(chat, text, **options):
        if chat == OWNER and text == TEXT:
            raise TelegramBadRequest(method=SendMessage(chat_id=chat, text=text), message="wrong entity")
        return rig.send(chat, text, **options)

    rig.bot.send_message.side_effect = reject
    result = await tap(rig, "📩")
    assert "исправленный текст" in result.text
    item, = Publications(rig.store).items.values()
    assert item.stage == "draft" and item.text == TEXT and item.entities == MARKS
    prompt = await tap(rig, "Править текст")
    await rig.text("Исправлено", uid=EDITOR, chat=EDITOR, parent=prompt)
    await tap(rig, "📩")
    assert last(rig, OWNER).text == "Исправлено"


@pytest.mark.parametrize("review, uncertain", [(False, False), (False, True), (True, False)])
async def test_stop_and_confirm_only_remaining_groups(rig, review, uncertain, monkeypatch):
    await rig.active()
    for chat in (-701, -702):
        await rig.join(chat=chat)
        await rig.press(rig.sent[-1][0])
    if review:
        grant(rig, rooms={"-701": "editor", "-702": "editor"})
        await draft(rig, "Рассылка на согласование")
        await tap(rig, "📩")
        prompt = await click(rig, "✏️", last(rig, OWNER))
    else:
        await private(rig, "/send", saved(rig))
        await click(rig, "Во все")
        prompt = await click(rig, "Править текст")
    await rig.text(TEXT, uid=OWNER, chat=OWNER, parent=prompt, entities=MARKS)
    attempts = []
    checkpoints = []
    book = rig.service.publisher.book
    save = book.save

    def observe(item):
        save(item)
        if len(attempts) == 2 and not item.recipients[1].get("sending"):
            checkpoints.append(item.recipients[1].get("format_error"))

    monkeypatch.setattr(book, "save", observe)

    def reject_second(chat, text, **options):
        if chat < 0 and text == TEXT:
            attempts.append(chat)
            if len(attempts) == 2:
                raise TelegramBadRequest(method=SendMessage(chat_id=chat, text=text), message="can't parse entities")
            sent = rig.send(chat, text, **options)
            if uncertain:
                raise TimeoutError
            return sent
        return rig.send(chat, text, **options)

    rig.bot.send_message.side_effect = reject_second
    confirm = "✅" if review else "Отправить"
    await click(rig, confirm, check(rig, OWNER))
    assert len(attempts) == 2 and checkpoints[0] is True
    report = last(rig, OWNER)
    assert "Рассылка остановлена" in report.text and "ожидает отправки" in report.text
    assert not {"Продолжить отправку", "Повторить неудачные"}.intersection(buttons(report))
    restart(rig)
    await private(rig, "/admin")
    await click(rig, "Требуют")
    await click(rig, "Проверить доставку")
    if uncertain:
        assert "Править текст" not in buttons(last(rig, OWNER))
        choices = await click(rig, "Проверить ·")
        assert "Повторить отправку" not in buttons(choices)
        await click(rig, "Уже отправлено")
    prompt = await click(rig, "Править текст", last(rig, OWNER))
    fixed = "Исправлено"
    marks = [dict(type="italic", offset=0, length=len(fixed))]
    await rig.text(fixed, uid=OWNER, chat=OWNER, parent=prompt, entities=marks)
    assert not any(m.chat.id < 0 and m.text == fixed for m, _ in rig.sent)
    preview = last(rig, OWNER)
    assert preview.text == fixed and str(attempts[0]) not in rig.sent[-2][0].text
    await click(rig, confirm, preview)
    await click(rig, confirm, preview)
    delivered = [(m.chat.id, m.text, o["entities"]) for m, o in rig.sent if m.chat.id < 0 and m.text in {TEXT, fixed}]
    assert len(delivered) == 3
    assert delivered[0] == (attempts[0], TEXT, formatting.telegram(MARKS))
    assert {chat for chat, _, _ in delivered} == {CHAT, -701, -702}
    assert all(t == fixed and e == formatting.telegram(marks) for _, t, e in delivered[1:])
