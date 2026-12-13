from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from bot import config


def test_default_telegram_menu_scheduler_and_voices():
    subprocess.run([sys.executable, "-c", """
from bot import commands, config, model_context, voice
assert [c.command for c in commands.BOT_COMMANDS] == ["cleancontext", "dnevnik", "collection"]
assert config.BACKUP_ENABLED and not config.BACKGROUND_JOBS_ENABLED
edition = model_context.edition()
assert list(edition.available(auto=True)) == [
    "lunar", "monday", "portraitist", "observer", "collector", "envy", "untouchable",
]
for key in edition.available():
    assert key in edition.selector()
    assert voice.MaskProposal(mask=key, reason="context", evidence="").mask == key
    assert len(edition.sections("reaction", key)) == 3
assert not edition.available(task="ask") and "solar" not in edition.selector().lower()
"""], env={"TELEGRAM_BOT_TOKEN": "1:test", "OWNER_TELEGRAM_ID": "1", "AITUNNEL_API_KEY": "test",
           "BACKGROUND_JOBS_ENABLED": "true"}, check=True)


def test_env_bool_blank_keeps_default(monkeypatch):
    monkeypatch.setenv("BOOL_FLAG", "")

    assert config._env_bool("BOOL_FLAG", True) is True
    assert config._env_bool("BOOL_FLAG", False) is False


def test_env_bool_explicit_false_overrides_default(monkeypatch):
    monkeypatch.setenv("BOOL_FLAG", "false")

    assert config._env_bool("BOOL_FLAG", True) is False


@pytest.mark.parametrize(("router", "tunnel", "expected"), [
    ("router-test", "tunnel-test", "OpenRouter"),
    ("router-test", "", "OpenRouter"),
    (" ", "tunnel-test", "AITunnel"),
    ("", "", None),
])
def test_web_provider_selection(router, tunnel, expected):
    env = {
        "UCHO_DEV_WEB": "1", "TELEGRAM_BOT_TOKEN": "1:test", "OWNER_TELEGRAM_ID": "1",
        "OPENROUTER_API_KEY": router, "AITUNNEL_API_KEY": tunnel,
    }
    output = subprocess.check_output(
        [sys.executable, "-c", """
from unittest.mock import patch
with patch("dotenv.load_dotenv"):
    from bot import config, llm
assert not config.DEBUG
assert bool(config.LLM_API_KEY) == (llm._client is not None)
if llm._client is not None:
    print(config.LLM_PROVIDER_NAME)
"""], env=env, cwd=Path(config.__file__).resolve().parents[1], text=True,
    )
    assert (output.strip() or None) == expected


@pytest.mark.parametrize(("provider", "prefix"), [("AITunnel", ""), ("OpenRouter", "google/")])
@pytest.mark.parametrize("override_ask", [False, True])
def test_llm_routes_for_provider(provider, prefix, override_ask):
    env = {
        "TELEGRAM_BOT_TOKEN": "test-token",
        "OWNER_TELEGRAM_ID": "1",
        "AITUNNEL_API_KEY": "test-key",
    }
    setting = "LLM"
    if provider == "OpenRouter":
        env["OPENROUTER_API_KEY"] = "test-key"
        setting = "OPENROUTER"
    if override_ask:
        env[f"{setting}_MODEL_ASK"] = prefix + "custom-primary"
        env[f"{setting}_FALLBACK_ASK"] = prefix + "custom-fallback"

    # Маршруты фиксируются при импорте. Чистый процесс изолирует их от других тестов.
    output = subprocess.check_output(
        [sys.executable, "-c", """
import json
from unittest.mock import patch
with patch("dotenv.load_dotenv"):
    from bot import llm
print(json.dumps([llm.LLM_PROVIDER_NAME, {t: llm._models_for(t) for t in llm._TASK_ROUTES}]))
"""],
        env=env,
        cwd=Path(config.__file__).resolve().parents[1],
        text=True,
    )
    actual_provider, routes = json.loads(output)
    assert actual_provider == provider
    default = [prefix + "gemini-3.8-flash", prefix + "gemini-3.7-flash"]
    ask = [prefix + "custom-primary", prefix + "custom-fallback"] if override_ask else default
    assert routes == {
        "process": default, "reaction": default, "mood": default, "about": default,
        "communication": default, "select_mask": default, "ask": ask, "margins": ask, "mirror": default,
    }
