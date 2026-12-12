"""Optional automatic return limit: keeps the wanted cooling.

The calculation lives in return_control.py, and taking over the setting
safely in owned_register.py.
"""

from __future__ import annotations

import time
from typing import Any

from homeassistant.util import dt as dt_util

from .const import (
    CONF_RETURN_ENERGY_ENTITY,
    CONF_RETURN_LIMIT_MAX,
    CONF_RETURN_LIMIT_MIN,
    CONF_RETURN_VOLUME_ENTITY,
    DEFAULT_MIN_COOLING,
    DEFAULT_RETURN_LIMIT_MAX,
    DEFAULT_RETURN_LIMIT_MIN,
    REGISTER_RETURN_LIMIT,
)
from .owned_register import OwnedRegisterManager
from .return_control import ReturnLimitCalculator, is_heating

ENERGY_TO_KWH = {"Wh": 0.001, "kWh": 1.0, "MWh": 1000.0, "GJ": 277.7778, "MJ": 0.2777778}
VOLUME_TO_M3 = {"m³": 1.0, "m3": 1.0, "L": 0.001, "l": 0.001}

STATUS_TEXT: dict[str, tuple[str, str, str, str]] = {
    # code: (danish, english, danish description, english description)
    "off": (
        "Fra", "Off",
        "Returgrænsen styres ikke automatisk.",
        "The return limit is not controlled automatically.",
    ),
    "manual": (
        "Fra - ændret i hånden", "Off - changed by hand",
        "Returgrænsen blev ændret uden om automatikken, så den slog sig selv fra og lod din værdi stå.",
        "The return limit was changed outside the automatic control, so it turned itself off and kept your value.",
    ),
    "mode": (
        "Returbegrænser er slået fra", "Return limiter is off",
        "Sæt Returmode til Maksimum, ellers har grænsen ingen virkning.",
        "Set Return mode to Maximum, otherwise the limit has no effect.",
    ),
    "failsafe": (
        "Fejlsikring", "Failsafe",
        "Der mangler data fra anlægget. Din egen returgrænse bruges, til målingerne er tilbage.",
        "Readings from the unit are missing. Your own return limit is used until they return.",
    ),
    "write_error": (
        "Kunne ikke ændre grænsen", "Could not change the limit",
        "Anlægget tog ikke imod ændringen. Der prøves igen om lidt.",
        "The unit did not accept the change. It will be tried again shortly.",
    ),
    "idle": (
        "Venter på varme", "Waiting for heating",
        "Der løber ikke varme til radiatorerne, så grænsen står stille.",
        "No heat flows to the radiators, so the limit is left alone.",
    ),
    "learning": (
        "Måler", "Measuring",
        "Måler fjernvarmens temperatur, før grænsen ændres.",
        "Measuring the district heating temperature before changing the limit.",
    ),
    "raising": (
        "Giver mere plads", "Allowing more",
        "Returbegrænsningen holder varmen tilbage, og der er afkøling nok. Grænsen hæves gradvist.",
        "The limiter holds heat back and the cooling is good enough. The limit is raised gradually.",
    ),
    "lowering": (
        "Strammer", "Tightening",
        "Grænsen sænkes gradvist for at holde den valgte afkøling.",
        "The limit is lowered gradually to keep the chosen cooling.",
    ),
    "max": (
        "På højeste grænse", "At highest limit",
        "Der er afkøling nok til mere, men grænsen må ikke komme højere.",
        "The cooling allows more, but the limit may not go higher.",
    ),
    "min": (
        "På laveste grænse", "At lowest limit",
        "Afkølingen kræver en lavere grænse, men den må ikke komme lavere.",
        "The cooling needs a lower limit, but it may not go lower.",
    ),
    "steady": (
        "Passer", "Steady",
        "Grænsen passer til fjernvarmens temperatur lige nu.",
        "The limit fits the district heating temperature right now.",
    ),
}


class WavinCalefaAutoReturnManager(OwnedRegisterManager):
    """Own the return limit while the feature is on."""

    register = REGISTER_RETURN_LIMIT
    scale = 100
    value_key = "return_limiter_max_temperature"
    store_suffix = "auto_return"
    STATUS = STATUS_TEXT
    REASONS = {
        "raised": ("Afkøling nok til mere varme", "Enough cooling for more heat"),
        "lowered": ("For at holde den ønskede afkøling", "To keep the wanted cooling"),
    }
    SETTINGS = {
        "min_cooling": (DEFAULT_MIN_COOLING, 10, 45),
        "tempo": ("normal", "slow", "fast"),
        "step": (1, 1, 3),
        "limit_min": (DEFAULT_RETURN_LIMIT_MIN, 25, 50),
        "limit_max": (DEFAULT_RETURN_LIMIT_MAX, 25, 50),
        "max_correction": (3, 0, 5),
    }

    def __init__(self, hass, entry, coordinator) -> None:
        """Initialize the manager."""
        super().__init__(hass, entry, coordinator)
        self.calculator = ReturnLimitCalculator()
        # Version 0.8.0 had the range as options.
        for key, option in (
            ("limit_min", CONF_RETURN_LIMIT_MIN), ("limit_max", CONF_RETURN_LIMIT_MAX)
        ):
            value = entry.options.get(option)
            if value is not None and self._setting_ok(key, value):
                self.settings[key] = value

    def _load_extra(self, saved: dict[str, Any]) -> None:
        self.calculator = ReturnLimitCalculator.from_dict(saved.get("calculator"))

    def _extra(self) -> dict[str, Any]:
        return {"calculator": self.calculator.as_dict()}

    def _started(self, value: float) -> None:
        self.calculator.changed_at = None

    def _settings_changed(self) -> None:
        self.calculator.tempo = self.settings["tempo"]
        self.calculator.max_correction = self.settings["max_correction"]

    # -- public state -----------------------------------------------------
    @property
    def min_cooling(self) -> float:
        """Return the wanted cooling."""
        return self.settings["min_cooling"]

    @property
    def limits(self) -> tuple[float, float]:
        """Return the lowest and highest limit the feature may set."""
        low, high = sorted((self.settings["limit_min"], self.settings["limit_max"]))
        return float(low), float(high)

    @property
    def ideal_limit(self) -> float | None:
        """Return the limit that fits right now, also while switched off."""
        value = self.calculator.ideal(self.min_cooling, *self.limits)
        return None if value is None else round(value, 1)

    @property
    def meter_configured(self) -> bool:
        """Return whether both meter counters have been chosen."""
        return bool(
            self.entry.options.get(CONF_RETURN_ENERGY_ENTITY)
            and self.entry.options.get(CONF_RETURN_VOLUME_ENTITY)
        )

    def recent_cooling(self) -> float | None:
        """Return the metered cooling over about a day."""
        value = self.calculator.recent_cooling(time.time())
        return None if value is None else round(value, 1)

    def attributes(self, danish: bool) -> dict[str, Any]:
        """Return the numbers behind the decision."""
        calc = self.calculator
        year = calc.year_cooling()
        return {
            "description": self.status_description(danish),
            **self.settings,
            "own_limit": self.own_value,
            "current_limit": self.current,
            "calculated_limit": self.ideal_limit,
            "limiter_holds_heat_back": calc.braking(time.time()),
            "district_heating_supply": None if calc.supply is None else round(calc.supply, 1),
            "return_offset": round(calc.offset, 1),
            "meter_correction": round(calc.correction, 1),
            "meter_configured": self.meter_configured,
            "cooling_24h": self.recent_cooling(),
            "cooling_year": None if year is None else round(year, 1),
            "cooling_year_since": None if calc.year is None
            else dt_util.as_local(dt_util.utc_from_timestamp(calc.year["since"])).date().isoformat(),
        }

    # -- control ----------------------------------------------------------
    def _read_total(self, key: str, factors: dict[str, float]) -> float | None:
        entity_id = self.entry.options.get(key)
        state = self.hass.states.get(entity_id) if entity_id else None
        if state is None:
            return None
        factor = factors.get(state.attributes.get("unit_of_measurement"))
        try:
            value = float(state.state)
        except ValueError:
            return None
        if factor is None or not 0 < value < 1e9:
            return None
        return value * factor

    def _measure(self, now: float, data: dict[str, Any], valid: bool) -> None:
        energy = self._read_total(CONF_RETURN_ENERGY_ENTITY, ENERGY_TO_KWH)
        volume = self._read_total(CONF_RETURN_VOLUME_ENTITY, VOLUME_TO_M3)
        if energy is not None and volume is not None:
            self.calculator.add_meter(now, dt_util.now().year, energy, volume)
        if valid:
            self.calculator.observe(now, data, self.current, self.min_cooling)
        if not self.enabled:
            # Correct only for a limit this feature is responsible for.
            self.calculator.correction = 0.0

    async def _async_decide(self, now: float, data: dict[str, Any], value: float) -> None:
        low, high = self.limits
        calc = self.calculator
        ideal = calc.ideal(self.min_cooling, low, high)
        if not calc.ready(now) or ideal is None:
            self.status = "learning" if is_heating(data) else "idle"
            return
        target = calc.next_limit(
            now, value, self.min_cooling, low, high, self.settings["step"]
        )
        if target is not None:
            if not await self._async_try_write(
                now, target, "raised" if target > value else "lowered"
            ):
                return
            calc.changed_at = now
            value = target
        if ideal >= value + 1 and calc.braking(now):
            self.status = "raising"
        elif ideal <= value - 1:
            self.status = "lowering"
        elif value >= high and calc.braking(now):
            self.status = "max"
        elif value <= low and calc.braking(now):
            self.status = "min"
        else:
            self.status = "steady"
