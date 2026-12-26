"""Tests for the Solplanet sensor catalog and platform setup."""

from __future__ import annotations

from copy import deepcopy
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from homeassistant.util import dt as dt_util

from custom_components.solplanet import sensor
from custom_components.solplanet.client import GetInverterDataResponse, GetMeterDataResponse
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
    assert len(live) == 11 + 6 + 6 + 6
    assert sum(item.key.startswith("inv-1_mppt_power") for item in live) == 2

    coordinator.data[INVERTER_IDENTIFIER]["inv-1"]["data"] = None
    sleeping = sensor.create_inverter_entities_description(coordinator, "inv-1")
    assert len(sleeping) == 17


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
    assert len(legacy) == 8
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


async def _setup_sensor_platform(coordinator, *, inverter_listener: bool = True):
    callbacks = []
    added = []

    def connect(_hass, _signal, callback):
        callbacks.append(callback)
        return lambda: None

    def add_entities(entities):
        added.extend(list(entities))

    entry = FakeEntry(coordinator)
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
