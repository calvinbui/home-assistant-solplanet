"""The Solplanet integration."""

from __future__ import annotations

import logging

import homeassistant.helpers.config_validation as cv
import homeassistant.helpers.device_registry as dr
import homeassistant.helpers.issue_registry as ir
from homeassistant.const import CONF_HOST, CONF_MAC, Platform
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.typing import UNDEFINED, ConfigType, UndefinedType

from .api_adapter import SolplanetApiAdapter
from .client import SolplanetClient
from .const import (
    BATTERY_IDENTIFIER,
    BATTERY_MANUFACTURER_NAMES,
    BATTERY_MODEL_NAMES,
    CONF_INTERVAL,
    CONF_MODBUS_TELEMETRY_FALLBACKS,
    CUSTOM_POLLING_URL,
    DOMAIN,
    DONGLE_IDENTIFIER,
    INVERTER_IDENTIFIER,
    MANUFACTURER,
    METER_IDENTIFIER,
    METER_MODEL_NAMES,
)
from .coordinator import (
    LIVE_UPDATE_INTERVAL,
    SolplanetBatteryUpdateCoordinator,
    SolplanetConfigEntry,
    SolplanetDongleUpdateCoordinator,
    SolplanetInverterUpdateCoordinator,
    SolplanetMetadataUpdateCoordinator,
    SolplanetMeterUpdateCoordinator,
    SolplanetRuntimeData,
    error_detail,
)
from .services import async_setup_services
from .validation import normalize_mac_address

PLATFORMS: list[Platform] = [
    Platform.SENSOR,
    Platform.NUMBER,
    Platform.SELECT,
    Platform.BINARY_SENSOR,
    Platform.SWITCH,
    Platform.BUTTON,
]
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)
_LOGGER = logging.getLogger(__name__)


def _network_mac_connections(*mac_addresses: str | None) -> set[tuple[str, str]]:
    """Return normalized device-registry connections for available MAC addresses."""
    return {
        (dr.CONNECTION_NETWORK_MAC, normalized_mac)
        for mac_address in mac_addresses
        if (normalized_mac := normalize_mac_address(mac_address)) is not None
    }


def _current_device_identifiers(
    entry: SolplanetConfigEntry,
) -> dict[str, set[tuple[str, str]]]:
    """Return registry identifiers represented by the current inventory."""
    data = entry.runtime_data.data
    return {
        DONGLE_IDENTIFIER: {
            (DOMAIN, f"{DONGLE_IDENTIFIER}_{dongle_id}") for dongle_id in data[DONGLE_IDENTIFIER]
        },
        INVERTER_IDENTIFIER: {(DOMAIN, inverter_id) for inverter_id in data[INVERTER_IDENTIFIER]},
        BATTERY_IDENTIFIER: {
            (DOMAIN, f"{BATTERY_IDENTIFIER}_{battery_id}") for battery_id in data[BATTERY_IDENTIFIER]
        },
        METER_IDENTIFIER: {(DOMAIN, f"{METER_IDENTIFIER}_{meter_id}") for meter_id in data[METER_IDENTIFIER]},
    }


def _device_type_from_identifier(identifier: tuple[str, str]) -> str:
    """Return the Solplanet device type encoded in a registry identifier."""
    value = identifier[1]
    if value.startswith(f"{DONGLE_IDENTIFIER}_"):
        return DONGLE_IDENTIFIER
    if value.startswith(f"{BATTERY_IDENTIFIER}_"):
        return BATTERY_IDENTIFIER
    if value.startswith(f"{METER_IDENTIFIER}_"):
        return METER_IDENTIFIER
    return INVERTER_IDENTIFIER


@callback
def _remove_stale_devices(
    device_registry: dr.DeviceRegistry,
    entry: SolplanetConfigEntry,
    current_identifiers: dict[str, set[tuple[str, str]]],
) -> None:
    """Detach devices absent from an authoritative inventory snapshot."""
    data = entry.runtime_data.data
    authoritative_device_types = {INVERTER_IDENTIFIER, BATTERY_IDENTIFIER}

    # Dongle and meter endpoint failures preserve their previous cache. An
    # empty cache is therefore not sufficient proof that the device vanished.
    if data[DONGLE_IDENTIFIER]:
        authoritative_device_types.add(DONGLE_IDENTIFIER)
    if data[METER_IDENTIFIER]:
        authoritative_device_types.add(METER_IDENTIFIER)

    all_current_identifiers = set().union(*current_identifiers.values())
    for device in dr.async_entries_for_config_entry(device_registry, entry.entry_id):
        solplanet_identifiers = {identifier for identifier in device.identifiers if identifier[0] == DOMAIN}
        if not solplanet_identifiers:
            continue
        if any(
            _device_type_from_identifier(identifier) not in authoritative_device_types
            for identifier in solplanet_identifiers
        ):
            continue
        if not solplanet_identifiers.isdisjoint(all_current_identifiers):
            continue

        _LOGGER.debug("Removing stale Solplanet device %s", device.id)
        device_registry.async_remove_device(device.id)


@callback
def _register_devices(
    device_registry: dr.DeviceRegistry,
    entry: SolplanetConfigEntry,
) -> None:
    """Create or update device-registry entries from the metadata cache."""
    data = entry.runtime_data.data
    current_identifiers = _current_device_identifiers(entry)
    configured_mac = getattr(entry, "data", {}).get(CONF_MAC)
    first_dongle_id = next(iter(data[DONGLE_IDENTIFIER]), None)
    first_inverter_id = next(iter(data[INVERTER_IDENTIFIER]), None)
    # Every other device is reached through the dongle, so it is their via device. With
    # no dongle in the inventory (V1, or a failed dongle read) an existing link is kept.
    dongle_device_id: str | UndefinedType = UNDEFINED

    for dongle_id, dongle_entry in data[DONGLE_IDENTIFIER].items():
        dongle = dongle_entry.get("data", {}) or {}
        connections = _network_mac_connections(
            dongle.get("ethmac"),
            dongle.get("wlanmac"),
            configured_mac if dongle_id == first_dongle_id else None,
        )
        identifiers = {(DOMAIN, f"{DONGLE_IDENTIFIER}_{dongle_id}")}
        # Earlier releases assigned the dongle MAC to the inverter when the first
        # V2 dongle read failed. HA may already have merged both identifiers on
        # that device. Keep the inverter's registry ID and release the dongle identity.
        for device in dr.async_entries_for_config_entry(device_registry, entry.entry_id):
            if any(
                identifier[0] == DOMAIN and _device_type_from_identifier(identifier) == INVERTER_IDENTIFIER
                for identifier in device.identifiers
            ) and (device.connections & connections or device.identifiers & identifiers):
                device_registry.async_update_device(
                    device.id,
                    new_connections=device.connections - connections,
                    new_identifiers=device.identifiers - identifiers,
                )
        dongle_device = device_registry.async_get_or_create(
            config_entry_id=entry.entry_id,
            connections=connections,
            identifiers=identifiers,
            name=dongle.get("nam") or "Solplanet Dongle",
            manufacturer=dongle.get("brd") or dongle.get("muf") or MANUFACTURER,
            model=dongle.get("mod") or dongle.get("hw") or "Dongle",
            serial_number=dongle.get("psn") or dongle_id,
            hw_version=dongle.get("hw") or None,
            sw_version=dongle.get("sw") or None,
        )
        if dongle_id == first_dongle_id:
            dongle_device_id = dongle_device.id

    for inverter_id, inverter_entry in data[INVERTER_IDENTIFIER].items():
        inverter_info = inverter_entry["info"]
        connections = _network_mac_connections(
            configured_mac
            if inverter_id == first_inverter_id and entry.runtime_data.api.version == "v1"
            else None
        )
        device_registry.async_get_or_create(
            config_entry_id=entry.entry_id,
            connections=connections,
            identifiers={(DOMAIN, inverter_id)},
            name=inverter_info.model,
            model=inverter_info.model,
            manufacturer=MANUFACTURER,
            serial_number=inverter_info.isn,
            sw_version=(
                f"Master: {inverter_info.msw}, Slave: {inverter_info.ssw}, Security: {inverter_info.tsw}"
            ),
            via_device_id=dongle_device_id,
        )

    for battery_id, battery_entry in data[BATTERY_IDENTIFIER].items():
        battery_info = battery_entry.get("info")
        if battery_info is None:
            continue

        battery_serial = (
            battery_info.battery.partno
            if battery_info.battery and battery_info.battery.partno
            else battery_info.isn
        )
        battery_manufacturer = (
            BATTERY_MANUFACTURER_NAMES.get(battery_info.muf) if battery_info.muf is not None else None
        )
        battery_model = (
            BATTERY_MODEL_NAMES.get((battery_info.muf, battery_info.mod))
            if battery_info.muf is not None and battery_info.mod is not None
            else None
        )
        device_registry.async_get_or_create(
            config_entry_id=entry.entry_id,
            identifiers={(DOMAIN, f"{BATTERY_IDENTIFIER}_{battery_id}")},
            name=battery_model or "Battery",
            manufacturer=battery_manufacturer,
            model=battery_model,
            serial_number=battery_serial,
            sw_version=getattr(battery_info.battery, "softwarever", None) or None,
            hw_version=getattr(battery_info.battery, "hardwarever", None) or None,
            via_device_id=dongle_device_id,
        )

    for meter_id, meter_entry in data[METER_IDENTIFIER].items():
        if meter_entry.get("is_submeter"):
            model_name = meter_entry.get("model_name") or None
            device_registry.async_get_or_create(
                config_entry_id=entry.entry_id,
                identifiers={(DOMAIN, f"{METER_IDENTIFIER}_{meter_id}")},
                name=model_name or "Sub-meter",
                serial_number=meter_id,
                manufacturer=MANUFACTURER,
                model=model_name,
                via_device_id=dongle_device_id,
            )
            continue
        meter_info = meter_entry.get("info")
        app_info = meter_entry.get("app_info")

        if isinstance(app_info, dict):
            equip_model_raw = app_info.get("equipModel")
            equip_model = (
                int(equip_model_raw)
                if isinstance(equip_model_raw, int | str) and str(equip_model_raw).isdigit()
                else None
            )
            model_name = (
                METER_MODEL_NAMES.get(equip_model) if equip_model is not None and equip_model != 255 else None
            )
            device_registry.async_get_or_create(
                config_entry_id=entry.entry_id,
                identifiers={(DOMAIN, f"{METER_IDENTIFIER}_{meter_id or ''}")},
                name=model_name or "Meter",
                serial_number=app_info.get("sn") or meter_id,
                manufacturer=MANUFACTURER,
                model=model_name,
                via_device_id=dongle_device_id,
            )
        elif meter_info is not None:
            model_name = meter_entry.get("model_name") or meter_info.name
            device_registry.async_get_or_create(
                config_entry_id=entry.entry_id,
                identifiers={(DOMAIN, f"{METER_IDENTIFIER}_{meter_id or ''}")},
                name="Energy meter",
                serial_number=meter_info.sn,
                manufacturer=meter_info.manufactory,
                model=model_name or None,
                via_device_id=dongle_device_id,
            )

    _remove_stale_devices(device_registry, entry, current_identifiers)


async def async_remove_config_entry_device(
    hass: HomeAssistant,
    entry: SolplanetConfigEntry,
    device: dr.DeviceEntry,
) -> bool:
    """Allow manual removal only when a device is absent from the inventory."""
    current_identifiers = set().union(*_current_device_identifiers(entry).values())
    solplanet_identifiers = {identifier for identifier in device.identifiers if identifier[0] == DOMAIN}
    return bool(solplanet_identifiers) and solplanet_identifiers.isdisjoint(current_identifiers)


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Set up the Solplanet integration (services only).

    Config entries are set up in `async_setup_entry`.
    """
    # Register services once for the integration domain.
    async_setup_services(hass)

    return True


async def async_setup_entry(hass: HomeAssistant, entry: SolplanetConfigEntry) -> bool:
    """Set up Solplanet from a config entry."""
    client = SolplanetClient(entry.data[CONF_HOST], async_get_clientsession(hass))
    try:
        api = await SolplanetApiAdapter.create(client)
    except RuntimeError as err:
        raise ConfigEntryNotReady(
            translation_domain=DOMAIN,
            translation_key="protocol_detection_failed",
            translation_placeholders={"error": error_detail(err)},
        ) from err

    _LOGGER.info("Using Solplanet protocol version: %s", api.version)

    device_registry = dr.async_get(hass)
    runtime = SolplanetRuntimeData(api)
    coordinator = SolplanetMetadataUpdateCoordinator(
        hass=hass,
        runtime=runtime,
        config_entry=entry,
    )
    runtime.metadata_coordinator = coordinator
    await coordinator.async_config_entry_first_refresh()

    runtime.inverter_coordinator = SolplanetInverterUpdateCoordinator(
        hass,
        runtime,
        entry,
        LIVE_UPDATE_INTERVAL,
    )
    await runtime.inverter_coordinator.async_refresh()

    runtime.battery_coordinator = SolplanetBatteryUpdateCoordinator(
        hass,
        runtime,
        entry,
        LIVE_UPDATE_INTERVAL,
    )
    await runtime.battery_coordinator.async_refresh()

    runtime.meter_coordinator = SolplanetMeterUpdateCoordinator(
        hass,
        runtime,
        entry,
        LIVE_UPDATE_INTERVAL,
    )
    await runtime.meter_coordinator.async_refresh()

    runtime.dongle_coordinator = SolplanetDongleUpdateCoordinator(
        hass,
        runtime,
        entry,
        LIVE_UPDATE_INTERVAL,
    )
    await runtime.dongle_coordinator.async_refresh()

    entry.runtime_data = runtime

    @callback
    def _async_register_devices() -> None:
        if not coordinator.last_update_success:
            return
        _register_devices(device_registry, entry)

    @callback
    def _async_forget_removed_device(event: Event[dr.EventDeviceRegistryUpdatedData]) -> None:
        """Let the platforms add a removed device's entities again if it comes back.

        This follows the device registry, not the inventory: a device can leave the inventory
        while its entities still exist, and adding those a second time is an error.
        """
        data = event.data
        if data["action"] != "remove" or data["device"]["config_entry_id"] != entry.entry_id:
            return
        removed: set[tuple[str, str]] = set()
        for domain, value in data["device"]["identifiers"]:
            if domain != DOMAIN:
                continue
            device_type = _device_type_from_identifier((domain, value))
            prefix = "" if device_type == INVERTER_IDENTIFIER else f"{device_type}_"
            removed.add((device_type, value.removeprefix(prefix)))
        for key in [key for key in runtime.known_entity_ids if key[1:] in removed]:
            del runtime.known_entity_ids[key]

    _async_register_devices()
    entry.async_on_unload(coordinator.async_add_listener(_async_register_devices))
    entry.async_on_unload(
        hass.bus.async_listen(dr.EVENT_DEVICE_REGISTRY_UPDATED, _async_forget_removed_device)
    )

    # Do not block setup if the inverter is sleeping or temporarily unreachable.
    # Entities are added regardless and will show `unknown` state until data is available.
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    return True


async def async_unload_entry(hass: HomeAssistant, entry: SolplanetConfigEntry) -> bool:
    """Unload a config entry."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def async_migrate_entry(hass: HomeAssistant, config_entry: SolplanetConfigEntry) -> bool:
    """Migrate old entry."""
    _LOGGER.debug(
        "Migrating configuration from version %s.%s",
        config_entry.version,
        config_entry.minor_version,
    )

    if config_entry.version > 1:
        # This means the user has downgraded from a future version
        return False

    if config_entry.version == 1 and config_entry.minor_version < 4:
        new_data = dict(config_entry.data)
        new_options = dict(config_entry.options)
        # 1.3: the Modbus fallback toggle is not needed to connect, so it is an option.
        new_options.setdefault(
            CONF_MODBUS_TELEMETRY_FALLBACKS,
            new_data.pop(CONF_MODBUS_TELEMETRY_FALLBACKS, False),
        )
        # 1.4: live data is polled at a fixed interval, so the setting is dropped from
        # wherever an earlier version kept it.
        previous_interval = new_options.pop(CONF_INTERVAL, new_data.pop(CONF_INTERVAL, None))
        hass.config_entries.async_update_entry(
            config_entry, data=new_data, options=new_options, version=1, minor_version=4
        )
        _LOGGER.info("Entry %s migrated to version 1.4.", config_entry.entry_id)

        if previous_interval is not None and previous_interval != LIVE_UPDATE_INTERVAL.total_seconds():
            ir.async_create_issue(
                hass,
                DOMAIN,
                _polling_interval_issue_id(config_entry),
                is_fixable=True,
                is_persistent=True,
                learn_more_url=CUSTOM_POLLING_URL,
                severity=ir.IssueSeverity.WARNING,
                translation_key="polling_interval_removed",
                translation_placeholders={
                    "name": config_entry.title,
                    "interval": str(previous_interval),
                    "url": CUSTOM_POLLING_URL,
                },
            )

    return True


def _polling_interval_issue_id(entry: SolplanetConfigEntry) -> str:
    """Return the repair issue ID telling a user their custom interval was removed."""
    return f"polling_interval_removed_{entry.entry_id}"


async def async_remove_entry(hass: HomeAssistant, entry: SolplanetConfigEntry) -> None:
    """Remove the repair issue that belongs to a deleted config entry."""
    ir.async_delete_issue(hass, DOMAIN, _polling_interval_issue_id(entry))
