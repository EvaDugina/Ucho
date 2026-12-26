import json

import pytest

from deploy.check_rollback import check


@pytest.mark.parametrize("status", ["sending", "resending", "resend_unknown", "unknown", "sent", "future"])
def test_candidate_writes_after_preflight(tmp_path, status):
    vault = tmp_path / "vault"
    user = vault / "users/1"
    user.mkdir(parents=True)
    check(vault)
    delivery = dict(status=status, ids=[123], parts=["A"])
    record = dict(seen=[], latest=dict(delivery=delivery))
    path = user / "_request.json"
    path.write_text(json.dumps({"bots": {"2": record}}))
    with pytest.raises(ValueError):
        check(vault)
    delivery.update(status="sent", recorded=True)
    path.write_text(json.dumps({"bots": {"2": record}}))
    check(vault)
    path.write_text("{")
    with pytest.raises(ValueError):
        check(vault)


@pytest.mark.parametrize("file", [".ucho/restored", "users/1/.ucho/paused-2/incident.json",
                                  "users/1/.ucho/war-input-2.json", "users/1/.ucho/waiting-input-2.json"])
def test_manual_review(tmp_path, file):
    path = tmp_path / file
    path.parent.mkdir(parents=True)
    path.write_text("1")
    with pytest.raises(ValueError):
        check(tmp_path)
