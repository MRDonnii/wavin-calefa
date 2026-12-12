"""Buttons for Wavin Calefa."""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from homeassistant.components.button import ButtonEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .auto_brake import WavinCalefaBrakeLearningManager
from .const import BRAKE_LEARNING_DATA, DOMAIN
from .coordinator import WavinCalefaCoordinator
from .entity_helpers import GROUP_HEATING, control_device_info, localized_name


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the buttons of the brake learning."""
    coordinator: WavinCalefaCoordinator = hass.data[DOMAIN][entry.entry_id]
    learning: WavinCalefaBrakeLearningManager = hass.data[BRAKE_LEARNING_DATA][
        entry.entry_id
    ]
    async_add_entities(
        [
            WavinCalefaButton(
                coordinator, entry, "brake_learning_keep", "mdi:content-save-check",
                ("Behold den lærte styrke", "Keep the learned strength"),
                learning.async_keep,
            ),
            WavinCalefaButton(
                coordinator, entry, "brake_learning_reset", "mdi:restart",
                ("Start læringen forfra", "Start learning over"),
                learning.async_reset,
            ),
        ]
    )


class WavinCalefaButton(ButtonEntity):
    """Run one action."""

    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(
        self,
        coordinator: WavinCalefaCoordinator,
        entry: ConfigEntry,
        key: str,
        icon: str,
        names: tuple[str, str],
        action: Callable[[], Awaitable[None]],
    ) -> None:
        """Initialize the button."""
        self._action = action
        self._attr_unique_id = f"{entry.entry_id}_{key}"
        self._attr_icon = icon
        self._attr_name = localized_name(coordinator.hass, entry, *names)
        self._attr_device_info = control_device_info(
            coordinator.hass, entry, GROUP_HEATING
        )

    async def async_press(self) -> None:
        """Run the action."""
        await self._action()
