"""Check the backup drill without launching a database in the unit test suite."""

from pathlib import Path
import subprocess

import pytest

from scripts.verification import verify_sql_recovery as probe


def test_bridge_requires_durable_player_replies_and_a_new_binding():
    ids = {"1111", "2222", "3333"}
    log = "\n".join(f"Companion scoped response: request={rid} run=abc origin=player_command"
                    for rid in sorted(ids))
    log += ("\nCompanion scoped response: request=4444 run=abc origin=heartbeat"
            "\nCompanion chat reply: source=llm chars=34 action=none"
            "\nCOMPANION_CHAT_SMOKE_PASS\nBRIDGE_RECOVERY_PASS\nBRIDGE_SMOKE_PASS")
    assert probe.validate_bridge(log, ids, live=True)["confirmed_player_requests"] == 3
    with pytest.raises(RuntimeError, match="BRIDGE_RECOVERY_PASS"):
        probe.validate_bridge(log.replace("BRIDGE_RECOVERY_PASS", ""), ids, live=False)
    with pytest.raises(RuntimeError, match="distinct"):
        probe.validate_bridge(log, {"1111", "2222", "4444"}, live=False)
    with pytest.raises(RuntimeError, match="distinct"):
        probe.validate_bridge(log.replace("2222", "1111"), ids, live=False)
    with pytest.raises(RuntimeError, match="live LLM"):
        probe.validate_bridge(log.replace("source=llm", "source=rule"), ids, live=True)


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
