"""Tests for the Solplanet sensor catalog and platform setup."""

from __future__ import annotations

from copy import deepcopy
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch
from zoneinfo import ZoneInfo

import pytest
from homeassistant.core import is_callback

from custom_components.solplanet import sensor
from custom_components.solplanet.client import (
    BatterySchedule,
    GetInverterDataResponse,
    GetMeterDataResponse,
    ScheduleSlot,
)
from custom_components.solplanet.const import (
    BATTERY_IDENTIFIER,
    INVERTER_IDENTIFIER,
    METER_IDENTIFIER,
)
from tests.helpers import FakeCoordinator, FakeEntry, integration_data


def test_sensor_value_mapper_helpers_cover_known_unknown_and_truncation() -> None:
    """Catalog mapper helpers preserve values and bound textual states."""
    response = GetInverterDataResponse(vpv=[200], ipv=[30])
    assert sensor._create_mppt_power_mapper(0)(response) == 6000
    assert sensor._create_mppt_power_mapper(0)(GetInverterDataResponse()) is None

    mapper = sensor._create_dict_mapper({1: "Ready"})
    assert mapper(1) == "Ready"
    assert mapper(7) == "Unknown (code: 7)"

    flags = sensor._create_dict_set_mapper(
        2,
        ["first", "second"],
        [{0: "First bit", 1: "Second bit"}, {0: "Third bit", 1: "Fourth bit"}],
        "No faults",
    )
    assert flags(SimpleNamespace(first=None, second=3)) == "No faults"
    assert flags(SimpleNamespace(first=2, second=3)) == "First bit"

    unknown = sensor._create_dict_set_mapper(2, ["field"], [{}], "None")
    assert unknown(SimpleNamespace(field=2)) == "Unknown (code: 0)"

    long = sensor._create_dict_set_mapper(
        4,
        ["field"],
        [{index: "x" * 100 for index in range(4)}],
        "None",
    )(SimpleNamespace(field=0))
    assert len(long) == 255
    assert long.endswith("...")


def test_inverter_catalog_handles_sleeping_and_live_dimensions() -> None:
    """Fixed inverter sensors exist while phase and MPPT sensors follow live dimensions."""
    coordinator = FakeCoordinator()
    live = sensor.create_inverter_entities_description(coordinator, "inv-1")
    assert len(live) == 13 + 6 + 6 + 6
    assert sum(item.key.startswith("inv-1_mppt_power") for item in live) == 2

    coordinator.data[INVERTER_IDENTIFIER]["inv-1"]["data"] = None
    sleeping = sensor.create_inverter_entities_description(coordinator, "inv-1")
    assert len(sleeping) == 19


def test_enum_sensors_declare_every_state_they_can_report() -> None:
    """Enum sensors list their states, and open-ended text sensors are not enums."""
    coordinator = FakeCoordinator()
    coordinator.data[METER_IDENTIFIER]["v1"] = {
        "data": SimpleNamespace(pac=1),
        "info": SimpleNamespace(regulate=10, abs=0, exp_m=500),
    }
    catalog = [
        *sensor.create_inverter_entities_description(coordinator, "inv-1"),
        *sensor.create_battery_entities_description(coordinator, "bat-1"),
        *sensor.create_dongle_entities_description(coordinator, "dongle-1"),
        *sensor.create_meter_entities_description(coordinator, "meter-1"),
        *sensor.create_meter_entities_description(coordinator, "v1"),
    ]
    enums = {item.unique_id_suffix: item for item in catalog if item.options is not None}

    assert all(
        (item.device_class is sensor.SensorDeviceClass.ENUM) is (item.options is not None) for item in catalog
    )
    assert set(enums) == {"power_limit_control", "power_limit_phase_mode", "power_limit_type"}
    assert enums["power_limit_control"].options == [
        "Disabled",
        "Limit power",
        "Limit current",
        "Zero power",
        "Enabled (unknown type)",
    ]
    assert enums["power_limit_phase_mode"].options == ["Phase-balanced", "Phase-specific"]
    assert enums["power_limit_type"].options == ["Absolute power", "Percentage of rated power"]

    payloads = [
        {},
        {"regulate": 10},
        *({"regulate": 10, "ctrlType": code, "abs": code, "limitType": code} for code in (0, 1, 2, 9, "bad")),
    ]
    for description in enums.values():
        states = {description.data_field_value_mapper(payload) for payload in payloads}
        assert states - {None} <= set(description.options)

    # The inverter status and error code fall back to "Unknown (code: N)", so they are plain text.
    by_key = {item.key: item for item in catalog}
    assert by_key["inv-1_flg"].device_class is None
    assert by_key["inv-1_err"].device_class is None


def test_meter_catalog_covers_v2_submeter_v1_and_limit_modes() -> None:
    """Meter descriptions distinguish V2 main meters, sub-meters and V1 data."""
    coordinator = FakeCoordinator()
    main = sensor.create_meter_entities_description(coordinator, "meter-1")
    assert len(main) == 19
    limit = next(item for item in main if item.unique_id_suffix == "power_limit_control")
    mapper = limit.data_field_value_mapper
    assert mapper(None) is None
    assert mapper({}) == "Disabled"
    assert mapper({"regulate": "bad"}) == "Disabled"
    assert mapper({"regulate": "10", "ctrlType": 0}) == "Limit power"
    assert mapper({"regulate": 10, "ctrlType": "1"}) == "Limit current"
    assert mapper({"regulate": 10, "ctrlType": 2}) == "Zero power"
    assert mapper({"regulate": 10, "ctrlType": "bad"}) == "Enabled (unknown type)"

    modern_by_suffix = {item.unique_id_suffix: item for item in main}
    assert (
        sensor.SolplanetSensor(
            modern_by_suffix["export_power_limit_setpoint"], "meter-1", coordinator
        )._attr_native_value
        == 3000
    )
    assert (
        sensor.SolplanetSensor(
            modern_by_suffix["power_limit_phase_mode"], "meter-1", coordinator
        )._attr_native_value
        == "Phase-balanced"
    )
    assert (
        sensor.SolplanetSensor(
            modern_by_suffix["communication_loss_timeout"], "meter-1", coordinator
        )._attr_native_value
        == 60
    )

    coordinator.data[METER_IDENTIFIER]["sub-1"] = {"app_info": {"model": 1}}
    assert sensor.create_meter_entities_description(coordinator, "sub-1") == []

    coordinator.data[METER_IDENTIFIER]["v1"] = {
        "data": SimpleNamespace(pac=1, iet=2, oet=3, itd=4, otd=5),
        "info": SimpleNamespace(
            regulate=10,
            abs=0,
            exp_m=500,
            abs_offset=0,
        ),
    }
    legacy = sensor.create_meter_entities_description(coordinator, "v1")
    assert len(legacy) == 10
    legacy_by_suffix = {item.unique_id_suffix: item for item in legacy}
    assert (
        sensor.SolplanetSensor(legacy_by_suffix["power_limit_control"], "v1", coordinator)._attr_native_value
        == "Limit power"
    )
    assert (
        sensor.SolplanetSensor(
            legacy_by_suffix["power_limit_phase_mode"], "v1", coordinator
        )._attr_native_value
        == "Phase-balanced"
    )
    assert (
        sensor.SolplanetSensor(
            legacy_by_suffix["export_power_limit_setpoint_percentage"],
            "v1",
            coordinator,
        )._attr_native_value
        == 5
    )
    assert "export_power_limit_setpoint" not in legacy_by_suffix

    indexed = GetMeterDataResponse(
        pac=0,
        iet=448,
        meter_general={"prc": 156},
    )
    coordinator.data[METER_IDENTIFIER]["indexed"] = {
        "data": indexed,
        "info": {},
        "is_submeter": True,
        "submeter_index": 1,
    }
    indexed_descriptions = sensor.create_meter_entities_description(
        coordinator,
        "indexed",
    )
    power = next(item for item in indexed_descriptions if item.unique_id_suffix == "submeter_power")
    assert power.data_field_path == ["pac"]
    assert sensor.SolplanetSensor(power, "indexed", coordinator)._attr_native_value == 0
    imported = next(
        item for item in indexed_descriptions if item.unique_id_suffix == "submeter_energy_imported_total"
    )
    assert sensor.SolplanetSensor(imported, "indexed", coordinator)._attr_native_value == pytest.approx(44.8)


def test_dongle_and_battery_catalog_mappers() -> None:
    """Diagnostic text mappers handle empty, long and unusual gateway values."""
    coordinator = FakeCoordinator()
    dongle = sensor.create_dongle_entities_description(coordinator, "dongle-1")
    assert len(dongle) == 7
    mode_mapper = dongle[0].data_field_value_mapper
    assert mode_mapper(None) is None
    assert mode_mapper(123) == "123"
    assert len(mode_mapper("x" * 300)) == 255

    warning_mapper = dongle[-1].data_field_value_mapper
    assert warning_mapper(None) == "No warnings"
    assert warning_mapper({}) == "No warnings"
    assert warning_mapper({"code": 1}) == "{'code': 1}"

    battery = sensor.create_battery_entities_description(coordinator, "bat-1")
    assert len(battery) > 25
    status = next(item for item in battery if item.key.endswith("_cst"))
    assert status.data_field_value_mapper(999) == "Fault (code: 999)"
    errors = next(item for item in battery if item.unique_id_suffix == "eb1")
    assert (
        errors.data_field_value_mapper(SimpleNamespace(eb1=0xFFFF, eb2=0xFFFF, eb3=0xFFFF, eb4=0xFFFF))
        == "No errors"
    )


async def _setup_sensor_platform(
    coordinator, *, inverter_listener: bool = True, meter_listener: bool = False
):
    callbacks = []
    added = []

    def connect(_hass, _signal, callback):
        callbacks.append(callback)
        return lambda: None

    def add_entities(entities):
        added.extend(list(entities))

    entry = FakeEntry(coordinator)
    if meter_listener:
        entry.runtime_data.meter_coordinator = coordinator
    if not inverter_listener:
        entry.runtime_data.inverter_coordinator = None
    with patch.object(sensor, "async_dispatcher_connect", side_effect=connect):
        await sensor.async_setup_entry(SimpleNamespace(), entry, add_entities)
    return entry, callbacks[0], added


async def test_sensor_setup_imports_full_catalog_and_discovers_devices() -> None:
    """Actual platform setup creates every device catalog and deduplicates discovery."""
    coordinator = FakeCoordinator()
    entry, discover, added = await _setup_sensor_platform(coordinator, inverter_listener=False)
    initial = len(added)
    assert initial > 80
    assert entry.unloads

    discover("other-entry", INVERTER_IDENTIFIER, {"inv-2"})
    discover(entry.entry_id, "unsupported", {"inv-2"})
    discover(entry.entry_id, INVERTER_IDENTIFIER, {"inv-1"})
    assert len(added) == initial

    coordinator.data[METER_IDENTIFIER]["meter-2"] = deepcopy(coordinator.data[METER_IDENTIFIER]["meter-1"])
    discover(entry.entry_id, METER_IDENTIFIER, {"meter-2"})
    assert len(added) > initial

    # Repeating the same discovery signal cannot create duplicate unique IDs.
    after_discovery = len(added)
    discover(entry.entry_id, METER_IDENTIFIER, {"meter-2"})
    assert len(added) == after_discovery


async def test_sensor_metadata_listener_adds_late_inverter_dimensions_once() -> None:
    """Phase/MPPT entities appear when live data arrives after a sleeping startup."""
    data = integration_data()
    live = data[INVERTER_IDENTIFIER]["inv-1"]["data"]
    data[INVERTER_IDENTIFIER]["inv-1"]["data"] = None
    coordinator = FakeCoordinator(data)
    _entry, _discover, added = await _setup_sensor_platform(coordinator)
    initial = len(added)
    assert len(coordinator.listeners) == 2

    coordinator.data[INVERTER_IDENTIFIER]["inv-1"]["data"] = live
    coordinator.listeners[0]()
    assert len(added) == initial + 12
    coordinator.listeners[0]()
    assert len(added) == initial + 12
    coordinator.listeners[1]()
    assert len(added) == initial + 12


async def test_dedicated_inverter_listener_can_add_late_dimensions() -> None:
    """The live inverter coordinator listener also creates late dimension sensors."""
    data = integration_data()
    live = data[INVERTER_IDENTIFIER]["inv-1"]["data"]
    data[INVERTER_IDENTIFIER]["inv-1"]["data"] = None
    coordinator = FakeCoordinator(data)
    _entry, _discover, added = await _setup_sensor_platform(coordinator)
    initial = len(added)
    coordinator.data[INVERTER_IDENTIFIER]["inv-1"]["data"] = live
    coordinator.listeners[1]()
    assert len(added) == initial + 12


@pytest.mark.parametrize(
    "raw, expected",
    [
        ([2352, 2353, 2305], [235.2, 235.3, 230.5]),
        ([0, 65535, None], [0, None, None]),
    ],
)
def test_legacy_meter_phase_voltage_values_and_sample_time(raw: list, expected: list) -> None:
    coordinator = FakeCoordinator()
    coordinator.data[METER_IDENTIFIER]["legacy"] = {
        "data": GetMeterDataResponse(vac_phs=raw, tim="2026-11-02 21:30:41"),
        "info": {},
    }
    descriptions = [
        d
        for d in sensor.create_meter_entities_description(coordinator, "legacy")
        if d.data_field_path[:1] == ["vac_phs"]
    ]
    assert len(descriptions) == 3
    for phase, (description, value) in enumerate(zip(descriptions, expected, strict=True)):
        entity = sensor.SolplanetSensor(description, "legacy", coordinator)
        if value is None:
            assert entity._attr_native_value is None
        else:
            assert entity._attr_native_value == pytest.approx(value)
        assert description.data_field_path == ["vac_phs", phase]
        assert description.native_unit_of_measurement == "V"
        assert description.device_class is sensor.SensorDeviceClass.VOLTAGE
        assert description.state_class is sensor.SensorStateClass.MEASUREMENT
        assert not description.entity_registry_enabled_default
        assert entity.extra_state_attributes == {"meter_sample_time": "2026-11-02 21:30:41"}

    coordinator.data[METER_IDENTIFIER]["legacy"]["data"] = GetMeterDataResponse(vac_phs=[2300])
    assert sensor.SolplanetSensor(descriptions[2], "legacy", coordinator)._attr_native_value is None


@pytest.mark.parametrize("data", [None, GetMeterDataResponse(), GetMeterDataResponse(vac_phs=[])])
def test_legacy_meter_without_phase_data_has_no_placeholder_sensors(data: object) -> None:
    coordinator = FakeCoordinator()
    coordinator.data[METER_IDENTIFIER]["legacy"] = {"data": data, "info": {}}
    assert not any(
        d.data_field_path[:1] == ["vac_phs"]
        for d in sensor.create_meter_entities_description(coordinator, "legacy")
    )


async def test_meter_listener_discovers_late_phase_voltages_once() -> None:
    coordinator = FakeCoordinator()
    coordinator.data[METER_IDENTIFIER]["legacy"] = {"data": None, "info": {}}
    _entry, _discover, added = await _setup_sensor_platform(coordinator, meter_listener=True)
    initial = len(added)
    coordinator.data[METER_IDENTIFIER]["legacy"]["data"] = GetMeterDataResponse(vac_phs=[2300])
    coordinator.listeners[-1]()
    assert len(added) == initial + 1
    coordinator.data[METER_IDENTIFIER]["legacy"]["data"] = GetMeterDataResponse(vac_phs=[2300, 2310, 2320])
    coordinator.listeners[-1]()
    assert len(added) == initial + 3
    coordinator.listeners[-1]()
    assert len(added) == initial + 3


@pytest.mark.parametrize(
    "field, raw, expected, unit",
    [
        ("iac_phs", [28, 25, 32], [2.8, 2.5, 3.2], "A"),
        ("iac_phs", [0, 65535, None], [0, None, None], "A"),
        ("pac_phs", [-321, 0, 875], [-321, 0, 875], "W"),
        ("pac_phs", [-2147483648, 2147483648, None], [None, None, None], "W"),
    ],
)
def test_legacy_meter_current_and_power_values(field, raw, expected, unit) -> None:
    coordinator = FakeCoordinator()
    coordinator.data[METER_IDENTIFIER]["legacy"] = {
        "data": GetMeterDataResponse(**{field: raw, "tim": "2026-11-03 06:27:48"}),
        "info": {},
    }
    descriptions = [
        d
        for d in sensor.create_meter_entities_description(coordinator, "legacy")
        if d.data_field_path[:1] == [field]
    ]
    assert len(descriptions) == 3
    for i, description in enumerate(descriptions):
        entity = sensor.SolplanetSensor(description, "legacy", coordinator)
        assert (
            entity._attr_native_value == pytest.approx(expected[i])
            if expected[i] is not None
            else entity._attr_native_value is None
        )
        assert description.native_unit_of_measurement == unit
        assert not description.entity_registry_enabled_default
        assert description.state_class is sensor.SensorStateClass.MEASUREMENT
        assert entity.extra_state_attributes == {"meter_sample_time": "2026-11-03 06:27:48"}
    coordinator.data[METER_IDENTIFIER]["legacy"]["data"] = GetMeterDataResponse(**{field: [1]})
    assert sensor.SolplanetSensor(descriptions[2], "legacy", coordinator)._attr_native_value is None


@pytest.mark.parametrize("raw, expected", [(4992, 49.92), (0, 0), (65535, None), (None, None)])
def test_legacy_meter_frequency(raw, expected) -> None:
    coordinator = FakeCoordinator()
    coordinator.data[METER_IDENTIFIER]["legacy"] = {
        "data": GetMeterDataResponse(meter_general={"fac": raw}),
        "info": {},
    }
    description = next(
        d
        for d in sensor.create_meter_entities_description(coordinator, "legacy")
        if d.data_field_path == ["meter_general", "fac"]
    )
    entity = sensor.SolplanetSensor(description, "legacy", coordinator)
    if expected is None:
        assert entity._attr_native_value is None
    else:
        assert entity._attr_native_value == pytest.approx(expected)
    assert description.native_unit_of_measurement == "Hz"
    assert not description.entity_registry_enabled_default


@pytest.mark.parametrize("value", [None, 123, "", "not a date", "20261303062748", "2026-13-03 06:27:48"])
def test_invalid_sample_time_remains_unknown(value) -> None:
    assert sensor._parse_sample_time(value) is None


@pytest.mark.parametrize("value", ["20261103062748", "2026-11-03 06:27:48", "2026-11-03T06:27:48+01:00"])
@pytest.mark.parametrize(
    "device_type, device_id, factory",
    [
        (INVERTER_IDENTIFIER, "inv-1", sensor.create_inverter_entities_description),
        (BATTERY_IDENTIFIER, "bat-1", sensor.create_battery_entities_description),
        (METER_IDENTIFIER, "legacy", sensor.create_meter_entities_description),
    ],
)
def test_sample_time_preserves_source_time_with_timezone(value, device_type, device_id, factory) -> None:
    coordinator = FakeCoordinator()
    if device_type == METER_IDENTIFIER:
        coordinator.data[device_type][device_id] = {"data": GetMeterDataResponse(), "info": {}}
    coordinator.data[device_type][device_id]["data"].tim = value
    description = next(d for d in factory(coordinator, device_id) if d.translation_key == "sample_time")
    with patch.object(sensor.dt_util, "DEFAULT_TIME_ZONE", ZoneInfo("Europe/Ljubljana")):
        entity = sensor.SolplanetSensor(description, device_id, coordinator)
        assert entity._attr_native_value == datetime(2026, 11, 3, 5, 27, 48, tzinfo=UTC)
        entity._attr_native_unit_of_measurement = None
        entity._unit_of_measurement_translation_key = None
        assert entity.state == "2026-11-03T05:27:48+00:00"
    assert description.device_class is sensor.SensorDeviceClass.TIMESTAMP
    assert not description.entity_registry_enabled_default


@pytest.mark.parametrize(
    "code, expected",
    [
        (0, "No warning"),
        (30, "Warning cleared"),
        (175, "Low battery charge"),
        (177, "Battery connection lost"),
        (179, "Cloud connection lost"),
        (999, "Unknown (code: 999)"),
        (65535, None),
        (None, None),
    ],
)
def test_inverter_warning_has_readable_message_and_raw_code(code, expected) -> None:
    coordinator = FakeCoordinator()
    coordinator.data[INVERTER_IDENTIFIER]["inv-1"]["data"].wan = code
    description = next(
        d
        for d in sensor.create_inverter_entities_description(coordinator, "inv-1")
        if d.translation_key == "warning_code"
    )
    entity = sensor.SolplanetSensor(description, "inv-1", coordinator)
    assert entity._attr_native_value == expected
    assert entity.extra_state_attributes == {"code": code}
    assert description.entity_category is sensor.EntityCategory.DIAGNOSTIC
    assert description.entity_registry_enabled_default


async def test_meter_listener_discovers_current_and_power_independently() -> None:
    coordinator = FakeCoordinator()
    coordinator.data[METER_IDENTIFIER]["legacy"] = {"data": None, "info": {}}
    _entry, _discover, added = await _setup_sensor_platform(coordinator, meter_listener=True)
    initial = len(added)
    coordinator.data[METER_IDENTIFIER]["legacy"]["data"] = GetMeterDataResponse(iac_phs=[0])
    coordinator.listeners[-1]()
    assert len(added) == initial + 1
    coordinator.data[METER_IDENTIFIER]["legacy"]["data"] = GetMeterDataResponse(
        iac_phs=[0, 1, 2], pac_phs=[-10, 0, 10]
    )
    coordinator.listeners[-1]()
    assert len(added) == initial + 6
    coordinator.listeners[-1]()
    assert len(added) == initial + 6
    assert len({e.unique_id for e in added}) == len(added)


@pytest.mark.parametrize(
    "battery_type,mode,expected", [(1, 4, True), (1, 2, False), (2, 4, False), (None, None, False)]
)
def test_custom_schedule_today_is_read_only_and_custom_only(battery_type, mode, expected):
    coordinator = FakeCoordinator()
    info = coordinator.data[BATTERY_IDENTIFIER]["bat-1"]["info"]
    info.type, info.mod_r = battery_type, mode
    periods = {day: [] for day in BatterySchedule.DAYS}
    periods["Mon"] = [ScheduleSlot(22, 0, 2, "charge")]
    schedule = {"slots": periods, "Pin": 3000, "Pout": 12000}
    coordinator.data[BATTERY_IDENTIFIER]["bat-1"]["schedule"] = schedule
    description = next(
        d
        for d in sensor.create_battery_entities_description(coordinator, "bat-1")
        if d.translation_key == "custom_schedule_today"
    )
    with patch.object(
        sensor.dt_util, "now", return_value=datetime(2026, 11, 30, 23, tzinfo=ZoneInfo("Europe/Ljubljana"))
    ):
        entity = sensor.SolplanetSensor(description, "bat-1", coordinator)
        assert entity.native_value == 1
        assert entity.available is expected
        assert entity.entity_category is sensor.EntityCategory.DIAGNOSTIC
        assert entity.extra_state_attributes == {
            "day": "Mon",
            "periods_today": ["22:00 - 00:00 (charge)"],
            "weekly_schedule": {
                day: [slot.human_readable() for slot in slots] for day, slots in periods.items()
            },
            "charging_power_w": 3000,
            "discharging_power_w": 12000,
        }
    coordinator.last_update_success = False
    assert not entity.available
    coordinator.last_update_success = True
    coordinator.data[BATTERY_IDENTIFIER]["bat-1"]["info"] = None
    assert not entity.available
    with patch.object(sensor.dt_util, "now", return_value=datetime(2026, 12, 1, tzinfo=UTC)):
        assert sensor._schedule_today_count(periods) == 0
        assert sensor._schedule_today_count({}) is None


async def test_schedule_today_rolls_over_at_local_midnight_and_removes_listener(hass):
    coordinator = FakeCoordinator()
    descriptions = sensor.create_battery_entities_description(coordinator, "bat-1")
    for key in ("custom_schedule_today", "sample_time"):
        description = next(d for d in descriptions if d.translation_key == key)
        entity = sensor.SolplanetSensor(description, "bat-1", coordinator)
        entity.hass = hass
        remove = Mock()
        with (
            patch.object(sensor.SolplanetEntity, "async_added_to_hass", new=AsyncMock()),
            patch.object(sensor, "async_track_time_change", return_value=remove) as track,
            patch.object(entity, "async_on_remove") as on_remove,
            patch.object(entity, "async_write_ha_state") as write,
        ):
            await entity.async_added_to_hass()
            if key == "custom_schedule_today":
                on_remove.assert_called_once_with(remove)
                assert track.call_args.kwargs == {"hour": 0, "minute": 0, "second": 0}
                assert is_callback(track.call_args.args[1])
                with patch.object(sensor.dt_util, "now", return_value=datetime(2026, 12, 1, tzinfo=UTC)):
                    track.call_args.args[1](datetime(2026, 12, 1, tzinfo=UTC))
                assert entity.native_value is None
                write.assert_called_once()
            else:
                track.assert_not_called()
