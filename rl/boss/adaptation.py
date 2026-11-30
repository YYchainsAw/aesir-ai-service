"""Simulator counterpart of the UE cross-encounter Boss style selector."""

from dataclasses import dataclass

from rl.boss.release import DEFAULT_STYLE, PolicyStyle

MIN_PROFILE_SAMPLES = 8


@dataclass(frozen=True)
class PlayerMatchProfile:
    samples: int
    attack_rate: float
    guard_fraction: float
    evade_rate: float
    mean_distance_cm: float
    result: str

    @property
    def qualifies(self) -> bool:
        return (
            self.result in ("boss_victory", "boss_defeat")
            and self.samples >= MIN_PROFILE_SAMPLES
            and (self.attack_rate > 0 or self.guard_fraction > 0 or self.evade_rate > 0)
        )


@dataclass
class PlayerProfileAccumulator:
    samples: int = 0
    attack_starts: int = 0
    guard_samples: int = 0
    evade_starts: int = 0
    distance_total_cm: float = 0.0
    was_attacking: bool = False
    was_evading: bool = False

    def add_sample(
        self, *, attacking: bool, guarding: bool, evading: bool, distance_cm: float,
    ) -> None:
        self.samples += 1
        self.attack_starts += int(attacking and not self.was_attacking)
        self.guard_samples += int(guarding)
        self.evade_starts += int(evading and not self.was_evading)
        self.distance_total_cm += distance_cm
        self.was_attacking = attacking
        self.was_evading = evading

    def summarize(self, *, result: str, sample_seconds: float) -> PlayerMatchProfile:
        duration = self.samples * sample_seconds
        return PlayerMatchProfile(
            samples=self.samples,
            attack_rate=self.attack_starts / duration if duration else 0.0,
            guard_fraction=self.guard_samples / self.samples if self.samples else 0.0,
            evade_rate=self.evade_starts / duration if duration else 0.0,
            mean_distance_cm=self.distance_total_cm / self.samples if self.samples else 0.0,
            result=result,
        )


@dataclass(frozen=True)
class StyleSelection:
    style_id: PolicyStyle
    reason: str


def select_counter_style(profile: PlayerMatchProfile | None) -> StyleSelection:
    if profile is None or not profile.qualifies:
        return StyleSelection(DEFAULT_STYLE, "insufficient_profile")
    if profile.guard_fraction >= 0.45 and profile.attack_rate < 0.50:
        return StyleSelection("aggressive", "guard_pressure")
    if profile.mean_distance_cm >= 210 and profile.evade_rate >= 0.40:
        return StyleSelection("aggressive", "evasive_spacing")
    if profile.attack_rate >= 0.45 and profile.guard_fraction < 0.45 and profile.mean_distance_cm <= 280:
        return StyleSelection("defensive", "attack_pressure")
    return StyleSelection(DEFAULT_STYLE, "mixed_profile")
