"""Транспорт, дисковый журнал и нажатия для сквозных проверок MVP A."""

import json

from aiogram.methods import SendMessage
from aiogram.types import Update
from test_groups import OWNER, user

from bot import main, userctx
from bot.intake import DurableDispatcher


def call_info(tg):
    """Постоянные ответы, без временных блоков с путями."""
    return [m.text for m in tg.calls if isinstance(m, SendMessage) and not m.disable_notification]


def rawstate(tg):
    return json.loads((userctx.user_root() / "_request.json").read_text())["bots"][str(tg.bot.id)]


def dispatcher(obj):
    dp = DurableDispatcher()
    dp.feed_update = obj.dp.feed_update if hasattr(obj, "dp") else main.router.parent_router.feed_update
    return dp


async def press(obj, dp, msg, label, mid):
    b = next(b for row in msg.reply_markup.inline_keyboard for b in row if b.text.startswith(label))
    query = Update.model_validate(
        {
            "update_id": mid,
            "callback_query": {
                "id": str(mid),
                "from": user(OWNER),
                "chat_instance": "s",
                "message": msg,
                "data": b.callback_data,
            },
        }
    )
    await dp._process_update(obj.bot, query)


async def press_as(rig, panel, uid):
    btn = panel.reply_markup.inline_keyboard[0][0]
    assert btn.callback_data.endswith(":revoke")
    q = Update.model_validate(
        {
            "update_id": rig.n + 1,
            "callback_query": {
                "id": str(rig.n + 1),
                "from": user(uid),
                "chat_instance": "g",
                "message": panel,
                "data": btn.callback_data,
            },
        }
    )
    await dispatcher(rig)._process_update(rig.bot, q)
