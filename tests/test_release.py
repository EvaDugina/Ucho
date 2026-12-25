from unittest.mock import AsyncMock

import pytest
from aiogram import Bot

from bot import commands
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
    public = commands.PUBLIC_COMMANDS
    transport.side_effect = [ConnectionResetError(), [], public, changed, public, bound[::-1], public,
                             bound, [], bound, public, bound, bound, public, []]
    monkeypatch.setattr(verify_menu, "create_bot", lambda: client)
    monkeypatch.setattr(verify_menu.asyncio, "sleep", AsyncMock())
    await verify_menu.verify_menu()
    assert transport.await_count == 15
    assert transport.await_args_list[-2].args[1].scope.type == 'all_private_chats'
    assert transport.await_args_list[-3].args[1].scope.chat_id == OWNER_TELEGRAM_ID
    assert transport.await_args.args[1].scope is None
    transport.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_setup_recovers_each_menu_separately(monkeypatch):
    bot = AsyncMock()
    bot.delete_my_commands.side_effect = [ConnectionResetError(), True]
    bot.set_my_commands.side_effect = [TimeoutError(), True, True]
    monkeypatch.setattr(commands.asyncio, "sleep", AsyncMock())
    await commands.setup_commands(bot)
    assert bot.delete_my_commands.await_count == 2
    assert bot.set_my_commands.await_count == 3
    assert bot.set_my_commands.await_args_list[-2].kwargs['commands'] == commands.PUBLIC_COMMANDS
    assert bot.set_my_commands.await_args.kwargs["scope"].chat_id == OWNER_TELEGRAM_ID


@pytest.mark.asyncio
@pytest.mark.parametrize(("error", "attempts"), [(ConnectionResetError(), 3), (ValueError(), 1)])
async def test_default_menu_failure_does_not_skip_owner(monkeypatch, error, attempts):
    bot = AsyncMock()
    bot.delete_my_commands.side_effect = error
    monkeypatch.setattr(commands.asyncio, "sleep", AsyncMock())
    await commands.setup_commands(bot)
    assert bot.delete_my_commands.await_count == attempts
    assert bot.set_my_commands.await_count == 2
    assert bot.set_my_commands.await_args.kwargs["scope"].chat_id == OWNER_TELEGRAM_ID
