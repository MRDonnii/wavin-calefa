"""Shared base for features that take over one of the unit's settings.

Whatever the feature does, the user's own value is never lost:

* The value that was set before is remembered and restored when switched off.
* If someone changes the setting by hand, on the unit or in Home Assistant,
  the feature turns itself off and leaves that value alone.
* If sensors fail for half an hour, the user's own value is restored until
  they work again.
* The intent is saved before every write, so a restart at any moment is safe.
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

from .const import RETURN_LIMITER_MODE_MAXIMUM
from .coordinator import WavinCalefaCoordinator
from .modbus import WavinCalefaClient, WavinCalefaError
from .return_control import sensors_valid

LOGGER = logging.getLogger(__name__)

FAILSAFE_AFTER = 30 * 60
WRITE_RETRY = 10 * 60
SAVE_INTERVAL = 15 * 60
MANUAL_CONFIRMATIONS = 2
MAX_CHANGES = 30

COMMON_REASONS = {
    "failsafe": ("Målinger mangler", "Readings are missing"),
    "restored": ("Slået fra, din egen indstilling sat tilbage", "Turned off, your own setting restored"),
}


class OwnedRegisterManager:
    """Own one holding register while the feature is on."""

    register = 0
    scale = 1
    value_key = ""
    store_suffix = ""
    # setting: (default, lowest, highest), or a tuple of choices, default first
    SETTINGS: dict[str, tuple] = {}
    STATUS: dict[str, tuple[str, str, str, str]] = {}
    REASONS: dict[str, tuple[str, str]] = {}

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
        self.status = "off"
        self.settings: dict[str, Any] = {
            key: spec[0] for key, spec in self.SETTINGS.items()
        }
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
        self._store = Store(
            hass, 1, store_key(entry.entry_id, self.store_suffix), atomic_writes=True
        )

    # -- for the subclass -------------------------------------------------
    def _load_extra(self, saved: dict[str, Any]) -> None:
        """Restore what the subclass saved."""

    def _extra(self) -> dict[str, Any]:
        """Return what the subclass wants saved."""
        return {}

    def _started(self, value: float) -> None:
        """React to being switched on."""

    def _changed_by_hand(self) -> None:
        """React to the user taking over."""

    def _settings_changed(self) -> None:
        """React to new settings."""

    def _measure(self, now: float, data: dict[str, Any], valid: bool) -> None:
        """Follow the unit, also while switched off."""

    async def _async_decide(self, now: float, data: dict[str, Any], value: float) -> None:
        """Set the status, and write a new value if one is needed."""
        raise NotImplementedError

    # -- public state -----------------------------------------------------
    @property
    def current(self) -> float | None:
        """Return the value read from the unit."""
        value = (self.coordinator.data or {}).get(self.value_key)
        return float(value) if isinstance(value, (int, float)) else None

    @property
    def own_value(self) -> float | None:
        """Return the value the user chose."""
        return self._original if self.enabled else self.current

    @property
    def changes_last_day(self) -> int:
        """Return how many times the value was moved during the last day."""
        since = time.time() - 24 * 3600
        return sum(change["at"] > since for change in self.changes)

    def describe_changes(self, danish: bool) -> list[dict[str, Any]]:
        """Return the newest changes first, ready to show."""
        reasons = {**COMMON_REASONS, **self.REASONS}
        return [
            {
                "time": local_time(change["at"]),
                "from": change["from"],
                "to": change["to"],
                "reason": reasons[change["reason"]][0 if danish else 1],
            }
            for change in reversed(self.changes)
        ]

    def status_text(self, danish: bool) -> str:
        """Return the short status."""
        return self.STATUS[self.status][0 if danish else 1]

    def status_description(self, danish: bool) -> str:
        """Return the explanation of the status."""
        return self.STATUS[self.status][2 if danish else 3]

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
        if self.enabled:
            self.status = "learning"
        elif saved.get("status") == "manual":
            self.status = "manual"
        stored = saved.get("settings")
        for key, value in (stored if isinstance(stored, dict) else saved).items():
            if key in self.SETTINGS and self._setting_ok(key, value):
                self.settings[key] = value
        self._original = saved.get("original")
        self._written = saved.get("written")
        self._pending = saved.get("pending")
        self.changes = [
            change
            for change in saved.get("changes") or []
            if isinstance(change, dict)
            and change.get("reason") in {**COMMON_REASONS, **self.REASONS}
        ]
        self._load_extra(saved)
        self._settings_changed()

    async def async_setup(self) -> None:
        """Start following the unit."""
        self._unsub = self.coordinator.async_add_listener(self._handle_update)
        await self.async_evaluate()

    async def async_unload(self) -> None:
        """Stop, but keep the value: a reload must not disturb the heating."""
        self._stopped = True
        if self._unsub is not None:
            self._unsub()
            self._unsub = None
        async with self._lock:
            await self._async_save()

    async def async_save(self) -> None:
        """Save now. Home Assistant does not unload anything when it stops."""
        async with self._lock:
            await self._async_save()

    async def _async_save(self) -> None:
        self._saved_at = time.time()
        await self._store.async_save(
            {
                "enabled": self.enabled,
                "status": self.status,
                "settings": self.settings,
                "original": self._original,
                "written": self._written,
                "pending": self._pending,
                "changes": self.changes,
                **self._extra(),
            }
        )

    # -- user actions -----------------------------------------------------
    async def async_set_enabled(self, enabled: bool) -> None:
        """Turn the feature on or off."""
        async with self._lock:
            if enabled and not self.enabled:
                if self.current is None:
                    raise HomeAssistantError("The unit's own setting is unknown")
                self._original = self._written = self.current
                self._pending = None
                self._mismatches = 0
                self._retry_at = 0.0
                self._invalid_since = None
                self.enabled = True
                self.status = "learning"
                self._started(self.current)
            elif not enabled:
                if self.enabled:
                    # Raises when the unit is unreachable, so the switch
                    # stays on instead of pretending the value was restored.
                    try:
                        await self._async_restore()
                    except (WavinCalefaError, ValueError) as err:
                        raise HomeAssistantError(
                            f"Could not restore your own setting: {err}"
                        ) from err
                self._release("off")
            await self._async_save()
        self._notify()
        if enabled:
            await self.async_evaluate()

    def _setting_ok(self, key: str, value: Any) -> bool:
        spec = self.SETTINGS[key]
        if isinstance(spec[0], str):
            return value in spec
        return (
            isinstance(value, (int, float))
            and not isinstance(value, bool)
            and spec[1] <= value <= spec[2]
        )

    async def async_set(self, key: str, value: Any) -> None:
        """Change one setting."""
        if not self._setting_ok(key, value):
            raise HomeAssistantError(f"{value} is not allowed for {key}")
        async with self._lock:
            self.settings[key] = value
            self._settings_changed()
            await self._async_save()
        await self.async_evaluate()

    # -- control ----------------------------------------------------------
    @callback
    def _handle_update(self) -> None:
        self.hass.async_create_task(self.async_evaluate())

    def _notify(self) -> None:
        for update in list(self._listeners):
            update()

    def _release(self, status: str) -> None:
        self.enabled = False
        self.status = status
        self._original = self._written = self._pending = None
        self._mismatches = 0

    async def async_evaluate(self) -> None:
        """Take in the newest readings and adjust the value if needed."""
        async with self._lock:
            if self._stopped:
                return
            if self.coordinator.last_update_success:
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
        value = self.current
        valid = sensors_valid(data) and value is not None
        self._measure(now, data, valid)
        if not self.enabled:
            return

        if value is not None and not self._owns(value):
            # One odd reading can be a scan that began before our own write.
            self._mismatches += 1
            if self._mismatches >= MANUAL_CONFIRMATIONS:
                LOGGER.info(
                    "%s changed by hand to %s; automatic control turned off",
                    self.value_key,
                    value,
                )
                self._release("manual")
                self._changed_by_hand()
            return
        self._mismatches = 0

        if data.get("return_limiter_mode") != RETURN_LIMITER_MODE_MAXIMUM:
            self.status = "mode"
            return

        if not valid:
            if self._invalid_since is None:
                self._invalid_since = now
            elif now - self._invalid_since >= FAILSAFE_AFTER:
                self.status = "failsafe"
                if (
                    value is not None
                    and self._original is not None
                    and abs(value - self._original) >= 0.05
                    and now >= self._retry_at
                    and await self._async_try_write(now, self._original, "failsafe")
                ):
                    self.status = "failsafe"
            return
        self._invalid_since = None
        if now < self._retry_at:
            return
        await self._async_decide(now, data, value)

    def _owns(self, value: float) -> bool:
        """Return whether the unit still holds a value written from here."""
        for known in (self._written, self._pending):
            if known is not None and abs(value - known) < 0.05:
                if known == self._pending:
                    self._written = known
                    self._pending = None
                return True
        return False

    async def _async_write(self, value: float, reason: str) -> None:
        """Write a value. The intent is saved first, so a restart is safe."""
        previous = self.current
        self._pending = value
        await self._async_save()
        await self.coordinator.async_write_holding_register(
            self.register, encode(value, self.scale)
        )
        self.changes.append(
            {"at": time.time(), "from": previous, "to": value, "reason": reason}
        )
        del self.changes[:-MAX_CHANGES]
        self._written = value
        self._pending = None

    async def _async_try_write(self, now: float, value: float, reason: str) -> bool:
        previous = self.current
        try:
            await self._async_write(value, reason)
        except (WavinCalefaError, ValueError) as err:
            LOGGER.warning("Could not change %s to %s: %s", self.value_key, value, err)
            self._retry_at = now + WRITE_RETRY
            self.status = "write_error"
            return False
        LOGGER.debug("%s %s -> %s (%s)", self.value_key, previous, value, reason)
        await self._async_save()
        return True

    async def _async_restore(self) -> None:
        """Put the user's own value back, unless someone changed it since."""
        value = self.current
        if (
            self._original is None
            or value is None
            or abs(value - self._original) < 0.05
            or not self._owns(value)
        ):
            return
        await self._async_write(self._original, "restored")


def local_time(timestamp: float) -> str:
    """Return a timestamp in the user's own time zone."""
    return dt_util.as_local(dt_util.utc_from_timestamp(timestamp)).isoformat(
        timespec="minutes"
    )


def encode(value: float, scale: int) -> int:
    """Return the raw register value; negative numbers as two's complement."""
    return round(value * scale) & 0xFFFF


def store_key(entry_id: str, suffix: str) -> str:
    """Return the storage key for one config entry."""
    return f"wavin_calefa.{entry_id}.{suffix}"


async def async_release_removed_entry(
    hass: HomeAssistant, entry: ConfigEntry, manager: type[OwnedRegisterManager]
) -> None:
    """Put the user's own value back when the integration is removed."""
    store = Store(hass, 1, store_key(entry.entry_id, manager.store_suffix), atomic_writes=True)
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
        wanted = encode(original, manager.scale)
        ours = [
            encode(value, manager.scale)
            for value in (saved.get("written"), saved.get("pending"))
            if value is not None
        ]
        try:
            current = await hass.async_add_executor_job(
                lambda: client.read_register(manager.register, input_type="holding")
            )
            if current in ours and current != wanted:
                await hass.async_add_executor_job(
                    client.write_register, manager.register, wanted
                )
        except (WavinCalefaError, ValueError) as err:
            LOGGER.warning(
                "Could not restore %s to %s on removal: %s",
                manager.value_key, original, err,
            )
    await store.async_remove()
