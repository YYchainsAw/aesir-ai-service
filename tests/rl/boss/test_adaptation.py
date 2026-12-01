from dataclasses import replace

import pytest

from rl.boss.adaptation import (
    PlayerMatchProfile,
    PlayerProfileAccumulator,
    StyleSelection,
    select_counter_style,
)
from rl.boss.adaptation_evaluation import MODES, SCENARIOS, compare_styles, summarize_comparison
from rl.boss.policy import RuleBossPolicy
from rl.boss.release import POLICY_STYLES


SETTLED = PlayerMatchProfile(8, 0.1, 0.1, 0.1, 200.0, "boss_victory")


@pytest.mark.parametrize(
    ("profile", "style", "reason"),
    [
        (None, "balanced", "insufficient_profile"),
        (replace(SETTLED, samples=7), "balanced", "insufficient_profile"),
        (replace(SETTLED, result="timeout"), "balanced", "insufficient_profile"),
        (replace(SETTLED, attack_rate=0, guard_fraction=0, evade_rate=0), "balanced", "insufficient_profile"),
        (replace(SETTLED, guard_fraction=0.45, attack_rate=0.49), "aggressive", "guard_pressure"),
        (replace(SETTLED, mean_distance_cm=210, evade_rate=0.40), "aggressive", "evasive_spacing"),
        (replace(SETTLED, attack_rate=0.45, mean_distance_cm=280, result="boss_defeat"), "defensive", "attack_pressure"),
        (replace(SETTLED, attack_rate=0.50, guard_fraction=0.45), "balanced", "mixed_profile"),
        (SETTLED, "balanced", "mixed_profile"),
    ],
)
def test_selector_matches_ue_thresholds(profile, style, reason):
    assert select_counter_style(profile) == StyleSelection(style, reason)


def test_profile_counts_action_starts_and_guard_occupancy():
    accumulator = PlayerProfileAccumulator()
    for index in range(8):
        accumulator.add_sample(
            attacking=index in (0, 1, 5),
            guarding=2 <= index <= 4,
            evading=index in (6, 7),
            distance_cm=100 + 10 * index,
        )

    assert accumulator.summarize(result="boss_defeat", sample_seconds=0.25) == PlayerMatchProfile(
        samples=8,
        attack_rate=1.0,
        guard_fraction=3 / 8,
        evade_rate=0.5,
        mean_distance_cm=135.0,
        result="boss_defeat",
    )


def test_comparison_pairs_rounds_and_updates_history_only_after_qualified_results():
    # Identical policies provide an exact outcome-equality check on simulator pairing.
    policies = dict.fromkeys(POLICY_STYLES, RuleBossPolicy())
    rows = compare_styles(policies, sessions_per_scenario=2)
    assert rows == compare_styles(policies, sessions_per_scenario=2)
    assert len(rows) == len(SCENARIOS) * 2 * len(MODES) * 6
    assert {row.selection.style_id for row in rows if row.mode == "rule_adaptive"} == set(POLICY_STYLES)

    preceding = {}
    rounds = {}
    for row in rows:
        pair_key = (row.scenario, row.session, row.round_number)
        assert row.episode == rounds.setdefault(pair_key, row.episode)
        key = (row.scenario, row.session, row.mode)
        assert row.prior_profile == preceding.get(key)
        if row.mode == "rule_adaptive":
            assert row.selection == select_counter_style(row.prior_profile)
        if row.measured_profile.qualifies:
            preceding[key] = row.measured_profile

    summary = summarize_comparison(rows)
    assert summary["post_opening_rounds"]["paired_adaptive_deltas"]["fixed_balanced"] == {
        "boss_win_rate": 0.0,
        "mean_reward": 0.0,
    }
    assert all(metrics["use_ability_share"] == 0 for metrics in summary["all_rounds"]["modes"].values())


def test_comparison_requires_all_three_styles():
    with pytest.raises(ValueError, match="archive must contain"):
        compare_styles({"balanced": RuleBossPolicy()}, sessions_per_scenario=1)
