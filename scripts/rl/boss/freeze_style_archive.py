"""Select and pin the two additional sim-007 Boss styles from trained seeds."""

from dataclasses import asdict
from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path
import sys
from tempfile import NamedTemporaryFile

import numpy as np
import torch
from sb3_contrib import MaskablePPO


ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from rl.boss.contract import BossAction, SCHEMA_VERSION, make_action_mask
from rl.boss.evaluation import evaluate_policy
from rl.boss.rewards import REWARD_REVISION
from rl.boss.sim import SIMULATION_REVISION, BossCombatState, BossPolicySim
from scripts.rl.boss.train import PPOBossPolicy


MODEL_DIR = ROOT / "models/rl/boss"
DEPLOYMENT = MODEL_DIR / "deployment"
DESCRIPTOR = ROOT / "rl/boss/deployment.json"
SELECTION_SEED = 50_000
HOLDOUT_SEED = 200_000
COUNTER_PROFILES = {"aggressive": ("defensive", "evasive"), "defensive": ("aggressive",)}
OFFENSIVE = (BossAction.LIGHT_ATTACK, BossAction.HEAVY_ATTACK,
             BossAction.GAP_CLOSER_SKILL, BossAction.UNBLOCKABLE_AREA_SKILL)
DEFENSIVE = (BossAction.DEFEND, BossAction.DODGE, BossAction.DISENGAGE)


class CandidatePolicy(PPOBossPolicy):
    def select_action(self, observation, state) -> BossAction:
        # Locked sim ticks advance the current action and ignore the placeholder.
        if state.is_decision_locked():
            return BossAction.PURSUE
        return super().select_action(observation, state)


def json_bytes(payload: dict) -> bytes:
    return (json.dumps(payload, indent=2, allow_nan=False) + "\n").encode("utf-8")


def write_atomic(path: Path, content: bytes) -> None:
    with NamedTemporaryFile(dir=path.parent, delete=False) as temporary:
        pending = Path(temporary.name)
        temporary.write(content)
    try:
        pending.replace(path)
    finally:
        pending.unlink(missing_ok=True)


def tactical_probes(model: MaskablePPO) -> dict:
    actions = {}
    for distance in (0.08, 0.093, 0.10, 0.11, 0.15, 0.25, 0.40):
        for attacking, blocking, situation in ((False, False, "neutral"),
                                                (True, False, "incoming"),
                                                (False, True, "guarded")):
            state = BossCombatState(
                normalized_distance=distance, target_attacking=attacking, target_blocking=blocking,
                recent_target_attacks=[0.75] if attacking else [],
                recent_target_blocks=[0.75] if blocking else [],
            )
            observation = np.asarray(state.observation(), dtype=np.float32)
            mask = np.asarray(make_action_mask(observation), dtype=np.bool_)
            action = BossAction(int(model.predict(observation, deterministic=True, action_masks=mask)[0]))
            if not mask[action] or action == BossAction.USE_ABILITY:
                raise ValueError(f"masked action selected at distance {distance} in {situation}")
            actions[f"{distance:g}_{situation}"] = action.name

    policy = CandidatePolicy(model)
    passive_results = {}
    for distance in (0.093, 0.35):
        wins, winning_steps = 0, []
        for seed in range(9_000, 9_020):
            sim = BossPolicySim(seed=seed, profile="aggressive")
            sim.state.normalized_distance = distance
            sim._passive_episode = True  # Same controlled dummy as the balanced freeze.
            sim._attack_scale = sim._approach_scale = 0.0
            result = None
            while result is None:
                action = policy.select_action(sim.state.observation(), sim.state)
                _, _, result = sim.step(action)
            if result == "boss_victory":
                wins += 1
                winning_steps.append(sim.state.step)
        passive_results[str(distance)] = {
            "wins": wins, "episodes": 20,
            "mean_winning_steps": sum(winning_steps) / wins if wins else None,
        }
    return {
        "distance_sweep": actions,
        "passive_dummy": passive_results,
        "all_probes_passed": all(row["wins"] == row["episodes"] for row in passive_results.values()),
    }


def evaluate(model: MaskablePPO, name: str, episodes: int, seed: int) -> dict:
    report = asdict(evaluate_policy(CandidatePolicy(model), policy_name=name,
                                   episodes_per_profile=episodes, base_seed=seed))
    distribution = report["action_distribution"]
    report["use_ability_share"] = distribution[BossAction.USE_ABILITY.name]
    if report["use_ability_share"] != 0.0:
        raise ValueError(f"{name} selected UseAbility")
    report["offensive_action_share"] = sum(distribution[action.name] for action in OFFENSIVE)
    report["defensive_action_share"] = sum(distribution[action.name] for action in DEFENSIVE)
    return {"base_seed": seed, "episodes_per_profile": episodes, **report}


def select_style(style: str) -> dict:
    candidates = []
    for seed in range(3):
        name = f"ppo_boss_schema_v4_sim007_{style}_seed_{seed}"
        path = MODEL_DIR / f"{name}.zip"
        training = json.loads(path.with_suffix(".manifest.json").read_text(encoding="utf-8"))
        expected_training = {
            "schema_version": SCHEMA_VERSION, "simulation_revision": SIMULATION_REVISION,
            "reward_revision": REWARD_REVISION, "reward_style": style, "seed": seed,
            "training_timesteps_requested_this_run": 400_000,
        }
        if any(training.get(key) != value for key, value in expected_training.items()):
            raise ValueError(f"training provenance mismatch for {name}")
        if training.get("total_timesteps", 0) < 400_000 or training.get("resumed_from") is not None:
            raise ValueError(f"expected an independent full training run for {name}")
        model = MaskablePPO.load(str(path), device="cpu")
        selection = evaluate(model, name, 100, SELECTION_SEED)
        probes = tactical_probes(model)
        profiles = COUNTER_PROFILES[style]
        counter_win_rate = sum(selection["metrics_by_profile"][p]["boss_win_rate"] for p in profiles) / len(profiles)
        candidates.append({"source_seed": seed, "selection_evaluation": selection,
                           "counter_profile_win_rate": counter_win_rate, "tactical_probes": probes})
        print(f"{style} seed={seed} wins={selection['boss_win_rate']:.3f} "
              f"counter_wins={counter_win_rate:.3f} probes={probes['all_probes_passed']}", flush=True)

    eligible = [row for row in candidates if row["tactical_probes"]["all_probes_passed"]]
    if not eligible:
        raise ValueError(f"no {style} candidate defeated both passive dummies in all probes")
    winner = max(eligible, key=lambda row: (
        row["counter_profile_win_rate"], row["selection_evaluation"]["boss_win_rate"],
        row["selection_evaluation"]["mean_reward"], -row["selection_evaluation"]["rejected_action_rate"],
    ))
    seed = winner["source_seed"]
    model_path = MODEL_DIR / f"ppo_boss_schema_v4_sim007_{style}_seed_{seed}.zip"
    model = MaskablePPO.load(str(model_path), device="cpu")
    holdout = evaluate(model, f"{style}_seed_{seed}", 50, HOLDOUT_SEED)
    print(f"Selected {style} seed={seed}; holdout wins={holdout['boss_win_rate']:.3f}", flush=True)
    return {
        "style_id": style, "source_seed": seed, "source_model": model_path.relative_to(ROOT).as_posix(),
        "selection_evaluation": winner["selection_evaluation"], "holdout_evaluation": holdout,
        "tactical_probes": winner["tactical_probes"], "selection_candidates": candidates,
        "selection_rule": ["pass_tactical_probes", "counter_profile_win_rate", "boss_win_rate",
                           "mean_balanced_reward", "lowest_rejected_action_rate"],
        "counter_player_profiles": list(COUNTER_PROFILES[style]),
    }


def freeze_style(selection: dict) -> dict:
    style = selection["style_id"]
    model_id = f"boss_policy_schema_v4_sim007_{style}"
    source = ROOT / selection["source_model"]
    model_bytes = source.read_bytes()
    training_bytes = source.with_suffix(".manifest.json").read_bytes()
    digest = sha256(model_bytes).hexdigest()
    revisions = {"schema_version": SCHEMA_VERSION, "simulation_revision": SIMULATION_REVISION,
                 "reward_revision": REWARD_REVISION}
    evaluation_bytes = json_bytes({**selection, **revisions, "sha256": digest,
                                   "artifact_type": "frozen_boss_policy", "environment": "python_simulator",
                                   "frozen_at_utc": datetime.now(timezone.utc).isoformat()})
    seed = selection["source_seed"]
    descriptor = {
        "release_id": f"boss-policy-schema-v4-sim007-{style}-seed{seed}-{digest[:12]}",
        "model_id": model_id, **revisions, "source_seed": seed,
    }
    for artifact, suffix, content in (("model", ".zip", model_bytes),
                                      ("training", ".training.manifest.json", training_bytes),
                                      ("selection", ".selection.json", evaluation_bytes)):
        artifact_digest = sha256(content).hexdigest()
        filename = f"{model_id}_{artifact_digest[:12]}{suffix}"
        write_atomic(DEPLOYMENT / filename, content)
        descriptor[f"{artifact}_file"] = filename
        descriptor[f"{artifact}_sha256"] = artifact_digest
    return descriptor


def main() -> None:
    torch.set_num_threads(1)
    descriptor = json.loads(DESCRIPTOR.read_text(encoding="utf-8"))
    if descriptor.get("simulation_revision") != SIMULATION_REVISION or SIMULATION_REVISION != "boss-sim-007":
        raise ValueError("expected the frozen sim-007 balanced baseline")
    selections = [select_style(style) for style in COUNTER_PROFILES]
    DEPLOYMENT.mkdir(parents=True, exist_ok=True)
    descriptor["styles"] = {row["style_id"]: freeze_style(row) for row in selections}
    write_atomic(DESCRIPTOR, json_bytes(descriptor))


if __name__ == "__main__":
    main()
