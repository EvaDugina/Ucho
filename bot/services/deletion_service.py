"""Сброс рабочей базы текущего пользователя.

Опасная операция держит две границы:
- только request-scoped пользователь из ``userctx``;
- только ровный корень ``<VAULT_PATH>/users/<uid>`` после resolve-проверки.

Сброс сохраняет корневой каталог пользователя.
Резервные снимки хранятся до ротации.
"""
from __future__ import annotations

import json
import logging
import shutil
from contextlib import suppress
from dataclasses import dataclass
from itertools import chain
from pathlib import Path

from .. import request_runtime, session, session_log, telegram_ids, userctx, vault
from ..errors import VaultError
from ..repositories.request_state import waiting_entries

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class DeleteUserDataResult:
    uid: int
    path: Path
    cleared: bool


def confirmation_args(uid: int) -> str:
    return f"УДАЛИТЬ {int(uid)}"


def confirmation_command(uid: int) -> str:
    return f"/leta {confirmation_args(uid)}"


def collect_chat_message_ids(
    *,
    extra_ids: list[int | None] | None = None,
    fill_until_message_id: int | None = None,
    fill_window: int = 300,
) -> list[int]:
    """Собрать Telegram message_id текущего пользователя для best-effort chat purge.

    Bot API не умеет "очистить историю чата" одним вызовом и не удаляет старые
    сообщения. Поэтому собираем известные ids из session-log и добавляем узкое
    окно перед текущей командой: туда попадают сама `/leta`, предыдущее
    предупреждение с точной фразой и другие недавние служебные сообщения.
    """
    ids: set[int] = set()
    record = request_runtime.bot_state(request_runtime.load_state(), telegram_ids.current_bot_id())
    ids.update(item["message_id"] for item in waiting_entries(record, userctx.current_uid()))
    root = userctx.user_root()
    chat = telegram_ids.ChatMessages.current()
    for row in session_log.iter_events():
        ids.update(chat.message_ids(row))
        if chat.owns(row) and row.get("reply_to_message_id") is not None:
            with suppress(TypeError, ValueError):
                ids.add(int(row["reply_to_message_id"]))

    deliveries = root / "_diary_delivery.json"
    if deliveries.is_file() and not deliveries.is_symlink():
        try:
            state = json.loads(deliveries.read_text("utf-8"))
            for slot in chain(state["slots"].values(), state.get("manual", {}).values()):
                ids.update(chat.message_ids(slot))
        except (ValueError, KeyError, TypeError, OSError):
            log.warning("could not read delivery message IDs for chat purge")

    if extra_ids:
        for value in extra_ids:
            if value is not None:
                ids.add(int(value))

    if fill_until_message_id is not None and fill_window > 0:
        end = int(fill_until_message_id)
        start = max(1, end - int(fill_window) + 1)
        ids.update(range(start, end + 1))

    return sorted(ids)


def _current_user_root() -> tuple[int, Path]:
    uid = userctx.current_uid()
    if uid is None:
        raise VaultError("delete_user_data called without current uid")

    target = userctx.root_for(uid)
    expected = userctx.system_root() / "users" / str(uid)
    users_root = userctx.system_root() / "users"
    try:
        target_resolved = target.resolve(strict=False)
        expected_resolved = expected.resolve(strict=False)
        parent_resolved = target.parent.resolve(strict=False)
        users_resolved = users_root.resolve(strict=False)
    except OSError as exc:
        raise VaultError("delete_user_data path resolution failed") from exc

    if target_resolved != expected_resolved or parent_resolved != users_resolved:
        raise VaultError("delete_user_data safety check failed")
    return uid, target


def _clear_directory_contents(target: Path) -> None:
    for child in target.iterdir():
        if child.is_symlink() or child.is_file():
            child.unlink()
        elif child.is_dir():
            shutil.rmtree(child)
        else:
            raise VaultError(f"delete_user_data unsupported path type: {child}")


def delete_current_user_data() -> DeleteUserDataResult:
    """Очистить содержимое ``users/<uid>``, сохранить корень и забыть runtime-сессию."""
    uid, target = _current_user_root()
    from ..owner.ledger import forget_user
    from ..owner.publications import forget_owner

    forget_owner(uid)
    forget_user(uid)
    if not target.exists():
        with vault.user_write("reset user data"):
            vault.ensure_layout()
        session.clear()
        vault.append_log("warn", "user_data_reset", f"uid={uid} data_absent")
        log.warning("user data reset from absent root: uid=%s", uid)
        return DeleteUserDataResult(uid=uid, path=target, cleared=True)
    if not target.is_dir() or target.is_symlink():
        raise VaultError("delete_user_data target is not a regular directory")

    had_contents = any(target.iterdir())
    with vault.user_write("reset user data"):
        _clear_directory_contents(target)
        vault.ensure_layout()

    session.clear()
    vault.append_log("warn", "user_data_reset", f"uid={uid}")
    log.warning("user data reset: uid=%s", uid)
    return DeleteUserDataResult(uid=uid, path=target, cleared=had_contents)
