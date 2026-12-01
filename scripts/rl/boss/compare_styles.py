"""Compare fixed, random, and prior-match rule selection in boss-sim-007."""

import argparse
from dataclasses import asdict
from hashlib import sha256
import json
from pathlib import Path
import sys


REPO_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO_ROOT))

from rl.boss.adaptation_evaluation import (
    DEFAULT_COMPARISON_SEED,
    SCENARIOS,
    compare_styles,
    summarize_comparison,
)
from rl.boss.contract import SCHEMA_VERSION
from rl.boss.evaluation import FrozenBossPolicy, validate_holdout_seeds
from rl.boss.release import POLICY_STYLES
from rl.boss.rewards import REWARD_REVISION
from rl.boss.sim import SIMULATION_REVISION, BossSimConfig
from scripts.rl.boss.eval import source_provenance


def main(argv=None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sessions", type=int, default=12, help="paired sessions per scenario")
    parser.add_argument("--base-seed", type=int, default=DEFAULT_COMPARISON_SEED)
    parser.add_argument("--random-style-seed", type=int, default=314159)
    parser.add_argument("--out", type=Path, required=True, help="new evidence directory")
    args = parser.parse_args(argv)

    try:
        validate_holdout_seeds(args.base_seed, args.sessions * sum(map(len, SCENARIOS.values())))
    except ValueError as exc:
        parser.error(str(exc))
    if args.out.exists():
        parser.error("--out already exists; evidence is never overwritten")

    from rl.boss.inference import load_policy_archive

    archive = load_policy_archive()
    if set(archive) != set(POLICY_STYLES):
        parser.error("the deployed archive must contain balanced, aggressive and defensive")
    for runtime in archive.values():
        runtime.load()
    policies = {style: FrozenBossPolicy(runtime) for style, runtime in archive.items()}
    rows = compare_styles(
        policies,
        sessions_per_scenario=args.sessions,
        base_seed=args.base_seed,
        random_style_seed=args.random_style_seed,
    )
    summary = {"scope": "Python calibrated combat simulator", **summarize_comparison(rows)}

    args.out.mkdir(parents=True, exist_ok=False)
    rounds_file = args.out / "rounds.jsonl"
    with rounds_file.open("x", encoding="utf-8", newline="\n") as stream:
        for row in rows:
            stream.write(json.dumps(asdict(row), sort_keys=True, allow_nan=False) + "\n")
    summary_file = args.out / "summary.json"
    _write_json(summary_file, summary)

    source = source_provenance()
    source["source_sha256"].update({
        str(path.relative_to(REPO_ROOT).as_posix()): sha256(path.read_bytes()).hexdigest()
        for path in (
            Path(__file__).resolve(),
            REPO_ROOT / "rl/boss/adaptation.py",
            REPO_ROOT / "rl/boss/adaptation_evaluation.py",
        )
    })
    _write_json(args.out / "manifest.json", {
        "scope": "Python calibrated combat simulator",
        "schema_version": SCHEMA_VERSION,
        "simulation_revision": SIMULATION_REVISION,
        "reward_revision": REWARD_REVISION,
        "metric_units": {"damage": "simulator health fractions", "duration": "simulator seconds"},
        "simulation_config": asdict(BossSimConfig()),
        "archive": {style: runtime.provenance for style, runtime in archive.items()},
        "sessions_per_scenario": args.sessions,
        "scenarios": SCENARIOS,
        "seed_protocol": {
            "first_simulation_seed": args.base_seed,
            "last_simulation_seed": args.base_seed + args.sessions * sum(map(len, SCENARIOS.values())) - 1,
            "random_style_seed": args.random_style_seed,
            "pairing": "same initial profile and seed per round; action-dependent simulator RNG may diverge",
        },
        "source": source,
        "artifacts": {path.name: sha256(path.read_bytes()).hexdigest() for path in (rounds_file, summary_file)},
    })
    for mode, metrics in summary["all_rounds"]["modes"].items():
        print(f"{mode} episodes={metrics['episodes']} boss_win_rate={metrics['boss_win_rate']:.3f}")
    print(f"Evidence {args.out.resolve()}")


def _write_json(path: Path, data: dict) -> None:
    path.write_text(json.dumps(data, indent=2, sort_keys=True, allow_nan=False) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
