"""Pure calculation for the automatic return limit. No Home Assistant imports.

Calefa's own return limiter compares the radiator return (CVV) with one fixed
number and lowers the supply when the return is above it. What the district
heating company bills on is the cooling: supply minus return at the meter,
averaged over the water used. The supply varies, so a fixed return limit is
too strict when the supply is hot and too loose when it is cold.

The limit that gives the wanted cooling is

    limit = supply - minimum cooling - offset + correction

* supply: filtered, and only sampled while radiators are actually heating,
  because the sensor cools down when no water flows.
* offset: how much warmer the district heating return is than the radiator
  return. Learned continuously, as it depends on the heat exchanger.
* correction: slowly moves the limit until the cooling the *meter* measured
  fits the target. This covers hot water and sensor errors, which the first
  three terms cannot see. Without a meter it fades to zero.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import math
from typing import Any

# kWh per m3 per degree for water at district heating return temperature.
WATER_KWH_PER_M3_K = 1.15

OFFSET_TAU = 6 * 3600
OFFSET_DEFAULT = 1.4
OFFSET_RANGE = (0.0, 4.0)
CORRECTION_RANGE = (-5.0, 5.0)  # widest the user can allow
CORRECTION_GAIN = 0.03  # degrees per hour, per degree of cooling error
CORRECTION_MAX_RATE = 0.1  # degrees per hour
CORRECTION_FADE_TAU = 24 * 3600

MIN_VALVE_OPEN = 5.0
SUPPLY_RANGE = (40.0, 110.0)
RETURN_RANGE = (10.0, 80.0)
SUPPLY_MIN_SAMPLE_TIME = 20 * 60
SUPPLY_MAX_AGE = 45 * 60
MAX_SAMPLE_GAP = 5 * 60

BRAKING_MARGIN = 1.0
BRAKING_MEMORY = 60 * 60

STEP = 1.0
# Quick down: when the supply suddenly gets colder, do not wait for the slow
# average. Judged on a 20 minute average, and only when the limit is far off.
QUICK_TAU = 20 * 60
QUICK_GAP = 3.0
QUICK_STEP = 2.0
QUICK_INTERVAL = 10 * 60
# The yearly requirement is judged on up to twelve months of meter readings.
LONG_WINDOW = 365 * 24 * 3600
LONG_MIN_TIME = 120 * 24 * 3600
YEAR_MARGIN = 0.5
# How eagerly it follows: supply filter, and seconds between raising/lowering.
TEMPOS = {
    "slow": (4 * 3600, 2 * 3600, 3600),
    "normal": (2 * 3600, 3600, 30 * 60),
    "fast": (3600, 30 * 60, 15 * 60),
}

METER_INTERVAL = 15 * 60
METER_WINDOW = 24 * 3600
METER_MAX_WINDOW = 72 * 3600
METER_MIN_ENERGY = 30.0
METER_GLITCH_TIME = 3600
METER_MAX_POWER = 60.0  # kWh per hour; anything above is a bad reading


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def _number(value: Any, low: float, high: float) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    value = float(value)
    return value if math.isfinite(value) and low <= value <= high else None


@dataclass
class ReturnLimitCalculator:
    """Follow the installation and work out which return limit fits."""

    supply: float | None = None
    supply_time: float = 0.0
    supply_at: float | None = None
    supply_fast: float | None = None
    offset: float = OFFSET_DEFAULT
    correction: float = 0.0
    braking_at: float | None = None
    changed_at: float | None = None
    meter: list[list[float]] = field(default_factory=list)
    year: dict[str, float] | None = None
    long: dict[str, float] | None = None
    last_at: float | None = None
    odd_since: float | None = None
    tempo: str = "normal"
    max_correction: float = 3.0
    holding: bool = False
    # One row per hour: [hour number, seconds heating, seconds held back]
    hours: list[list[float]] = field(default_factory=list)

    # -- persistence ------------------------------------------------------
    def as_dict(self) -> dict[str, Any]:
        """Return everything worth keeping over a restart."""
        return {
            "supply": self.supply,
            "supply_time": self.supply_time,
            "supply_at": self.supply_at,
            "supply_fast": self.supply_fast,
            "offset": self.offset,
            "correction": self.correction,
            "changed_at": self.changed_at,
            "meter": self.meter,
            "year": self.year,
            "long": self.long,
            "hours": self.hours,
        }

    @classmethod
    def from_dict(cls, saved: dict[str, Any] | None) -> "ReturnLimitCalculator":
        """Restore, ignoring anything that is missing or damaged."""
        result = cls()
        if not isinstance(saved, dict):
            return result
        supply = _number(saved.get("supply"), *SUPPLY_RANGE)
        supply_at = _number(saved.get("supply_at"), 0, 1e12)
        if supply is not None and supply_at is not None:
            result.supply = supply
            result.supply_at = supply_at
            result.supply_time = _number(saved.get("supply_time"), 0, 1e12) or 0.0
            result.supply_fast = _number(saved.get("supply_fast"), *SUPPLY_RANGE)
        offset = _number(saved.get("offset"), *OFFSET_RANGE)
        if offset is not None:
            result.offset = offset
        correction = _number(saved.get("correction"), *CORRECTION_RANGE)
        if correction is not None:
            result.correction = correction
        result.changed_at = _number(saved.get("changed_at"), 0, 1e12)
        for key in ("meter", "hours"):
            rows = saved.get(key)
            if isinstance(rows, list) and all(
                isinstance(row, list)
                and len(row) == 3
                and all(_number(cell, 0, 1e12) is not None for cell in row)
                for row in rows
            ):
                setattr(result, key, [list(row) for row in rows])
        year = saved.get("year")
        if isinstance(year, dict) and all(
            _number(year.get(key), 0, 1e12) is not None
            for key in ("year", "since", "energy", "volume")
        ):
            result.year = dict(year)
        long = saved.get("long")
        if isinstance(long, dict) and all(
            _number(long.get(key), 0, 1e12) is not None
            for key in ("since", "energy", "volume")
        ):
            result.long = dict(long)
        return result

    # -- measurements -----------------------------------------------------
    def add_meter(self, now: float, year: int, energy: float, volume: float) -> None:
        """Store a reading of the meter's total counters (kWh and m3)."""
        if self.meter:
            last_at, last_energy, last_volume = self.meter[-1]
            elapsed = now - last_at
            if (
                elapsed < 0
                or energy < last_energy
                or volume < last_volume
                or energy - last_energy > METER_MAX_POWER * elapsed / 3600 + 2
            ):
                # A single bad reading is ignored. If it lasts, the meter or
                # the clock really changed and the history starts over.
                if self.odd_since is None or now < self.odd_since:
                    self.odd_since = now
                if now - self.odd_since < METER_GLITCH_TIME:
                    return
                self.meter = []
                self.year = self.long = None
            elif elapsed < METER_INTERVAL:
                self.odd_since = None
                return
        self.odd_since = None
        self.meter.append([now, energy, volume])
        while len(self.meter) > 2 and self.meter[1][0] <= now - METER_MAX_WINDOW:
            self.meter.pop(0)
        if self.year is None or int(self.year["year"]) != year:
            self.year = {
                "year": year, "since": now, "energy": energy, "volume": volume
            }
        if self.long is None:
            self.long = {"since": now, "energy": energy, "volume": volume}

    def seed(
        self, now: float, year: int, year_start: float, rows: list[list[float]]
    ) -> bool:
        """Take in older readings of the counters, oldest first: [time, kWh, m3].

        They come from the statistics, so the yearly averages also cover the
        time before this was installed. Returns whether they could be used.
        """
        if not self.meter:
            return False
        _, energy, volume = self.meter[-1]
        rows = [
            row for row in rows
            if row[0] < now and 0 < row[1] <= energy and 0 < row[2] <= volume
        ]
        # Another unit or another meter than the one read live would give
        # nonsense, so the newest old reading has to be close to the live one.
        if not rows or not (
            (rows[-1][1] >= 0.5 * energy or energy - rows[-1][1] <= 100)
            and (rows[-1][2] >= 0.5 * volume or volume - rows[-1][2] <= 5)
        ):
            return False
        # A counter only goes up. Leave out readings that do not fit the rest.
        good = [
            row for index, row in enumerate(rows)
            if sum(o[1] < row[1] or o[2] < row[2] for o in rows[index + 1:]) <= 2
            and sum(o[1] > row[1] or o[2] > row[2] for o in rows[:index]) <= 2
        ]
        first = next((row for row in good if row[0] >= now - LONG_WINDOW), None)
        if first is None:
            return False
        self.long = {"since": first[0], "energy": first[1], "volume": first[2]}
        start = next((row for row in good if row[0] >= year_start), None)
        if start is not None and (
            self.year is None
            or int(self.year["year"]) != year
            or start[0] < self.year["since"]
        ):
            self.year = {
                "year": year, "since": start[0], "energy": start[1], "volume": start[2]
            }
        return True

    @staticmethod
    def _cooling(energy: float, volume: float) -> float | None:
        if energy <= 0 or volume <= 0:
            return None
        return _number(energy / volume / WATER_KWH_PER_M3_K, 0.5, 90)

    def recent_cooling(self, now: float) -> float | None:
        """Cooling over the last day; longer when little heat was used."""
        if len(self.meter) < 2 or now - self.meter[-1][0] > 3 * 3600:
            return None
        last = self.meter[-1]
        for first in reversed(self.meter[:-1]):
            if (
                last[0] - first[0] >= METER_WINDOW
                and last[1] - first[1] >= METER_MIN_ENERGY
            ):
                return self._cooling(last[1] - first[1], last[2] - first[2])
        return None

    def year_cooling(self) -> float | None:
        """Cooling since the turn of the year, or since measuring started."""
        if self.year is None or not self.meter:
            return None
        energy = self.meter[-1][1] - self.year["energy"]
        if energy < METER_MIN_ENERGY:
            return None
        return self._cooling(energy, self.meter[-1][2] - self.year["volume"])

    def long_time(self) -> float:
        """Return how many seconds the long average covers."""
        if self.long is None or not self.meter:
            return 0.0
        return max(0.0, self.meter[-1][0] - self.long["since"])

    def long_cooling(self) -> float | None:
        """Cooling over up to the last twelve months."""
        if self.long is None or not self.meter:
            return None
        energy = self.meter[-1][1] - self.long["energy"]
        if energy < METER_MIN_ENERGY:
            return None
        return self._cooling(energy, self.meter[-1][2] - self.long["volume"])

    def catch_up(self, requirement: float, most: float) -> float:
        """Return how much more cooling to ask for while the year is behind.

        Only tightens, in half degrees, and never before there is enough
        history to say how the year is going.
        """
        cooling = self.long_cooling()
        if requirement <= 0 or cooling is None or self.long_time() < LONG_MIN_TIME:
            return 0.0
        missing = _clamp(requirement + YEAR_MARGIN - cooling, 0.0, max(0.0, most))
        return math.floor(missing * 2 + 0.5) / 2

    def observe(
        self,
        now: float,
        data: dict[str, Any],
        limit: float,
        target: float,
        low: float | None = None,
        high: float | None = None,
    ) -> None:
        """Take in one reading of the unit."""
        elapsed = 0.0 if self.last_at is None else now - self.last_at
        self.last_at = now
        if not 0 <= elapsed <= MAX_SAMPLE_GAP:
            elapsed = 0.0

        heating = is_heating(data)
        supply = _number(data.get("source_inlet_temperature"), *SUPPLY_RANGE)
        back = _number(data.get("source_return_temperature"), *RETURN_RANGE)
        radiator = _number(data.get("cvv_return_temperature"), *RETURN_RANGE)

        if heating and radiator is not None and radiator >= limit - BRAKING_MARGIN:
            self.braking_at = now
        self.holding = heating and radiator is not None and radiator >= limit
        hour = now // 3600
        if not self.hours or self.hours[-1][0] != hour:
            self.hours = [row for row in self.hours if hour - 24 < row[0] < hour]
            self.hours.append([hour, 0.0, 0.0])
        if heating:
            self.hours[-1][1] += elapsed
            if self.holding:
                self.hours[-1][2] += elapsed

        # A hot water tap pulls the shared supply and return away from what
        # the radiators cause, so those readings say nothing about heating.
        tapping = (_number(data.get("domestic_cold_water_flow"), 0, 1e6) or 0) > 0
        if heating and not tapping:
            if supply is not None:
                if self.supply is None or now - (self.supply_at or 0) > 3 * 3600:
                    self.supply = self.supply_fast = supply
                    self.supply_time = 0.0
                else:
                    fast = self.supply if self.supply_fast is None else self.supply_fast
                    self.supply_fast = fast + (supply - fast) * (
                        1 - math.exp(-elapsed / min(QUICK_TAU, max(self.supply_time, 60)))
                    )
                    self.supply += (supply - self.supply) * (
                        1
                        - math.exp(
                            # A plain average until enough has been measured.
                            -elapsed / min(TEMPOS[self.tempo][0], max(self.supply_time, 60))
                        )
                    )
                    self.supply_time += elapsed
                self.supply_at = now
            if back is not None and radiator is not None:
                offset = _clamp(back - radiator, *OFFSET_RANGE)
                self.offset += (offset - self.offset) * (
                    1 - math.exp(-elapsed / OFFSET_TAU)
                )

        cooling = self.recent_cooling(now)
        if cooling is None:
            self.correction *= math.exp(-elapsed / CORRECTION_FADE_TAU)
        elif heating:
            rate = _clamp(
                (cooling - target) * CORRECTION_GAIN,
                -CORRECTION_MAX_RATE,
                CORRECTION_MAX_RATE,
            )
            # Only loosen beyond the formula while the limiter holds heat back,
            # and never wind up against the user's limit ceiling or floor.
            if rate < 0 or self.correction < 0 or self.braking(now):
                updated = self.correction + rate * elapsed / 3600
                if rate > 0 and high is not None and limit >= high:
                    updated = min(updated, max(0.0, self.correction))
                elif rate < 0 and low is not None and limit <= low:
                    updated = max(updated, min(0.0, self.correction))
                self.correction = _clamp(
                    updated, -self.max_correction, self.max_correction
                )

    def held_back_share(self) -> float | None:
        """Return how much of the heating time of the last day was held back."""
        heating = sum(row[1] for row in self.hours)
        if heating < 1800:
            return None
        return 100 * sum(row[2] for row in self.hours) / heating

    # -- decision ---------------------------------------------------------
    def ready(self, now: float) -> bool:
        """Return whether the supply temperature is known well enough."""
        return (
            self.supply is not None
            and self.supply_at is not None
            and self.supply_time >= SUPPLY_MIN_SAMPLE_TIME
            and now - self.supply_at <= SUPPLY_MAX_AGE
        )

    def braking(self, now: float) -> bool:
        """Return whether the limiter recently held heat back."""
        return self.braking_at is not None and now - self.braking_at <= BRAKING_MEMORY

    def raw_ideal(self, target: float) -> float | None:
        """Return the unclamped limit that gives the wanted cooling right now."""
        if self.supply is None:
            return None
        return self.supply - target - self.offset + self.correction

    def ideal(self, target: float, low: float, high: float) -> float | None:
        """Return the limit that gives the wanted cooling right now."""
        raw = self.raw_ideal(target)
        return None if raw is None else _clamp(raw, low, high)

    def fast_ideal(self, target: float, low: float, high: float) -> float | None:
        """Return the clamped limit based on the fast supply filter."""
        if self.supply_fast is None:
            return None
        return _clamp(
            self.supply_fast - target - self.offset + self.correction, low, high
        )

    def next_limit(
        self,
        now: float,
        limit: float,
        target: float,
        low: float,
        high: float,
        step: float = STEP,
        quick: bool = False,
    ) -> float | None:
        """Return a new limit, or None when it should be left alone.

        At most `step` degrees at a time, whole degrees, quicker down than up, and up only when the
        limiter actually holds heat back. With `quick`, a limit that is far
        too high after a sudden drop in the supply is lowered without waiting,
        and the slow filter never raises the limit above what the fast filter
        allows.
        """
        ideal = self.ideal(target, low, high)
        if ideal is None or not self.ready(now):
            return None
        _, raise_interval, lower_interval = TEMPOS[self.tempo]
        since = math.inf if self.changed_at is None else now - self.changed_at
        if since < 0:
            since = math.inf
        fast = self.fast_ideal(target, low, high) if quick else None
        if fast is not None and since >= QUICK_INTERVAL and fast <= limit - QUICK_GAP:
            return max(low, limit - QUICK_STEP)
        if ideal <= limit - STEP and since >= lower_interval:
            return max(low, limit - min(step, math.floor(limit - ideal)))
        raise_target = ideal if fast is None else min(ideal, fast)
        if raise_target >= limit + STEP and since >= raise_interval and self.braking(now):
            return min(high, limit + min(step, math.floor(raise_target - limit)))
        return None


def is_heating(data: dict[str, Any]) -> bool:
    """Return whether district heating water flows to the radiators."""
    valve = _number(data.get("cvv_valve_position"), 0, 101)
    return data.get("standby") != 1 and valve is not None and valve > MIN_VALVE_OPEN


def sensors_valid(data: dict[str, Any]) -> bool:
    """Return whether the unit delivers every reading the control needs."""
    return (
        _number(data.get("source_inlet_temperature"), 0, 120) is not None
        and _number(data.get("source_return_temperature"), 0, 120) is not None
        and _number(data.get("cvv_return_temperature"), 0, 120) is not None
        and _number(data.get("cvv_valve_position"), 0, 101) is not None
        and not any(
            data.get(key)
            for key in ("dhi_sensor_failure", "dho_sensor_failure", "itc_hr_sensor_failure")
        )
    )
