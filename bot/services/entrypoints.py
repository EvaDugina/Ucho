"""Общие для действующего и архивного маршрутов обработчики."""
import logging
from pathlib import Path

from aiogram.types import FSInputFile, Message, MessageEntity

from .. import request_runtime
from ..commands import set_owner_commands
from . import session_messages, start_caption

log = logging.getLogger(__name__)


async def cmd_start(message: Message, *, owner: bool = True) -> None:
    if owner:
        try:
            await set_owner_commands(message.bot)
        except Exception:
            log.exception("failed to set commands after /start")
    request_runtime.check()
    number, caption = start_caption.choose(message.bot.id)
    await message.answer_photo(
        photo=FSInputFile(Path(__file__).resolve().parents[1] / "assets" / "start-mirror.jpg"),
        has_spoiler=True,
        caption=caption,
        parse_mode=None,
        caption_entities=[session_messages.pre_entity(caption)],
    )
    start_caption.remember(message.bot.id, number)


async def cmd_pebble(message: Message) -> None:
    await message.answer("Больно.", parse_mode=None, entities=[MessageEntity(type="italic", offset=0, length=7)])
