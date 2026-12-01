"""Solplanet base entity."""

import logging
from collections import abc
from dataclasses import dataclass
from typing import Any, cast, override

from homeassistant.core import CALLBACK_TYPE, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity import EntityDescription
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN, INVERTER_IDENTIFIER
from .coordinator import SolplanetDataUpdateCoordinator
from .exceptions import InverterInSleepModeError

_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True, kw_only=True)
class SolplanetEntityDescription(EntityDescription):
    """Describe Solplanet sensor entity."""

    data_field_device_type: str
    data_field_path: list[str | int]
    data_field_data_type: str
    data_field_NaN_value: int | None = None
    data_field_value_multiply: float | None = None
    data_field_value_mapper: abc.Callable[[Any], Any] | None = None
    unique_id_suffix: str | None = None
    attributes_fn: abc.Callable[[Any], dict[str, Any]] | None = None


def get_entity_unique_id(description: SolplanetEntityDescription, device_id: str) -> str:
    """Return the stable entity-registry unique ID for a description and device."""
    suffix = description.unique_id_suffix or "_".join(
        str(path_item) for path_item in description.data_field_path
    )
    if description.data_field_device_type == INVERTER_IDENTIFIER:
        return f"solplanet_{device_id}_{suffix}"
    return f"solplanet_{description.data_field_device_type}_{device_id}_{suffix}"


def should_create_entity(
    coordinator: SolplanetDataUpdateCoordinator,
    platform: str,
    description: SolplanetEntityDescription,
    device_id: str,
) -> bool:
    """Return whether an entity backed by an optional value should be created.

    Some devices never report certain values (for example the grid status in the inverter JSON, or the
    battery "More Settings" read over Modbus), which would leave their entities Unknown forever. Such
    entities are created once a value has been reported. An entity that is already registered is always
    kept, so a device that is asleep or slow at startup does not make an existing entity disappear.
    """
    unique_id = get_entity_unique_id(description, device_id)
    if er.async_get(coordinator.hass).async_get_entity_id(platform, DOMAIN, unique_id) is not None:
        return True
    value: Any = (
        coordinator.data.get(description.data_field_device_type, {})
        .get(device_id, {})
        .get(description.data_field_data_type)
    )
    for path_item in description.data_field_path:
        if value is None:
            return False
        value = (
            value.get(path_item) if isinstance(value, abc.Mapping) else getattr(value, str(path_item), None)
        )
    return value is not None


class SolplanetEntity(CoordinatorEntity[SolplanetDataUpdateCoordinator]):
    """Base class for Solplanet entities backed by the coordinator.

    Notes:
    - Do not set `entity_id` manually. Home Assistant assigns it via the entity registry.
    - Use `unique_id` for stable entity IDs across restarts.
    """

    entity_description: SolplanetEntityDescription
    unique_id_suffix: str
    _attr_has_entity_name = True

    def __init__(
        self,
        description: SolplanetEntityDescription,
        isn: str,
        coordinator: SolplanetDataUpdateCoordinator,
    ) -> None:
        """Initialize the entity."""
        coordinator = coordinator.runtime.coordinator_for(
            description.data_field_device_type,
            description.data_field_data_type,
        )
        super().__init__(coordinator)
        self.entity_description = description
        self.unique_id_suffix = description.unique_id_suffix or "_".join(
            str(path_item) for path_item in description.data_field_path
        )
        self._isn = isn
        self._on_registry_removal: CALLBACK_TYPE | None = None

        # Stable unique_id for the entity registry
        self._attr_unique_id = get_entity_unique_id(description, isn)

        # Set initial value (may be None if inverter is sleeping / data not ready yet)
        self._set_native_value()

    @callback
    def async_on_registry_removal(self, forget: CALLBACK_TYPE) -> None:
        """Set what the platform runs when this entity is deleted from the entity registry."""
        self._on_registry_removal = forget

    @override
    async def async_removed_from_registry(self) -> None:
        """Let the platform add this entity again when its device comes back.

        Removing a device deletes its entities from the registry. Each platform only adds an
        entity it has not created before, so it must forget this one or the entity would stay
        missing until the integration is reloaded.
        """
        if self._on_registry_removal is not None:
            self._on_registry_removal()

    @callback
    @override
    def _handle_coordinator_update(self) -> None:
        """Handle updated data from the coordinator."""
        self._set_native_value()
        super()._handle_coordinator_update()

    def _set_native_value(self) -> None:
        try:
            self._attr_native_value = self._get_value_from_coordinator()
        except InverterInSleepModeError:
            # When the inverter is sleeping or a specific device payload isn't present,
            # keep the entity "available" and just show unknown (None) state.
            self._attr_native_value = None
            _LOGGER.debug(
                "No data for %s (%s) - inverter may be sleeping",
                self.entity_description.key,
                self._isn,
            )

    def _get_value_from_coordinator(self) -> float | int | str | None:
        """Return the value from coordinator data."""
        try:
            data = self.coordinator.data[self.entity_description.data_field_device_type][self._isn][
                self.entity_description.data_field_data_type
            ]
        except KeyError:
            raise InverterInSleepModeError from None

        for path_item in self.entity_description.data_field_path:
            if isinstance(data, list):
                try:
                    data = data[int(path_item)]
                except IndexError, TypeError, ValueError:
                    return None
            elif hasattr(data, "__dict__"):
                data = getattr(data, str(path_item), None)
            elif isinstance(data, dict):
                data = data.get(path_item)
            else:
                return None

        if data is None:
            return None

        if self.entity_description.data_field_value_mapper is not None:
            data = self.entity_description.data_field_value_mapper(data)

        if (
            self.entity_description.data_field_NaN_value is not None
            and data == self.entity_description.data_field_NaN_value
        ):
            _LOGGER.debug("NaN value received from Inverter")
            return None

        if data is not None and self.entity_description.data_field_value_multiply is not None:
            data = data * self.entity_description.data_field_value_multiply

        return cast(float | int | str | None, data)

    @property
    @override
    def available(self) -> bool:
        """Return entity availability.

        A missing value remains Unknown while the device stays available. Endpoint failures and
        devices no longer present in the latest inventory are unavailable.
        """
        return (
            self.coordinator.last_update_success
            and self._isn not in self.coordinator.failed_device_ids
            and self._isn in self.coordinator.data.get(self.entity_description.data_field_device_type, {})
        )

    @property
    @override
    def device_info(self) -> DeviceInfo:
        """Return device information about this sensor."""
        device_type = self.entity_description.data_field_device_type
        if device_type == INVERTER_IDENTIFIER:
            return DeviceInfo(identifiers={(DOMAIN, self._isn)})
        return DeviceInfo(identifiers={(DOMAIN, f"{device_type}_{self._isn or ''}")})

    @property
    @override
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Return additional state attributes."""
        if not self.entity_description.attributes_fn:
            return None

        try:
            data = self.coordinator.data[self.entity_description.data_field_device_type][self._isn][
                self.entity_description.data_field_data_type
            ]
        except KeyError:
            return None

        try:
            return self.entity_description.attributes_fn(data)
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("Error getting attributes: %s", err)
            return None
