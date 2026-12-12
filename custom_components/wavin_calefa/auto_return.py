"""Optional automatic return limit: keeps the chosen minimum cooling.

The calculation lives in return_control.py. This module reads the unit and
the optional meter, writes the limit, and makes sure the user's own value is
never lost:

* Off by default. The value that was set before is restored when switched off.
* If someone changes the limit by hand, on the unit or in Home Assistant, the
  feature turns itself off and leaves that value alone.
* If sensors fail for half an hour, the user's own value is restored until
  they work again.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import logging
import time
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.storage import Store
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
    RETURN_LIMITER_MODE_MAXIMUM,
)
from .coordinator import WavinCalefaCoordinator
from .modbus import WavinCalefaClient, WavinCalefaError
from .return_control import ReturnLimitCalculator, is_heating, sensors_valid

LOGGER = logging.getLogger(__name__)

FAILSAFE_AFTER = 30 * 60
WRITE_RETRY = 10 * 60
SAVE_INTERVAL = 15 * 60
MANUAL_CONFIRMATIONS = 2
MAX_CHANGES = 30

REASONS = {
    "raised": ("Afkøling nok til mere varme", "Enough cooling for more heat"),
    "lowered": ("For at holde den ønskede afkøling", "To keep the wanted cooling"),
    "failsafe": ("Målinger mangler", "Readings are missing"),
    "restored": ("Slået fra, din egen grænse sat tilbage", "Turned off, your own limit restored"),
}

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


class WavinCalefaAutoReturnManager:
    """Own the return limit while the feature is on."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        coordinator: WavinCalefaCoordinator,
    ) -> None:
        """Initialize the manager."""
        self.hass = hass
        self.entry = entry
        self.coordinator = coordinator
        self.enabled = False
        self.min_cooling = DEFAULT_MIN_COOLING
        self.status = "off"
        self.calculator = ReturnLimitCalculator()
        self.changes: list[dict[str, Any]] = []
        self._original: float | None = None
        self._written: float | None = None
        self._pending: float | None = None
        self._mismatches = 0
        self._invalid_since: float | None = None
        self._retry_at = 0.0
        self._saved_at = 0.0
        self._stopped = False
        self._lock = asyncio.Lock()
        self._listeners: list[Callable[[], None]] = []
        self._unsub: Callable[[], None] | None = None
        self._store = Store(hass, 1, store_key(entry.entry_id), atomic_writes=True)

    # -- public state -----------------------------------------------------
    @property
    def limits(self) -> tuple[float, float]:
        """Return the lowest and highest limit the feature may set."""
        options = self.entry.options
        low = float(options.get(CONF_RETURN_LIMIT_MIN, DEFAULT_RETURN_LIMIT_MIN))
        high = float(options.get(CONF_RETURN_LIMIT_MAX, DEFAULT_RETURN_LIMIT_MAX))
        return low, max(low, high)

    @property
    def current_limit(self) -> float | None:
        """Return the limit read from the unit."""
        value = (self.coordinator.data or {}).get("return_limiter_max_temperature")
        return float(value) if isinstance(value, (int, float)) else None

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

    @property
    def own_limit(self) -> float | None:
        """Return the limit the user chose."""
        return self._original if self.enabled else self.current_limit

    @property
    def changes_last_day(self) -> int:
        """Return how many times the limit was moved during the last day."""
        since = time.time() - 24 * 3600
        return sum(change["at"] > since for change in self.changes)

    def describe_changes(self, danish: bool) -> list[dict[str, Any]]:
        """Return the newest changes first, ready to show."""
        return [
            {
                "time": dt_util.as_local(
                    dt_util.utc_from_timestamp(change["at"])
                ).isoformat(timespec="minutes"),
                "from": change["from"],
                "to": change["to"],
                "reason": REASONS[change["reason"]][0 if danish else 1],
            }
            for change in reversed(self.changes)
        ]

    def status_text(self, danish: bool) -> str:
        """Return the short status."""
        return STATUS_TEXT[self.status][0 if danish else 1]

    def attributes(self, danish: bool) -> dict[str, Any]:
        """Return the numbers behind the decision."""
        calc = self.calculator
        year = calc.year_cooling()
        return {
            "description": STATUS_TEXT[self.status][2 if danish else 3],
            "minimum_cooling": self.min_cooling,
            "own_limit": self.own_limit,
            "current_limit": self.current_limit,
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

    def async_add_listener(self, update: Callable[[], None]) -> Callable[[], None]:
        """Register a callback for state changes."""
        self._listeners.append(update)

        def _remove() -> None:
            if update in self._listeners:
                self._listeners.remove(update)

        return _remove

    # -- lifecycle --------------------------------------------------------
    async def async_load(self) -> None:
        """Load saved state before entities are created."""
        saved = await self._store.async_load()
        if not isinstance(saved, dict):
            return
        self.enabled = bool(saved.get("enabled"))
        self.status = "learning" if self.enabled else (
            "manual" if saved.get("status") == "manual" else "off"
        )
        goal = saved.get("min_cooling")
        if isinstance(goal, (int, float)):
            self.min_cooling = float(goal)
        self._original = saved.get("original")
        self._written = saved.get("written")
        self._pending = saved.get("pending")
        self.changes = [
            change
            for change in saved.get("changes") or []
            if isinstance(change, dict) and change.get("reason") in REASONS
        ]
        self.calculator = ReturnLimitCalculator.from_dict(saved.get("calculator"))

    async def async_setup(self) -> None:
        """Start following the unit."""
        self._unsub = self.coordinator.async_add_listener(self._handle_update)
        await self.async_evaluate()

    async def async_unload(self) -> None:
        """Stop, but keep the limit: a reload must not disturb the heating."""
        self._stopped = True
        if self._unsub is not None:
            self._unsub()
            self._unsub = None
        async with self._lock:
            await self._async_save()

    async def _async_save(self) -> None:
        self._saved_at = time.time()
        await self._store.async_save(
            {
                "enabled": self.enabled,
                "status": self.status,
                "min_cooling": self.min_cooling,
                "original": self._original,
                "written": self._written,
                "pending": self._pending,
                "changes": self.changes,
                "calculator": self.calculator.as_dict(),
            }
        )

    # -- user actions -----------------------------------------------------
    async def async_set_enabled(self, enabled: bool) -> None:
        """Turn the feature on or off."""
        async with self._lock:
            if enabled and not self.enabled:
                if self.current_limit is None:
                    raise HomeAssistantError("The unit's return limit is unknown")
                self._original = self._written = self.current_limit
                self._pending = None
                self._mismatches = 0
                self._retry_at = 0.0
                self.calculator.changed_at = None
                self.enabled = True
                self.status = "learning"
            elif not enabled:
                if self.enabled:
                    # Raises when the unit is unreachable, so the switch
                    # stays on instead of pretending the value was restored.
                    try:
                        await self._async_restore()
                    except (WavinCalefaError, ValueError) as err:
                        raise HomeAssistantError(
                            f"Could not restore the return limit: {err}"
                        ) from err
                self.enabled = False
                self._forget()
                self.status = "off"
            await self._async_save()
        self._notify()
        if enabled:
            await self.async_evaluate()

    async def async_set_min_cooling(self, value: float) -> None:
        """Choose the minimum cooling."""
        async with self._lock:
            self.min_cooling = float(value)
            await self._async_save()
        await self.async_evaluate()

    # -- control ----------------------------------------------------------
    @callback
    def _handle_update(self) -> None:
        self.hass.async_create_task(self.async_evaluate())

    def _notify(self) -> None:
        for update in list(self._listeners):
            update()

    def _forget(self) -> None:
        self._original = self._written = self._pending = None
        self._mismatches = 0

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

    async def async_evaluate(self) -> None:
        """Take in the newest readings and adjust the limit if needed."""
        async with self._lock:
            if self._stopped or not self.coordinator.last_update_success:
                return
            before = (self.enabled, self.status)
            await self._async_evaluate_locked(time.time())
            if (
                before != (self.enabled, self.status)
                or time.time() - self._saved_at > SAVE_INTERVAL
            ):
                await self._async_save()
        self._notify()

    async def _async_evaluate_locked(self, now: float) -> None:
        data = self.coordinator.data or {}
        limit = self.current_limit
        energy = self._read_total(CONF_RETURN_ENERGY_ENTITY, ENERGY_TO_KWH)
        volume = self._read_total(CONF_RETURN_VOLUME_ENTITY, VOLUME_TO_M3)
        if energy is not None and volume is not None:
            self.calculator.add_meter(now, dt_util.now().year, energy, volume)

        valid = sensors_valid(data) and limit is not None
        if valid:
            # Also measured while switched off, so it is ready when turned on.
            self.calculator.observe(now, data, limit, self.min_cooling)
        if not self.enabled:
            # Correct only for a limit this feature is responsible for.
            self.calculator.correction = 0.0
            return

        if limit is not None and not self._owns(limit):
            self._mismatches += 1
            if self._mismatches >= MANUAL_CONFIRMATIONS:
                LOGGER.info(
                    "Return limit changed by hand to %s; automatic control turned off",
                    limit,
                )
                self.enabled = False
                self._forget()
                self.status = "manual"
            return
        self._mismatches = 0

        if data.get("return_limiter_mode") != RETURN_LIMITER_MODE_MAXIMUM:
            self.status = "mode"
            return

        if not valid:
            if self._invalid_since is None:
                self._invalid_since = now
            elif now - self._invalid_since >= FAILSAFE_AFTER and limit is not None:
                self.status = "failsafe"
                if self._original is not None and limit != self._original and now >= self._retry_at:
                    await self._async_try_write(now, self._original, "failsafe")
                    if self.status != "write_error":
                        self.status = "failsafe"
            return
        self._invalid_since = None

        low, high = self.limits
        ideal = self.calculator.ideal(self.min_cooling, low, high)
        if not self.calculator.ready(now) or ideal is None:
            self.status = "learning" if is_heating(data) else "idle"
            return
        if now < self._retry_at:
            return
        target = self.calculator.next_limit(now, limit, self.min_cooling, low, high)
        if target is not None:
            await self._async_try_write(
                now, target, "raised" if target > limit else "lowered"
            )
            if self.status == "write_error":
                return
            limit = target
        if ideal >= limit + 1 and self.calculator.braking(now):
            self.status = "raising"
        elif ideal <= limit - 1:
            self.status = "lowering"
        elif limit >= high and self.calculator.braking(now):
            self.status = "max"
        elif limit <= low and self.calculator.braking(now):
            self.status = "min"
        else:
            self.status = "steady"

    def _owns(self, limit: float) -> bool:
        """Return whether the unit still holds a value written from here."""
        for value in (self._written, self._pending):
            if value is not None and abs(limit - value) < 0.05:
                if value == self._pending:
                    self._written = value
                    self._pending = None
                return True
        return False

    async def _async_write(self, value: float, reason: str) -> None:
        """Write a limit. The intent is saved first, so a restart is safe."""
        previous = self.current_limit
        self._pending = value
        await self._async_save()
        await self.coordinator.async_write_holding_register(
            REGISTER_RETURN_LIMIT, round(value * 100)
        )
        self.changes.append(
            {"at": time.time(), "from": previous, "to": value, "reason": reason}
        )
        del self.changes[:-MAX_CHANGES]
        self._written = value
        self._pending = None

    async def _async_try_write(self, now: float, value: float, reason: str) -> None:
        previous = self.current_limit
        try:
            await self._async_write(value, reason)
        except (WavinCalefaError, ValueError) as err:
            LOGGER.warning("Could not change the return limit to %s: %s", value, err)
            self._retry_at = now + WRITE_RETRY
            self.status = "write_error"
            return
        LOGGER.debug("Return limit %s -> %s", previous, value)
        self.calculator.changed_at = now
        self.status = "steady"
        await self._async_save()

    async def _async_restore(self) -> None:
        """Put the user's own limit back, unless someone changed it since."""
        limit = self.current_limit
        if (
            self._original is None
            or limit is None
            or abs(limit - self._original) < 0.05
            or not self._owns(limit)
        ):
            return
        await self._async_write(self._original, "restored")


def store_key(entry_id: str) -> str:
    """Return the storage key for one config entry."""
    return f"wavin_calefa.{entry_id}.auto_return"


async def async_release_removed_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Put the user's own limit back when the integration is removed."""
    store = Store(hass, 1, store_key(entry.entry_id), atomic_writes=True)
    saved = await store.async_load()
    if not isinstance(saved, dict):
        return
    original = saved.get("original")
    if saved.get("enabled") and original is not None:
        client = WavinCalefaClient(
            host=entry.data["host"],
            port=entry.data["port"],
            unit_id=entry.data["unit_id"],
        )
        ours = [
            round(value * 100)
            for value in (saved.get("written"), saved.get("pending"))
            if value is not None
        ]
        try:
            current = await hass.async_add_executor_job(
                lambda: client.read_register(REGISTER_RETURN_LIMIT, input_type="holding")
            )
            if current in ours and current != round(original * 100):
                await hass.async_add_executor_job(
                    client.write_register, REGISTER_RETURN_LIMIT, round(original * 100)
                )
        except (WavinCalefaError, ValueError) as err:
            LOGGER.warning(
                "Could not restore the return limit to %s on removal: %s", original, err
            )
    await store.async_remove()
