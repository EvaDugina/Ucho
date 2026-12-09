from pathlib import Path

import pytest

from bot import backup
from deploy.activate_vault import activate


def test_pull_keeps_previous_vault_and_editor_settings(tmp_path):
    source, local = tmp_path / "server", tmp_path / "Vault"
    source.mkdir()
    (source / "entry").write_text("серверная запись")
    snapshot = backup.create_backup(source, tmp_path / "snapshots").path
    (local / ".obsidian").mkdir(parents=True)
    (local / ".obsidian" / "app.json").write_text("{}")
    (local / "entry").write_text("локальная версия")
    (local / "other").touch()
    previous = activate(snapshot, local)
    assert (previous / "entry").read_text() == "локальная версия"
    assert (previous / "other").is_file() and not (local / "other").exists()
    assert (local / "entry").read_text() == "серверная запись"
    assert (local / ".obsidian" / "app.json").read_text() == "{}"
    assert backup.verify_backup(snapshot)


@pytest.mark.parametrize("fault", ["missing", "corrupt", "link", "busy"])
def test_failed_pull_preserves_active_directory(tmp_path, monkeypatch, fault):
    source, local = tmp_path / "server", tmp_path / "Vault"
    source.mkdir()
    (source / "entry").write_text("новая")
    snapshot = backup.create_backup(source, tmp_path / "snapshots").path
    local.mkdir()
    (local / "entry").write_text("прежняя")
    if fault == "missing":
        (snapshot / "data" / "entry").unlink()
    elif fault == "corrupt":
        (snapshot / "data" / "entry").write_text("порча")
    elif fault == "link":
        (snapshot / "data" / "extra").symlink_to(local, target_is_directory=True)
    else:
        rename = Path.rename

        def fail_install(path, target):
            if ".incoming-" in path.name and target == local:
                raise PermissionError("busy")
            return rename(path, target)

        monkeypatch.setattr(Path, "rename", fail_install)
    with pytest.raises((ValueError, OSError)):
        activate(snapshot, local)
    assert (local / "entry").read_text() == "прежняя"
    assert not list(tmp_path.glob(".Vault.incoming-*"))
