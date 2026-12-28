import json

import pytest

from deploy.check_rollback import RECOVERY_VERSION, check, select
from deploy.check_storage import check_user


@pytest.mark.parametrize("version", [None, "", "1", "02", "4", "<no value>"])
def test_unknown_contract_even_with_empty_storage(tmp_path, version):
    with pytest.raises(ValueError, match="incompatible recovery"):
        check(tmp_path, previous_version=version)


def test_current_contract(tmp_path):
    assert RECOVERY_VERSION == "3"
    check(tmp_path, previous_version="3")


@pytest.mark.parametrize("status", ["sending", "resending", "resend_unknown", "unknown", "sent", "future"])
def test_candidate_writes_after_preflight(tmp_path, status, monkeypatch):
    from bot import userctx

    vault = tmp_path / "vault"
    monkeypatch.setattr(userctx, "VAULT_PATH", vault)
    user = vault / "users/1"
    user.mkdir(parents=True)
    check(vault, previous_version=RECOVERY_VERSION)
    delivery = dict(status=status, ids=[123], parts=["A"])
    record = dict(seen=[], latest=dict(delivery=delivery))
    path = user / "_request.json"
    path.write_text(json.dumps({"bots": {"2": record}}))
    with pytest.raises(ValueError):
        check(vault, previous_version=RECOVERY_VERSION)
    delivery.update(status="sent", recorded=True)
    path.write_text(json.dumps({"bots": {"2": record}}))
    # Флага recorded недостаточно без полной записи и исходного события.
    with pytest.raises(ValueError):
        check(vault, previous_version=RECOVERY_VERSION)
    path.write_text("{")
    with pytest.raises(ValueError):
        check(vault, previous_version=RECOVERY_VERSION)


@pytest.mark.parametrize("file", [".ucho/restored", "users/1/.ucho/paused-2/incident.json",
                                  "users/1/.ucho/war-input-2.json", "users/1/.ucho/waiting-input-2.json"])
def test_manual_review(tmp_path, file):
    path = tmp_path / file
    path.parent.mkdir(parents=True)
    path.write_text("1")
    with pytest.raises(ValueError):
        check(tmp_path, previous_version=RECOVERY_VERSION)


@pytest.mark.parametrize("account", ["1000:1000", "10001:10001"])
def test_installation_identity(monkeypatch, account):
    import os

    uid = int(account.split(":")[0])
    monkeypatch.setattr(os, "getuid", lambda: uid)
    monkeypatch.setattr(os, "getgid", lambda: uid)
    check_user(account)
    for other in {"0:0", "1000:10001", "10001:10001", "1000:1000"} - {account}:
        with pytest.raises(SystemExit):
            check_user(other)


@pytest.mark.parametrize("file", ["groups/1/_publications/item.bin", "users/1/.ucho/news-pages-1.json"])
def test_new_screen_or_sealed_draft_requires_reserve(tmp_path, file):
    path = tmp_path / file
    path.parent.mkdir(parents=True)
    path.write_text('{"rows":[]}')
    assert select(tmp_path, previous_version="2") == "reserve"
    check(tmp_path, previous_version="3")


@pytest.mark.parametrize("fields", [{}, {"heading": "Опять без света.", "anchor": "на ощупь"}])
def test_closed_news_page_still_has_a_link_in_raw(tmp_path, fields):
    path = tmp_path / "users/1/00_raw/sessions/news.jsonl"
    path.parent.mkdir(parents=True)
    war = dict(line="Пишу на ощупь.", lead="В городе нет света.", anchor="нет света", view="link")
    war.update(fields)
    path.write_text(json.dumps(dict(kind="war", metadata={"war": war})) + "\n")
    assert select(tmp_path, previous_version="2") == "reserve"
    assert select(tmp_path, previous_version="3") == "previous"


@pytest.mark.parametrize("field", ["waiting", "context_editor", "source_overrides"])
def test_command_compatibility(tmp_path, monkeypatch, field):
    from bot import userctx

    monkeypatch.setattr(userctx, "VAULT_PATH", tmp_path)
    user = tmp_path / "users/1"
    user.mkdir(parents=True)
    value = [{"chat_id": 1, "message_id": 3, "request_id": "a"}] if field == "waiting" else {"thought": {}}
    state = {"bots": {"1": {"seen": [], field: value}}}
    (user / "_request.json").write_text(json.dumps(state))
    assert select(tmp_path, previous_version="2") == "reserve"
    check(tmp_path, previous_version="3")
