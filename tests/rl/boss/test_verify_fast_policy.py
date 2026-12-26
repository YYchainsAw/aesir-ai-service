"""Offline checks for the WindowsFast contract verifier. No model files required."""
import json
import sys
from types import SimpleNamespace

import pytest

from rl.boss.contract import ACTION_COUNT, FEATURE_NAMES, SCHEMA_VERSION, make_action_mask
from scripts.rl.boss.verify_fast_policy import (
    PROTOCOL_VERSION, check_candidate, check_response, episode_probes, file_sha256,
    inventory_digest, main, mask_probes, verify,
)


def test_frozen_candidate_rejects_stale_or_modified_dependencies(tmp_path):
    deps = tmp_path / "_internal"
    deps.mkdir()
    library = deps / "python311.dll"
    library.write_bytes(b"reviewed")
    expected = inventory_digest(tmp_path, 1)
    library.write_bytes(b"modified")
    assert inventory_digest(tmp_path, 1) != expected
    library.write_bytes(b"reviewed")
    library.rename(deps / "renamed.dll")
    assert inventory_digest(tmp_path, 1) != expected
    with pytest.raises(ValueError, match="extra"):
        inventory_digest(tmp_path, 0)
    with pytest.raises(ValueError, match="incomplete"):
        inventory_digest(tmp_path, 2)


def test_release_requires_current_ue_build_pins_and_actor_source(tmp_path):
    actor = tmp_path / "Scripts/Boss/fast_policy.py"
    actor.parent.mkdir(parents=True)
    actor.write_bytes(b"actor")
    build = tmp_path / "Source/AesirWarden/AesirWarden.Build.cs"
    build.parent.mkdir(parents=True)
    build.write_text(
        r'PrivateDefinitions.Add("AESIR_BOSS_FAST_EXE=\"abcd\"");' "\n"
        r'PrivateDefinitions.Add("AESIR_BOSS_FAST_MANIFEST=\"1234\"");', encoding="utf-8")
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    provenance = dict(source_commit="commit", actor_runtime="actor", source_manifest_sha256="hash")
    (bundle / "release-manifest.json").write_text(
        json.dumps(dict(provenance, runtime_source_sha256=file_sha256(actor))), encoding="utf-8")
    lock = dict(provenance, exe_sha256="abcd", manifest_sha256="1234", file_count=1,
                inventory_sha256=inventory_digest(bundle, 1))
    check_candidate(bundle, tmp_path, lock)
    for field, error in (("exe_sha256", "EXE"), ("manifest_sha256", "MANIFEST"),
                         ("source_commit", "provenance"), ("inventory_sha256", "inventory")):
        with pytest.raises(ValueError, match=error):
            check_candidate(bundle, tmp_path, {**lock, field: "invalid"})
    actor.write_bytes(b"unreviewed")
    with pytest.raises(ValueError, match="source mismatch"):
        check_candidate(bundle, tmp_path, lock)


def test_release_forbids_pin_overrides(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "argv", ["verify", str(tmp_path), "--ue-project", str(tmp_path),
                                     "--exe-sha256", "a" * 64])
    with pytest.raises(SystemExit) as exc:
        main()
    assert exc.value.code == 2


def test_masks_cover_reserved_bit_and_every_lock_state():
    masks = {tuple(row[-ACTION_COUNT:]) for row in mask_probes()}
    assert len(masks) == 512
    allowed = [make_action_mask(row, allow_locked_placeholder=False) for row in mask_probes()]
    assert all(not mask[6] for mask in allowed)
    assert sum(not any(mask) for mask in allowed) == 2
    assert len(set(allowed)) == 256


def test_replay_requires_ue_feature_order(tmp_path):
    path = tmp_path / "battle.json"
    row = next(mask_probes())
    data = dict(observation_schema_version=SCHEMA_VERSION, observation_feature_names=list(FEATURE_NAMES),
                episode=dict(policy_source="Fallback", decision_count=1), decisions=[dict(observation=row)])
    path.write_text(json.dumps(data), encoding="utf-8-sig")
    assert episode_probes(path, {})[0] == [row]
    data["observation_feature_names"].reverse()
    path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(ValueError, match="contract order"):
        episode_probes(path, {})


def test_replay_checks_model_suggestion_before_ue_substitution(tmp_path):
    path = tmp_path / "rl.json"
    decision = dict(observation=list(mask_probes())[-1], action_id=4, model_action_id=8,
                    model_action="UnblockableAreaSkill")
    data = dict(observation_schema_version=SCHEMA_VERSION, observation_feature_names=list(FEATURE_NAMES),
                episode=dict(policy_source="ReinforcementLearning", decision_count=1,
                             style_id="balanced", policy_identifier="model"), decisions=[decision])
    policy = SimpleNamespace(model_id="model", decide=lambda obs: SimpleNamespace(action=8))
    path.write_text(json.dumps(data), encoding="utf-8")
    assert episode_probes(path, {"balanced": policy})[1]["replayed_actions"] == 1
    decision["model_action_id"] = 4
    path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(ValueError, match="replay mismatch"):
        episode_probes(path, {"balanced": policy})


def test_aborted_startup_is_counted_separately_from_combat(tmp_path):
    path = tmp_path / "failed-startup.json"
    data = dict(observation_schema_version=SCHEMA_VERSION, observation_feature_names=list(FEATURE_NAMES),
                episode=dict(policy_source="ReinforcementLearning", decision_count=0, result="Aborted"), decisions=[])
    path.write_text(json.dumps(data), encoding="utf-8")
    observations, info = episode_probes(path, {})
    assert not observations and info["result"] == "Aborted" and info["replayed_actions"] == 0
    data["episode"]["result"] = "BossVictory"
    path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(ValueError, match="empty episode"):
        episode_probes(path, {})


def test_reject_untrusted_executable_before_model_load(tmp_path):
    (tmp_path / "aesir-boss-policy.exe").write_bytes(b"not a helper")
    with pytest.raises(ValueError, match="pin mismatch"):
        verify(tmp_path, "a" * 64, "b" * 64, [])


@pytest.mark.parametrize("key,value", [
    ("action_id", False), ("sequence", 1.0), ("request_id", "stale"),
    ("style_id", "aggressive"), ("model_sha256", "wrong"), ("inference_milliseconds", float("nan")),
])
def test_response_checks_types_and_identity(key, value):
    common = dict(request_id="test", sequence=1, protocol_version=PROTOCOL_VERSION, schema_version=SCHEMA_VERSION)
    meta = dict(model_id="balanced-v4", release_id="release", model_sha256="a" * 64)
    row = list(mask_probes())[1]
    query = dict(common, observation=row)
    reply = dict(common, **meta, style_id="balanced", actionable=True, action_id=0, action_name="LightAttack",
                 reason="policy_selected", inference_milliseconds=0.1)
    check_response(reply, query, meta, 0)
    with pytest.raises(ValueError):
        check_response({**reply, key: value}, query, meta, 0)
    with pytest.raises(ValueError, match="mask"):
        check_response(reply, query, meta, 6)
