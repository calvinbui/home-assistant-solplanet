"""Solplanet button platform."""

from __future__ import annotations

import logging
from collections import abc
from dataclasses import dataclass
from functools import partial
from typing import Any, override

from homeassistant.components.button import ButtonDeviceClass, ButtonEntity, ButtonEntityDescription
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import SolplanetConfigEntry
from .const import DISCOVERY_SIGNAL, DONGLE_IDENTIFIER
from .coordinator import SolplanetDataUpdateCoordinator
from .entity import SolplanetEntity, SolplanetEntityDescription, get_entity_unique_id

_LOGGER = logging.getLogger(__name__)
PARALLEL_UPDATES = 0


@dataclass(frozen=True, kw_only=True)
class SolplanetButtonEntityDescription(SolplanetEntityDescription, ButtonEntityDescription):
    """Describe Solplanet button entity."""

    callback: abc.Callable[[], Any]


class SolplanetButton(SolplanetEntity, ButtonEntity):
    """Representation of a Solplanet button."""

    entity_description: SolplanetButtonEntityDescription

    @override
    def _set_native_value(self) -> None:
        """Buttons do not have state."""
        return

    @override
    async def async_press(self) -> None:
        """Handle the button press."""
        await self.entity_description.callback()


def create_dongle_entities_description(
    coordinator: SolplanetDataUpdateCoordinator, dongle_id: str
) -> list[SolplanetButtonEntityDescription]:
    """Create button entities for dongle actions."""
    return [
        SolplanetButtonEntityDescription(
            key=f"{dongle_id}_sync_time",
            translation_key="sync_time",
            entity_category=EntityCategory.CONFIG,
            data_field_device_type=DONGLE_IDENTIFIER,
            data_field_data_type="data",
            data_field_path=[],
            unique_id_suffix="sync_time",
            callback=lambda: coordinator.dongle_sync_time(),
        ),
        SolplanetButtonEntityDescription(
            key=f"{dongle_id}_reboot",
            translation_key="reboot",
            device_class=ButtonDeviceClass.RESTART,
            entity_category=EntityCategory.CONFIG,
            data_field_device_type=DONGLE_IDENTIFIER,
            data_field_data_type="data",
            data_field_path=[],
            unique_id_suffix="reboot",
            callback=lambda: coordinator.dongle_reboot(),
        ),
    ]


async def async_setup_entry(
    hass: HomeAssistant,
    entry: SolplanetConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up button entities for Solplanet from a config entry."""
    coordinator = entry.runtime_data.coordinator

    def _create_buttons(device_ids: set[str]) -> list[SolplanetButton]:
        buttons: list[SolplanetButton] = []
        for device_id in device_ids:
            known_unique_ids = coordinator.runtime.known_entity_ids["button", DONGLE_IDENTIFIER, device_id]
            for description in create_dongle_entities_description(coordinator, device_id):
                unique_id = get_entity_unique_id(description, device_id)
                if unique_id in known_unique_ids:
                    continue
                button = SolplanetButton(description=description, isn=device_id, coordinator=coordinator)
                button.async_on_registry_removal(partial(known_unique_ids.discard, unique_id))
                known_unique_ids.add(unique_id)
                buttons.append(button)
        return buttons

    @callback
    def _async_add_discovered_buttons(
        config_entry_id: str,
        device_type: str,
        device_ids: set[str],
    ) -> None:
        """Add buttons for dongles found after setup."""
        if config_entry_id != entry.entry_id or device_type != DONGLE_IDENTIFIER:
            return
        async_add_entities(_create_buttons(device_ids))

    entry.async_on_unload(async_dispatcher_connect(hass, DISCOVERY_SIGNAL, _async_add_discovered_buttons))
    async_add_entities(_create_buttons(set(coordinator.data[DONGLE_IDENTIFIER])))
