"""Pure logic that learns how hard the return limiter should brake.

No Home Assistant imports. "Strength" is the size of the unit's return gain:
2.0 here is -2.0 in the unit, i.e. the supply is lowered 2 degrees for every
degree the radiator return is above the limit.

A strong brake reacts to a warm return by cutting the supply a lot. The return
answers some twenty minutes later, so a brake that is too strong keeps
overshooting in both directions. One that is too weak lets the return stay
above the limit. Which strength is right depends on the house, so it is tried:

1. Measure the strength in use for some days.
2. Try one step weaker or stronger for as long.
3. Keep it if it was clearly better and the cooling is still good enough,
   otherwise go back, measure again and try the other way.
4. When neither way is better, stay, and look again after some weeks.

Two periods are only compared when the weather and the limit were alike.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import math
from typing import Any

from .return_control import MAX_SAMPLE_GAP, RETURN_RANGE, WATER_KWH_PER_M3_K, _number, is_heating

DAY = 24 * 3600
AVERAGE_TAU = 45 * 60
BRAKE_ACTIVE_MARGIN = 1.0
BRAKE_ACTIVE_MEMORY = 60 * 60
SETTLE_TIME = 6 * 3600
MIN_HEATING_SHARE = 1 / 3
GIVE_UP_FACTOR = 5
CLEARLY_BETTER = 0.90
CLEARLY_WORSE = 1.5
EARLY_LOOK = 8 * 3600
MIN_HELD_BACK = 5.0
SAME_OUTDOOR = 3.0
SAME_LIMIT = 2.0
# A measurement starts over if the limit moves this far from its average.
PERIOD_LIMIT_SPREAD = 2.5
LIMIT_MOVED_SHOWN = 2 * 3600
COOLING_SLACK = 0.3
MIN_ENERGY = 30.0
LOOK_AGAIN_AFTER = 21 * DAY
MAX_RESULTS = 40

# How much the degrees above the limit count against the swing.
PRIORITIES = {"calm": 0.25, "balanced": 0.75, "cooling": 1.5}


@dataclass
class LearningSettings:
    """What the user decides."""

    weakest: float = 0.4
    strongest: float = 4.0
    step: float = 0.4
    days: float = 2.0
    priority: str = "balanced"
    target_cooling: float = 25.0


@dataclass
class BrakeLearner:
    """Try strengths one at a time and remember what worked."""

    best: float | None = None
    candidate: float | None = None
    baseline: dict[str, Any] | None = None
    rejected: list[int] = field(default_factory=list)
    direction: int = 0
    period: dict[str, float] = field(default_factory=dict)
    done_at: float | None = None
    not_needed: bool = False
    results: list[dict[str, Any]] = field(default_factory=list)
    settle_until: float = 0.0
    # One row per hour: [hour number, seconds, sum of squared deviation]
    hours: list[list[float]] = field(default_factory=list)
    average: float | None = None
    last_at: float | None = None
    heating: bool = False
    limit_moved_at: float | None = None
    active_at: float | None = None

    # -- persistence ------------------------------------------------------
    _SAVED = (
        "best", "candidate", "baseline", "rejected", "direction", "period",
        "done_at", "not_needed", "results", "settle_until", "hours", "active_at",
    )

    def as_dict(self) -> dict[str, Any]:
        """Return everything worth keeping over a restart."""
        return {key: getattr(self, key) for key in self._SAVED}

    @classmethod
    def from_dict(cls, saved: dict[str, Any] | None) -> "BrakeLearner":
        """Restore; start over if anything does not have the expected form."""
        result = cls()
        if not isinstance(saved, dict):
            return result
        for key in cls._SAVED:
            value, default = saved.get(key), getattr(result, key)
            if value is None:
                continue
            if default is None or isinstance(default, float):
                fits = isinstance(value, dict if key == "baseline" else (int, float))
            else:
                fits = isinstance(value, type(default))
            if not fits:
                return cls()
            setattr(result, key, value)
        return result

    # -- what to run with -------------------------------------------------
    def start(self, strength: float) -> None:
        """Begin with the strength in use, or carry on where it was left."""
        if self.best is None:
            self.best = round(strength, 1)
        self.candidate = None
        self._restart_period()

    def reset(self) -> None:
        """Forget what was learned."""
        hours = self.hours
        self.__dict__.update(BrakeLearner().__dict__)
        self.hours = hours

    @property
    def wanted(self) -> float | None:
        """Return the strength the unit should have now."""
        return self.best if self.candidate is None else self.candidate

    @property
    def phase(self) -> str:
        """Return what is going on."""
        if self.candidate is not None:
            return "trial"
        if self.done_at is not None:
            return "done"
        return "not_needed" if self.not_needed else "baseline"

    # -- measuring --------------------------------------------------------
    def _restart_period(self) -> None:
        self.period = {}

    def applied(self, now: float) -> None:
        """Note that the strength changed; let the house settle first."""
        self.settle_until = now + SETTLE_TIME
        self._restart_period()

    def limit_moving(self, now: float) -> bool:
        """Return whether a measurement was just started over for the limit."""
        return (
            self.limit_moved_at is not None
            and 0 <= now - self.limit_moved_at < LIMIT_MOVED_SHOWN
        )

    def swing_last_day(self) -> float | None:
        """Return how much the radiator return goes up and down (one sigma)."""
        seconds = sum(row[1] for row in self.hours)
        if seconds < 3600:
            return None
        return math.sqrt(sum(row[2] for row in self.hours) / seconds)

    def progress(self, now: float, settings: LearningSettings) -> float | None:
        """Return how far the current measurement is, in percent."""
        if not self.period or self.phase == "done":
            return None
        need = settings.days * DAY
        return 100 * max(
            0.0,
            min(
                1.0,
                (now - self.period["start"]) / need,
                self.period["heat"] / (need * MIN_HEATING_SHARE),
            ),
        )

    def observe(
        self,
        now: float,
        data: dict[str, Any],
        limit: float,
        meter: list[float] | None,
        learning: bool,
    ) -> None:
        """Take in one reading; `meter` is [time, kWh, m3]."""
        elapsed = 0.0 if self.last_at is None else now - self.last_at
        gap = not 0 <= elapsed <= MAX_SAMPLE_GAP
        self.last_at = now
        self.heating = is_heating(data)
        radiator = _number(data.get("cvv_return_temperature"), *RETURN_RANGE)
        if not self.heating or radiator is None:
            return
        if gap or self.average is None:
            self.average = radiator
            return
        was_active = (
            self.active_at is not None
            and 0 <= now - self.active_at <= BRAKE_ACTIVE_MEMORY
        )
        if radiator >= limit - BRAKE_ACTIVE_MARGIN:
            self.active_at = now
            if not was_active:
                # Reaching the limit after an idle spell is warm-up, not oscillation.
                self.average = radiator
        self.average += (radiator - self.average) * (1 - math.exp(-elapsed / AVERAGE_TAU))
        squared = (radiator - self.average) ** 2 * elapsed

        hour = now // 3600
        if not self.hours or self.hours[-1][0] != hour:
            self.hours = [row for row in self.hours if hour - 24 < row[0] < hour]
            self.hours.append([hour, 0.0, 0.0])
        self.hours[-1][1] += elapsed
        self.hours[-1][2] += squared

        if not learning or self.done_at is not None or now < self.settle_until:
            return
        if not self.period:
            self.period = {
                "start": now, "heat": 0.0, "swing": 0.0, "swing_time": 0.0,
                "over": 0.0, "held": 0.0,
                "outdoor": 0.0, "outdoor_time": 0.0, "limit": 0.0,
                "cooling": 0.0, "cooling_time": 0.0,
            }
        period = self.period
        if "swing_time" not in period:
            # Keep an already running period from an earlier version consistent.
            period["swing_time"] = period["heat"]
        if (
            period["heat"] > 3600
            and abs(limit - period["limit"] / period["heat"]) > PERIOD_LIMIT_SPREAD
        ):
            # The automatic return limit is still finding its level. What was
            # measured before and after cannot be put together.
            self.limit_moved_at = now
            self._restart_period()
            return
        period["heat"] += elapsed
        if self.active_at is not None and 0 <= now - self.active_at <= BRAKE_ACTIVE_MEMORY:
            period["swing"] += squared
            period["swing_time"] += elapsed
        period["over"] += max(0.0, radiator - limit) * elapsed
        period["held"] += elapsed if radiator >= limit else 0.0
        period["limit"] += limit * elapsed
        outdoor = _number(data.get("outdoor_temperature"), -50, 60)
        if outdoor is not None:
            period["outdoor"] += outdoor * elapsed
            period["outdoor_time"] += elapsed
        supply = _number(data.get("source_inlet_temperature"), 30, 120)
        back = _number(data.get("source_return_temperature"), *RETURN_RANGE)
        if supply is not None and back is not None and not (
            data.get("domestic_cold_water_flow") or 0
        ):
            period["cooling"] += (supply - back) * elapsed
            period["cooling_time"] += elapsed
        if meter is not None:
            if "energy" not in period:
                period.update(energy=meter[1], volume=meter[2])
            period.update(energy_now=meter[1], volume_now=meter[2])

    def _summary(self, weight: float) -> dict[str, Any]:
        period, heat = self.period, self.period["heat"]
        swing_time = period.get("swing_time", heat)
        swing = math.sqrt(period["swing"] / swing_time) if swing_time > 0 else 0.0
        over = period["over"] / heat
        cooling = None
        energy = period.get("energy_now", 0) - period.get("energy", 0)
        volume = period.get("volume_now", 0) - period.get("volume", 0)
        if "energy" in period and energy >= MIN_ENERGY and volume > 0:
            cooling = energy / volume / WATER_KWH_PER_M3_K
        elif period["cooling_time"] > 3600:
            cooling = period["cooling"] / period["cooling_time"]
        return {
            "strength": self.wanted,
            "swing": round(swing, 2),
            "over": round(over, 2),
            "held": round(100 * period["held"] / heat, 1),
            "score": round(swing + weight * over, 3),
            "cooling": None if cooling is None else round(cooling, 1),
            "outdoor": round(period["outdoor"] / period["outdoor_time"], 1)
            if period["outdoor_time"] else None,
            "limit": round(period["limit"] / heat, 1),
        }

    # -- deciding ---------------------------------------------------------
    def decide(self, now: float, settings: LearningSettings) -> None:
        """Move on when a period is complete. Changes `wanted`."""
        if self.best is None:
            return
        if self.done_at is not None:
            if now - self.done_at >= LOOK_AGAIN_AFTER:
                self.done_at = None
                self.rejected = []
                self._restart_period()
            return
        if not self.period:
            return
        weight = PRIORITIES.get(settings.priority, PRIORITIES["balanced"])
        need, elapsed = settings.days * DAY, now - self.period["start"]
        if self.candidate is not None and self.period["heat"] >= EARLY_LOOK:
            early = self._summary(weight)
            if self._same_conditions(early) and (
                early["score"] > CLEARLY_WORSE * self._base_score(weight)
                or self._too_little_cooling(early, settings, margin=1.0)
            ):
                self._finish_trial(now, early, settings, weight)
                return
        if elapsed < need or self.period["heat"] < need * MIN_HEATING_SHARE:
            if elapsed > need * GIVE_UP_FACTOR:
                self._restart_period()  # too mild to say anything
            return
        result = self._summary(weight)
        if self.candidate is None:
            self._finish_baseline(now, result, settings)
        else:
            self._finish_trial(now, result, settings, weight)

    def _finish_baseline(
        self, now: float, result: dict[str, Any], settings: LearningSettings
    ) -> None:
        self.baseline = result
        self._remember(now, result, "measured")
        self._restart_period()
        self.not_needed = result["held"] < MIN_HELD_BACK
        if not self.not_needed:
            self._next_candidate(now, settings)

    def _next_candidate(self, now: float, settings: LearningSettings) -> None:
        # Carry on the way that helped; otherwise try a weaker brake first.
        order = (self.direction, -self.direction) if self.direction else (-1, 1)
        low, high = sorted((settings.weakest, settings.strongest))
        for direction in order:
            if direction in self.rejected:
                continue
            value = round(min(high, max(low, self.best + direction * settings.step)), 1)
            if (value - self.best) * direction > 0.05:
                self.candidate, self.direction = value, direction
                return
        self.direction = 0
        self.done_at = now

    def _base_score(self, weight: float) -> float:
        return self.baseline["swing"] + weight * self.baseline["over"]

    def _same_conditions(self, result: dict[str, Any]) -> bool:
        base = self.baseline
        if abs(result["limit"] - base["limit"]) > SAME_LIMIT:
            return False
        if result["outdoor"] is None or base["outdoor"] is None:
            return True
        return abs(result["outdoor"] - base["outdoor"]) <= SAME_OUTDOOR

    def _too_little_cooling(
        self, result: dict[str, Any], settings: LearningSettings, margin: float = 0.0
    ) -> bool:
        cooling, before = result["cooling"], self.baseline["cooling"]
        return (
            cooling is not None
            and cooling < settings.target_cooling - margin
            and (before is None or cooling < before - COOLING_SLACK - margin)
        )

    def _finish_trial(
        self, now: float, result: dict[str, Any], settings: LearningSettings, weight: float
    ) -> None:
        if not self._same_conditions(result):
            verdict = "unclear"
        elif self._too_little_cooling(result, settings):
            verdict = "cooling"
        elif result["score"] <= CLEARLY_BETTER * self._base_score(weight):
            verdict = "better"
        else:
            verdict = "worse"
        self._remember(now, result, verdict)
        self._restart_period()
        if verdict == "better":
            # The way back is known to be worse; go on from here.
            self.best, self.baseline = self.candidate, result
            self.candidate = None
            self.rejected = [-self.direction]
            self._next_candidate(now, settings)
            return
        self.candidate = None
        if verdict != "unclear":
            self.rejected.append(self.direction)
            self.direction = 0
            if {-1, 1} <= set(self.rejected):
                self.done_at = now

    def _remember(self, now: float, result: dict[str, Any], verdict: str) -> None:
        self.results.append({"at": now, "verdict": verdict, **result})
        del self.results[:-MAX_RESULTS]
