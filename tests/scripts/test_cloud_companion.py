"""Use synthetic responses only. The real SSH probe is explicitly opt-in."""
import json

import pytest

from scripts.verification import verify_cloud_companion as probe


def scope():
    return dict(game_id="aesir", companion_id="companion.alice", player_id="test-player", save_id="api-save")


@pytest.mark.parametrize("changes,run_id", [
    ({"player_id": "other"}, None),
    ({"save_id": "wrong"}, None),
    ({}, "already-claimed"),
])
def test_probe_never_binds_an_existing_run_or_foreign_context(monkeypatch, changes, run_id):
    def context(base, path, body=None):
        assert path.startswith("context?")
        assert body is None
        return dict(scope={**scope(), **changes}, run_id=run_id)

    monkeypatch.setattr(probe, "http", context)
    with pytest.raises(RuntimeError, match="Refusing to "):
        probe.sample("http://127.0.0.1:9", "test-player", "api-save")


def test_fresh_probe_links_and_validates_the_response_envelope(monkeypatch):
    context = dict(scope=scope(), run_id=None, control_revision=0, service_instance_id="instance")

    def fake_http(base, path, body=None):
        if path.startswith("context?"):
            return dict(context)
        if path == "runs/bind":
            assert body["expected_run_id"] is None
            context.update(run_id=body["run_id"], run_binding_id="binding", memory_epoch="epoch")
            return {}
        assert path == "companion/chat"
        assert body["run_binding_id"] == context["run_binding_id"]
        return dict(scope=scope(), run_id=context["run_id"], request_id=body["request_id"],
                    source="llm", reply_text="  仅限本次。  ")

    monkeypatch.setattr(probe, "http", fake_http)
    report = probe.sample("http://127.0.0.1:9", "test-player", "api-save")
    assert report["source"] == "llm" and report["chars"] == 5
    assert "reply_text" not in report


def test_signals_keep_ue_chitchat_without_leaking_the_dialogue_or_identity(tmp_path):
    folders = {
        "DIALOGUE_SIGNALS_DIR": [
            dict(save_id="api-save", source="llm"),
            dict(save_id="foreign", source="fallback"),
        ],
        "AGENT_STEPS_DIR": [
            dict(action="none", save_id="ue-save", reason_codes=["IDLE"]),
            dict(action="none", save_id="ue-save", observability_source="llm",
                 reason_codes=["CHITCHAT_DIALOGUE"]),
            dict(action="directive", save_id="ue-save", directive_action_type="follow"),
        ],
    }
    for folder, rows in folders.items():
        (tmp_path / folder).mkdir()
        lines = [json.dumps({**row, "player_id": "sensitive", "text": "sensitive"}) for row in rows]
        (tmp_path / folder / "alice.jsonl").write_text("\n".join(lines) + "\n{", encoding="utf-8")

    report = probe.summary(tmp_path, ["api-save", "ue-save"])
    assert [row["client"] for row in report["DIALOGUE_SIGNALS_DIR"]] == ["api"]
    steps = report["AGENT_STEPS_DIR"]
    assert [row["client"] for row in steps] == ["ue", "ue"]
    assert steps[0]["observability_source"] == "llm"
    assert steps[1]["directive_action_type"] == "follow"
    assert "sensitive" not in json.dumps(report)
    assert "ue-save" not in json.dumps(report)
