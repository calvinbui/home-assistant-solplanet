"""Tests for the Solplanet sensor catalog and platform setup."""

from __future__ import annotations

from copy import deepcopy
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch
from zoneinfo import ZoneInfo

import pytest
from homeassistant.core import is_callback
from homeassistant.util import dt as dt_util

from custom_components.solplanet import sensor
from custom_components.solplanet.client import (
    BatterySchedule,
    GetInverterDataResponse,
    GetMeterDataResponse,
    ScheduleSlot,
)
from custom_components.solplanet.const import (
    BATTERY_IDENTIFIER,
    INVERTER_ERROR_CODES,
    INVERTER_IDENTIFIER,
    METER_IDENTIFIER,
)
from tests.helpers import TIME_OF_USE_PERIODS, FakeCoordinator, FakeEntry, integration_data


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
    assert len(live) == 12 + 6 + 6 + 6
    assert sum(item.key.startswith("inv-1_mppt_power") for item in live) == 2

    coordinator.data[INVERTER_IDENTIFIER]["inv-1"]["data"] = None
    sleeping = sensor.create_inverter_entities_description(coordinator, "inv-1")
    assert len(sleeping) == 18


def _energy_today_sensor(coordinator: FakeCoordinator) -> sensor.SolplanetSensor:
    """Create the inverter's daily energy sensor."""
    description = next(
        item
        for item in sensor.create_inverter_entities_description(coordinator, "inv-1")
        if item.key == "inv-1_etd"
    )
    return sensor.SolplanetSensor(description, "inv-1", coordinator)


def _replay_energy_today(
    readings: list[tuple[str, str | None, int | None]],
) -> list[tuple[float | None, str | None]]:
    """Return the value and last_reset day after each (Home Assistant time, tim, etd) reading."""
    coordinator = FakeCoordinator()
    entity = None
    results = []
    for now, tim, etd in readings:
        coordinator.data[INVERTER_IDENTIFIER]["inv-1"]["data"] = GetInverterDataResponse(tim=tim, etd=etd)
        local_now = datetime.fromisoformat(now).replace(tzinfo=dt_util.get_default_time_zone())
        with patch.object(sensor.dt_util, "now", return_value=local_now):
            if entity is None:
                entity = _energy_today_sensor(coordinator)
            else:
                entity._set_native_value()
        if entity.last_reset is not None:
            assert entity.last_reset == dt_util.start_of_local_day(entity.last_reset)
        results.append(
            (
                None if entity.native_value is None else round(entity.native_value, 1),
                entity.last_reset and entity.last_reset.date().isoformat(),
            )
        )
    return results


def test_energy_today_is_a_net_total_that_resets_with_the_inverter_day() -> None:
    """Falling and negative values are kept, and the cycle restarts with the inverter's own day."""
    assert _energy_today_sensor(FakeCoordinator()).state_class is sensor.SensorStateClass.TOTAL
    assert _replay_energy_today(
        [
            ("2026-12-26T20:40:00", "20261226204000", 154),
            ("2026-12-26T20:41:00", "20261226204100", 153),
            ("2026-12-26T23:59:59", "20261226235946", -197),
            # The inverter repeats its last reading for a while after midnight.
            ("2026-12-27T00:00:10", "20261226235946", -197),
            ("2026-12-27T00:00:19", "20261227000016", 0),
            ("2026-12-27T02:40:00", "20261227024000", -1),
        ]
    ) == [
        (15.4, "2026-12-26"),
        (15.3, "2026-12-26"),
        (-19.7, "2026-12-26"),
        (-19.7, "2026-12-26"),
        (0.0, "2026-12-27"),
        (-0.1, "2026-12-27"),
    ]


def test_energy_today_reset_follows_an_inverter_clock_that_runs_fast() -> None:
    """The cycle restarts with the counter even when Home Assistant is still on the day before."""
    assert _replay_energy_today(
        [
            ("2026-12-26T23:55:00", "20261226235900", 106),
            ("2026-12-26T23:56:30", "20261227000030", 0),
        ]
    ) == [(10.6, "2026-12-26"), (0.0, "2026-12-27")]


UNUSABLE_TIMES = [
    None,
    "",
    "bad",
    "20261399000000",
    "20261227999999",
    "20261227bad",
    "202612270000160",
    "20000101000000",
    "20991231000000",
]


@pytest.mark.parametrize("tim", UNUSABLE_TIMES)
def test_energy_today_holds_a_reading_without_a_usable_day_across_the_reset(tim: str | None) -> None:
    """A reading that may be from either side of the reset is not used until the day is known."""
    assert _replay_energy_today(
        [
            ("2026-12-26T23:59:46", "20261226235946", 106),
            ("2026-12-27T00:00:05", tim, 106),
            ("2026-12-27T00:00:16", tim, 0),
            ("2026-12-27T00:00:29", "20261227000029", 1),
        ]
    ) == [
        (10.6, "2026-12-26"),
        (10.6, "2026-12-26"),
        (10.6, "2026-12-26"),
        (0.1, "2026-12-27"),
    ]


def test_energy_today_never_returns_to_a_reading_from_the_day_before() -> None:
    """A repeated reply from before the reset does not replace today's value, however long it lasts."""
    assert _replay_energy_today(
        [
            ("2026-12-26T23:59:46", "20261226235946", 106),
            ("2026-12-27T00:00:29", "20261227000029", 1),
            ("2026-12-27T00:00:40", "20261226235946", 106),
            ("2026-12-27T01:30:00", "20261226235946", 106),
            ("2026-12-27T08:00:00", "20261226235946", 106),
            ("2026-12-27T08:01:00", "20261227080100", 3),
        ]
    ) == [
        (10.6, "2026-12-26"),
        (0.1, "2026-12-27"),
        (0.1, "2026-12-27"),
        (0.1, "2026-12-27"),
        (0.1, "2026-12-27"),
        (0.3, "2026-12-27"),
    ]


def test_energy_today_keeps_the_home_assistant_day_over_an_older_reading() -> None:
    """A reading from the day before is not used after a start without an inverter day either."""
    assert _replay_energy_today(
        [
            ("2026-12-27T00:00:20", None, 0),
            ("2026-12-27T00:00:30", "20261226235946", 106),
            ("2026-12-27T00:01:00", "20261227000100", 1),
        ]
    ) == [(0.0, "2026-12-27"), (0.0, "2026-12-27"), (0.1, "2026-12-27")]


def test_energy_today_ignores_a_reading_dated_a_day_ahead() -> None:
    """A valid time that is a day ahead does not start tomorrow's cycle, today or at midnight."""
    assert _replay_energy_today(
        [
            ("2026-12-26T11:59:00", "20261226115900", 105),
            ("2026-12-26T12:00:00", "20261227120000", 106),
            ("2026-12-26T13:02:00", "20261226130200", 112),
            ("2026-12-27T00:00:19", "20261227000016", 0),
        ]
    ) == [(10.5, "2026-12-26"), (10.5, "2026-12-26"), (11.2, "2026-12-26"), (0.0, "2026-12-27")]


@pytest.mark.parametrize(
    ("before", "after"),
    [("2026-12-26T17:00:00", "2026-12-26T17:00:30"), ("2026-12-27T10:00:00", "2026-12-27T10:00:30")],
)
def test_energy_today_follows_an_inverter_clock_in_another_time_zone(before: str, after: str) -> None:
    """The cycle restarts with the counter when the inverter is hours ahead of or behind the time."""
    assert _replay_energy_today([(before, "20261226235959", 106), (after, "20261227000029", 0)]) == [
        (10.6, "2026-12-26"),
        (0.0, "2026-12-27"),
    ]


@pytest.mark.parametrize("tim", UNUSABLE_TIMES)
def test_energy_today_does_not_reset_early_on_an_unusable_time(tim: str | None) -> None:
    """A malformed time that starts with tomorrow's date does not start tomorrow's cycle."""
    assert _replay_energy_today(
        [
            ("2026-12-26T12:00:00", "20261226120000", 106),
            ("2026-12-26T12:01:00", tim, 107),
            ("2026-12-26T12:02:00", "20261226120200", 108),
        ]
    ) == [(10.6, "2026-12-26"), (10.6, "2026-12-26"), (10.8, "2026-12-26")]


def test_energy_today_does_not_freeze_when_the_inverter_day_stays_missing() -> None:
    """After an hour the Home Assistant day is used until the inverter reports its day again."""
    assert _replay_energy_today(
        [
            ("2026-12-26T23:50:00", "20261226235000", 106),
            ("2026-12-26T23:55:00", None, 106),
            ("2026-12-27T00:54:00", None, 3),
            ("2026-12-27T00:55:00", None, 4),
            ("2026-12-27T00:56:00", None, 5),
            ("2026-12-27T00:57:00", "20261227005700", 6),
            # A usable day starts the hour again.
            ("2026-12-27T00:58:00", None, 7),
        ]
    ) == [
        (10.6, "2026-12-26"),
        (10.6, "2026-12-26"),
        (10.6, "2026-12-26"),
        (0.4, "2026-12-27"),
        (0.5, "2026-12-27"),
        (0.6, "2026-12-27"),
        (0.6, "2026-12-27"),
    ]


def test_energy_today_uses_the_home_assistant_day_without_an_inverter_day() -> None:
    """An inverter that never reports its time still resets daily, and starts no cycle while asleep."""
    assert _replay_energy_today(
        [
            ("2026-12-26T05:00:00", None, None),
            ("2026-12-26T12:00:00", None, 50),
            ("2026-12-27T05:00:00", None, None),
            ("2026-12-27T06:00:00", None, 1),
        ]
    ) == [(None, None), (5.0, "2026-12-26"), (None, "2026-12-26"), (0.1, "2026-12-27")]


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
    assert len(main) == 21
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


@pytest.mark.parametrize(
    ("settings", "expected_import", "expected_export"),
    [
        ({"ctrlType": 1, "maxInCurr": 62, "maxOutCurr": 63}, 62, 63),
        ({"ctrlType": 1, "maxInCurr": 16, "maxOutCurr": 25}, 16, 25),
        ({"ctrlType": "1", "maxInCurr": "12", "maxOutCurr": "20"}, 12, 20),
        ({"ctrlType": 1, "maxInCurr": 0, "maxOutCurr": 0}, 0, 0),
        ({"ctrlType": 0, "maxInCurr": 16, "maxOutCurr": 25}, None, None),
        ({"ctrlType": 2, "maxInCurr": 16, "maxOutCurr": 25}, None, None),
        ({"ctrlType": "bad", "maxInCurr": 16, "maxOutCurr": 25}, None, None),
        ({"maxInCurr": 16, "maxOutCurr": 25}, None, None),
        ({"ctrlType": 1, "maxInCurr": 16}, 16, None),
        ({"ctrlType": 1, "maxOutCurr": 25}, None, 25),
        ({"ctrlType": 1, "maxInCurr": "invalid"}, None, None),
        ({}, None, None),
    ],
)
def test_current_limit_sensor_values(settings, expected_import, expected_export) -> None:
    """Current sensors use the correct fields and only expose current-limit mode."""
    coordinator = FakeCoordinator()
    coordinator.data[METER_IDENTIFIER]["meter-1"]["meter_req"] = settings
    descriptions = {
        item.unique_id_suffix: item
        for item in sensor.create_meter_entities_description(coordinator, "meter-1")
    }
    for suffix, expected in (
        ("import_current_limit", expected_import),
        ("export_current_limit", expected_export),
    ):
        entity = sensor.SolplanetSensor(descriptions[suffix], "meter-1", coordinator)
        assert entity._attr_native_value == expected
        assert descriptions[suffix].native_unit_of_measurement == "A"
        assert not descriptions[suffix].entity_registry_enabled_default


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
    assert (
        errors.data_field_value_mapper(SimpleNamespace(eb1=0x7FFF, eb2=0xBFFF, eb3=0xFFDF, eb4=0xFFFF))
        == "Electric core temperature fault, Shutdown current abnormality, Battery short circuit"
    )


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        (0, "No error"),
        (80, "80 - Software Version Mismatch"),
        (2007, "2007 - Grid over vol"),
        (4213, "Unknown (code: 4213)"),
        (4402, "4402 - MPPT1 voltage high"),
        (4409, "4409 - MPPT8 voltage high"),
        (4600, "4600 - PV1 reverse connection"),
        (4829, "4829 - PV30 AFCI self-check failed"),
        (5205, "5205 - AFCI 6 malfunction"),
        (5206, "5206 - PV7 AFCI fault"),
        (5222, "5222 - PV23 AFCI fault"),
        (5415, "5415 - Boost8 overcurrent"),
        (5430, "5430 - Boost6 flyover capacitor total hardware overvoltage"),
        (8100, "8100 - BMS1 Communication data error"),
        (8213, "Unknown (code: 8213)"),
        (9315, "9315 - BMS2 Static current self-test failure"),
    ],
)
def test_inverter_error_codes_have_descriptions(code: int, expected: str) -> None:
    """Plain, grouped and battery error codes all resolve to the app's descriptions."""
    assert sensor._create_dict_mapper(INVERTER_ERROR_CODES)(code) == expected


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


async def test_sensors_of_a_deleted_device_are_added_again_on_discovery() -> None:
    """A device deleted from Home Assistant gets its sensors back when it is discovered again."""
    coordinator = FakeCoordinator()
    entry, discover, added = await _setup_sensor_platform(coordinator, inverter_listener=False)
    initial = len(added)
    of_battery = [
        entity for entity in added if entity.entity_description.data_field_device_type == BATTERY_IDENTIFIER
    ]
    assert of_battery

    listed = coordinator.data[BATTERY_IDENTIFIER]["bat-1"]
    coordinator.forget_device(BATTERY_IDENTIFIER, "bat-1")
    coordinator.data[BATTERY_IDENTIFIER]["bat-1"] = listed

    discover(entry.entry_id, BATTERY_IDENTIFIER, {"bat-1"})
    assert sorted(entity.unique_id for entity in added[initial:]) == sorted(
        entity.unique_id for entity in of_battery
    )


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


def _descriptions(factory, coordinator, device_id: str, *translation_keys: str) -> list:
    """Return a device's sensor descriptions that have one of the given translation keys."""
    return [d for d in factory(coordinator, device_id) if d.translation_key in translation_keys]


def _inverter_descriptions(coordinator, *translation_keys: str) -> list:
    return _descriptions(sensor.create_inverter_entities_description, coordinator, "inv-1", *translation_keys)


def _battery_descriptions(coordinator, *translation_keys: str) -> list:
    return _descriptions(sensor.create_battery_entities_description, coordinator, "bat-1", *translation_keys)


def _legacy_meter(data: object) -> FakeCoordinator:
    """Return a coordinator that also has a legacy meter with the given data."""
    coordinator = FakeCoordinator()
    coordinator.data[METER_IDENTIFIER]["legacy"] = {"data": data, "info": {}}
    return coordinator


def _meter_phase_descriptions(coordinator, field: str) -> list:
    return [
        d
        for d in sensor.create_meter_entities_description(coordinator, "legacy")
        if d.data_field_path[:1] == [field]
    ]


def _values(descriptions: list, device_id: str, coordinator) -> list:
    return [sensor.SolplanetSensor(d, device_id, coordinator).native_value for d in descriptions]


def _at(moment: datetime):
    """Set the clock that the schedule sensors take today's weekday from."""
    return patch.object(sensor.dt_util, "now", return_value=moment)


_MONDAY_NIGHT = datetime(2026, 11, 30, 23, tzinfo=ZoneInfo("Europe/Ljubljana"))
_TUESDAY = datetime(2026, 12, 1, tzinfo=UTC)


@pytest.mark.parametrize(
    "field, raw, expected, unit, device_class",
    [
        ("vac_phs", [2352, 2353, 2305], [235.2, 235.3, 230.5], "V", sensor.SensorDeviceClass.VOLTAGE),
        ("vac_phs", [0, 65535, None], [0, None, None], "V", sensor.SensorDeviceClass.VOLTAGE),
        ("iac_phs", [28, 25, 32], [2.8, 2.5, 3.2], "A", sensor.SensorDeviceClass.CURRENT),
        ("iac_phs", [0, 65535, None], [0, None, None], "A", sensor.SensorDeviceClass.CURRENT),
        ("pac_phs", [-321, 0, 875], [-321, 0, 875], "W", sensor.SensorDeviceClass.POWER),
        ("pac_phs", [-2147483648, 2147483648, None], [None, None, None], "W", sensor.SensorDeviceClass.POWER),
    ],
)
def test_legacy_meter_phase_values(field, raw, expected, unit, device_class) -> None:
    coordinator = _legacy_meter(GetMeterDataResponse(**{field: raw, "tim": "2026-11-03 06:27:48"}))
    descriptions = _meter_phase_descriptions(coordinator, field)
    assert [d.data_field_path for d in descriptions] == [[field, phase] for phase in range(3)]
    for description, value in zip(descriptions, expected, strict=True):
        entity = sensor.SolplanetSensor(description, "legacy", coordinator)
        assert entity._attr_native_value == (None if value is None else pytest.approx(value))
        assert description.native_unit_of_measurement == unit
        assert description.device_class is device_class
        assert description.state_class is sensor.SensorStateClass.MEASUREMENT
        assert not description.entity_registry_enabled_default
        assert entity.extra_state_attributes is None

    # A phase that the meter does not report is unknown.
    coordinator.data[METER_IDENTIFIER]["legacy"]["data"] = GetMeterDataResponse(**{field: [1]})
    assert sensor.SolplanetSensor(descriptions[2], "legacy", coordinator)._attr_native_value is None


@pytest.mark.parametrize("data", [None, GetMeterDataResponse(), GetMeterDataResponse(vac_phs=[])])
def test_legacy_meter_without_phase_data_has_no_placeholder_sensors(data: object) -> None:
    assert _meter_phase_descriptions(_legacy_meter(data), "vac_phs") == []


async def test_meter_listener_discovers_late_phase_values_once() -> None:
    coordinator = _legacy_meter(None)
    _entry, _discover, added = await _setup_sensor_platform(coordinator, meter_listener=True)
    initial = len(added)
    voltages = [2300, 2310, 2320]
    for data, expected in (
        (GetMeterDataResponse(vac_phs=voltages[:1]), 1),
        (GetMeterDataResponse(vac_phs=voltages), 3),
        (GetMeterDataResponse(vac_phs=voltages, iac_phs=[0]), 4),
        (GetMeterDataResponse(vac_phs=voltages, iac_phs=[0, 1, 2], pac_phs=[-10, 0, 10]), 9),
    ):
        coordinator.data[METER_IDENTIFIER]["legacy"]["data"] = data
        # The second update finds nothing new.
        for _ in range(2):
            coordinator.listeners[-1]()
            assert len(added) == initial + expected
    assert len({e.unique_id for e in added}) == len(added)


@pytest.mark.parametrize("raw, expected", [(4992, 49.92), (0, 0), (65535, None), (None, None)])
def test_legacy_meter_frequency(raw, expected) -> None:
    coordinator = _legacy_meter(GetMeterDataResponse(meter_general={"fac": raw}))
    (description,) = _descriptions(
        sensor.create_meter_entities_description, coordinator, "legacy", "frequency"
    )
    entity = sensor.SolplanetSensor(description, "legacy", coordinator)
    assert entity._attr_native_value == (None if expected is None else pytest.approx(expected))
    assert description.data_field_path == ["meter_general", "fac"]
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
    coordinator = _legacy_meter(GetMeterDataResponse())
    coordinator.data[device_type][device_id]["data"].tim = value
    (description,) = _descriptions(factory, coordinator, device_id, "sample_time")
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
        (0, "No error"),
        (35, "35 - Utility Loss"),
        (100, "No error"),
        (135, "35 - Utility Loss"),
        (199, "Unknown (code: 199)"),
        (200, "Unknown (code: 200)"),
        (305, "305 - Inverter Offline"),
    ],
)
def test_inverter_error_accepts_codes_offset_by_100(code: int, expected: str) -> None:
    coordinator = FakeCoordinator()
    coordinator.data[INVERTER_IDENTIFIER]["inv-1"]["data"].err = code
    (description,) = _inverter_descriptions(coordinator, "error_code")
    assert _values([description], "inv-1", coordinator) == [expected]


@pytest.mark.parametrize(
    "code, expected",
    [
        (0, "No warning"),
        (30, "Warning cleared"),
        (175, "Low battery charge"),
        (177, "Battery connection lost"),
        (179, "Cloud connection lost"),
        (192, "Meter or CT connection abnormal"),
        (193, "Grid loss"),
        (999, "Unknown (code: 999)"),
        (65535, None),
    ],
)
def test_inverter_warning_has_readable_message_and_raw_code(code, expected) -> None:
    coordinator = FakeCoordinator()
    # An inverter that reports no warning code gets no sensor.
    assert _inverter_descriptions(coordinator, "warning_code") == []

    coordinator.data[INVERTER_IDENTIFIER]["inv-1"]["data"].wan = code
    (description,) = _inverter_descriptions(coordinator, "warning_code")
    entity = sensor.SolplanetSensor(description, "inv-1", coordinator)
    assert entity._attr_native_value == expected
    assert entity.extra_state_attributes == {"code": code}
    assert description.entity_category is sensor.EntityCategory.DIAGNOSTIC
    assert description.entity_registry_enabled_default

    # A registered sensor stays when the code stops being reported.
    coordinator.data[INVERTER_IDENTIFIER]["inv-1"]["data"].wan = None
    assert _inverter_descriptions(coordinator, "warning_code") == []
    coordinator.entity_registry.register("sensor", "solplanet_inv-1_wan")
    assert [d.key for d in _inverter_descriptions(coordinator, "warning_code")] == ["inv-1_wan"]
    assert _values([description], "inv-1", coordinator) == [None]


def test_battery_warnings_describe_both_warning_fields() -> None:
    battery = sensor.create_battery_entities_description(FakeCoordinator(), "bat-1")
    warnings = next(item for item in battery if item.unique_id_suffix == "wb1")
    assert (
        warnings.data_field_value_mapper(SimpleNamespace(wb1=0xF7FF, wb2=0xFFFD, wb3=0xFFFF, wb4=0xFFFF))
        == "Short circuit, Balancing short circuit"
    )


_CUSTOM_SLOTS = {day: [] for day in BatterySchedule.DAYS} | {"Mon": [ScheduleSlot(22, 0, 2, "charge")]}
_TIME_OF_USE_WEEK = {
    day: {"energy_pattern": "battery_first", "periods": []} for day in BatterySchedule.DAYS
} | {"Mon": {"energy_pattern": "load_first", "periods": TIME_OF_USE_PERIODS[1:]}}


@pytest.mark.parametrize(
    "key, data_type, data, attributes",
    [
        (
            "custom_schedule_today",
            "schedule",
            {"slots": _CUSTOM_SLOTS, "Pin": 3000, "Pout": 12000},
            {
                "periods_today": ["22:00 - 00:00 (charge)"],
                "weekly_schedule": {
                    day: [s.human_readable() for s in slots] for day, slots in _CUSTOM_SLOTS.items()
                },
                "charging_power_w": 3000,
                "discharging_power_w": 12000,
            },
        ),
        (
            "time_of_use_schedule_today",
            "time_of_use",
            _TIME_OF_USE_WEEK,
            {
                "energy_pattern": "load_first",
                "periods_today": TIME_OF_USE_PERIODS[1:],
                "weekly_schedule": _TIME_OF_USE_WEEK,
            },
        ),
    ],
)
def test_schedule_today_shows_the_week_in_every_work_mode(key, data_type, data, attributes) -> None:
    coordinator = FakeCoordinator()
    battery = coordinator.data[BATTERY_IDENTIFIER]["bat-1"]
    battery[data_type] = data
    (description,) = _battery_descriptions(coordinator, key)
    with _at(_MONDAY_NIGHT):
        entity = sensor.SolplanetSensor(description, "bat-1", coordinator)
        assert entity.native_value == 1
        assert entity.entity_category is sensor.EntityCategory.DIAGNOSTIC
        assert entity.extra_state_attributes == {"day": "Mon"} | attributes

    # The schedule stays saved while another mode runs, and even without the battery settings.
    for info in (SimpleNamespace(type=1, mod_r=2), SimpleNamespace(type=2, mod_r=1), None):
        battery["info"] = info
        assert entity.available
    coordinator.last_update_success = False
    assert not entity.available

    with _at(_TUESDAY):
        assert _values([description], "bat-1", coordinator) == [0]


def test_time_of_use_schedule_is_shown_only_when_the_gateway_reports_it():
    coordinator = FakeCoordinator()
    battery = coordinator.data[BATTERY_IDENTIFIER]["bat-1"]
    for unread in ({}, {"time_of_use": None}):
        battery.pop("time_of_use", None)
        battery.update(unread)
        assert _battery_descriptions(coordinator, "time_of_use_schedule_today") == []

    # A registered sensor stays while the plan cannot be read, and shows nothing.
    coordinator.entity_registry.register("sensor", "solplanet_battery_bat-1_time_of_use_schedule_today")
    (description,) = _battery_descriptions(coordinator, "time_of_use_schedule_today")
    entity = sensor.SolplanetSensor(description, "bat-1", coordinator)
    assert entity.native_value is None
    assert entity.extra_state_attributes is None


def test_line_voltages_are_shown_only_when_the_inverter_reports_them():
    coordinator = FakeCoordinator()
    assert _inverter_descriptions(coordinator, "ac_line_voltage") == []

    coordinator.data[INVERTER_IDENTIFIER]["inv-1"]["data"].vll = [3933, 3942, 3950]
    found = _inverter_descriptions(coordinator, "ac_line_voltage")
    assert [(d.translation_placeholders, d.key) for d in found] == [
        ({"phases": phases}, f"inv-1_vll_{i}") for i, phases in enumerate(("RS", "RT", "ST"))
    ]
    assert all(d.entity_category is sensor.EntityCategory.DIAGNOSTIC for d in found)
    assert _values(found, "inv-1", coordinator) == pytest.approx([393.3, 394.2, 395.0])
    for description in found:
        assert description.entity_registry_enabled_default
        assert description.native_unit_of_measurement == "V"

    # A registered sensor stays when the inverter is asleep and reports nothing.
    coordinator.data[INVERTER_IDENTIFIER]["inv-1"]["data"] = None
    assert _inverter_descriptions(coordinator, "ac_line_voltage") == []
    coordinator.entity_registry.register("sensor", "solplanet_inv-1_vll_1")
    assert [d.key for d in _inverter_descriptions(coordinator, "ac_line_voltage")] == ["inv-1_vll_1"]
    assert _values(found[1:2], "inv-1", coordinator) == [None]


def test_battery_power_limits_are_shown_only_when_the_battery_reports_them():
    coordinator = FakeCoordinator()
    keys = ("max_charge_power", "max_discharge_power")
    assert _battery_descriptions(coordinator, *keys) == []

    info = coordinator.data[BATTERY_IDENTIFIER]["bat-1"]["info"]
    info.charge_max_p, info.discharge_max_p = 3000, 12000
    found = _battery_descriptions(coordinator, *keys)
    assert [d.translation_key for d in found] == list(keys)
    assert _values(found, "bat-1", coordinator) == [3000, 12000]
    assert all(d.entity_category is sensor.EntityCategory.DIAGNOSTIC for d in found)


async def test_schedule_today_rolls_over_at_local_midnight_and_removes_listener(hass):
    coordinator = FakeCoordinator()
    coordinator.data[BATTERY_IDENTIFIER]["bat-1"]["time_of_use"] = {"Mon": _TIME_OF_USE_WEEK["Mon"]}
    for key in ("custom_schedule_today", "time_of_use_schedule_today", "sample_time"):
        (description,) = _battery_descriptions(coordinator, key)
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
            if key != "sample_time":
                on_remove.assert_called_once_with(remove)
                assert track.call_args.kwargs == {"hour": 0, "minute": 0, "second": 0}
                assert is_callback(track.call_args.args[1])
                with _at(_TUESDAY):
                    track.call_args.args[1](_TUESDAY)
                assert entity.native_value is None
                write.assert_called_once()
            else:
                track.assert_not_called()
