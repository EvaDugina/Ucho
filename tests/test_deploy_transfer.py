"""Проверяем настоящий шифротекст и восстановление без Telegram и рабочих секретов."""
import base64
import json
import os

import pytest
from cryptography.exceptions import InvalidTag
from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives.asymmetric import rsa

from bot import backup
from deploy import transfer as ship


@pytest.fixture(scope="module")
def recipient():
    return rsa.generate_private_key(public_exponent=65537, key_size=3072)


@pytest.fixture
def bundle(tmp_path, recipient, capsys):
    vault = tmp_path / "vault"
    group = vault / "groups/42/-10"
    group.mkdir(parents=True)
    keys = tmp_path / "ring"
    ring = keys / "42/-10"
    ring.mkdir(parents=True)
    for name in ("room", "consent"):
        (ring / f"{name}.key").write_bytes(Fernet.generate_key())
    state = json.dumps({"chat": -10, "grants": {"1": "consent"}}).encode()
    (group / "state.bin").write_bytes(Fernet((ring / "room.key").read_bytes()).encrypt(state))
    message = json.dumps({"text": "secret-record"}).encode()
    raw = group / "00_raw/sessions"
    raw.mkdir(parents=True)
    (raw / "0000000000000001.consent.bin").write_bytes(Fernet((ring / "consent.key").read_bytes()).encrypt(message))
    (vault / ".env").write_text("must-not-leak")
    (vault / "noise").write_bytes(os.urandom(150000))
    snap = backup.create_backup(vault, tmp_path / "snap")
    root = tmp_path / "archive"
    root.mkdir()
    digest = ship.file_hash(snap.path / "manifest.json")
    context = f"{'a'*32} {'b'*40} {'c'*64} {'d'*64} {snap.path.name} {digest} {snap.files} {snap.bytes} 0.4.0"
    ship.export(snap.path, keys, recipient.public_key(), context.encode())
    wire = capsys.readouterr().out
    assert "secret-record" not in wire and "must-not-leak" not in wire
    lines = wire.splitlines()
    _, keyset, data, sealed = lines.pop().split()
    for line in lines:
        op, name, block = line.split()
        assert op == "PACK" and name in ship.PARTS
        with (root / (name + ".enc")).open("ab") as dest:
            dest.write(base64.b64decode(block, validate=True))
    meta = dict(context=context, data=data, keys=sealed, keyset=keyset)
    (root / "manifest.json").write_text(json.dumps(meta))
    return root, keys, meta


def test_check_and_emergency_restore(bundle, recipient, tmp_path):
    root, keys, meta = bundle
    assert ship.verify(root, recipient).endswith(meta["keys"])
    out = tmp_path / "out"
    out.mkdir()
    ship.verify(root, recipient, out, keys)
    assert ship.key_digest(out / "recovered/group-keys") == ship.key_digest(keys)
    assert not (out / "recovered/vault/.env").exists()
    with pytest.raises(ValueError):
        ship.verify(root, recipient, out, keys)


def test_revoked_consent_cannot_return(bundle, recipient, tmp_path):
    root, keys, _ = bundle
    (keys / "42/-10/consent.key").unlink()
    out = tmp_path / "out"
    out.mkdir()
    with pytest.raises(ValueError):
        ship.verify(root, recipient, out, keys)
    assert not list(out.iterdir())
    ship.verify(root, recipient, out)
    assert (out / "recovered/vault").is_dir() and not (out / "recovered/group-keys").exists()


@pytest.mark.parametrize("fault", ["deleted", "corrupt", "context", "mix", "missing", "wrong", "extra", "link"])
def test_refuse_damage(bundle, recipient, tmp_path, fault):
    root, ring, meta = bundle
    key = ring / "42/-10/consent.key"
    if fault in ("missing", "wrong"):
        key.unlink()
        if fault == "wrong":
            key.write_bytes(Fernet.generate_key())
        real = next((tmp_path / "snap").glob("backup-*")) / "data"
        with pytest.raises((ValueError, InvalidToken)):
            ship.verify_groups(real, ring)
        return
    if fault in ("extra", "link"):
        if fault == "link":
            (ring / "other").symlink_to(key)
        else:
            (ring / ".env").write_text("forbidden")
        with pytest.raises(ValueError):
            ship.key_digest(ring)
        return
    if fault == "deleted":
        (root / "keys.enc").unlink()
    if fault == "corrupt":
        file = root / "data.enc"
        file.write_bytes(file.read_bytes()[:-1])
    if fault == "context":
        meta["context"] = meta["context"].replace("0.4.0", "0.5.0")
    if fault == "mix":
        (root / "keys.enc").write_bytes((root / "data.enc").read_bytes())
        meta["keys"] = meta["data"]
    (root / "manifest.json").write_text(json.dumps(meta))
    with pytest.raises((OSError, ValueError, InvalidTag)):
        ship.verify(root, recipient)
