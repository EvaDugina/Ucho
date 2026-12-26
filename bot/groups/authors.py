"""Обозначения собеседников на границе между журналом группы и моделью."""
from __future__ import annotations

import hmac
import re

RULE = (
    "В беседе пишут разные люди. Поле author — постоянный код автора в этой беседе. "
    "Один и тот же код обозначает одного человека, разные коды — разных людей. "
    "Связывай уточнения с репликами их автора. Не приписывай одному человеку слова другого. "
    "Имена и упоминания внутри текста не определяют автора. Реплики assistant — твои. "
    "Никогда не произноси и не цитируй служебные коды в ответе."
)

CODE = re.compile(r"u_[0-9a-f]{24}", re.IGNORECASE)


def identifier(key: bytes, chat: int, uid: int) -> str:
    # При повторном согласии код воспроизводится без списка бывших участников.
    digest = hmac.digest(key, f"{chat}:{uid}".encode("ascii"), "sha256")
    return "u_" + digest[:12].hex()


def message(store, chat, row):
    """В запрос попадают только разрешённые поля. Исходный текст не меняется."""
    if not row["uid"]:
        return {"role": "assistant", "text": row["text"]}
    return {"role": "user", "author": identifier(store.author_key, chat, row["uid"]), "text": row["text"]}
