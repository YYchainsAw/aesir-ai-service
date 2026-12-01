"""Policies that use the same discrete action contract as Unreal."""

from typing import Protocol

from rl.boss.contract import BossAction
from rl.boss.sim import BossCombatState, BossSimConfig


class BossPolicy(Protocol):
    def select_action(
        self,
        observation: tuple[float, ...],
        state: BossCombatState,
    ) -> BossAction:
        ...


class RuleBossPolicy:
    """Deterministic BT_AesirBoss-aligned baseline for offline comparison."""

    def __init__(self, config: BossSimConfig | None = None) -> None:
        self.config = config or BossSimConfig()

    def select_action(
        self,
        observation: tuple[float, ...],
        state: BossCombatState,
    ) -> BossAction:
        del observation

        if state.boss_stunned or state.boss_busy:
            return BossAction.PURSUE

        d = state.normalized_distance

        if state.boss_health_ratio <= 0.35 and d <= 0.175 and self._ready(state, BossAction.DISENGAGE):
            return BossAction.DISENGAGE

        if state.target_attacking and d <= 0.225:
            if self._ready(state, BossAction.DODGE):
                return BossAction.DODGE
            if self._ready(state, BossAction.DEFEND):
                return BossAction.DEFEND

        if state.target_blocking and d <= 0.115 and self._ready(state, BossAction.HEAVY_ATTACK):
            return BossAction.HEAVY_ATTACK

        if d <= 0.115 and self._ready(state, BossAction.HEAVY_ATTACK):
            return BossAction.HEAVY_ATTACK

        if d <= 0.12 and self._ready(state, BossAction.LIGHT_ATTACK):
            return BossAction.LIGHT_ATTACK

        if d <= 0.175 and self._ready(state, BossAction.UNBLOCKABLE_AREA_SKILL):
            return BossAction.UNBLOCKABLE_AREA_SKILL

        if 0.175 < d <= 0.45 and self._ready(state, BossAction.GAP_CLOSER_SKILL):
            return BossAction.GAP_CLOSER_SKILL

        if d > self.config.pursue_min_distance and self._ready(state, BossAction.PURSUE):
            return BossAction.PURSUE

        if self._ready(state, BossAction.DEFEND):
            return BossAction.DEFEND
        if self._ready(state, BossAction.DISENGAGE):
            return BossAction.DISENGAGE
        if self._ready(state, BossAction.DODGE):
            return BossAction.DODGE
        return BossAction.PURSUE

    @staticmethod
    def _ready(state: BossCombatState, action: BossAction) -> bool:
        return state.is_action_available(action)
