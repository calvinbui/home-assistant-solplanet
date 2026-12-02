"""Tests for Solplanet integration setup and device registration."""

from __future__ import annotations

import asyncio
import importlib
from collections.abc import Iterator
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
from homeassistant.const import CONF_HOST, CONF_MAC
from homeassistant.exceptions import ConfigEntryNotReady, ServiceValidationError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.typing import UNDEFINED
from pytest_homeassistant.common import MockConfigEntry

import custom_components.solplanet as integration
from custom_components.solplanet.client import (
    BatterySchedule,
    GetBatteryDataResponse,
    GetBatteryInfoResponse,
    GetInverterDataResponse,
    GetInverterInfoItemResponse,
    GetInverterInfoResponse,
)
from custom_components.solplanet.const import (
    BATTERY_IDENTIFIER,
    CONF_INTERVAL,
    CONF_MODBUS_TELEMETRY_FALLBACKS,
    CUSTOM_POLLING_URL,
    DOMAIN,
    DONGLE_IDENTIFIER,
    INVERTER_IDENTIFIER,
    METER_IDENTIFIER,
)
from custom_components.solplanet.coordinator import LIVE_UPDATE_INTERVAL, SolplanetRuntimeData


def _entry() -> SimpleNamespace:
    """Return the config-entry surface used by setup."""
    return SimpleNamespace(
        data={CONF_HOST: "inverter.local"},
        options={},
        entry_id="entry-id",
        runtime_data=None,
        async_on_unload=Mock(),
        version=1,
        minor_version=4,
    )


def _hass() -> SimpleNamespace:
    """Return the Home Assistant surface used by integration setup."""
    return SimpleNamespace(
        config_entries=SimpleNamespace(
            async_forward_entry_setups=AsyncMock(),
            async_unload_platforms=AsyncMock(),
            async_update_entry=Mock(),
        ),
    )


@pytest.fixture(autouse=True)
def _patch_registry_entries() -> Iterator[None]:
    """Route the public config-entry lookup to the fake registry's entries."""
    real_lookup = integration.dr.async_entries_for_config_entry

    def lookup(registry, entry_id):
        if isinstance(registry, dr.DeviceRegistry):
            return real_lookup(registry, entry_id)
        return registry.entries_for_config_entry(entry_id)

    with patch.object(integration.dr, "async_entries_for_config_entry", side_effect=lookup):
        yield


def _registry(*devices: SimpleNamespace) -> SimpleNamespace:
    """Return the device-registry surface used by setup and cleanup."""
    return SimpleNamespace(
        async_get_or_create=Mock(),
        async_remove_device=Mock(),
        async_update_device=Mock(),
        entries_for_config_entry=Mock(return_value=list(devices)),
    )


def _device(device_id: str, *identifiers: tuple[str, str]) -> SimpleNamespace:
    """Return a minimal device-registry entry."""
    return SimpleNamespace(id=device_id, identifiers=set(identifiers), connections=set())


def test_register_devices_covers_all_inventory_types() -> None:
    """Metadata inventory is represented accurately in the device registry."""
    battery_hardware = SimpleNamespace(
        partno="BAT-SERIAL",
        softwarever="2.0",
        hardwarever="1.0",
    )
    battery_info = SimpleNamespace(
        isn="BAT-INV",
        muf=5,
        mod=1,
        battery=battery_hardware,
    )
    inverter_info = SimpleNamespace(
        isn="INV-1",
        model="ASW5000",
        msw="M1",
        ssw="S1",
        tsw="T1",
    )
    legacy_meter = SimpleNamespace(
        sn="LEGACY-METER",
        manufactory="Eastron",
        name="SDM630",
    )
    runtime = SimpleNamespace(
        api=SimpleNamespace(version="v2"),
        data={
            DONGLE_IDENTIFIER: {
                "DG-1": {
                    "data": {
                        "nam": "Roof gateway",
                        "brd": "Solplanet",
                        "mod": "WiFi Stick",
                        "psn": "DG-SERIAL",
                        "ethmac": "AA-BB-CC-DD-EE-FF",
                        "wlanmac": "122233445566",
                        "hw": "H1",
                        "sw": "S1",
                    }
                },
                "DG-2": {"data": None},
            },
            INVERTER_IDENTIFIER: {"INV-1": {"info": inverter_info}},
            BATTERY_IDENTIFIER: {
                "BAT-1": {"info": battery_info},
                "missing": {"info": None},
            },
            METER_IDENTIFIER: {
                "APP-METER": {"app_info": {"sn": "APP-SERIAL", "equipModel": "1"}},
                "UNKNOWN-APP": {"app_info": {"equipModel": "not-a-number"}},
                "LEGACY-METER": {"info": legacy_meter},
                "missing": {},
            },
        },
    )
    entry = SimpleNamespace(
        data={CONF_MAC: "788899AABBCC"},
        entry_id="entry-id",
        runtime_data=runtime,
    )
    registry = _registry()
    registry.async_get_or_create.side_effect = lambda **kwargs: SimpleNamespace(
        id=f"device-{min(kwargs['identifiers'])[1]}"
    )

    integration._register_devices(registry, entry)

    assert registry.async_get_or_create.call_count == 7
    calls = [call.kwargs for call in registry.async_get_or_create.call_args_list]
    # The dongles are the gateways; every other device is reached through the first one.
    assert "via_device_id" not in calls[0]
    assert "via_device_id" not in calls[1]
    assert [call["via_device_id"] for call in calls[2:]] == ["device-dongle_DG-1"] * 5
    assert (calls[0]["hw_version"], calls[0]["sw_version"]) == ("H1", "S1")
    # Values the dongle does not report are left unset instead of stored as empty text.
    assert (calls[1]["hw_version"], calls[1]["sw_version"]) == (None, None)
    assert (calls[3]["hw_version"], calls[3]["sw_version"]) == ("1.0", "2.0")
    assert calls[5]["model"] is None
    assert calls[0]["name"] == "Roof gateway"
    assert calls[0]["connections"] == {
        (dr.CONNECTION_NETWORK_MAC, "aa:bb:cc:dd:ee:ff"),
        (dr.CONNECTION_NETWORK_MAC, "12:22:33:44:55:66"),
        (dr.CONNECTION_NETWORK_MAC, "78:88:99:aa:bb:cc"),
    }
    assert calls[1]["name"] == "Solplanet Dongle"
    assert calls[2]["sw_version"] == "Master: M1, Slave: S1, Security: T1"
    assert calls[3]["name"] == "ASW2.5S-LB-G1"
    assert calls[3]["identifiers"] == {(DOMAIN, "battery_BAT-1")}
    assert calls[3]["manufacturer"] == "Solplanet"
    assert calls[3]["serial_number"] == "BAT-SERIAL"
    assert calls[4]["model"] == "EASTRON SDM630-Modbus V2"
    assert calls[5]["name"] == "Meter"
    assert calls[6]["name"] == "Energy meter"


@pytest.mark.parametrize("legacy_identity", ["none", "mac", "merged"])
async def test_register_devices_links_devices_to_the_dongle_in_the_registry(hass, legacy_identity) -> None:
    """The real device registry shows the inverter, battery and meter behind the dongle."""
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_HOST: "inverter.local", CONF_MAC: "AABBCCDDEEFF"})
    entry.add_to_hass(hass)
    entry.runtime_data = SimpleNamespace(
        api=SimpleNamespace(version="v2"),
        data={
            DONGLE_IDENTIFIER: {},
            INVERTER_IDENTIFIER: {
                "INV-1": {"info": SimpleNamespace(isn="INV-1", model="ASW5000", msw="M", ssw="S", tsw="T")}
            },
            BATTERY_IDENTIFIER: {
                "INV-1": {"info": SimpleNamespace(isn="INV-1", muf=None, mod=None, battery=None)}
            },
            METER_IDENTIFIER: {"MTR-1": {"app_info": {"sn": "MTR-1", "equipModel": 1}}},
        },
    )
    registry = dr.async_get(hass)
    connections = {(dr.CONNECTION_NETWORK_MAC, "aa:bb:cc:dd:ee:ff")}
    if legacy_identity != "none":
        identifiers = {(DOMAIN, "INV-1")}
        if legacy_identity == "merged":
            identifiers.add((DOMAIN, "dongle_DG-1"))
        registry.async_get_or_create(
            config_entry_id=entry.entry_id, identifiers=identifiers, connections=connections
        )
    integration._register_devices(registry, entry)
    inverter = registry.async_get_device_by_identifier((DOMAIN, "INV-1"), entry.entry_id)
    assert inverter is not None
    inverter_id = inverter.id
    if legacy_identity == "none":
        assert not inverter.connections

    entry.runtime_data.data[DONGLE_IDENTIFIER] = {"DG-1": {"data": {"psn": "DG-1"}}}
    integration._register_devices(registry, entry)

    dongle = registry.async_get_device_by_identifier((DOMAIN, "dongle_DG-1"), entry.entry_id)
    assert dongle is not None
    assert dongle.id != inverter_id
    assert dongle.connections == connections
    assert dongle.via_device_id is None
    assert (dongle.hw_version, dongle.sw_version) == (None, None)
    for identifier in ("INV-1", "battery_INV-1", "meter_MTR-1"):
        device = registry.async_get_device_by_identifier((DOMAIN, identifier), entry.entry_id)
        assert device is not None
        assert device.via_device_id == dongle.id

    # A failed dongle read leaves the dongle out of the inventory; the link is kept.
    entry.runtime_data.data[DONGLE_IDENTIFIER] = {}
    integration._register_devices(registry, entry)
    inverter = registry.async_get_device_by_identifier((DOMAIN, "INV-1"), entry.entry_id)
    assert inverter is not None
    assert inverter.id == inverter_id
    assert not inverter.connections
    assert inverter.via_device_id == dongle.id


def test_register_devices_labels_indexed_sub_meter() -> None:
    """Indexed telemetry creates distinct main and sub-meter registry devices."""
    meter_info = SimpleNamespace(sn=None, manufactory="Eastron", name="SDM630")
    runtime = SimpleNamespace(
        data={
            DONGLE_IDENTIFIER: {},
            INVERTER_IDENTIFIER: {},
            BATTERY_IDENTIFIER: {},
            METER_IDENTIFIER: {
                "INV": {"info": meter_info},
                "INV_sub1": {
                    "info": meter_info,
                    "model_name": "EASTRON SEM3-M-2L-CT2",
                    "is_submeter": True,
                    "submeter_index": 1,
                },
            },
        }
    )
    entry = SimpleNamespace(data={}, entry_id="entry-id", runtime_data=runtime)
    registry = _registry()

    integration._register_devices(registry, entry)

    calls = [call.kwargs for call in registry.async_get_or_create.call_args_list]
    assert [item["name"] for item in calls] == ["Energy meter", "EASTRON SEM3-M-2L-CT2"]
    # Without a dongle device (V1) there is nothing to link through.
    assert [item["via_device_id"] for item in calls] == [UNDEFINED, UNDEFINED]
    assert calls[0]["serial_number"] is None
    assert calls[1]["serial_number"] == "INV_sub1"
    assert calls[1]["model"] == "EASTRON SEM3-M-2L-CT2"
    assert calls[1]["identifiers"] == {(DOMAIN, "meter_INV_sub1")}


def test_register_devices_never_removes_a_device() -> None:
    """A device the inventory does not list stays until the user deletes it."""
    inverter_info = SimpleNamespace(
        isn="INV-1",
        model="ASW5000",
        msw="M1",
        ssw="S1",
        tsw="T1",
    )
    runtime = SimpleNamespace(
        api=SimpleNamespace(version="v2"),
        data={
            DONGLE_IDENTIFIER: {"DG-1": {"data": {}}},
            INVERTER_IDENTIFIER: {"INV-1": {"info": inverter_info}},
            BATTERY_IDENTIFIER: {},
            METER_IDENTIFIER: {"METER-1": {"app_info": {"sn": "METER-1", "equipModel": "1"}}},
        },
    )
    entry = SimpleNamespace(entry_id="entry-id", runtime_data=runtime)
    registry = _registry(
        _device("current-inverter", (DOMAIN, "INV-1")),
        _device("stale-inverter", (DOMAIN, "OLD-INV")),
        _device("stale-battery", (DOMAIN, "battery_OLD-BAT")),
        _device("current-dongle", (DOMAIN, "dongle_DG-1")),
        _device("stale-dongle", (DOMAIN, "dongle_OLD-DG")),
        _device("current-meter", (DOMAIN, "meter_METER-1")),
        _device("stale-meter", (DOMAIN, "meter_OLD-METER")),
        _device("other-integration", ("other", "device")),
    )

    integration._register_devices(registry, entry)

    assert registry.async_get_or_create.call_count == 3
    registry.async_remove_device.assert_not_called()
    registry.async_update_device.assert_not_called()
    registry.entries_for_config_entry.assert_called_with("entry-id")


def test_register_devices_links_the_configured_mac_to_a_v1_inverter() -> None:
    """Without a dongle device, the first inverter carries the configured MAC address."""
    inverter_info = SimpleNamespace(
        isn="INV-1",
        model="ASW5000",
        msw="M1",
        ssw="S1",
        tsw="T1",
    )
    entry = SimpleNamespace(
        data={CONF_MAC: "AABBCCDDEEFF"},
        entry_id="entry-id",
        runtime_data=SimpleNamespace(
            api=SimpleNamespace(version="v1"),
            data={
                DONGLE_IDENTIFIER: {},
                INVERTER_IDENTIFIER: {"INV-1": {"info": inverter_info}},
                BATTERY_IDENTIFIER: {"BAT-PRESENT": {"info": None}},
                METER_IDENTIFIER: {},
            },
        ),
    )
    registry = _registry()

    integration._register_devices(registry, entry)

    assert registry.async_get_or_create.call_args.kwargs["connections"] == {
        (dr.CONNECTION_NETWORK_MAC, "aa:bb:cc:dd:ee:ff")
    }
    registry.async_remove_device.assert_not_called()


def _hybrid_system_api() -> SimpleNamespace:
    """Return an API double for one hybrid inverter with a battery behind a dongle."""

    async def get(endpoint: str) -> dict:
        return {"psn": "DG-1", "ethmac": "AABBCCDDEEFF"} if endpoint == "getdev.cgi" else {}

    return SimpleNamespace(
        version="v2",
        client=SimpleNamespace(
            get=AsyncMock(side_effect=get),
            post=AsyncMock(side_effect=RuntimeError("no app protocol")),
        ),
        get_inverter_info=AsyncMock(),
        get_inverter_data=AsyncMock(return_value=GetInverterDataResponse(pac=1000)),
        get_battery_info=AsyncMock(
            return_value=GetBatteryInfoResponse(type=1, mod_r=2, discharge_max=10, charge_max=90)
        ),
        get_battery_data=AsyncMock(return_value=GetBatteryDataResponse(soc=55, pb=500)),
        get_meter_info=AsyncMock(side_effect=RuntimeError("no meter")),
        get_schedule=AsyncMock(
            return_value={
                "Pin": 1000,
                "Pout": 900,
                "raw": {**dict.fromkeys(BatterySchedule.DAYS, [0] * 6), "Pin": 1000, "Pout": 900},
                "slots": {},
            }
        ),
        modbus_read_holding_registers=AsyncMock(side_effect=RuntimeError("no modbus")),
        set_schedule_pin=AsyncMock(),
    )


async def test_battery_left_out_of_the_inventory_stays_until_it_is_deleted(
    hass, enable_custom_integrations, caplog
) -> None:
    """Issue #42: a reply that drops the battery must not cost its device or its entities."""
    api = _hybrid_system_api()
    device_registry = dr.async_get(hass)

    def inventory(mty: int | None) -> GetInverterInfoResponse:
        return GetInverterInfoResponse(inv=[GetInverterInfoItemResponse(isn="INV-1", mty=mty, model="SH")])

    def battery_device() -> dr.DeviceEntry | None:
        return device_registry.async_get_device_by_identifier((DOMAIN, "battery_INV-1"), entry.entry_id)

    def battery_entity_ids() -> set[str]:
        if (device := battery_device()) is None:
            return set()
        return {
            item.entity_id
            for item in er.async_entries_for_device(
                er.async_get(hass), device.id, include_disabled_entities=True
            )
        }

    async def refresh() -> None:
        await metadata.async_refresh()
        await hass.async_block_till_done()

    async def delete(device: dr.DeviceEntry) -> bool:
        """Delete a device the way the device page does."""
        if allowed := await integration.async_remove_config_entry_device(hass, entry, device):
            device_registry.async_remove_device(device.id)
            await hass.async_block_till_done()
        return allowed

    api.get_inverter_info.return_value = inventory(11)
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_HOST: "inverter.local"}, minor_version=4)
    entry.add_to_hass(hass)
    with patch.object(integration.SolplanetApiAdapter, "create", AsyncMock(return_value=api)):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    metadata = entry.runtime_data.coordinator
    schedule_power = "number.battery_schedule_input_power"
    at_setup = battery_entity_ids()
    assert {schedule_power, "select.battery_work_mode"} <= at_setup
    assert len(at_setup) > len([entity_id for entity_id in at_setup if hass.states.get(entity_id)])
    assert not await delete(battery_device())

    # Replies that do not flag the inverter as storage change nothing, however many there are.
    api.get_inverter_info.return_value = inventory(None)
    for _ in range(4):
        await refresh()
        assert battery_entity_ids() == at_setup
        assert hass.states.get(schedule_power).state == "1000"
    await hass.services.async_call(
        "number", "set_value", {"entity_id": schedule_power, "value": 500}, blocking=True
    )
    api.set_schedule_pin.assert_awaited_once_with(500)

    # Only the battery is no longer listed, so only the battery can be deleted.
    inverter = device_registry.async_get_device_by_identifier((DOMAIN, "INV-1"), entry.entry_id)
    assert not await delete(inverter)
    assert await delete(battery_device())
    assert battery_device() is None
    assert hass.states.get(schedule_power) is None
    await refresh()
    assert battery_device() is None
    assert "Unexpected error" not in caplog.text

    # When the battery is listed again it is added back, disabled entities included.
    api.get_inverter_info.return_value = inventory(11)
    await refresh()
    assert battery_entity_ids() == at_setup
    await hass.services.async_call(
        "number", "set_value", {"entity_id": schedule_power, "value": 600}, blocking=True
    )
    api.set_schedule_pin.assert_awaited_with(600)
    assert "does not generate unique IDs" not in caplog.text

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


async def test_battery_left_out_at_startup_keeps_its_device_and_returns(
    hass, enable_custom_integrations
) -> None:
    """A reply that drops the battery right after a restart leaves its device and entities alone."""
    api = _hybrid_system_api()
    registry = er.async_get(hass)

    def inventory(mty: int | None) -> GetInverterInfoResponse:
        return GetInverterInfoResponse(inv=[GetInverterInfoItemResponse(isn="INV-1", mty=mty, model="SH")])

    def battery_entities() -> dict[str, str]:
        device = dr.async_get(hass).async_get_device_by_identifier((DOMAIN, "battery_INV-1"), entry.entry_id)
        assert device is not None
        return {
            item.entity_id: item.unique_id
            for item in er.async_entries_for_device(registry, device.id, include_disabled_entities=True)
        }

    api.get_inverter_info.return_value = inventory(11)
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_HOST: "inverter.local"}, minor_version=4)
    entry.add_to_hass(hass)
    schedule_power = "number.battery_schedule_input_power"
    with patch.object(integration.SolplanetApiAdapter, "create", AsyncMock(return_value=api)):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        at_setup = battery_entities()

        api.get_inverter_info.return_value = inventory(None)
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()

    # Nothing lists the battery in this session, so its entities exist but are not provided.
    assert battery_entities() == at_setup
    assert hass.states.get(schedule_power).state == "unavailable"

    api.get_inverter_info.return_value = inventory(11)
    await entry.runtime_data.coordinator.async_refresh()
    await hass.async_block_till_done()
    assert battery_entities() == at_setup
    assert hass.states.get(schedule_power).state == "1000"

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


@pytest.mark.asyncio
async def test_controls_of_a_replaced_inverter_do_not_reach_its_replacement(
    hass, enable_custom_integrations
) -> None:
    """The old devices stay until they are deleted, but their gateway-wide controls are refused."""
    api = _hybrid_system_api()
    api.modbus_read_holding_registers = AsyncMock(return_value=[1, 0, 1, 50])
    api.modbus_write_single_holding_register = AsyncMock()
    entity_registry = er.async_get(hass)

    def inventory(serial: str, rate: int) -> GetInverterInfoResponse:
        item = GetInverterInfoItemResponse(isn=serial, mty=11, model="SH", rate=rate)
        return GetInverterInfoResponse(inv=[item])

    def entity_id(platform: str, unique_id: str) -> str:
        found = entity_registry.async_get_entity_id(platform, DOMAIN, unique_id)
        assert found is not None
        return found

    api.get_inverter_info.return_value = inventory("OLD", 10000)
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_HOST: "inverter.local"}, minor_version=4)
    entry.add_to_hass(hass)
    with patch.object(integration.SolplanetApiAdapter, "create", AsyncMock(return_value=api)):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    old_power = entity_id("switch", "solplanet_OLD_inverter_power")
    old_schedule_power = entity_id("number", "solplanet_battery_OLD_Pin")
    assert hass.states.get(old_schedule_power).attributes["max"] == 10000

    # A smaller inverter replaces the old one. Nothing is removed.
    api.get_inverter_info.return_value = inventory("NEW", 5000)
    await entry.runtime_data.coordinator.async_refresh()
    await hass.async_block_till_done()
    new_power = entity_id("switch", "solplanet_NEW_inverter_power")
    new_schedule_power = entity_id("number", "solplanet_battery_NEW_Pin")
    assert hass.states.get(old_power).state == "on"

    for domain, service, data in (
        ("switch", "turn_off", {"entity_id": old_power}),
        ("number", "set_value", {"entity_id": old_schedule_power, "value": 2000}),
    ):
        with pytest.raises(ServiceValidationError) as exc_info:
            await hass.services.async_call(domain, service, data, blocking=True)
        assert exc_info.value.translation_key == "device_not_reported"
        assert exc_info.value.translation_placeholders == {"serial": "OLD"}
    api.modbus_write_single_holding_register.assert_not_awaited()
    api.set_schedule_pin.assert_not_awaited()

    # The replacement is controlled through its own entities, within its own rating.
    assert hass.states.get(new_schedule_power).attributes["max"] == 5000
    await hass.services.async_call("switch", "turn_off", {"entity_id": new_power}, blocking=True)
    api.modbus_write_single_holding_register.assert_awaited_once()
    await hass.services.async_call(
        "number", "set_value", {"entity_id": new_schedule_power, "value": 2000}, blocking=True
    )
    api.set_schedule_pin.assert_awaited_once_with(2000)

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


async def test_manual_device_removal_requires_a_device_the_inventory_does_not_list() -> None:
    """The delete button is allowed only for Solplanet devices the gateway no longer lists."""
    runtime = SolplanetRuntimeData(SimpleNamespace())
    runtime.data[INVERTER_IDENTIFIER] = {"INV-1": {}, "INV-2": {}}
    runtime.data[BATTERY_IDENTIFIER] = {"INV-1": {}, "INV-2": {}}
    runtime.unlisted_device_ids[BATTERY_IDENTIFIER] = {"INV-2"}
    for key in (
        ("sensor", BATTERY_IDENTIFIER, "INV-1"),
        ("sensor", BATTERY_IDENTIFIER, "INV-2"),
        ("number", BATTERY_IDENTIFIER, "INV-2"),
        ("sensor", INVERTER_IDENTIFIER, "INV-2"),
    ):
        runtime.known_entity_ids[key].add("unique-id")
    entry = SimpleNamespace(runtime_data=runtime)

    async def allowed(*identifiers: tuple[str, str]) -> bool:
        return await integration.async_remove_config_entry_device(
            SimpleNamespace(), entry, _device("device", *identifiers)
        )

    assert not await allowed((DOMAIN, "INV-1"))
    assert not await allowed((DOMAIN, "battery_INV-1"))
    assert not await allowed(("other", "device"))
    # A device that also carries a listed identity stays, and nothing of it is forgotten.
    assert not await allowed((DOMAIN, "battery_INV-2"), (DOMAIN, "INV-2"))
    assert len(runtime.known_entity_ids) == 4

    # Devices the cache has never held: left over from an earlier session.
    assert await allowed((DOMAIN, "OLD-INV"))
    assert await allowed((DOMAIN, "dongle_OLD-DG"))
    assert await allowed((DOMAIN, "meter_OLD-METER_sub1"))

    # A kept device is dropped from the cache, so it stops being polled and can be added again.
    assert await allowed((DOMAIN, "battery_INV-2"))
    assert set(runtime.data[BATTERY_IDENTIFIER]) == {"INV-1"}
    assert runtime.unlisted_device_ids[BATTERY_IDENTIFIER] == set()
    assert set(runtime.known_entity_ids) == {
        ("sensor", BATTERY_IDENTIFIER, "INV-1"),
        ("sensor", INVERTER_IDENTIFIER, "INV-2"),
    }
    assert set(runtime.data[INVERTER_IDENTIFIER]) == {"INV-1", "INV-2"}


@pytest.mark.asyncio
async def test_manual_device_removal_waits_for_a_refresh_in_progress() -> None:
    """A refresh that lists the device again while the delete waits keeps the device."""
    runtime = SolplanetRuntimeData(SimpleNamespace())
    runtime.data[BATTERY_IDENTIFIER] = {"INV-1": {}}
    runtime.unlisted_device_ids[BATTERY_IDENTIFIER] = {"INV-1"}
    entry = SimpleNamespace(runtime_data=runtime)

    async with runtime.coordinator_lock:
        removal = asyncio.create_task(
            integration.async_remove_config_entry_device(
                SimpleNamespace(), entry, _device("battery", (DOMAIN, "battery_INV-1"))
            )
        )
        await asyncio.sleep(0)
        assert not removal.done()
        runtime.unlisted_device_ids[BATTERY_IDENTIFIER] = set()

    assert not await removal
    assert set(runtime.data[BATTERY_IDENTIFIER]) == {"INV-1"}


@pytest.mark.asyncio
async def test_setup_entry_imports_real_platforms_and_builds_runtime() -> None:
    """A full setup forwards every importable platform and wires all coordinators."""
    hass = _hass()
    entry = _entry()
    api = SimpleNamespace(version="v2")
    client = Mock()
    registry = _registry()
    metadata = SimpleNamespace(
        async_config_entry_first_refresh=AsyncMock(),
        async_add_listener=Mock(return_value="remove-listener"),
        last_update_success=True,
    )
    inverter = SimpleNamespace(async_refresh=AsyncMock())
    battery = SimpleNamespace(async_refresh=AsyncMock())
    meter = SimpleNamespace(async_refresh=AsyncMock())
    dongle = SimpleNamespace(async_refresh=AsyncMock())

    async def forward_and_import(_entry: object, platforms: list[object]) -> None:
        for platform in platforms:
            importlib.import_module(f"custom_components.solplanet.{platform.value}")

    hass.config_entries.async_forward_entry_setups.side_effect = forward_and_import

    with (
        patch.object(integration, "async_get_clientsession", return_value="session") as get_session,
        patch.object(integration, "SolplanetClient", return_value=client) as client_factory,
        patch.object(integration.SolplanetApiAdapter, "create", AsyncMock(return_value=api)),
        patch.object(integration.dr, "async_get", return_value=registry),
        patch.object(
            integration,
            "SolplanetMetadataUpdateCoordinator",
            return_value=metadata,
        ) as metadata_factory,
        patch.object(
            integration,
            "SolplanetInverterUpdateCoordinator",
            return_value=inverter,
        ) as inverter_factory,
        patch.object(
            integration,
            "SolplanetBatteryUpdateCoordinator",
            return_value=battery,
        ),
        patch.object(
            integration,
            "SolplanetMeterUpdateCoordinator",
            return_value=meter,
        ),
        patch.object(
            integration,
            "SolplanetDongleUpdateCoordinator",
            return_value=dongle,
        ),
    ):
        assert await integration.async_setup_entry(hass, entry) is True

    get_session.assert_called_once_with(hass)
    client_factory.assert_called_once_with("inverter.local", "session")
    metadata_factory.assert_called_once()
    metadata.async_config_entry_first_refresh.assert_awaited_once()
    inverter.async_refresh.assert_awaited_once()
    battery.async_refresh.assert_awaited_once()
    meter.async_refresh.assert_awaited_once()
    dongle.async_refresh.assert_awaited_once()
    assert inverter_factory.call_args.args[3] == LIVE_UPDATE_INTERVAL
    assert LIVE_UPDATE_INTERVAL.total_seconds() == 60
    assert isinstance(entry.runtime_data, SolplanetRuntimeData)
    assert entry.runtime_data.metadata_coordinator is metadata
    entry.async_on_unload.assert_called_once_with("remove-listener")
    listener = metadata.async_add_listener.call_args.args[0]
    # Devices are registered again after a refresh, but only after one that succeeded.
    entry.runtime_data.data[INVERTER_IDENTIFIER]["INV-1"] = {
        "info": SimpleNamespace(isn="INV-1", model="ASW5000", msw="M1", ssw="S1", tsw="T1")
    }
    registry.async_get_or_create.assert_not_called()
    metadata.last_update_success = False
    listener()
    registry.async_get_or_create.assert_not_called()
    metadata.last_update_success = True
    listener()
    registry.async_get_or_create.assert_called_once()
    hass.config_entries.async_forward_entry_setups.assert_awaited_once_with(
        entry,
        integration.PLATFORMS,
    )


@pytest.mark.asyncio
async def test_setup_entry_translates_detection_failure() -> None:
    """Protocol detection failures defer config-entry setup."""
    hass = _hass()
    entry = _entry()
    with (
        patch.object(integration, "async_get_clientsession", return_value="session"),
        patch.object(integration, "SolplanetClient"),
        patch.object(
            integration.SolplanetApiAdapter,
            "create",
            AsyncMock(side_effect=RuntimeError("not ready")),
        ),
        pytest.raises(ConfigEntryNotReady) as exc_info,
    ):
        await integration.async_setup_entry(hass, entry)
    assert exc_info.value.translation_domain == DOMAIN
    assert exc_info.value.translation_key == "protocol_detection_failed"
    assert exc_info.value.translation_placeholders == {"error": "not ready"}


@pytest.mark.asyncio
async def test_unload_entry_returns_platform_unload_result() -> None:
    """Unloading reports whether every platform unloaded."""
    hass = _hass()
    entry = _entry()
    hass.config_entries.async_unload_platforms.side_effect = [False, True]

    assert await integration.async_unload_entry(hass, entry) is False
    assert await integration.async_unload_entry(hass, entry) is True
    hass.config_entries.async_unload_platforms.assert_awaited_with(entry, integration.PLATFORMS)


def _stored_entry(minor_version: int, data: dict, options: dict | None = None) -> SimpleNamespace:
    """Return a stored config entry as an earlier version left it."""
    return SimpleNamespace(
        version=1,
        minor_version=minor_version,
        data=data,
        options=options or {},
        entry_id=f"entry-{minor_version}",
        title="Roof inverter",
    )


@pytest.mark.asyncio
async def test_migrate_entry_rejects_future_versions() -> None:
    """An entry written by a newer major version is not touched."""
    hass = _hass()
    future = SimpleNamespace(version=2, minor_version=0, data={}, options={}, entry_id="future")

    assert await integration.async_migrate_entry(hass, future) is False
    hass.config_entries.async_update_entry.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("entry", "expected_options"),
    [
        pytest.param(
            _stored_entry(1, {CONF_HOST: "inverter.local"}),
            {CONF_MODBUS_TELEMETRY_FALLBACKS: False},
            id="1.1 without an interval",
        ),
        pytest.param(
            _stored_entry(2, {CONF_HOST: "inverter.local", CONF_INTERVAL: 60}),
            {CONF_MODBUS_TELEMETRY_FALLBACKS: False},
            id="1.2 with the default interval",
        ),
        pytest.param(
            _stored_entry(
                3,
                {CONF_HOST: "inverter.local"},
                {CONF_INTERVAL: 60, CONF_MODBUS_TELEMETRY_FALLBACKS: True},
            ),
            {CONF_MODBUS_TELEMETRY_FALLBACKS: True},
            id="1.3 with the default interval",
        ),
    ],
)
async def test_migrate_entry_drops_a_default_interval_silently(
    entry: SimpleNamespace, expected_options: dict
) -> None:
    """Entries that never changed the interval migrate without a repair issue."""
    hass = _hass()
    with patch.object(integration.ir, "async_create_issue") as create_issue:
        assert await integration.async_migrate_entry(hass, entry) is True

    hass.config_entries.async_update_entry.assert_called_once_with(
        entry,
        data={CONF_HOST: "inverter.local"},
        options=expected_options,
        version=1,
        minor_version=4,
    )
    create_issue.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("entry", "expected_data", "expected_options", "interval"),
    [
        pytest.param(
            _stored_entry(
                2,
                {
                    CONF_HOST: "inverter.local",
                    CONF_MAC: "c0:48:2f:20:00:01",
                    CONF_INTERVAL: 30,
                    CONF_MODBUS_TELEMETRY_FALLBACKS: True,
                },
            ),
            {CONF_HOST: "inverter.local", CONF_MAC: "c0:48:2f:20:00:01"},
            {CONF_MODBUS_TELEMETRY_FALLBACKS: True},
            "30",
            id="1.2 with settings in the entry data",
        ),
        pytest.param(
            _stored_entry(
                3,
                {CONF_HOST: "inverter.local"},
                {CONF_INTERVAL: 120, CONF_MODBUS_TELEMETRY_FALLBACKS: False},
            ),
            {CONF_HOST: "inverter.local"},
            {CONF_MODBUS_TELEMETRY_FALLBACKS: False},
            "120",
            id="1.3 with settings in the entry options",
        ),
    ],
)
async def test_migrate_entry_reports_a_removed_custom_interval(
    entry: SimpleNamespace, expected_data: dict, expected_options: dict, interval: str
) -> None:
    """A custom interval is dropped and the user is told how to replace it."""
    hass = _hass()
    original_data = dict(entry.data)
    with patch.object(integration.ir, "async_create_issue") as create_issue:
        assert await integration.async_migrate_entry(hass, entry) is True

    hass.config_entries.async_update_entry.assert_called_once_with(
        entry,
        data=expected_data,
        options=expected_options,
        version=1,
        minor_version=4,
    )
    assert entry.data == original_data
    create_issue.assert_called_once_with(
        hass,
        DOMAIN,
        f"polling_interval_removed_{entry.entry_id}",
        is_fixable=True,
        is_persistent=True,
        learn_more_url=CUSTOM_POLLING_URL,
        severity=integration.ir.IssueSeverity.WARNING,
        translation_key="polling_interval_removed",
        translation_placeholders={
            "name": "Roof inverter",
            "interval": interval,
            "url": CUSTOM_POLLING_URL,
        },
    )


@pytest.mark.asyncio
async def test_migrate_entry_leaves_current_entries_alone() -> None:
    """An entry already on the current version is not rewritten."""
    hass = _hass()
    current = _stored_entry(4, {CONF_HOST: "inverter.local"}, {CONF_MODBUS_TELEMETRY_FALLBACKS: True})
    with patch.object(integration.ir, "async_create_issue") as create_issue:
        assert await integration.async_migrate_entry(hass, current) is True

    hass.config_entries.async_update_entry.assert_not_called()
    create_issue.assert_not_called()


@pytest.mark.asyncio
async def test_remove_entry_deletes_its_repair_issue() -> None:
    """Deleting a config entry also removes the interval notice raised for it."""
    hass = _hass()
    entry = _entry()
    with patch.object(integration.ir, "async_delete_issue") as delete_issue:
        await integration.async_remove_entry(hass, entry)

    delete_issue.assert_called_once_with(hass, DOMAIN, "polling_interval_removed_entry-id")
