"""Paired cross-match style-selection experiments in the Python simulator."""

from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass
import random
from statistics import fmean

from rl.boss.adaptation import PlayerMatchProfile, PlayerProfileAccumulator, StyleSelection, select_counter_style
from rl.boss.contract import BossAction
from rl.boss.evaluation import EpisodeMetrics, run_episode
from rl.boss.policy import BossPolicy
from rl.boss.release import DEFAULT_STYLE, POLICY_STYLES, PolicyStyle
from rl.boss.sim import MAX_RELEVANT_DISTANCE_CM, BossCombatState, BossSimConfig


DEFAULT_COMPARISON_SEED = 300_000
MODES = ("fixed_balanced", "random_style", "rule_adaptive")
SCENARIOS = {
    "stable_aggressive": ("aggressive",) * 6,
    "stable_defensive": ("defensive",) * 6,
    "stable_evasive": ("evasive",) * 6,
    "switched_ade": ("aggressive", "aggressive", "defensive", "defensive", "evasive", "evasive"),
    "switched_dea": ("defensive", "defensive", "evasive", "evasive", "aggressive", "aggressive"),
    "switched_ead": ("evasive", "evasive", "aggressive", "aggressive", "defensive", "defensive"),
}


@dataclass(frozen=True)
class ComparisonRound:
    mode: str
    scenario: str
    session: int
    round_number: int
    selection: StyleSelection
    prior_profile: PlayerMatchProfile | None
    measured_profile: PlayerMatchProfile
    episode: EpisodeMetrics


class _ProfiledPolicy:
    def __init__(self, policy: BossPolicy):
        self.policy = policy
        self.profile = PlayerProfileAccumulator()

    def select_action(self, observation: tuple[float, ...], state: BossCombatState) -> BossAction:
        self.profile.add_sample(
            attacking=state.target_attacking,
            guarding=state.target_blocking,
            evading=state.target_dodging,
            distance_cm=state.normalized_distance * MAX_RELEVANT_DISTANCE_CM,
        )
        return self.policy.select_action(observation, state)


def compare_styles(
    policies: Mapping[PolicyStyle, BossPolicy], *, sessions_per_scenario: int,
    base_seed: int = DEFAULT_COMPARISON_SEED, random_style_seed: int = 314159,
) -> list[ComparisonRound]:
    if set(policies) != set(POLICY_STYLES):
        raise ValueError("the archive must contain balanced, aggressive and defensive")
    if sessions_per_scenario <= 0 or base_seed < 0:
        raise ValueError("sessions must be positive and the first simulator seed nonnegative")

    rows = []
    next_seed = base_seed
    selector_rng = random.Random(random_style_seed)
    sample_seconds = BossSimConfig().decision_seconds
    for scenario, profiles in SCENARIOS.items():
        for session in range(1, sessions_per_scenario + 1):
            # Each archive model is deterministic and stateless. All modes share
            # a round's simulator seed, so identical selections share the replay.
            cache: dict[tuple[PolicyStyle, int], tuple[EpisodeMetrics, PlayerMatchProfile]] = {}
            for mode in MODES:
                prior_profile = None
                for offset, profile in enumerate(profiles):
                    selection = _choose_style(mode, selector_rng, prior_profile)
                    key = (selection.style_id, offset)
                    if key not in cache:
                        recorded_policy = _ProfiledPolicy(policies[selection.style_id])
                        episode = run_episode(recorded_policy, seed=next_seed + offset, player_profile=profile)
                        cache[key] = (
                            episode,
                            recorded_policy.profile.summarize(result=episode.result, sample_seconds=sample_seconds),
                        )
                    episode, measured = cache[key]
                    rows.append(ComparisonRound(
                        mode, scenario, session, offset + 1, selection, prior_profile, measured, episode,
                    ))
                    if measured.qualifies:
                        prior_profile = measured
            next_seed += len(profiles)
    return rows


def _choose_style(
    mode: str, rng: random.Random, prior_profile: PlayerMatchProfile | None,
) -> StyleSelection:
    if mode == "fixed_balanced":
        return StyleSelection(DEFAULT_STYLE, "fixed")
    if mode == "random_style":
        return StyleSelection(rng.choice(POLICY_STYLES), "uniform_random")
    return select_counter_style(prior_profile)


def _metrics(rows: list[ComparisonRound]) -> dict:
    results = Counter(row.episode.result for row in rows)
    choices = Counter(row.selection.style_id for row in rows)
    actions: Counter[str] = Counter()
    for row in rows:
        actions.update(row.episode.action_counts)
    total_actions = sum(actions.values())
    return {
        "episodes": len(rows),
        "boss_win_rate": results["boss_victory"] / len(rows),
        "results": dict(sorted(results.items())),
        "style_counts": {style: choices[style] for style in POLICY_STYLES},
        "selection_reasons": dict(sorted(Counter(row.selection.reason for row in rows).items())),
        "mean_duration_seconds": BossSimConfig().decision_seconds * fmean(row.episode.decisions for row in rows),
        "mean_reward": fmean(row.episode.total_reward for row in rows),
        "mean_damage_dealt": fmean(row.episode.damage_dealt for row in rows),
        "mean_damage_received": fmean(row.episode.damage_received for row in rows),
        "rejected_action_rate": sum(row.episode.rejected_actions for row in rows) / max(total_actions, 1),
        "use_ability_share": actions[BossAction.USE_ABILITY.name] / max(total_actions, 1),
        "action_counts": dict(sorted(actions.items())),
    }


def summarize_comparison(rows: list[ComparisonRound]) -> dict:
    groups = {
        "all_rounds": rows,
        "opening_rounds": [row for row in rows if row.round_number == 1],
        "post_opening_rounds": [row for row in rows if row.round_number > 1],
        "stable_sessions": [row for row in rows if row.scenario.startswith("stable_")],
        "switched_sessions": [row for row in rows if row.scenario.startswith("switched_")],
        "opponent_changed_rounds": [
            row for row in rows
            if row.round_number > 1
            and SCENARIOS[row.scenario][row.round_number - 2] != row.episode.player_profile
        ],
        **{
            case: [row for row in rows if row.scenario == case]
            for case in SCENARIOS
        },
    }
    summary = {}
    for name, group in groups.items():
        mode_groups = {mode: [row for row in group if row.mode == mode] for mode in MODES}
        paired = {
            mode: {(row.scenario, row.session, row.round_number): row.episode for row in items}
            for mode, items in mode_groups.items()
        }
        adaptive = paired["rule_adaptive"]
        summary[name] = {
            "modes": {mode: _metrics(items) for mode, items in mode_groups.items()},
            "paired_adaptive_deltas": {
                mode: {
                    "boss_win_rate": fmean(
                        int(result.result == "boss_victory") - int(paired[mode][key].result == "boss_victory")
                        for key, result in adaptive.items()
                    ),
                    "mean_reward": fmean(
                        result.total_reward - paired[mode][key].total_reward
                        for key, result in adaptive.items()
                    ),
                }
                for mode in ("fixed_balanced", "random_style")
            },
        }
    return summary
