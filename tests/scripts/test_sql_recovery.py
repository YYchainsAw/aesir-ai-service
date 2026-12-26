"""Check the backup drill without launching a database in the unit test suite."""

from pathlib import Path
import subprocess

import pytest

from scripts import verify_sql_recovery as probe


def test_restore_only_uses_drill_client_profile_and_fresh_database(tmp_path, monkeypatch):
    binaries = tmp_path / "mysql bin"
    content = b"synthetic sql\n"
    calls = []

    def run(args, **kwargs):
        name = Path(args[0])
        calls.append(name.stem)
        assert name.parent == binaries
        assert args[1:3] == [f"--defaults-file={tmp_path / 'client.cnf'}", "--no-login-paths"]
        assert not any("password" in arg for arg in args)
        assert kwargs["cwd"] == tmp_path and kwargs["check"]
        assert kwargs["stderr"] == subprocess.DEVNULL
        if name.stem == "mysqldump":
            assert args[-1] == "alice_test" and "--single-transaction" in args
            assert "--databases" not in args  # avoid a USE statement targeting the source
            kwargs["stdout"].write(content)
        else:
            assert args[-1] == "alice_restored"
            assert kwargs["stdin"].read() == content

    monkeypatch.setattr(probe.subprocess, "run", run)
    report = probe.restore_to_empty(tmp_path, binaries)
    assert calls == ["mysqldump", "mysql"]
    assert set(report) == {"backup_bytes", "restore_sql_ms"}
    assert report["backup_bytes"] == len(content)


def test_failed_dump_never_imports_partial_data(tmp_path, monkeypatch):
    def fail_dump(args, **kwargs):
        assert Path(args[0]).stem == "mysqldump"
        kwargs["stdout"].write(b"partial")
        raise subprocess.CalledProcessError(1, args)

    monkeypatch.setattr(probe.subprocess, "run", fail_dump)
    with pytest.raises(subprocess.CalledProcessError):
        probe.restore_to_empty(tmp_path, tmp_path)
    with pytest.raises(FileExistsError):
        probe.restore_to_empty(tmp_path, tmp_path)
