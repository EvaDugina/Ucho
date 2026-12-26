"""Клавиатура личного ответа."""
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from . import model_context
from .services import apples


def _button(label, value):
    return InlineKeyboardButton(text=label, callback_data=value)


def variant_buttons(current: str, mode: str = "reaction", *, offer=False) -> InlineKeyboardMarkup:
    edition = apples.active_edition()
    poem = mode == "poem" and not model_context.experiment.get()
    options = [] if poem else [
        _button(("✓ " if key == current else "") + edition.moods[key][0], data)
        for data, key in edition.variants.items() if key
    ]
    rows = [[_button("Ещё" if poem else apples.ANOTHER_LABEL, apples.ANOTHER), _button("Контекст", "ctx:open")]]
    if offer:
        rows.insert(0, [_button("Ответить заново", "ctx:redo")])
    return InlineKeyboardMarkup(inline_keyboard=[*rows, *(options[i:i+3] for i in range(0, len(options), 3))])
