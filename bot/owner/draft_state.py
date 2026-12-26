"""Переходы до формирования экрана. Публикация остаётся отдельным действием."""
from .compose import COMMANDS, Unavailable
from .publications import REVIEW


def begin(book, pid, version):
    item = book.items.get(pid)
    if not item or item.version != version or not book.current(item) or pid in book.busy:
        raise Unavailable("Эта кнопка устарела. Открой «Требуют решения» в /admin.")
    return item


def advance(book, item, action):
    if item.stage != REVIEW or action != "open":
        item.version += 1
        book.save(item)


def configure(item, action, value):
    if action == "mode":
        if value not in COMMANDS:
            raise Unavailable("Неизвестный режим.")
        item.mode = value
    elif action == "occasion":
        if item.mode != "war" or item.war:
            raise Unavailable("Повод уже выбран.")
        item.war = value
    elif action == "period":
        item.period = value
    elif action == "toggle":
        item.flags[value] = not item.flags[value]
    elif action != "continue":
        raise Unavailable("Недоступное действие.")
