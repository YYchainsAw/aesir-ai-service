"""Gymnasium environment for the UE-aligned high-level Boss policy."""

from typing import Any

import gymnasium as gym
import numpy as np
from gymnasium import spaces

from rl.boss.contract import (
    ACTION_COUNT,
    FEATURE_NAMES,
    OBSERVATION_HIGH,
    OBSERVATION_LOW,
    SCHEMA_VERSION,
    make_action_mask,
)
from rl.boss.rewards import REWARD_REVISION, compute_reward, get_reward_weights
from rl.boss.sim import (
    PLAYER_PROFILES,
    SIMULATION_REVISION,
    BossPolicySim,
    BossSimConfig,
)

EPISODE_SEED_STRATEGY = "gym_rng_per_episode_v1"
_MAX_EPISODE_SEED = 2**31 - 1


class AesirBossEnv(gym.Env):
    """Boss-as-agent environment with optional mixed profiles and TTA styles."""

    metadata = {"render_modes": []}

    def __init__(
        self,
        seed: int = 0,
        profile: str = "mixed",
        max_steps: int = 480,
        reward_style: str = "balanced",
        randomize_episode: bool = False,
        skip_locked_steps: bool = True,
    ) -> None:
        super().__init__()
        if profile != "mixed" and profile not in PLAYER_PROFILES:
            raise ValueError(f"unknown player profile: {profile}")
        self._reward_style = reward_style
        self._reward_weights = get_reward_weights(reward_style)
        self._configured_profile = profile
        self._active_profile = "aggressive" if profile == "mixed" else profile
        self._active_episode_seed = seed
        self._randomize_episode = randomize_episode
        self._skip_locked_steps = skip_locked_steps
        self._sim = BossPolicySim(
            seed=seed,
            profile=self._active_profile,
            config=BossSimConfig(max_steps=max_steps),
            randomize_episode=randomize_episode,
        )
        self.action_space = spaces.Discrete(ACTION_COUNT)
        self.observation_space = spaces.Box(
            low=np.asarray(OBSERVATION_LOW, dtype=np.float32),
            high=np.asarray(OBSERVATION_HIGH, dtype=np.float32),
            dtype=np.float32,
        )

    def reset(
        self,
        *,
        seed: int | None = None,
        options: dict[str, Any] | None = None,
    ):
        super().reset(seed=seed)
        requested_profile = (options or {}).get("profile", self._configured_profile)
        if requested_profile == "mixed":
            names = tuple(PLAYER_PROFILES)
            requested_profile = names[int(self.np_random.integers(len(names)))]
        if requested_profile not in PLAYER_PROFILES:
            raise ValueError(f"unknown player profile: {requested_profile}")
        self._active_profile = requested_profile
        episode_seed = (
            int(seed)
            if seed is not None
            else int(self.np_random.integers(0, _MAX_EPISODE_SEED))
        )
        self._active_episode_seed = episode_seed
        self._sim.reset(
            seed=episode_seed,
            profile=requested_profile,
            randomize_episode=self._randomize_episode,
        )
        return self._observation(), self._base_info()

    def step(self, action: int):
        _, events, terminal_reason = self._sim.step(int(action))
        reward, terms = compute_reward(
            events, terminal_reason, weights=self._reward_weights
        )
        events.reward_terms = terms

        total_damage_dealt = events.damage_dealt
        total_damage_received = events.damage_received
        locked_steps_elapsed = 0

        if self._skip_locked_steps:
            while terminal_reason is None and self._sim.state.is_decision_locked():
                _, lock_events, terminal_reason = self._sim.step(int(action))
                lock_reward, lock_terms = compute_reward(
                    lock_events, terminal_reason, weights=self._reward_weights
                )
                reward += lock_reward
                for key, val in lock_terms.items():
                    terms[key] = terms.get(key, 0.0) + val
                total_damage_dealt += lock_events.damage_dealt
                total_damage_received += lock_events.damage_received
                locked_steps_elapsed += 1

        terminated = terminal_reason in ("boss_victory", "boss_defeat")
        truncated = terminal_reason == "timeout"
        info = self._base_info()
        info.update(
            {
                "terminal_reason": terminal_reason,
                "action": events.action.name,
                "accepted": events.accepted,
                "action_result": events.result,
                "damage_dealt": total_damage_dealt,
                "damage_received": total_damage_received,
                "target_perfect_guarded": events.target_perfect_guarded,
                "repeat_count": events.repeat_count,
                "locked_steps_elapsed": locked_steps_elapsed,
                "reward_terms": terms,
            }
        )
        return self._observation(), reward, terminated, truncated, info

    def render(self):  # pragma: no cover
        return None

    def action_masks(self) -> np.ndarray:
        """Action mask consumed directly by sb3-contrib MaskablePPO."""
        return np.asarray(
            make_action_mask(self._sim.state.observation()),
            dtype=np.bool_,
        )

    @property
    def unwrapped_sim(self) -> BossPolicySim:
        return self._sim

    def _base_info(self) -> dict[str, Any]:
        return {
            "schema_version": SCHEMA_VERSION,
            "simulation_revision": SIMULATION_REVISION,
            "feature_names": FEATURE_NAMES,
            "reward_revision": REWARD_REVISION,
            "reward_style": self._reward_style,
            "player_profile": self._active_profile,
            "episode_seed": self._active_episode_seed,
            "episode_seed_strategy": EPISODE_SEED_STRATEGY,
        }

    def _observation(self) -> np.ndarray:
        return np.asarray(self._sim.state.observation(), dtype=np.float32)
