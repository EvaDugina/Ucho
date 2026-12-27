"""Контракты каталога и расписания без регистрации фоновой публикации."""
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from test_admin_expansion import rig as admin_rig
from test_groups import CHAT, OWNER

from bot import command_catalog as catalog
from bot import commands
from bot.owner import delivery
from bot.owner.access import Grant
from bot.owner.compose import Unavailable
from bot.services import apples, scheduled_draft

rig = admin_rig


def test_catalog():
    assert [item.command for item in commands.PUBLIC_COMMANDS] == ["pebble"]
    assert "start" not in [item.command for item in commands.BOT_COMMANDS]
    assert catalog.BY_MODE["free"] is catalog.BY_MODE["weather"]
    assert catalog.BY_MODE["question"].name == "ask"
    assert all(key in apples.STEPS for key in catalog.MODES)
    assert catalog.BY_NAME["war"].modes == catalog.BY_NAME["waiting"].modes == ()


@pytest.mark.parametrize("version", [apples._LEGACY_GREETINGS, apples._PREVIOUS_GREETINGS])
def test_published_greeting_keeps_edited_lines(version):
    data = apples.baseline().model_dump()
    original = list(version)
    original[2] = "Сколько дней в одном дне?"
    data["prompts"][apples.GREETING] = "\r\n".join(original) + "\r\n"
    edition = apples.AppleEdition.model_validate(data)
    lines = edition.prompts[apples.GREETING].splitlines()
    assert lines[0] == "Гречневая крупа. Откуда такая нежность?"
    assert lines[1:] == ["Супу на одну тарелку.", original[2], "Я тут читала вслух."]
    assert edition.prompts[apples.GREETING] == "\r\n".join(lines) + "\r\n"
    assert data["prompts"][apples.GREETING].splitlines() == original


def test_another_entry(tmp_path):
    """Изолированный импорт как при новом старте. Меняются только каталог и промпт."""
    root = Path(__file__).resolve().parents[1]
    for folder in ("bot", "prompts"):
        shutil.copytree(root / folder, tmp_path / folder, ignore=shutil.ignore_patterns("__pycache__"))
    path = tmp_path / "bot/command_catalog.py"
    addition = """
    Command("sketch", "Написать этюд", (
        Mode("sketch", "Этюд", "apples/sketch.md", "lisa_entry"),
    ), ("time",), delegated=True, triggers=("telegram", "studio")),
"""
    path.write_text(path.read_text().replace("COMMANDS = (", "COMMANDS = (" + addition, 1))
    (tmp_path / "prompts/apples/sketch.md").write_text("Напиши короткий этюд.")
    for name in ("conftest.py", "test_apples.py", "sample_entry.py"):
        shutil.copyfile(root / "tests" / name, tmp_path / name)
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "sample_entry.py"],
        cwd=tmp_path, env={**os.environ, "PYTHONPATH": str(tmp_path)}, capture_output=True, text=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.asyncio
async def test_schedule(rig):
    await rig.active()
    user = Grant(903, "Ирина", role="publisher", rooms={str(CHAT): "*"})
    assert rig.service.directory.change(user)
    job = scheduled_draft.Job("poem", user.uid, CHAT, "2026-W52")
    first = scheduled_draft.prepare(rig.service, job)
    assert first is scheduled_draft.prepare(rig.service, job)
    assert first.stage == "draft" and first.mode == "poem"
    assert delivery.permitted(rig.runtime, first, first.recipients[0])
    assert rig.service.directory.change(user, existing=True, remove=True)
    assert not delivery.permitted(rig.runtime, first, first.recipients[0])
    with pytest.raises(Unavailable):
        scheduled_draft.prepare(rig.service, job)
    with pytest.raises(Unavailable):
        scheduled_draft.prepare(rig.service, scheduled_draft.Job("war", OWNER, CHAT, "2026-W52"))
