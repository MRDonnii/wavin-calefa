"""Writable on/off controls for Wavin Calefa."""

from __future__ import annotations

import time

from homeassistant.components.switch import SwitchEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .auto_standby import WavinCalefaAutoStandbyManager
from .const import (
    AUTO_RETURN_DATA,
    AUTO_STANDBY_DATA,
    BRAKE_LEARNING_DATA,
    DOMAIN,
    REGISTER_STANDBY,
)
from .coordinator import WavinCalefaCoordinator
from .owned_register import OwnedRegisterManager
from .entity_helpers import (
    GROUP_DHW,
    GROUP_HEATING,
    GROUP_ROOM,
    GROUP_SYSTEM,
    control_device_info,
    localized_name,
)


def _set_presentation(
    entity: SwitchEntity,
    coordinator: WavinCalefaCoordinator,
    entry: ConfigEntry,
    group: str,
    danish: str,
    english: str,
) -> None:
    """Set a reliable localized name and native device group."""
    entity._attr_name = localized_name(
        coordinator.hass, entry, danish, english
    )
    entity._attr_device_info = control_device_info(
        coordinator.hass, entry, group
    )


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up verified Calefa switches."""
    coordinator: WavinCalefaCoordinator = hass.data[DOMAIN][entry.entry_id]
    entities: list[SwitchEntity] = [
        WavinCalefaStandbySwitch(coordinator, entry),
        WavinCalefaVacationSwitch(coordinator, entry),
        WavinCalefaVacationForDhwSwitch(coordinator, entry),
        WavinCalefaVacationForChSwitch(coordinator, entry),
        WavinCalefaRoomScheduleSwitch(coordinator, entry),
        WavinCalefaRoomTemporaryModeSwitch(coordinator, entry),
        WavinCalefaReturnLimiterPrioritySwitch(coordinator, entry),
        WavinCalefaOwnedRegisterSwitch(
            hass.data[AUTO_RETURN_DATA][entry.entry_id],
            coordinator,
            entry,
            "auto_return_enabled",
            "mdi:thermometer-auto",
            ("Automatisk returgrænse", "Automatic return limit"),
        ),
        WavinCalefaManagerSettingSwitch(
            hass.data[AUTO_RETURN_DATA][entry.entry_id],
            coordinator,
            entry,
            "quick_down",
            "auto_return_quick_down",
            "mdi:arrow-down-bold-circle-outline",
            ("Hurtig ned ved for lille afkøling", "Quick down when the cooling is too low"),
        ),
        WavinCalefaOwnedRegisterSwitch(
            hass.data[BRAKE_LEARNING_DATA][entry.entry_id],
            coordinator,
            entry,
            "brake_learning_enabled",
            "mdi:school",
            ("Lær bremsens styrke", "Learn brake strength"),
        ),
    ]
    auto_standby: WavinCalefaAutoStandbyManager | None = hass.data.get(
        AUTO_STANDBY_DATA, {}
    ).get(entry.entry_id)
    if auto_standby is not None and auto_standby.configured:
        entities.append(
            WavinCalefaAutoStandbyEnabledSwitch(auto_standby, coordinator, entry)
        )
    async_add_entities(entities)


class WavinCalefaStandbySwitch(
    CoordinatorEntity[WavinCalefaCoordinator], SwitchEntity
):
    """Block or release space heating using Calefa standby mode."""

    _attr_has_entity_name = True
    _attr_icon = "mdi:power-sleep"

    def __init__(
        self, coordinator: WavinCalefaCoordinator, entry: ConfigEntry
    ) -> None:
        """Initialize the switch."""
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_standby_control"
        _set_presentation(
            self, coordinator, entry, GROUP_SYSTEM, "Standby", "Standby"
        )

    @property
    def is_on(self) -> bool | None:
        """Return whether Calefa standby is active."""
        value = self.coordinator.data.get("standby")
        return bool(value) if isinstance(value, int) else None

    async def async_turn_on(self, **kwargs: object) -> None:
        """Activate standby and block space heating."""
        manager = self.hass.data.get(AUTO_STANDBY_DATA, {}).get(self.coordinator.entry.entry_id)
        if manager is not None:
            await manager.async_manual_standby(True)
        else:
            await self.coordinator.async_write_holding_register(REGISTER_STANDBY, 1)

    async def async_turn_off(self, **kwargs: object) -> None:
        """Release standby and allow space heating."""
        manager = self.hass.data.get(AUTO_STANDBY_DATA, {}).get(self.coordinator.entry.entry_id)
        if manager is not None:
            await manager.async_manual_standby(False)
        else:
            await self.coordinator.async_write_holding_register(REGISTER_STANDBY, 0)


class WavinCalefaVacationSwitch(
    CoordinatorEntity[WavinCalefaCoordinator], SwitchEntity
):
    """Control the global Calefa vacation mode."""

    _attr_has_entity_name = True
    _attr_icon = "mdi:beach"

    def __init__(
        self, coordinator: WavinCalefaCoordinator, entry: ConfigEntry
    ) -> None:
        """Initialize the switch."""
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_vacation_control"
        _set_presentation(
            self, coordinator, entry, GROUP_SYSTEM, "Ferie", "Vacation"
        )

    @property
    def is_on(self) -> bool | None:
        """Return whether global vacation mode is active."""
        value = self.coordinator.data.get("vacation")
        return bool(value) if isinstance(value, int) else None

    async def async_turn_on(self, **kwargs: object) -> None:
        """Activate vacation mode."""
        await self.coordinator.async_write_holding_register(27, 1)

    async def async_turn_off(self, **kwargs: object) -> None:
        """Deactivate vacation mode."""
        await self.coordinator.async_write_holding_register(27, 0)


class WavinCalefaVacationForDhwSwitch(
    CoordinatorEntity[WavinCalefaCoordinator], SwitchEntity
):
    """Control whether vacation mode applies to domestic hot water."""

    _attr_has_entity_name = True
    _attr_icon = "mdi:water-boiler"

    def __init__(
        self, coordinator: WavinCalefaCoordinator, entry: ConfigEntry
    ) -> None:
        """Initialize the switch."""
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_vacation_for_dhw"
        _set_presentation(
            self,
            coordinator,
            entry,
            GROUP_DHW,
            "Ferie BV",
            "Vacation HW",
        )

    @property
    def is_on(self) -> bool | None:
        """Return whether vacation mode applies to domestic hot water."""
        value = self.coordinator.data.get("vacation_for_dhw")
        return bool(value) if isinstance(value, int) else None

    async def async_turn_on(self, **kwargs: object) -> None:
        """Apply vacation mode to domestic hot water."""
        await self.coordinator.async_write_holding_register(6525, 1)

    async def async_turn_off(self, **kwargs: object) -> None:
        """Exclude domestic hot water from vacation mode."""
        await self.coordinator.async_write_holding_register(6525, 0)


class WavinCalefaVacationForChSwitch(
    CoordinatorEntity[WavinCalefaCoordinator], SwitchEntity
):
    """Control whether vacation mode applies to central heating."""

    _attr_has_entity_name = True
    _attr_icon = "mdi:radiator"

    def __init__(
        self, coordinator: WavinCalefaCoordinator, entry: ConfigEntry
    ) -> None:
        """Initialize the switch."""
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_vacation_for_ch"
        _set_presentation(
            self,
            coordinator,
            entry,
            GROUP_HEATING,
            "Ferie CV",
            "Vacation CH",
        )

    @property
    def is_on(self) -> bool | None:
        """Return whether vacation mode applies to central heating."""
        value = self.coordinator.data.get("vacation_for_ch")
        return bool(value) if isinstance(value, int) else None

    async def async_turn_on(self, **kwargs: object) -> None:
        """Apply vacation mode to central heating."""
        await self.coordinator.async_write_holding_register(7505, 1)

    async def async_turn_off(self, **kwargs: object) -> None:
        """Exclude central heating from vacation mode."""
        await self.coordinator.async_write_holding_register(7505, 0)


class WavinCalefaRoomScheduleSwitch(
    CoordinatorEntity[WavinCalefaCoordinator], SwitchEntity
):
    """Control the room heating schedule with its inverted register logic."""

    _attr_has_entity_name = True
    _attr_icon = "mdi:calendar-clock"

    def __init__(
        self, coordinator: WavinCalefaCoordinator, entry: ConfigEntry
    ) -> None:
        """Initialize the switch."""
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_room_schedule"
        _set_presentation(
            self,
            coordinator,
            entry,
            GROUP_ROOM,
            "Skema",
            "Schedule",
        )

    @property
    def is_on(self) -> bool | None:
        """Return whether the room schedule is enabled."""
        value = self.coordinator.data.get("room_schedule_disabled")
        return value == 0 if isinstance(value, int) else None

    async def async_turn_on(self, **kwargs: object) -> None:
        """Enable the room schedule."""
        await self.coordinator.async_write_holding_register(7508, 0)

    async def async_turn_off(self, **kwargs: object) -> None:
        """Disable the room schedule."""
        await self.coordinator.async_write_holding_register(7508, 1)


class WavinCalefaRoomTemporaryModeSwitch(
    CoordinatorEntity[WavinCalefaCoordinator], SwitchEntity
):
    """Control a temporary room-temperature override."""

    _attr_has_entity_name = True
    _attr_icon = "mdi:timer-cog-outline"

    def __init__(
        self, coordinator: WavinCalefaCoordinator, entry: ConfigEntry
    ) -> None:
        """Initialize the switch."""
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_room_temporary_mode"
        _set_presentation(
            self,
            coordinator,
            entry,
            GROUP_ROOM,
            "Midl. mode",
            "Temp. mode",
        )

    @property
    def is_on(self) -> bool | None:
        """Return whether a temporary room override is active."""
        value = self.coordinator.data.get("room_temporary_mode")
        return bool(value) if isinstance(value, int) else None

    async def async_turn_on(self, **kwargs: object) -> None:
        """Activate a temporary override for the default 15 minutes."""
        await self.coordinator.async_ensure_temporary_mode_allowed()
        expiry = int(time.time()) + 15 * 60
        await self.coordinator.async_write_holding_registers(
            {
                7510: (expiry >> 16) & 0xFFFF,
                7511: expiry & 0xFFFF,
                7509: 1,
            }
        )

    async def async_turn_off(self, **kwargs: object) -> None:
        """Deactivate the temporary override."""
        await self.coordinator.async_write_holding_register(7509, 0)


class WavinCalefaReturnLimiterPrioritySwitch(
    CoordinatorEntity[WavinCalefaCoordinator], SwitchEntity
):
    """Allow the return limiter to override minimum supply temperature."""

    _attr_has_entity_name = True
    _attr_icon = "mdi:call-merge"

    def __init__(
        self, coordinator: WavinCalefaCoordinator, entry: ConfigEntry
    ) -> None:
        """Initialize the switch."""
        super().__init__(coordinator)
        self._attr_unique_id = (
            f"{entry.entry_id}_return_limiter_priority_over_supply"
        )
        _set_presentation(
            self,
            coordinator,
            entry,
            GROUP_HEATING,
            "Returprioritet",
            "Return priority",
        )

    @property
    def is_on(self) -> bool | None:
        """Return whether return limiting has priority over supply control."""
        value = self.coordinator.data.get(
            "return_limiter_priority_over_supply"
        )
        return bool(value) if isinstance(value, int) else None

    async def async_turn_on(self, **kwargs: object) -> None:
        """Give return limiting priority over supply control."""
        await self.coordinator.async_write_holding_register(7718, 1)

    async def async_turn_off(self, **kwargs: object) -> None:
        """Remove return limiting priority over supply control."""
        await self.coordinator.async_write_holding_register(7718, 0)


class WavinCalefaAutoStandbyEnabledSwitch(RestoreEntity, SwitchEntity):
    """Pause or resume the optional automatic-standby feature at will.

    Separate from the "Enable automatic standby" option in the integration's
    options flow: that option controls whether the feature is set up at all.
    This switch lets it be paused temporarily without going back into
    settings, and its state survives restarts.
    """

    _attr_has_entity_name = True
    _attr_icon = "mdi:radiator-disabled"

    def __init__(
        self,
        auto_standby: WavinCalefaAutoStandbyManager,
        coordinator: WavinCalefaCoordinator,
        entry: ConfigEntry,
    ) -> None:
        """Initialize the switch."""
        self._auto_standby = auto_standby
        self._attr_unique_id = f"{entry.entry_id}_auto_standby_enabled"
        _set_presentation(
            self,
            coordinator,
            entry,
            GROUP_HEATING,
            "Automatisk standby",
            "Automatic standby",
        )

    async def async_added_to_hass(self) -> None:
        """Restore the last known runtime state."""
        await super().async_added_to_hass()
        last_state = await self.async_get_last_state()
        if last_state is not None:
            self._auto_standby.runtime_enabled = last_state.state == "on"

    @property
    def is_on(self) -> bool:
        """Return whether the auto-standby feature may currently act."""
        return self._auto_standby.runtime_enabled

    async def async_turn_on(self, **kwargs: object) -> None:
        """Resume the auto-standby feature."""
        self._auto_standby.runtime_enabled = True
        self.async_write_ha_state()
        await self._auto_standby._async_evaluate()  # noqa: SLF001

    async def async_turn_off(self, **kwargs: object) -> None:
        """Pause the auto-standby feature and release any held standby."""
        self._auto_standby.runtime_enabled = False
        self.async_write_ha_state()
        await self._auto_standby._async_evaluate()  # noqa: SLF001


class WavinCalefaOwnedRegisterSwitch(SwitchEntity):
    """Let the integration take over one of the unit's settings."""

    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(
        self,
        manager: OwnedRegisterManager,
        coordinator: WavinCalefaCoordinator,
        entry: ConfigEntry,
        key: str,
        icon: str,
        names: tuple[str, str],
    ) -> None:
        """Initialize the switch."""
        self._manager = manager
        self._attr_unique_id = f"{entry.entry_id}_{key}"
        self._attr_icon = icon
        _set_presentation(self, coordinator, entry, GROUP_HEATING, *names)

    async def async_added_to_hass(self) -> None:
        """Follow the manager, which can turn itself off."""
        self.async_on_remove(self._manager.async_add_listener(self.async_write_ha_state))

    @property
    def is_on(self) -> bool:
        """Return whether the feature is on."""
        return self._manager.enabled

    async def async_turn_on(self, **kwargs: object) -> None:
        """Take over the setting."""
        await self._manager.async_set_enabled(True)

    async def async_turn_off(self, **kwargs: object) -> None:
        """Stop, and put the user's own value back."""
        await self._manager.async_set_enabled(False)


class WavinCalefaManagerSettingSwitch(SwitchEntity):
    """An on/off setting of the automatic return limit."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(
        self,
        manager: OwnedRegisterManager,
        coordinator: WavinCalefaCoordinator,
        entry: ConfigEntry,
        setting: str,
        key: str,
        icon: str,
        names: tuple[str, str],
    ) -> None:
        """Initialize the switch."""
        self._manager = manager
        self._setting = setting
        self._attr_unique_id = f"{entry.entry_id}_{key}"
        self._attr_icon = icon
        _set_presentation(self, coordinator, entry, GROUP_HEATING, *names)

    async def async_added_to_hass(self) -> None:
        """Follow the manager."""
        self.async_on_remove(self._manager.async_add_listener(self.async_write_ha_state))

    @property
    def is_on(self) -> bool:
        """Return whether the setting is on."""
        return self._manager.settings[self._setting] == "on"

    async def async_turn_on(self, **kwargs: object) -> None:
        """Turn the setting on."""
        await self._manager.async_set(self._setting, "on")

    async def async_turn_off(self, **kwargs: object) -> None:
        """Turn the setting off."""
        await self._manager.async_set(self._setting, "off")
