"""Reproducible simulator metrics for rule and frozen RL Boss policies.

The rule policy is a Python simulator baseline, not a measurement of UE BT.
"""

from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
import statistics
from typing import TYPE_CHECKING

from rl.boss.contract import BossAction
from rl.boss.policy import BossPolicy
from rl.boss.rewards import REWARD_REVISION, compute_reward
from rl.boss.sim import SIMULATION_REVISION, BossPolicySim, PLAYER_PROFILES

if TYPE_CHECKING:
    from rl.boss.inference import BossPolicyRuntime


# These explicit seeds were used to select the existing frozen candidate.
# Training resets draw from a broad RNG domain; this exclusion only establishes
# a separate post-freeze evaluation protocol, not mathematical seed disjointness
# from every training episode.
SELECTION_SEED_FIRST = 50_000
SELECTION_SEED_LAST = 50_299
DEFAULT_HOLDOUT_SEED = 200_000


class FrozenBossPolicy:
    """Use the production runtime's validation, masks and deterministic predictor."""

    def __init__(self, runtime: "BossPolicyRuntime") -> None:
        self.runtime = runtime

    @classmethod
    def from_model(cls, model_path: Path) -> "FrozenBossPolicy":
        from rl.boss.inference import BossPolicyRuntime

        runtime = BossPolicyRuntime(model_path)
        runtime.load()
        return cls(runtime)

    def select_action(self, observation, state) -> BossAction:
        del state
        decision = self.runtime.decide(list(observation))
        if decision.actionable:
            if decision.action is None:
                raise ValueError("actionable frozen decision has no action")
            return BossAction(decision.action)
        if decision.reason != "state_locked" or decision.action is not None:
            raise ValueError("unexpected non-actionable frozen decision")
        # The simulator explicitly ignores the placeholder in a locked state;
        # run_episode records it as state_locked, outside action distribution.
        return BossAction.PURSUE


def validate_holdout_seeds(base_seed: int, episodes_per_profile: int) -> None:
    if episodes_per_profile <= 0:
        raise ValueError("episodes_per_profile must be positive")
    if base_seed < 0:
        raise ValueError("base_seed must be nonnegative")
    last_seed = base_seed + episodes_per_profile - 1
    if base_seed <= SELECTION_SEED_LAST and last_seed >= SELECTION_SEED_FIRST:
        raise ValueError("held-out seeds overlap candidate selection seeds 50000..50299")


@dataclass(frozen=True)
class EpisodeMetrics:
    seed: int
    player_profile: str
    result: str
    decisions: int
    total_reward: float
    damage_dealt: float
    damage_received: float
    accepted_actions: int
    rejected_actions: int
    state_locked_decisions: int
    repeated_actions: int
    successful_dodges: int
    successful_defends: int
    target_perfect_guards: int
    action_counts: dict[str, int]


@dataclass(frozen=True)
class AggregateMetrics:
    episodes: int
    boss_win_rate: float
    boss_win_rate_ci95_low: float
    boss_win_rate_ci95_high: float
    boss_defeat_rate: float
    timeout_rate: float
    mean_decisions: float
    mean_reward: float
    mean_damage_dealt: float
    mean_damage_received: float
    rejected_action_rate: float
    state_locked_rate: float
    repeated_action_rate: float
    mean_successful_dodges: float
    mean_successful_defends: float
    mean_target_perfect_guards: float
    action_distribution: dict[str, float]


@dataclass(frozen=True)
class EvaluationReport(AggregateMetrics):
    policy_name: str
    schema_version: int
    simulation_revision: str
    reward_revision: str
    results_by_profile: dict[str, dict[str, int]] = field(default_factory=dict)
    metrics_by_profile: dict[str, AggregateMetrics] = field(default_factory=dict)


def run_episode(
    policy: BossPolicy,
    *,
    seed: int,
    player_profile: str,
) -> EpisodeMetrics:
    sim = BossPolicySim(seed=seed, profile=player_profile)
    action_counts: Counter[str] = Counter()
    total_reward = 0.0
    damage_dealt = 0.0
    damage_received = 0.0
    accepted = 0
    rejected = 0
    state_locked = 0
    repeated = 0
    successful_dodges = 0
    successful_defends = 0
    target_perfect_guards = 0
    terminal_reason: str | None = None

    while terminal_reason is None:
        observation = sim.state.observation()
        action = policy.select_action(observation, sim.state)
        _, events, terminal_reason = sim.step(action)
        reward, _ = compute_reward(events, terminal_reason)
        total_reward += reward
        damage_dealt += events.damage_dealt
        damage_received += events.damage_received
        if events.result == "state_locked":
            state_locked += 1
        else:
            action_counts[events.action.name] += 1
            accepted += int(events.accepted)
            rejected += int(not events.accepted)
            repeated += int(events.repeat_count > 2)
        successful_dodges += int(events.successful_dodge)
        successful_defends += int(events.successful_defend)
        target_perfect_guards += int(events.target_perfect_guarded)

    return EpisodeMetrics(
        seed=seed,
        player_profile=player_profile,
        result=terminal_reason,
        decisions=sim.state.step,
        total_reward=total_reward,
        damage_dealt=damage_dealt,
        damage_received=damage_received,
        accepted_actions=accepted,
        rejected_actions=rejected,
        state_locked_decisions=state_locked,
        repeated_actions=repeated,
        successful_dodges=successful_dodges,
        successful_defends=successful_defends,
        target_perfect_guards=target_perfect_guards,
        action_counts=dict(action_counts),
    )


def evaluate_policy(
    policy: BossPolicy,
    *,
    policy_name: str,
    episodes_per_profile: int = 20,
    base_seed: int = 0,
    episode_sink: Callable[[EpisodeMetrics], None] | None = None,
    on_episode: Callable[[EpisodeMetrics], None] | None = None,
) -> EvaluationReport:
    if episodes_per_profile <= 0:
        raise ValueError("episodes_per_profile must be positive")

    episodes = []
    for profile in PLAYER_PROFILES:
        for index in range(episodes_per_profile):
            episode = run_episode(policy, seed=base_seed + index, player_profile=profile)
            episodes.append(episode)
            if episode_sink is not None:
                episode_sink(episode)
            if on_episode is not None:
                on_episode(episode)
    results_by_profile: dict[str, dict[str, int]] = {}
    for episode in episodes:
        profile_results = results_by_profile.setdefault(episode.player_profile, {})
        profile_results[episode.result] = profile_results.get(episode.result, 0) + 1

    aggregate = _aggregate_metrics(episodes)
    metrics_by_profile = {
        profile: _aggregate_metrics(
            [episode for episode in episodes if episode.player_profile == profile]
        )
        for profile in PLAYER_PROFILES
    }
    from rl.boss.contract import SCHEMA_VERSION

    return EvaluationReport(
        **aggregate.__dict__,
        policy_name=policy_name,
        schema_version=SCHEMA_VERSION,
        simulation_revision=SIMULATION_REVISION,
        reward_revision=REWARD_REVISION,
        results_by_profile=results_by_profile,
        metrics_by_profile=metrics_by_profile,
    )


def _aggregate_metrics(episodes: list[EpisodeMetrics]) -> AggregateMetrics:
    if not episodes:
        raise ValueError("cannot aggregate an empty episode collection")

    result_counts = Counter(episode.result for episode in episodes)
    win_rate = result_counts["boss_victory"] / len(episodes)
    ci_low, ci_high = _wilson_interval(
        result_counts["boss_victory"],
        len(episodes),
    )
    action_counts: Counter[str] = Counter()
    for episode in episodes:
        action_counts.update(episode.action_counts)

    decision_count = sum(episode.decisions for episode in episodes)
    total_actions = sum(action_counts.values())
    actionable_decisions = sum(
        episode.accepted_actions + episode.rejected_actions for episode in episodes
    )
    return AggregateMetrics(
        episodes=len(episodes),
        boss_win_rate=win_rate,
        boss_win_rate_ci95_low=ci_low,
        boss_win_rate_ci95_high=ci_high,
        boss_defeat_rate=result_counts["boss_defeat"] / len(episodes),
        timeout_rate=result_counts["timeout"] / len(episodes),
        mean_decisions=statistics.fmean(episode.decisions for episode in episodes),
        mean_reward=statistics.fmean(episode.total_reward for episode in episodes),
        mean_damage_dealt=statistics.fmean(episode.damage_dealt for episode in episodes),
        mean_damage_received=statistics.fmean(
            episode.damage_received for episode in episodes
        ),
        rejected_action_rate=(
            sum(episode.rejected_actions for episode in episodes)
            / max(actionable_decisions, 1)
        ),
        state_locked_rate=(
            sum(episode.state_locked_decisions for episode in episodes)
            / max(decision_count, 1)
        ),
        repeated_action_rate=(
            sum(episode.repeated_actions for episode in episodes)
            / max(actionable_decisions, 1)
        ),
        mean_successful_dodges=statistics.fmean(
            episode.successful_dodges for episode in episodes
        ),
        mean_successful_defends=statistics.fmean(
            episode.successful_defends for episode in episodes
        ),
        mean_target_perfect_guards=statistics.fmean(
            episode.target_perfect_guards for episode in episodes
        ),
        action_distribution={
            action.name: action_counts[action.name] / max(total_actions, 1)
            for action in BossAction
        },
    )


def _wilson_interval(successes: int, trials: int) -> tuple[float, float]:
    if trials <= 0:
        raise ValueError("trials must be positive")
    z = 1.959963984540054
    probability = successes / trials
    denominator = 1.0 + z * z / trials
    center = (probability + z * z / (2.0 * trials)) / denominator
    margin = (
        z
        * (
            probability * (1.0 - probability) / trials
            + z * z / (4.0 * trials * trials)
        )
        ** 0.5
        / denominator
    )
    return max(0.0, center - margin), min(1.0, center + margin)
