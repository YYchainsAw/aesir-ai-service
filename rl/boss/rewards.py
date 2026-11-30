"""Versioned, modular reward terms for the Boss policy and TTA styles."""

from dataclasses import dataclass

from rl.boss.sim import BossStepEvents

REWARD_REVISION = "boss-reward-005"


@dataclass(frozen=True)
class BossRewardWeights:
    damage_dealt: float = 5.0
    damage_received: float = -4.0
    successful_dodge: float = 0.25
    successful_defend: float = 0.20
    interrupt: float = 0.25
    target_perfect_guarded: float = -0.20
    boss_stunned: float = -0.35
    whiff_attack: float = -0.15
    wasted_defense: float = -0.15
    gap_close_bonus: float = 0.40
    invalid_action: float = -0.25
    repeated_action: float = -0.05
    repeated_action_penalty_cap: int = 5
    decision_step: float = -0.01
    lock_tick_step: float = -0.002
    victory: float = 10.0
    defeat: float = -10.0
    timeout: float = -1.5


REWARD_STYLE_PRESETS: dict[str, BossRewardWeights] = {
    "balanced": BossRewardWeights(),
    "aggressive": BossRewardWeights(
        damage_dealt=6.5,
        damage_received=-3.0,
        successful_dodge=0.10,
        successful_defend=0.10,
        interrupt=0.35,
        target_perfect_guarded=-0.15,
        boss_stunned=-0.30,
        whiff_attack=-0.20,
        wasted_defense=-0.20,
        gap_close_bonus=0.50,
        invalid_action=-0.25,
        repeated_action=-0.05,
        decision_step=-0.02,
        lock_tick_step=-0.003,
        victory=12.0,
        defeat=-9.0,
        timeout=-3.0,
    ),
    "defensive": BossRewardWeights(
        damage_dealt=4.0,
        damage_received=-5.5,
        successful_dodge=0.50,
        successful_defend=0.45,
        interrupt=0.20,
        target_perfect_guarded=-0.30,
        boss_stunned=-0.50,
        whiff_attack=-0.20,
        wasted_defense=-0.12,
        gap_close_bonus=0.30,
        invalid_action=-0.25,
        repeated_action=-0.05,
        decision_step=-0.005,
        lock_tick_step=-0.0015,
        victory=10.0,
        defeat=-12.0,
        timeout=-1.0,
    ),
}


def get_reward_weights(style: str = "balanced") -> BossRewardWeights:
    """Return modular reward weights for the requested TTA style preset."""
    if style not in REWARD_STYLE_PRESETS:
        raise ValueError(f"unknown reward style: {style}")
    return REWARD_STYLE_PRESETS[style]


def compute_reward(
    events: BossStepEvents,
    terminal_reason: str | None,
    weights: BossRewardWeights | None = None,
) -> tuple[float, dict[str, float]]:
    w = weights or BossRewardWeights()
    terms = {
        "damage_dealt": events.damage_dealt * w.damage_dealt,
        "damage_received": events.damage_received * w.damage_received,
        "decision_step": (
            w.lock_tick_step if events.result == "state_locked" else w.decision_step
        ),
    }
    if events.successful_dodge:
        terms["successful_dodge"] = w.successful_dodge
    if events.successful_defend:
        terms["successful_defend"] = w.successful_defend
    if events.interrupted_target:
        terms["interrupt"] = w.interrupt
    if events.target_perfect_guarded:
        terms["target_perfect_guarded"] = w.target_perfect_guarded
    if events.boss_stunned:
        terms["boss_stunned"] = w.boss_stunned
    if events.closed_gap > 0.0:
        terms["gap_close"] = events.closed_gap * w.gap_close_bonus
    if events.wasted_defense:
        terms["wasted_defense"] = w.wasted_defense
    if events.result == "accepted_miss":
        terms["whiff_attack"] = w.whiff_attack
    if not events.accepted and events.result != "state_locked":
        terms["invalid_action"] = w.invalid_action
    if events.repeat_count > 2:
        repeated_steps = min(
            events.repeat_count - 2,
            w.repeated_action_penalty_cap,
        )
        terms["repeated_action"] = w.repeated_action * repeated_steps
    if terminal_reason == "boss_victory":
        terms["terminal"] = w.victory
    elif terminal_reason == "boss_defeat":
        terms["terminal"] = w.defeat
    elif terminal_reason == "timeout":
        terms["terminal"] = w.timeout
    return float(sum(terms.values())), terms
