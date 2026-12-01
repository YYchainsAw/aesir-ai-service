"""UE-calibrated deterministic high-level Boss combat simulator.

One step equals one policy decision tick (0.25s). Multi-second UE montages
(attacks, dodge, defend, pursue) lock the Boss via Busy state across steps,
matching UAesirBossActionComponent and AM_Boss_* frame timings.
"""

from dataclasses import dataclass, field
import random

from rl.boss.contract import BossAction, make_observation

SIMULATION_REVISION = "boss-sim-007"

MAX_RELEVANT_DISTANCE_CM = 2000.0
DISTANCE_TREND_SCALE_NORM = 0.20  # 2 * 200cm / 2000cm = 0.20 (UAesirBossObservationComponent)

BOSS_MAX_HEALTH = 500.0
BOSS_MAX_POISE = 240.0
PLAYER_MAX_HEALTH = 150.0
PLAYER_MAX_GUARD_PRESSURE = 120.0


@dataclass(frozen=True)
class PlayerProfile:
    name: str
    attack_probability: float
    block_probability: float
    evade_probability: float
    preferred_distance: float
    attack_range: float
    approach_per_step: float
    attack_damage: float  # Light hit ratio vs 500 Boss HP (25/500 = 0.05)
    poise_damage: float  # Light poise ratio vs 240 Boss MaxPoise (30/240 = 0.125)
    perfect_guard_probability: float
    heavy_attack_ratio: float = 0.30
    heavy_attack_damage: float = 40.0 / BOSS_MAX_HEALTH
    heavy_poise_damage: float = 45.0 / BOSS_MAX_POISE
    attack_cooldown_steps: int = 7
    dodge_cooldown_steps: int = 5


PLAYER_PROFILES: dict[str, PlayerProfile] = {
    "aggressive": PlayerProfile(
        name="aggressive",
        attack_probability=0.70,
        block_probability=0.10,
        evade_probability=0.14,
        preferred_distance=0.105,
        attack_range=0.125,
        approach_per_step=0.056,
        attack_damage=25.0 / BOSS_MAX_HEALTH,
        poise_damage=30.0 / BOSS_MAX_POISE,
        perfect_guard_probability=0.10,
        heavy_attack_ratio=0.40,
        attack_cooldown_steps=6,
        dodge_cooldown_steps=5,
    ),
    "defensive": PlayerProfile(
        name="defensive",
        attack_probability=0.42,
        block_probability=0.45,
        evade_probability=0.12,
        preferred_distance=0.135,
        attack_range=0.125,
        approach_per_step=0.048,
        attack_damage=25.0 / BOSS_MAX_HEALTH,
        poise_damage=30.0 / BOSS_MAX_POISE,
        perfect_guard_probability=0.52,
        heavy_attack_ratio=0.25,
        attack_cooldown_steps=8,
        dodge_cooldown_steps=5,
    ),
    "evasive": PlayerProfile(
        name="evasive",
        attack_probability=0.52,
        block_probability=0.08,
        evade_probability=0.36,
        preferred_distance=0.155,
        attack_range=0.125,
        approach_per_step=0.056,
        attack_damage=25.0 / BOSS_MAX_HEALTH,
        poise_damage=30.0 / BOSS_MAX_POISE,
        perfect_guard_probability=0.18,
        heavy_attack_ratio=0.30,
        attack_cooldown_steps=7,
        dodge_cooldown_steps=4,
    ),
}


@dataclass(frozen=True)
class AttackSpec:
    total_steps: int
    hit_steps: tuple[int, ...]
    range_limit: float
    damage_ratio: float
    guard_pressure_ratio: float
    guard_interaction: str  # "blockable", "perfect_guard_required", "unblockable"
    pg_stagger_on_last_steps: int
    cooldown_steps: int
    applies_global_recovery: bool
    root_motion_advance_per_hit: float = 0.0


ATTACK_SPECS: dict[BossAction, AttackSpec] = {
    BossAction.LIGHT_ATTACK: AttackSpec(
        total_steps=21,
        hit_steps=(2, 6, 12),
        range_limit=0.12,
        damage_ratio=20.0 / PLAYER_MAX_HEALTH,
        guard_pressure_ratio=40.0 / PLAYER_MAX_GUARD_PRESSURE,
        guard_interaction="blockable",
        pg_stagger_on_last_steps=2,
        cooldown_steps=0,
        applies_global_recovery=True,
        root_motion_advance_per_hit=0.015,
    ),
    BossAction.HEAVY_ATTACK: AttackSpec(
        total_steps=16,
        hit_steps=(4, 8),
        range_limit=0.115,
        damage_ratio=30.0 / PLAYER_MAX_HEALTH,
        guard_pressure_ratio=60.0 / PLAYER_MAX_GUARD_PRESSURE,
        guard_interaction="perfect_guard_required",
        pg_stagger_on_last_steps=3,
        cooldown_steps=0,
        applies_global_recovery=True,
    ),
    BossAction.GAP_CLOSER_SKILL: AttackSpec(
        total_steps=25,
        hit_steps=(6, 10, 16),
        range_limit=0.45,
        damage_ratio=18.0 / PLAYER_MAX_HEALTH,
        guard_pressure_ratio=70.0 / PLAYER_MAX_GUARD_PRESSURE,
        guard_interaction="perfect_guard_required",
        pg_stagger_on_last_steps=3,
        cooldown_steps=12,
        applies_global_recovery=False,
    ),
    BossAction.UNBLOCKABLE_AREA_SKILL: AttackSpec(
        total_steps=37,
        hit_steps=(3,),
        range_limit=0.175,
        damage_ratio=28.0 / PLAYER_MAX_HEALTH,
        guard_pressure_ratio=120.0 / PLAYER_MAX_GUARD_PRESSURE,
        guard_interaction="unblockable",
        pg_stagger_on_last_steps=0,
        cooldown_steps=18,
        applies_global_recovery=False,
    ),
}


@dataclass
class BossSimConfig:
    decision_seconds: float = 0.25
    max_steps: int = 480
    light_range: float = 0.12
    heavy_range: float = 0.115
    area_skill_range: float = 0.175
    gap_closer_range: float = 0.45
    gap_closer_stopping_distance: float = 0.085
    pursue_min_distance: float = 0.10
    pursue_acceptance_radius: float = 0.095
    pursue_step_distance: float = 0.065  # 520 cm/s * 0.25s / 2000 cm
    pursue_timeout_steps: int = 16
    defend_duration_steps: int = 5
    defend_cooldown_steps: int = 8
    dodge_duration_steps: int = 3
    dodge_cooldown_steps: int = 10
    dodge_distance_per_step: float = 0.03
    disengage_duration_steps: int = 3
    disengage_cooldown_steps: int = 10
    disengage_distance_per_step: float = 0.04
    global_attack_recovery_steps: int = 4
    stun_duration_steps: int = 10  # 2.5s on BP_AesirBoss


@dataclass
class BossCombatState:
    step: int = 0
    boss_health_ratio: float = 1.0
    target_health_ratio: float = 1.0
    normalized_distance: float = 0.35
    facing_alignment: float = 1.0
    has_line_of_sight: bool = True
    boss_stunned_steps: int = 0
    boss_attacking: bool = False
    target_blocking: bool = False
    target_attacking: bool = False
    target_dodging: bool = False
    target_guard_pressure_ratio: float = 0.0
    distance_trend: float = 0.5
    boss_poise: float = 0.0  # accumulated poise damage ratio in [0, 1]
    cooldown_steps: dict[BossAction, int] = field(default_factory=dict)
    global_attack_cooldown_steps: int = 0
    active_action: BossAction | None = None
    active_elapsed_steps: int = 0
    active_total_steps: int = 0
    active_hits_landed: int = 0
    active_missed_launch: bool = False
    target_hitstun_steps: int = 0
    target_guard_broken_steps: int = 0
    player_attack_cooldown_steps: int = 0
    player_dodge_cooldown_steps: int = 0
    player_attack_windup_steps: int = 0
    player_attack_is_heavy: bool = False
    last_action: BossAction | None = None
    consecutive_action_count: int = 0
    recent_target_attacks: list[float] = field(default_factory=list)
    recent_target_blocks: list[float] = field(default_factory=list)
    recent_target_dodges: list[float] = field(default_factory=list)

    @property
    def boss_stunned(self) -> bool:
        return self.boss_stunned_steps > 0

    @property
    def boss_busy(self) -> bool:
        return self.active_action is not None

    @property
    def target_dead(self) -> bool:
        return self.target_health_ratio <= 0.0

    @property
    def boss_dead(self) -> bool:
        return self.boss_health_ratio <= 0.0

    def is_action_available(self, action: BossAction) -> bool:
        """Mirror UAesirBossActionComponent::CanExecuteAction legality checks."""
        if action == BossAction.USE_ABILITY:
            # BP_AesirBossAIController leaves UseAbility unconfigured.
            return False
        if action == BossAction.PURSUE and self.normalized_distance <= 0.10:
            # Mirror UE ValidateAction: block no-op Pursue inside melee acceptance range.
            return False
        if self.boss_dead or self.boss_stunned or self.boss_busy:
            return False
        if (
            action in ATTACK_SPECS
            and self.global_attack_cooldown_steps > 0
        ):
            return False
        return self.cooldown_steps.get(action, 0) <= 0

    def is_decision_locked(self) -> bool:
        return not any(self.is_action_available(action) for action in BossAction)

    def observation(self):
        recent_attack_rate = self._recent_rate(self.recent_target_attacks)
        recent_block_rate = self._recent_rate(self.recent_target_blocks)
        recent_dodge_rate = self._recent_rate(self.recent_target_dodges)
        return make_observation(
            (
                self.boss_health_ratio,
                self.target_health_ratio,
                self.normalized_distance,
                self.facing_alignment,
                float(self.has_line_of_sight),
                float(self.boss_stunned),
                float(self.boss_attacking),
                float(self.target_blocking),
                float(self.target_attacking),
                float(self.target_dead),
                max(0.0, min(1.0, 1.0 - self.boss_poise)),
                self.target_guard_pressure_ratio,
                float(self.target_dodging),
                recent_attack_rate,
                recent_block_rate,
                recent_dodge_rate,
                self.distance_trend,
                *(float(self.is_action_available(action)) for action in BossAction),
            )
        )

    @staticmethod
    def _recent_rate(samples: list[float]) -> float:
        return sum(samples) / len(samples) if samples else 0.0


@dataclass
class BossStepEvents:
    action: BossAction
    accepted: bool = False
    result: str = "accepted"
    damage_dealt: float = 0.0
    damage_received: float = 0.0
    successful_dodge: bool = False
    successful_defend: bool = False
    interrupted_target: bool = False
    target_perfect_guarded: bool = False
    boss_stunned: bool = False
    closed_gap: float = 0.0
    wasted_defense: bool = False
    repeat_count: int = 1
    reward_terms: dict[str, float] = field(default_factory=dict)


class BossPolicySim:
    """Reproducible UE-calibrated Boss combat environment."""

    def __init__(
        self,
        seed: int = 0,
        profile: str = "aggressive",
        config: BossSimConfig | None = None,
        *,
        randomize_episode: bool = False,
    ) -> None:
        self.config = config or BossSimConfig()
        self._profile_name = self._validate_profile(profile)
        self._seed = seed
        self._randomize_episode = randomize_episode
        self._rng = random.Random(seed)
        self._attack_scale = 1.0
        self._approach_scale = 1.0
        self._passive_episode = False
        self.state = self._make_initial_state()

    @property
    def profile(self) -> PlayerProfile:
        return PLAYER_PROFILES[self._profile_name]

    def _make_initial_state(self) -> BossCombatState:
        if self._randomize_episode:
            initial_dist = self._rng.uniform(0.085, 0.60)
            self._passive_episode = self._rng.random() < 0.15
            if self._passive_episode:
                self._attack_scale = 0.0
                self._approach_scale = 0.0
            else:
                self._attack_scale = self._rng.uniform(0.85, 1.15)
                self._approach_scale = self._rng.uniform(0.85, 1.15)
        else:
            initial_dist = 0.35
            self._passive_episode = False
            self._attack_scale = 1.0
            self._approach_scale = 1.0
        return BossCombatState(normalized_distance=initial_dist)

    def reset(
        self,
        seed: int | None = None,
        profile: str | None = None,
        *,
        randomize_episode: bool | None = None,
    ) -> BossCombatState:
        if seed is not None:
            self._seed = seed
        if profile is not None:
            self._profile_name = self._validate_profile(profile)
        if randomize_episode is not None:
            self._randomize_episode = randomize_episode
        self._rng = random.Random(self._seed)
        self.state = self._make_initial_state()
        return self.state

    def step(self, action_value: int) -> tuple[BossCombatState, BossStepEvents, str | None]:
        if self._terminal_reason() is not None:
            raise RuntimeError("episode already finished; call reset()")

        action = BossAction(action_value)
        state = self.state
        distance_before = state.normalized_distance
        cooldowns_to_tick = set(state.cooldown_steps)
        had_global_cd = state.global_attack_cooldown_steps > 0
        was_stunned = state.boss_stunned
        was_busy = state.boss_busy
        target_attacking_before = state.target_attacking

        events = BossStepEvents(action=action)
        player_strike_ready = self._advance_player_windup_and_timers()

        if was_stunned or was_busy:
            events.result = "state_locked"
        elif action == BossAction.USE_ABILITY:
            self._track_repetition(action, events)
            events.result = "not_configured"
        elif (
            action in ATTACK_SPECS and had_global_cd
        ) or state.cooldown_steps.get(action, 0) > 0:
            self._track_repetition(action, events)
            events.result = "cooldown"
        else:
            self._track_repetition(action, events)
            self._start_boss_action(
                action,
                events,
                target_attacking_before=target_attacking_before,
            )

        self._tick_active_boss_action(events)
        if player_strike_ready:
            self._resolve_player_attack(events)
        self._choose_next_player_intent()
        self._advance_timers(
            cooldowns_to_tick,
            had_global_cd=had_global_cd,
            was_stunned=was_stunned,
        )

        distance_delta = state.normalized_distance - distance_before
        state.distance_trend = max(
            0.0,
            min(1.0, 0.5 + distance_delta / (2.0 * DISTANCE_TREND_SCALE_NORM)),
        )
        state.step += 1
        state.boss_health_ratio = max(0.0, state.boss_health_ratio)
        state.target_health_ratio = max(0.0, state.target_health_ratio)
        return state, events, self._terminal_reason()

    def _advance_player_windup_and_timers(self) -> bool:
        """Advance player stun/cooldowns and check if a telegraphed strike lands now."""
        state = self.state
        if state.target_guard_broken_steps > 0:
            state.target_guard_broken_steps -= 1
        if state.target_hitstun_steps > 0:
            state.target_hitstun_steps -= 1
            state.player_attack_windup_steps = 0
        if state.player_attack_cooldown_steps > 0:
            state.player_attack_cooldown_steps -= 1
        if state.player_dodge_cooldown_steps > 0:
            state.player_dodge_cooldown_steps -= 1

        if state.player_attack_windup_steps > 0:
            state.player_attack_windup_steps -= 1
            if state.player_attack_windup_steps == 0:
                return True
        return False

    def _choose_next_player_intent(self) -> None:
        """Populate observable player intent for the NEXT decision observation."""
        state = self.state
        profile = self.profile
        state.target_attacking = state.player_attack_windup_steps > 0
        state.target_blocking = False
        state.target_dodging = False

        if state.target_dead:
            self._record_player_samples(state)
            return

        if self._passive_episode:
            state.target_attacking = False
            self._record_player_samples(state)
            return

        if state.target_guard_broken_steps > 0 or state.target_hitstun_steps > 0:
            state.target_attacking = False
            self._record_player_samples(state)
            return

        # If already mid-windup, keep the telegraph visible until strike resolution.
        if state.target_attacking:
            self._record_player_samples(state)
            return

        # Evade if boss is actively winding up / swinging nearby and player dodge is off cooldown.
        if (
            state.boss_attacking
            and state.active_elapsed_steps <= 6
            and state.player_dodge_cooldown_steps <= 0
            and state.normalized_distance <= self.config.area_skill_range + 0.04
            and self._rng.random() < profile.evade_probability
        ):
            state.target_dodging = True
            state.player_dodge_cooldown_steps = profile.dodge_cooldown_steps
            state.normalized_distance = min(1.0, state.normalized_distance + 0.04)
            self._record_player_samples(state)
            return

        if state.normalized_distance > profile.preferred_distance:
            if (
                not self._randomize_episode
                or state.normalized_distance <= 0.22
                or self._rng.random() < 0.50
            ):
                approach = profile.approach_per_step * self._approach_scale
                state.normalized_distance = max(
                    0.08,
                    state.normalized_distance - approach,
                )

        if state.normalized_distance <= profile.attack_range:
            roll = self._rng.random()
            atk_p = min(0.90, profile.attack_probability * self._attack_scale)
            if roll < atk_p and state.player_attack_cooldown_steps <= 0:
                state.target_attacking = True
                state.player_attack_windup_steps = 1
                state.player_attack_is_heavy = (
                    self._rng.random() < profile.heavy_attack_ratio
                )
                state.player_attack_cooldown_steps = profile.attack_cooldown_steps
            elif roll < atk_p + profile.block_probability:
                state.target_blocking = True
            elif (
                roll < atk_p + profile.block_probability + profile.evade_probability
                and state.player_dodge_cooldown_steps <= 0
            ):
                state.target_dodging = True
                state.player_dodge_cooldown_steps = profile.dodge_cooldown_steps

        self._record_player_samples(state)

    def _record_player_samples(self, state: BossCombatState) -> None:
        self._push_recent_sample(
            state.recent_target_attacks,
            float(state.target_attacking),
        )
        self._push_recent_sample(
            state.recent_target_blocks,
            float(state.target_blocking),
        )
        self._push_recent_sample(
            state.recent_target_dodges,
            float(state.target_dodging),
        )

    def _start_boss_action(
        self,
        action: BossAction,
        events: BossStepEvents,
        *,
        target_attacking_before: bool = False,
    ) -> None:
        state = self.state

        if action == BossAction.PURSUE:
            if state.normalized_distance <= self.config.pursue_min_distance:
                events.result = "already_at_goal"
                return
            state.active_action = BossAction.PURSUE
            state.active_elapsed_steps = 0
            state.active_total_steps = self.config.pursue_timeout_steps
            events.accepted = True
            return

        if action == BossAction.DISENGAGE:
            if state.normalized_distance >= 0.90:
                events.result = "already_at_goal"
                return
            if (
                not target_attacking_before
                and state.normalized_distance > 0.22
                and state.boss_health_ratio > 0.35
            ):
                events.wasted_defense = True
            state.active_action = BossAction.DISENGAGE
            state.active_elapsed_steps = 0
            state.active_total_steps = self.config.disengage_duration_steps
            state.cooldown_steps[action] = self.config.disengage_cooldown_steps
            events.accepted = True
            return

        if action == BossAction.DEFEND:
            if not target_attacking_before and state.normalized_distance > 0.18:
                events.wasted_defense = True
            state.active_action = BossAction.DEFEND
            state.active_elapsed_steps = 0
            state.active_total_steps = self.config.defend_duration_steps
            state.cooldown_steps[action] = self.config.defend_cooldown_steps
            events.accepted = True
            return

        if action == BossAction.DODGE:
            if (
                not target_attacking_before
                and state.normalized_distance > 0.22
                and state.boss_health_ratio > 0.35
            ):
                events.wasted_defense = True
            state.active_action = BossAction.DODGE
            state.active_elapsed_steps = 0
            state.active_total_steps = self.config.dodge_duration_steps
            state.cooldown_steps[action] = self.config.dodge_cooldown_steps
            events.accepted = True
            return

        spec = ATTACK_SPECS[action]
        state.active_action = action
        state.active_elapsed_steps = 0
        state.active_total_steps = spec.total_steps
        state.active_hits_landed = 0
        state.boss_attacking = True
        if spec.cooldown_steps > 0:
            state.cooldown_steps[action] = spec.cooldown_steps

        out_of_range = (
            not state.has_line_of_sight
            or (action != BossAction.UNBLOCKABLE_AREA_SKILL and state.facing_alignment < 0.25)
            or state.normalized_distance > spec.range_limit
        )
        state.active_missed_launch = out_of_range
        events.accepted = True
        if out_of_range:
            events.result = "accepted_miss"

    def _tick_active_boss_action(self, events: BossStepEvents) -> None:
        state = self.state
        active = state.active_action
        if active is None or state.boss_stunned:
            return

        state.active_elapsed_steps += 1
        step_idx = state.active_elapsed_steps

        if active == BossAction.PURSUE:
            d_prev = state.normalized_distance
            state.normalized_distance = max(
                0.08,
                state.normalized_distance - self.config.pursue_step_distance,
            )
            if d_prev > 0.12:
                events.closed_gap += max(0.0, d_prev - state.normalized_distance)
            if (
                state.normalized_distance <= self.config.pursue_acceptance_radius
                or step_idx >= state.active_total_steps
            ):
                self._clear_active_action()
            return

        if active == BossAction.DISENGAGE:
            state.normalized_distance = min(
                1.0,
                state.normalized_distance + self.config.disengage_distance_per_step,
            )
            if step_idx >= state.active_total_steps:
                self._clear_active_action()
            return

        if active == BossAction.DODGE:
            state.normalized_distance = min(
                1.0,
                state.normalized_distance + self.config.dodge_distance_per_step,
            )
            if step_idx >= state.active_total_steps:
                self._clear_active_action()
            return

        if active == BossAction.DEFEND:
            if step_idx >= state.active_total_steps:
                self._clear_active_action()
            return

        spec = ATTACK_SPECS[active]
        if active == BossAction.GAP_CLOSER_SKILL and 1 <= step_idx <= 4:
            if not state.active_missed_launch and state.normalized_distance > self.config.gap_closer_stopping_distance:
                d_prev = state.normalized_distance
                dash_step = min(
                    0.10,
                    state.normalized_distance - self.config.gap_closer_stopping_distance,
                )
                state.normalized_distance = max(
                    self.config.gap_closer_stopping_distance,
                    state.normalized_distance - dash_step,
                )
                if d_prev > 0.12:
                    events.closed_gap += max(0.0, d_prev - state.normalized_distance)

        if step_idx in spec.hit_steps:
            if spec.root_motion_advance_per_hit > 0.0:
                state.normalized_distance = max(
                    0.08,
                    state.normalized_distance - spec.root_motion_advance_per_hit,
                )
            effective_range = (
                0.13
                if active == BossAction.GAP_CLOSER_SKILL
                else spec.range_limit
            )
            if (
                state.has_line_of_sight
                and (active == BossAction.UNBLOCKABLE_AREA_SKILL or state.facing_alignment >= 0.25)
                and state.normalized_distance <= effective_range
            ):
                is_last_hit = step_idx == spec.hit_steps[-1]
                self._resolve_boss_hit(active, spec, is_last_hit, events)

        if state.boss_stunned:
            # Perfect guard staggered the Boss mid-combo.
            self._clear_active_action()
            return

        if step_idx >= state.active_total_steps:
            if state.active_hits_landed == 0 and not state.active_missed_launch:
                events.result = "accepted_miss"
            self._clear_active_action()
            if spec.applies_global_recovery:
                state.global_attack_cooldown_steps = self.config.global_attack_recovery_steps

    def _clear_active_action(self) -> None:
        state = self.state
        state.active_action = None
        state.active_elapsed_steps = 0
        state.active_total_steps = 0
        state.active_hits_landed = 0
        state.active_missed_launch = False
        state.boss_attacking = False

    def _resolve_boss_hit(
        self,
        action: BossAction,
        spec: AttackSpec,
        is_last_hit: bool,
        events: BossStepEvents,
    ) -> None:
        state = self.state
        if state.target_dodging:
            return

        state.active_hits_landed += 1

        if (
            state.target_blocking
            and spec.guard_interaction != "unblockable"
            and self._rng.random() < self.profile.perfect_guard_probability
        ):
            events.target_perfect_guarded = True
            if is_last_hit and spec.pg_stagger_on_last_steps > 0:
                state.boss_stunned_steps = spec.pg_stagger_on_last_steps
            return

        if state.target_blocking and spec.guard_interaction != "unblockable":
            if spec.guard_interaction == "perfect_guard_required":
                state.target_guard_pressure_ratio = 0.0
                state.target_blocking = False
                state.target_guard_broken_steps = 4
                events.interrupted_target = True
            else:
                state.target_guard_pressure_ratio += spec.guard_pressure_ratio
                if state.target_guard_pressure_ratio >= 1.0:
                    state.target_guard_pressure_ratio = 0.0
                    state.target_blocking = False
                    state.target_guard_broken_steps = 4
                    events.interrupted_target = True
            return

        effective_damage = min(spec.damage_ratio, max(state.target_health_ratio, 0.0))
        state.target_health_ratio -= effective_damage
        events.damage_dealt += effective_damage
        state.target_hitstun_steps = max(state.target_hitstun_steps, 3)
        state.player_attack_windup_steps = 0

    def _resolve_player_attack(self, events: BossStepEvents) -> None:
        state = self.state
        if (
            state.target_dead
            or state.target_hitstun_steps > 0
            or state.target_guard_broken_steps > 0
            or state.normalized_distance > self.profile.attack_range + 0.02
        ):
            return
        if state.active_action in (BossAction.DODGE, BossAction.DISENGAGE):
            events.successful_dodge = True
            return

        is_heavy = state.player_attack_is_heavy
        damage = (
            self.profile.heavy_attack_damage
            if is_heavy
            else self.profile.attack_damage
        )
        poise_dmg = (
            self.profile.heavy_poise_damage
            if is_heavy
            else self.profile.poise_damage
        )

        # GA_Boss_Defend grants State_Blocking: blocks Blockable (Light) 100%,
        # while Player Heavy (PerfectGuardRequired) bypasses basic Defend.
        if state.active_action == BossAction.DEFEND and not is_heavy:
            events.successful_defend = True
            return

        effective_damage = min(damage, max(state.boss_health_ratio, 0.0))
        state.boss_health_ratio -= effective_damage
        events.damage_received = effective_damage
        state.boss_poise += poise_dmg
        if state.boss_poise >= 1.0 and not state.boss_dead:
            state.boss_poise = 0.0
            state.boss_stunned_steps = self.config.stun_duration_steps
            events.boss_stunned = True
            self._clear_active_action()

    @staticmethod
    def _push_recent_sample(samples: list[float], value: float) -> None:
        samples.append(value)
        if len(samples) > 8:
            del samples[:-8]

    def _track_repetition(self, action: BossAction, events: BossStepEvents) -> None:
        state = self.state
        if state.last_action == action:
            state.consecutive_action_count += 1
        else:
            state.last_action = action
            state.consecutive_action_count = 1
        events.repeat_count = state.consecutive_action_count

    def _advance_timers(
        self,
        cooldowns_to_tick: set[BossAction],
        *,
        had_global_cd: bool,
        was_stunned: bool,
    ) -> None:
        for action in cooldowns_to_tick:
            remaining = self.state.cooldown_steps[action] - 1
            if remaining <= 0:
                del self.state.cooldown_steps[action]
            else:
                self.state.cooldown_steps[action] = remaining

        if had_global_cd and self.state.global_attack_cooldown_steps > 0:
            self.state.global_attack_cooldown_steps -= 1

        if was_stunned and self.state.boss_stunned_steps > 0:
            self.state.boss_stunned_steps -= 1

    def _terminal_reason(self) -> str | None:
        if self.state.target_dead:
            return "boss_victory"
        if self.state.boss_dead:
            return "boss_defeat"
        if self.state.step >= self.config.max_steps:
            return "timeout"
        return None

    @staticmethod
    def _validate_profile(profile: str) -> str:
        if profile not in PLAYER_PROFILES:
            raise ValueError(f"unknown player profile: {profile}")
        return profile
