"""Dependency-free tests for the Boss policy contract and simulator."""

import pytest

from rl.boss.contract import (
    BossAction,
    FEATURE_NAMES,
    OBSERVATION_DIM,
    OBSERVATION_HIGH,
    OBSERVATION_LOW,
    SCHEMA_VERSION,
    make_action_mask,
    make_observation,
)
from rl.boss.evaluation import evaluate_policy, run_episode
from rl.boss.policy import RuleBossPolicy
from rl.boss.rewards import (
    REWARD_REVISION,
    REWARD_STYLE_PRESETS,
    BossRewardWeights,
    compute_reward,
    get_reward_weights,
)
from rl.boss.sim import DISTANCE_TREND_SCALE_NORM, SIMULATION_REVISION, BossPolicySim, BossStepEvents


def test_contract_matches_unreal_schema_v4() -> None:
    assert SCHEMA_VERSION == 4
    assert OBSERVATION_DIM == 26
    assert FEATURE_NAMES == (
        "boss_health_ratio",
        "target_health_ratio",
        "normalized_distance",
        "facing_alignment",
        "has_line_of_sight",
        "boss_stunned",
        "boss_attacking",
        "target_blocking",
        "target_attacking",
        "target_dead",
        "boss_poise_ratio",
        "target_guard_pressure_ratio",
        "target_dodging",
        "recent_target_attack_rate",
        "recent_target_block_rate",
        "recent_target_dodge_rate",
        "distance_trend",
        "light_attack_available",
        "heavy_attack_available",
        "defend_available",
        "dodge_available",
        "pursue_available",
        "disengage_available",
        "use_ability_available",
        "gap_closer_skill_available",
        "unblockable_area_skill_available",
    )
    assert [action.value for action in BossAction] == list(range(9))
    assert OBSERVATION_LOW == (0.0,) * OBSERVATION_DIM
    assert OBSERVATION_HIGH == (1.0,) * OBSERVATION_DIM


def test_action_availability_tracks_unconfigured_busy_stun_and_cooldown() -> None:
    sim = BossPolicySim(seed=0, profile="defensive")
    avail = sim.state.observation()[17:]
    expected_initial = tuple(
        0.0 if action == BossAction.USE_ABILITY else 1.0 for action in BossAction
    )
    assert avail == expected_initial
    assert make_action_mask(sim.state.observation())[BossAction.USE_ABILITY] is False

    sim.state.cooldown_steps[BossAction.DODGE] = 2
    assert sim.state.observation()[20] == 0.0
    assert make_action_mask(sim.state.observation())[BossAction.DODGE] is False

    sim.state.normalized_distance = 0.09
    assert sim.state.is_action_available(BossAction.PURSUE) is False
    assert sim.state.observation()[21] == 0.0
    assert make_action_mask(sim.state.observation())[BossAction.PURSUE] is False
    sim.state.normalized_distance = 0.35

    sim.state.boss_stunned_steps = 2
    assert sim.state.observation()[17:] == (0.0,) * len(BossAction)
    assert make_action_mask(sim.state.observation()) == tuple(bool(value) for value in expected_initial)


def test_multi_step_attack_locks_boss_and_triggers_global_recovery() -> None:
    sim = BossPolicySim(seed=0, profile="aggressive")
    sim.state.normalized_distance = 0.10
    state, events, _ = sim.step(BossAction.HEAVY_ATTACK)
    assert events.accepted is True
    assert state.boss_attacking is True
    assert state.boss_busy is True
    assert state.observation()[17:] == (0.0,) * len(BossAction)

    # While active montage runs, additional actions are ignored as state_locked.
    state, lock_events, _ = sim.step(BossAction.LIGHT_ATTACK)
    assert lock_events.result == "state_locked"
    assert lock_events.accepted is False

    # Advance until HeavyAttack completes (16 steps total; 2 elapsed so 14 left).
    for _ in range(14):
        state, _, terminal = sim.step(BossAction.PURSUE)
        if terminal:
            break
    if not state.boss_stunned and not state.boss_dead and not state.target_dead:
        assert state.boss_busy is False
        assert state.global_attack_cooldown_steps == sim.config.global_attack_recovery_steps
        assert state.is_action_available(BossAction.LIGHT_ATTACK) is False
        assert state.is_action_available(BossAction.DEFEND) is True


def test_distance_trend_uses_unreal_200cm_scale() -> None:
    sim = BossPolicySim(seed=7, profile="aggressive")
    sim.state.normalized_distance = 0.50
    state, _, _ = sim.step(BossAction.PURSUE)
    delta = state.normalized_distance - 0.50
    expected_trend = max(0.0, min(1.0, 0.5 + delta / (2.0 * DISTANCE_TREND_SCALE_NORM)))
    assert state.distance_trend == pytest.approx(expected_trend)


def test_repeated_action_penalty_is_capped() -> None:
    weights = BossRewardWeights()
    events = BossStepEvents(
        action=BossAction.HEAVY_ATTACK,
        accepted=False,
        result="invalid_range_or_facing",
        repeat_count=100,
    )
    _, terms = compute_reward(events, terminal_reason=None, weights=weights)
    assert REWARD_REVISION == "boss-reward-005"
    assert terms["repeated_action"] == pytest.approx(
        weights.repeated_action * weights.repeated_action_penalty_cap
    )


def test_modular_tta_reward_style_presets() -> None:
    assert {"balanced", "aggressive", "defensive"} <= set(REWARD_STYLE_PRESETS)
    assert get_reward_weights("aggressive").damage_dealt > get_reward_weights("defensive").damage_dealt
    assert get_reward_weights("defensive").successful_dodge > get_reward_weights("aggressive").successful_dodge
    with pytest.raises(ValueError, match="unknown reward style"):
        get_reward_weights("invalid_style")


def test_same_seed_and_profile_are_reproducible() -> None:
    actions = [4, 4, 1, 3, 0, 2, 5, 4, 7] * 10
    trajectories = []
    for _ in range(2):
        sim = BossPolicySim(seed=11, profile="evasive")
        trajectory = []
        for action in actions:
            state, events, terminal_reason = sim.step(action)
            reward, terms = compute_reward(events, terminal_reason)
            trajectory.append((state.observation(), reward, terms, terminal_reason))
            if terminal_reason:
                break
        trajectories.append(trajectory)
    assert trajectories[0] == trajectories[1]


def test_player_profiles_produce_different_trajectories() -> None:
    trajectories = {}
    for profile in ("aggressive", "defensive", "evasive"):
        sim = BossPolicySim(seed=5, profile=profile)
        trajectory = []
        for _ in range(40):
            state, events, _ = sim.step(BossAction.PURSUE)
            trajectory.append(
                (round(state.normalized_distance, 4), state.target_attacking, state.target_blocking, events.damage_received)
            )
        trajectories[profile] = trajectory
    assert len({tuple(value) for value in trajectories.values()}) == 3


def test_committed_attack_miss_is_accepted_and_penalized() -> None:
    sim = BossPolicySim(seed=7, profile="aggressive")
    _, events, terminal_reason = sim.step(BossAction.HEAVY_ATTACK)
    reward, terms = compute_reward(events, terminal_reason)
    assert events.accepted is True
    assert events.result == "accepted_miss"
    assert "invalid_action" not in terms
    assert terms["whiff_attack"] < 0.0
    assert reward < 0.0


def test_invalid_movement_action_has_named_negative_reward() -> None:
    sim = BossPolicySim(seed=7, profile="aggressive")
    sim.state.normalized_distance = 0.08
    _, events, terminal_reason = sim.step(BossAction.PURSUE)
    reward, terms = compute_reward(events, terminal_reason)
    assert events.accepted is False
    assert events.result == "already_at_goal"
    assert terms["invalid_action"] < 0.0
    assert reward < 0.0


def test_damage_metrics_exclude_overkill() -> None:
    sim = BossPolicySim(seed=2, profile="aggressive")
    sim.state.normalized_distance = 0.10
    sim.state.target_health_ratio = 0.01
    sim.state.target_blocking = False
    sim.state.target_dodging = False

    sim.step(BossAction.LIGHT_ATTACK)
    _, events, terminal_reason = sim.step(BossAction.LIGHT_ATTACK)

    assert terminal_reason == "boss_victory"
    assert events.damage_dealt == pytest.approx(0.01)
    assert sim.state.target_health_ratio == pytest.approx(0.0)


def test_target_perfect_guard_has_named_negative_reward() -> None:
    events = BossStepEvents(
        action=BossAction.HEAVY_ATTACK,
        accepted=True,
        target_perfect_guarded=True,
    )

    reward, terms = compute_reward(events, terminal_reason=None)

    assert terms["target_perfect_guarded"] < 0.0
    assert reward < 0.0


def test_rule_baseline_reaches_terminal_state() -> None:
    result = run_episode(RuleBossPolicy(), seed=13, player_profile="defensive")
    assert result.result in ("boss_victory", "boss_defeat", "timeout")
    assert result.decisions > 0
    assert result.action_counts.get("USE_ABILITY", 0) == 0
    assert (
        sum(result.action_counts.values()) + result.state_locked_decisions
        == result.decisions
    )


def test_evaluation_reports_defense_metrics_by_profile() -> None:
    report = evaluate_policy(
        RuleBossPolicy(),
        policy_name="BehaviorTreeRuleBaseline",
        episodes_per_profile=2,
        base_seed=21,
    )
    assert report.episodes == 6
    assert report.simulation_revision == SIMULATION_REVISION == "boss-sim-007"
    assert set(report.results_by_profile) == {"aggressive", "defensive", "evasive"}
    assert set(report.metrics_by_profile) == {"aggressive", "defensive", "evasive"}
    assert all(metrics.episodes == 2 for metrics in report.metrics_by_profile.values())
    assert 0.0 <= report.boss_win_rate <= 1.0
    assert report.boss_win_rate_ci95_low <= report.boss_win_rate
    assert report.boss_win_rate <= report.boss_win_rate_ci95_high
    assert 0.0 <= report.rejected_action_rate <= 1.0
    assert 0.0 <= report.state_locked_rate <= 1.0
    assert sum(report.action_distribution.values()) == pytest.approx(1.0)
    assert all(
        sum(metrics.action_distribution.values()) == pytest.approx(1.0)
        for metrics in report.metrics_by_profile.values()
    )
    assert all(
        set(metrics.action_distribution) == {action.name for action in BossAction}
        for metrics in report.metrics_by_profile.values()
    )


def test_calibrated_profiles_avoid_baseline_ceiling_results() -> None:
    report = evaluate_policy(
        RuleBossPolicy(),
        policy_name="BehaviorTreeRuleBaseline",
        episodes_per_profile=100,
        base_seed=0,
    )
    assert all(
        0.02 < metrics.boss_win_rate < 0.98
        for metrics in report.metrics_by_profile.values()
    )
    assert report.metrics_by_profile["defensive"].mean_target_perfect_guards > 0.0


@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
def test_observation_contract_requires_finite_values(value):
    observation = [0.0] * OBSERVATION_DIM
    observation[0] = value
    with pytest.raises(ValueError):
        make_observation(observation)
