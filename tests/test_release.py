from unittest.mock import AsyncMock

import pytest
from aiogram import Bot

from bot.commands import BOT_COMMANDS
from bot.config import OWNER_TELEGRAM_ID
from deploy import verify_menu
from deploy.remove_legacy_library import remove_library


@pytest.mark.parametrize("unsafe", ["missing_mount", "overlap", "symlink", "nested_mount"])
def test_migration_rejects_unsafe_library(tmp_path, unsafe):
    vault, backups = tmp_path / "vault", tmp_path / "backups"
    library = vault / "books"
    diary = vault / "users" / "1"
    diary.mkdir(parents=True)
    backups.mkdir()
    entry = diary / "entry"
    entry.write_text("Дневник", "utf-8")
    if unsafe == "symlink":
        library.symlink_to(diary, target_is_directory=True)
    else:
        library.mkdir()
        (library / "source").touch()
    mounts = [f"1 0 8:1 /active {vault} rw"]
    if unsafe != "missing_mount":
        root = "/active/books/snapshots" if unsafe == "overlap" else "/snapshots"
        mounts.append(f"2 0 8:1 {root} {backups} rw")
    if unsafe == "nested_mount":
        mounts.append(f"3 0 8:2 / {library / 'subtree'} rw")
    with pytest.raises(ValueError):
        remove_library(vault, backups, "\n".join(mounts))
    assert library.exists()
    assert entry.read_text("utf-8") == "Дневник"
    if not library.is_symlink():
        assert (library / "source").exists()


def test_migration_unlinks_internal_symlink_without_following_it(tmp_path):
    vault, backups = tmp_path / "vault", tmp_path / "backups"
    library = vault / "books"
    library.mkdir(parents=True)
    backups.mkdir()
    snapshot = backups / "snapshot"
    snapshot.touch()
    (library / "link").symlink_to(backups, target_is_directory=True)
    remove_library(vault, backups, f"1 0 8:1 /active {vault} rw\n2 0 8:1 /saved {backups} rw")
    assert not library.exists()
    assert snapshot.exists()


@pytest.mark.asyncio
async def test_release_verifies_actual_owner_menu(monkeypatch):
    transport = AsyncMock()
    client = Bot("1:test", session=transport)
    bound = [command.model_copy().as_(client) for command in BOT_COMMANDS]
    changed = [bound[0].model_copy(update={"description": "Прежнее описание"}), *bound[1:]]
    transport.side_effect = [[], changed, bound[::-1], bound]
    monkeypatch.setattr(verify_menu, "create_bot", lambda: client)
    monkeypatch.setattr(verify_menu.asyncio, "sleep", AsyncMock())
    await verify_menu.verify_menu()
    assert transport.await_count == 4
    assert transport.await_args.args[1].scope.chat_id == OWNER_TELEGRAM_ID
    transport.close.assert_awaited_once()
