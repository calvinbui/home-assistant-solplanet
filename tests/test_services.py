"""Tests for Solplanet service target resolution and handlers."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

import probatio
import pytest
import yaml
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError

from custom_components.solplanet import services
from custom_components.solplanet.client import BatterySchedule, BatteryWorkModes, ScheduleSlot
from custom_components.solplanet.const import (
    DOMAIN,
)
from tests.helpers import TIME_OF_USE_PERIODS, TIME_OF_USE_RAW_PERIODS, FakeCoordinator


class FakeServiceRegistry:
    """Capture Home Assistant service registrations."""

    def __init__(self) -> None:
        self.handlers: dict[str, object] = {}
        self.schemas: dict[str, probatio.Schema] = {}

    def async_register(self, domain, name, handler, *, schema) -> None:
        assert domain == DOMAIN
        self.handlers[name] = handler
        self.schemas[name] = schema


def _call(**data):
    return SimpleNamespace(data=data)


def _device(*identifiers, entry_id="entry-1"):
    return SimpleNamespace(identifiers=identifiers, config_entry_id=entry_id)


def _assert_translated_exception(
    error: HomeAssistantError,
    key: str,
    placeholders: dict[str, str] | None = None,
) -> None:
    """Assert an exception references the Solplanet translation catalog."""
    assert error.translation_domain == DOMAIN
    assert error.translation_key == key
    assert error.translation_placeholders == placeholders


def test_build_target_extracts_only_supported_target_fields() -> None:
    """Merged service target fields are copied from call data."""
    assert services._build_target(_call(value=1)) == {}
    assert services._build_target(_call(entity_id="sensor.one", value=1)) == {"entity_id": "sensor.one"}
    assert services._build_target(_call(device_id=["one"], entity_id=["sensor.one"])) == {
        "entity_id": ["sensor.one"],
        "device_id": ["one"],
    }


def _hybrid(coordinator: FakeCoordinator, *serials: str) -> FakeCoordinator:
    """List the inverter of each battery: a battery is stored under its inverter's serial."""
    for serial in serials or ("bat-1",):
        coordinator.data["inverter"][serial] = {}
        coordinator.data["battery"].setdefault(serial, {})
    return coordinator


async def _setup_services(coordinator: FakeCoordinator | object | None = None):
    registry = FakeServiceRegistry()
    coordinator = coordinator or _hybrid(FakeCoordinator())
    coordinator.api = SimpleNamespace(version="v2")
    entry = SimpleNamespace(entry_id="entry-1", runtime_data=SimpleNamespace(coordinator=coordinator))
    devices = {
        "battery-device": _device((DOMAIN, "battery_bat-1")),
        "meter-device": _device((DOMAIN, "meter_meter-1")),
        "stale-battery": _device((DOMAIN, "battery_missing")),
        "stale-meter": _device((DOMAIN, "meter_missing")),
        "other-battery": _device((DOMAIN, "battery_bat-1"), entry_id="entry-2"),
        "second-local-battery": _device((DOMAIN, "battery_bat-2")),
        "other-meter": _device((DOMAIN, "meter_meter-1"), entry_id="entry-2"),
    }
    hass = SimpleNamespace(
        services=registry,
        data={services.dr.DATA_REGISTRY: SimpleNamespace(async_get=devices.get)},
        config_entries=SimpleNamespace(async_loaded_entries=Mock(return_value=[entry])),
    )
    services.async_setup_services(hass)
    assert set(registry.handlers) == {
        "set_schedule_slots",
        "replace_schedule_day",
        "replace_time_of_use_day",
        "set_battery_config",
        "clear_schedule",
        "set_meter_limit_power",
        "set_meter_limit_current",
        "set_meter_zero_power",
        "disable_meter_power_limit",
        "set_compatibility_meter_power_limit",
    }
    return hass, registry, coordinator


_TIME_OF_USE_FIELDS = {"day": ["Tus"], "energy_pattern": "battery_first", "periods": TIME_OF_USE_PERIODS}


def _schedule_call(**overrides):
    data = {
        "device_id": "battery-device",
        "day": "Mon",
        "start_hour": 3,
        "start_minute": 0,
        "duration": 1,
        "mode": "charge",
    }
    data.update(overrides)
    return _call(**data)


@pytest.mark.parametrize(
    ("action", "device", "method", "fields"),
    [
        ("set_battery_config", "battery", "set_battery_config", {"soc_max": 95}),
        ("clear_schedule", "battery", "modify_battery_schedule", {"day": "Mon"}),
        ("set_schedule_slots", "battery", "modify_battery_schedule", _schedule_call().data),
        ("replace_schedule_day", "battery", "replace_battery_schedule_day", {"day": "Mon", "slots": []}),
        ("replace_time_of_use_day", "battery", "replace_time_of_use_day", _TIME_OF_USE_FIELDS),
        ("disable_meter_power_limit", "meter", "set_meter_power_limit", {}),
    ],
)
async def test_unloaded_target_blocks_every_write(action, device, method, fields) -> None:
    """The second device belongs to an unloaded entry, even though its serial matches the first."""
    _, registry, coordinator = await _setup_services()
    with pytest.raises(ServiceValidationError) as exc_info:
        await registry.handlers[action](
            _call(**(fields | {"device_id": [f"{device}-device", f"other-{device}"]}))
        )
    assert exc_info.value.translation_key == f"{device}_coordinator_not_found"
    getattr(coordinator, method).assert_not_awaited()


async def test_entity_and_device_targets_are_checked_and_deduplicated() -> None:
    _, registry, coordinator = await _setup_services()
    handler = registry.handlers["set_battery_config"]
    entities = {
        "sensor.battery": SimpleNamespace(device_id="battery-device"),
        "sensor.orphan": SimpleNamespace(device_id=None),
    }
    with patch.object(services.er, "async_get", return_value=SimpleNamespace(async_get=entities.get)):
        for target in (
            {"entity_id": ["sensor.battery", "sensor.orphan"]},
            {"entity_id": ["sensor.battery", "sensor.unknown"]},
            {"device_id": ["battery-device", "meter-device"]},
            {"device_id": ["battery-device", "removed-device"]},
        ):
            with pytest.raises(ServiceValidationError) as exc_info:
                await handler(_call(soc_max=95, **target))
            assert exc_info.value.translation_key == "invalid_action_target"
        coordinator.set_battery_config.assert_not_awaited()
        await handler(_call(soc_max=95, entity_id="sensor.battery", device_id=["battery-device"]))
        coordinator.set_battery_config.assert_awaited_once()


async def test_validate_all_meter_gateways_before_writing() -> None:
    hass, registry, first = await _setup_services()
    second = FakeCoordinator()
    second.api = SimpleNamespace(version="v2")
    hass.config_entries.async_loaded_entries.return_value.append(
        SimpleNamespace(entry_id="entry-2", runtime_data=SimpleNamespace(coordinator=second))
    )
    handler = registry.handlers["set_meter_limit_power"]
    call = _power_call(device_id=["meter-device", "other-meter"])
    second.get_max_inverter_rate_w = Mock(return_value=1000)
    with pytest.raises(ServiceValidationError) as exc_info:
        await handler(call)
    assert exc_info.value.translation_key == "target_exceeds_rated_power"
    first.set_meter_power_limit.assert_not_awaited()
    second.set_meter_power_limit.assert_not_awaited()
    second.get_max_inverter_rate_w.return_value = 5000
    await handler(call)
    first.set_meter_power_limit.assert_awaited_once()
    second.set_meter_power_limit.assert_awaited_once()


async def test_append_targets_the_shared_schedule_only_once() -> None:
    _, registry, coordinator = await _setup_services()
    _hybrid(coordinator, "bat-2")
    await registry.handlers["set_schedule_slots"](
        _schedule_call(device_id=["battery-device", "second-local-battery"])
    )
    coordinator.modify_battery_schedule.assert_awaited_once()


@pytest.mark.parametrize(
    ("action", "method", "fields"),
    [
        ("set_schedule_slots", "modify_battery_schedule", _schedule_call().data),
        ("clear_schedule", "modify_battery_schedule", {"day": "Mon"}),
        ("replace_schedule_day", "replace_battery_schedule_day", {"day": "Mon", "slots": []}),
        ("replace_time_of_use_day", "replace_time_of_use_day", _TIME_OF_USE_FIELDS),
    ],
)
@pytest.mark.parametrize(
    "targets",
    [["battery-device", "second-local-battery"], ["second-local-battery", "battery-device"]],
    ids=["stale-last", "stale-first"],
)
async def test_schedule_action_is_refused_if_any_battery_on_the_gateway_is_stale(
    action: str, method: str, fields: dict, targets: list[str]
) -> None:
    """One write goes to each gateway, so the stale battery must be caught before one is picked."""
    _, registry, coordinator = await _setup_services()
    # The second battery's inverter is kept from an earlier inventory.
    _hybrid(coordinator, "bat-2")
    coordinator.unlisted_device_ids["inverter"] = {"bat-2"}

    with pytest.raises(ServiceValidationError) as exc_info:
        await registry.handlers[action](_call(**(fields | {"device_id": targets})))

    _assert_translated_exception(exc_info.value, "device_not_reported", {"serial": "bat-2"})
    getattr(coordinator, method).assert_not_awaited()
    coordinator.async_request_recovery_refresh.assert_called_once_with()


async def test_replace_schedule_checks_every_rating_before_writing() -> None:
    hass, registry, first = await _setup_services()
    second = _hybrid(FakeCoordinator())
    second.get_max_inverter_rate_w = Mock(return_value=1000)
    hass.config_entries.async_loaded_entries.return_value.append(
        SimpleNamespace(entry_id="entry-2", runtime_data=SimpleNamespace(coordinator=second))
    )
    with pytest.raises(ServiceValidationError) as exc_info:
        await registry.handlers["replace_schedule_day"](
            _call(device_id=["battery-device", "other-battery"], day="Mon", slots=[], pin=2000)
        )
    assert exc_info.value.translation_key == "target_exceeds_rated_power"
    first.replace_battery_schedule_day.assert_not_awaited()
    second.replace_battery_schedule_day.assert_not_awaited()


@pytest.mark.parametrize(
    ("version", "meter", "error"),
    [
        ("v1", {}, "meter_power_limit_unsupported_v1"),
        ("v2", {"is_submeter": True}, "invalid_action_target"),
        ("v2", {"app_info": {}}, "invalid_action_target"),
        # A former main meter keeps its cached reading; only its recorded role counts.
        ("v2", {"app_info": {}, "app_role": "sub", "app_data": {"power": 1}}, "invalid_action_target"),
    ],
)
async def test_meter_actions_reject_unsupported_targets(version, meter, error) -> None:
    _, registry, coordinator = await _setup_services()
    coordinator.api.version = version
    coordinator.data["meter"]["meter-1"] = meter
    with pytest.raises(ServiceValidationError) as exc_info:
        await registry.handlers["disable_meter_power_limit"](_call(device_id="meter-device"))
    assert exc_info.value.translation_key == error
    coordinator.set_meter_power_limit.assert_not_awaited()


async def test_replace_schedule_day_validates_and_forwards_slots_and_power() -> None:
    """Replacement validates the complete day and forwards optional power values."""
    _hass, registry, coordinator = await _setup_services()
    handler = registry.handlers["replace_schedule_day"]
    call = _call(
        device_id="battery-device",
        day="Mon",
        slots=[
            {
                "start_hour": 3,
                "start_minute": 0,
                "duration": 1,
                "mode": "charge",
            },
            {
                "start_hour": 8,
                "start_minute": 30,
                "duration": 2,
                "mode": "discharge",
            },
        ],
        pin=2500,
        pout=3000,
    )

    await handler(call)

    coordinator.replace_battery_schedule_day.assert_awaited_once_with(
        "bat-1",
        "Mon",
        [ScheduleSlot(3, 0, 1, "charge"), ScheduleSlot(8, 30, 2, "discharge")],
        pin=2500,
        pout=3000,
    )


async def test_replace_time_of_use_day_encodes_the_readable_periods_and_forwards_them() -> None:
    _hass, registry, coordinator = await _setup_services()

    await registry.handlers["replace_time_of_use_day"](
        _call(device_id="battery-device", **_TIME_OF_USE_FIELDS)
    )

    plan = {"plan": TIME_OF_USE_RAW_PERIODS, "mode": 1}
    coordinator.replace_time_of_use_day.assert_awaited_once_with("bat-1", "Tus", plan)

    # Several days get the same periods, one verified write per day.
    coordinator.replace_time_of_use_day.reset_mock()
    await registry.handlers["replace_time_of_use_day"](
        _call(device_id="battery-device", **(_TIME_OF_USE_FIELDS | {"day": ["Sat", "Sun"]}))
    )
    assert coordinator.replace_time_of_use_day.await_args_list == [
        call("bat-1", "Sat", plan),
        call("bat-1", "Sun", plan),
    ]


@pytest.mark.parametrize(
    ("period", "field", "error"),
    [
        (0, "end", "invalid_schedule"),
        (1, "power_w", "target_exceeds_rated_power"),
        (0, "grid_charge_power_w", "target_exceeds_rated_power"),
    ],
)
async def test_replace_time_of_use_day_writes_nothing_when_the_day_is_refused(
    period: int, field: str, error: str
) -> None:
    """A gap in the day and a power above the inverter rating are both caught before the write."""
    _hass, registry, coordinator = await _setup_services()
    coordinator.get_max_inverter_rate_w = Mock(return_value=2000)
    periods = [dict(item) for item in TIME_OF_USE_PERIODS]
    periods[period][field] = "06:00" if field == "end" else 2001

    with pytest.raises(ServiceValidationError) as exc_info:
        await registry.handlers["replace_time_of_use_day"](
            _call(device_id="battery-device", **(_TIME_OF_USE_FIELDS | {"periods": periods}))
        )

    assert exc_info.value.translation_key == error
    coordinator.replace_time_of_use_day.assert_not_awaited()


async def test_replace_time_of_use_day_schema_accepts_sensor_periods_and_rejects_unsafe_values() -> None:
    _hass, registry, _coordinator = await _setup_services()
    schema = registry.schemas["replace_time_of_use_day"]
    assert schema(_TIME_OF_USE_FIELDS) == _TIME_OF_USE_FIELDS
    assert schema(_TIME_OF_USE_FIELDS | {"day": "Tus"}) == _TIME_OF_USE_FIELDS

    for field, value in (
        ("start", "7:00"),
        ("start", "24:00"),
        ("end", "24:30"),
        ("power_w", -1),
        ("power_w", 1000.5),
        ("target_soc", 101),
        ("grid_charge", "yes"),
        ("grid_charge_power_w", -1),
        ("unknown", 1),
    ):
        periods = [TIME_OF_USE_PERIODS[0] | {field: value}, TIME_OF_USE_PERIODS[1]]
        with pytest.raises(probatio.Invalid):
            schema(_TIME_OF_USE_FIELDS | {"periods": periods})
    for field, value in (
        ("day", "Tue"),
        ("day", []),
        ("day", ["Mon", "Tue"]),
        ("energy_pattern", "grid_first"),
    ):
        with pytest.raises(probatio.Invalid):
            schema(_TIME_OF_USE_FIELDS | {field: value})


@pytest.mark.parametrize("power_field", ["pin", "pout"])
async def test_replace_schedule_day_rejects_power_above_inverter_rating(
    power_field: str,
) -> None:
    """Optional schedule power values cannot exceed the inverter rating."""
    _hass, registry, coordinator = await _setup_services()
    coordinator.get_max_inverter_rate_w = Mock(return_value=2000)
    call = _call(
        device_id="battery-device",
        day="Mon",
        slots=[],
        **{power_field: 2100},
    )

    with pytest.raises(ServiceValidationError) as exc_info:
        await registry.handlers["replace_schedule_day"](call)

    _assert_translated_exception(
        exc_info.value,
        "target_exceeds_rated_power",
        {"max_rate": "2000"},
    )
    coordinator.replace_battery_schedule_day.assert_not_awaited()


async def test_replace_schedule_day_rejects_overlaps_without_writing() -> None:
    """Overlapping or invalid replacement slots fail before a device write."""
    _hass, registry, coordinator = await _setup_services()
    handler = registry.handlers["replace_schedule_day"]
    call = _call(
        device_id="battery-device",
        day="Mon",
        slots=[
            {
                "start_hour": 8,
                "start_minute": 0,
                "duration": 2,
                "mode": "charge",
            },
            {
                "start_hour": 9,
                "start_minute": 30,
                "duration": 1,
                "mode": "discharge",
            },
        ],
    )

    with pytest.raises(ServiceValidationError) as exc_info:
        await handler(call)

    _assert_translated_exception(
        exc_info.value,
        "invalid_schedule",
        {"error": ("Slot 08:00 - 10:00 (charge) overlaps with 09:30 - 10:30 (discharge)")},
    )
    coordinator.replace_battery_schedule_day.assert_not_awaited()


async def test_replace_schedule_day_schema_rejects_unsafe_values() -> None:
    """The service schema bounds slot and power values and rejects fractional inputs."""
    _hass, registry, _coordinator = await _setup_services()
    schema = registry.schemas["replace_schedule_day"]
    base = {
        "day": "Mon",
        "slots": [
            {
                "start_hour": 8,
                "start_minute": 0,
                "duration": 1,
                "mode": "charge",
            }
        ],
    }
    assert schema({**base, "pin": 150})["pin"] == 150
    with pytest.raises(probatio.Invalid):
        schema({**base, "pin": 10001})
    with pytest.raises(probatio.Invalid):
        schema({**base, "slots": [{**base["slots"][0], "start_hour": 8.5}]})
    with pytest.raises(probatio.Invalid):
        schema({**base, "slots": [{**base["slots"][0], "start_minute": 15}]})
    with pytest.raises(probatio.Invalid):
        schema({**base, "slots": [{**base["slots"][0], "start_minute": 0.5}]})
    with pytest.raises(probatio.Invalid):
        schema({**base, "slots": base["slots"] * 7})
    coerced = schema({**base, "slots": [{**base["slots"][0], "start_hour": 8.0, "duration": "2"}]})
    assert coerced["slots"][0]["start_hour"] == 8
    assert coerced["slots"][0]["duration"] == 2
    for invalid in (True, "eight", None):
        with pytest.raises(probatio.Invalid):
            schema({**base, "slots": [{**base["slots"][0], "start_hour": invalid}]})


async def test_replace_schedule_day_rejects_unknown_targets() -> None:
    """Replacement fails before a write when no battery target matches."""
    _hass, registry, coordinator = await _setup_services()
    handler = registry.handlers["replace_schedule_day"]
    call = _call(device_id="battery-device", day="Mon", slots=[])

    with pytest.raises(ServiceValidationError) as exc_info:
        await handler(_call(day="Mon", slots=[]))
    _assert_translated_exception(exc_info.value, "no_valid_battery_targets")

    with pytest.raises(ServiceValidationError) as exc_info:
        await handler(_call(**(call.data | {"device_id": "stale-battery"})))
    _assert_translated_exception(
        exc_info.value,
        "battery_coordinator_not_found",
        {"identifiers": "missing"},
    )
    coordinator.replace_battery_schedule_day.assert_not_awaited()


async def test_set_schedule_slots_appends_to_the_fresh_schedule_and_validates() -> None:
    """A slot is appended to the freshly read day, and invalid results are rejected."""
    _hass, registry, coordinator = await _setup_services()
    handler = registry.handlers["set_schedule_slots"]

    with pytest.raises(ServiceValidationError) as exc_info:
        await handler(_schedule_call(device_id=[]))
    _assert_translated_exception(exc_info.value, "no_valid_battery_targets")

    with pytest.raises(ServiceValidationError) as exc_info:
        await handler(_schedule_call(device_id="stale-battery"))
    _assert_translated_exception(
        exc_info.value,
        "battery_coordinator_not_found",
        {"identifiers": "missing"},
    )

    await handler(_schedule_call())
    coordinator.modify_battery_schedule.assert_awaited_once()
    isn, add_slot = coordinator.modify_battery_schedule.await_args.args
    assert isn == "bat-1"

    # The handler never reads the cached schedule: the modifier works on whatever
    # the coordinator read from the inverter just before writing.
    existing = ScheduleSlot(1, 0, 1, "charge")
    fresh = {day: [] for day in BatterySchedule.DAYS} | {"Mon": [existing]}
    updated = add_slot(fresh)
    assert updated["Mon"] == [existing, ScheduleSlot(3, 0, 1, "charge")]
    assert updated["Tus"] == []
    assert fresh["Mon"] == [existing]

    with pytest.raises(ServiceValidationError) as exc_info:
        add_slot(fresh | {"Mon": [ScheduleSlot(3, 0, 2, "discharge")]})
    assert exc_info.value.translation_placeholders is not None
    assert "overlaps" in exc_info.value.translation_placeholders["error"]
    _assert_translated_exception(
        exc_info.value,
        "invalid_schedule",
        exc_info.value.translation_placeholders,
    )

    with pytest.raises(ServiceValidationError) as exc_info:
        add_slot(fresh | {"Mon": [ScheduleSlot(index + 10, 0, 1, "charge") for index in range(6)]})
    _assert_translated_exception(exc_info.value, "schedule_slot_limit")

    failure = HomeAssistantError("offline")
    coordinator.modify_battery_schedule.side_effect = failure
    with pytest.raises(HomeAssistantError) as exc_info:
        await handler(_schedule_call())
    assert exc_info.value is failure


async def test_clear_schedule_handles_day_all_missing_and_unmatched_targets() -> None:
    """Schedule clearing can reset one day or all days and reports invalid targets."""
    _hass, registry, coordinator = await _setup_services()
    handler = registry.handlers["clear_schedule"]

    with pytest.raises(ServiceValidationError) as exc_info:
        await handler(_call(day="Mon"))
    _assert_translated_exception(exc_info.value, "no_valid_battery_targets")

    with pytest.raises(ServiceValidationError) as exc_info:
        await handler(_call(device_id="stale-battery", day="Mon"))
    _assert_translated_exception(
        exc_info.value,
        "battery_coordinator_not_found",
        {"identifiers": "missing"},
    )

    monday = ScheduleSlot(1, 0, 1, "charge")
    friday = ScheduleSlot(18, 30, 2, "discharge")
    fresh = {day: [] for day in BatterySchedule.DAYS} | {"Mon": [monday], "Fri": [friday]}
    await handler(_call(device_id="battery-device", day="Mon"))
    clear_monday = coordinator.modify_battery_schedule.await_args.args[1]
    await handler(_call(device_id="battery-device", day="all"))
    clear_all = coordinator.modify_battery_schedule.await_args.args[1]

    # Clearing one day keeps the other days the inverter currently holds.
    assert clear_monday(fresh) == fresh | {"Mon": []}
    assert clear_all(fresh) == {day: [] for day in BatterySchedule.DAYS}
    assert fresh["Mon"] == [monday]


def _power_call(**overrides):
    data = {
        "device_id": "meter-device",
        "abs": 1,
        "limitType": 0,
        "target": 3000,
        "powerDiff": 100,
        "lostTime": 10,
        "lostPowerMax": 4000,
    }
    data.update(overrides)
    return _call(**data)


async def test_meter_power_handler_builds_absolute_and_percent_payloads() -> None:
    """Power limiting builds the two vendor payload variants."""
    _hass, registry, coordinator = await _setup_services()
    handler = registry.handlers["set_meter_limit_power"]
    await handler(_power_call())
    assert coordinator.set_meter_power_limit.await_args.args[0] == {
        "regulate": 10,
        "ctrlType": 0,
        "abs": 1,
        "limitType": 0,
        "lostTime": 10,
        "lostPowerMax": 4000,
        "powerDiff": 100,
        "target": 3000,
    }
    await handler(_power_call(limitType=1, target=None, targetPer=75))
    assert coordinator.set_meter_power_limit.await_args.args[0]["targetPer"] == 75

    with pytest.raises(ServiceValidationError) as exc_info:
        await handler(_power_call(target=None))
    _assert_translated_exception(exc_info.value, "absolute_power_target_required")
    with pytest.raises(ServiceValidationError) as exc_info:
        await handler(_power_call(limitType=1, target=None))
    _assert_translated_exception(exc_info.value, "percentage_power_target_required")
    with pytest.raises(ServiceValidationError) as exc_info:
        await handler(_power_call(target=5001))
    _assert_translated_exception(
        exc_info.value,
        "target_exceeds_rated_power",
        {"max_rate": "5000"},
    )
    with pytest.raises(ServiceValidationError) as exc_info:
        await handler(_power_call(lostPowerMax=5001))
    _assert_translated_exception(
        exc_info.value,
        "lost_power_exceeds_rated_power",
        {"max_rate": "5000"},
    )


async def test_retained_meter_cannot_write_to_its_replacement() -> None:
    _, registry, coordinator = await _setup_services()
    handler = registry.handlers["set_meter_limit_power"]
    coordinator.data["meter"]["missing"] = {"app_info": {}, "app_role": "main", "app_data": {}}
    coordinator.unlisted_device_ids["meter"] = {"missing"}

    with pytest.raises(ServiceValidationError) as exc_info:
        await handler(_power_call(device_id=["meter-device", "stale-meter"]))
    _assert_translated_exception(exc_info.value, "device_not_reported", {"serial": "missing"})
    coordinator.set_meter_power_limit.assert_not_awaited()
    coordinator.async_request_recovery_refresh.assert_called_once_with()

    await handler(_power_call(device_id="meter-device"))
    coordinator.set_meter_power_limit.assert_awaited_once()


async def test_meter_power_rate_limit_and_target_failures() -> None:
    """Rated-power validation uses the inverter rating and reports unresolved meters."""
    _hass, registry, coordinator = await _setup_services()
    handler = registry.handlers["set_meter_limit_power"]
    coordinator.get_max_inverter_rate_w = Mock(return_value=10000)

    await handler(_power_call(target=9999, lostPowerMax=9999))
    with pytest.raises(ServiceValidationError) as exc_info:
        await handler(_power_call(target=10001, lostPowerMax=1))
    _assert_translated_exception(
        exc_info.value,
        "target_exceeds_rated_power",
        {"max_rate": "10000"},
    )

    with pytest.raises(ServiceValidationError) as exc_info:
        await handler(_power_call(device_id=[]))
    _assert_translated_exception(exc_info.value, "no_valid_meter_targets")
    with pytest.raises(ServiceValidationError) as exc_info:
        await handler(_power_call(device_id="stale-meter"))
    _assert_translated_exception(
        exc_info.value,
        "meter_coordinator_not_found",
        {"identifiers": "missing"},
    )


async def test_current_zero_and_disable_meter_handlers() -> None:
    """Current, zero-power and disable services validate and forward exact payloads."""
    _hass, registry, coordinator = await _setup_services()
    current = registry.handlers["set_meter_limit_current"]
    with pytest.raises(ServiceValidationError) as exc_info:
        await current(
            _call(
                device_id="meter-device",
                lostTime=10,
                lostCurrMax=11,
                maxOutCurr=10,
                maxInCurr=9,
                currDiff=1,
            )
        )
    _assert_translated_exception(
        exc_info.value,
        "lost_current_exceeds_output_current",
    )
    await current(
        _call(
            device_id="meter-device",
            lostTime="10",
            lostCurrMax="8",
            maxOutCurr="10",
            maxInCurr="9",
            currDiff="1",
        )
    )
    assert coordinator.set_meter_power_limit.await_args.args[0] == {
        "regulate": 10,
        "ctrlType": 1,
        "failSafe": 1,
        "usageType": 0,
        "lostTime": 10,
        "lostCurrMax": 8,
        "maxOutCurr": 10,
        "maxInCurr": 9,
        "currDiff": 1,
    }

    await registry.handlers["set_meter_zero_power"](_call(device_id="meter-device", lostTime="15"))
    assert coordinator.set_meter_power_limit.await_args.args[0] == {
        "regulate": 10,
        "ctrlType": 2,
        "lostTime": 15,
    }

    await registry.handlers["disable_meter_power_limit"](_call(device_id="meter-device"))
    assert coordinator.set_meter_power_limit.await_args.args[0] == {"regulate": 5}


async def test_compatibility_meter_power_handler_builds_setmeter_payload() -> None:
    """The 404 compatibility action scales percentage and maps its two toggles."""
    _hass, registry, coordinator = await _setup_services()
    await registry.handlers["set_compatibility_meter_power_limit"](
        _call(
            device_id="meter-device",
            enabled=True,
            target_percentage=5,
            fail_safe=False,
        )
    )
    coordinator.set_compatibility_meter_power_limit.assert_awaited_once_with(
        {
            "enb": 1,
            "mod": 1,
            "regulate": 10,
            "power_limit_mode": 0,
            "com_interruption_enable_g100": 0,
            "billing_method": 0,
            "offset": 0,
            "target": 500,
            "abs": 0,
        },
        sn="meter-1",
    )

    await registry.handlers["set_compatibility_meter_power_limit"](
        _call(
            device_id="meter-device",
            enabled=False,
            target_percentage=-0.5,
            fail_safe=True,
        )
    )
    payload = coordinator.set_compatibility_meter_power_limit.await_args.args[0]
    assert payload["regulate"] == 5
    assert payload["target"] == -50
    assert payload["com_interruption_enable_g100"] == 1


async def test_set_battery_config_forwards_mode_and_limits() -> None:
    """The combined service resolves the mode by name and writes once per battery."""
    _hass, registry, coordinator = await _setup_services()
    handler = registry.handlers["set_battery_config"]
    call = _call(device_id="battery-device", mode="Reserve power mode", soc_min=10, soc_max=95)

    await handler(call)

    coordinator.set_battery_config.assert_awaited_once_with(
        "bat-1",
        mode=BatteryWorkModes.by_name("Reserve power mode"),
        soc_min=10,
        soc_max=95,
    )


async def test_set_battery_config_validates_before_writing() -> None:
    """Empty requests, inverted limits and unknown targets never reach the gateway."""
    _hass, registry, coordinator = await _setup_services()
    handler = registry.handlers["set_battery_config"]

    with pytest.raises(ServiceValidationError) as exc_info:
        await handler(_call(device_id="battery-device"))
    _assert_translated_exception(exc_info.value, "battery_config_empty")

    with pytest.raises(ServiceValidationError) as exc_info:
        await handler(_call(device_id="battery-device", soc_min=90, soc_max=90))
    _assert_translated_exception(
        exc_info.value, "battery_soc_range_invalid", {"soc_min": "90", "soc_max": "90"}
    )

    with pytest.raises(ServiceValidationError) as exc_info:
        await handler(_call(soc_max=95))
    _assert_translated_exception(exc_info.value, "no_valid_battery_targets")

    with pytest.raises(ServiceValidationError) as exc_info:
        await handler(_call(device_id="stale-battery", soc_max=95))
    _assert_translated_exception(exc_info.value, "battery_coordinator_not_found", {"identifiers": "missing"})
    coordinator.set_battery_config.assert_not_awaited()


async def test_set_battery_config_schema_bounds() -> None:
    """The schema accepts known modes and bounded integer SOC values only."""
    _hass, registry, _coordinator = await _setup_services()
    schema = registry.schemas["set_battery_config"]
    assert schema({"mode": "Custom mode", "soc_max": "95"})["soc_max"] == 95
    for invalid in ({"mode": "Turbo"}, {"soc_min": 4}, {"soc_max": 101}, {"soc_max": 9}):
        with pytest.raises(probatio.Invalid):
            schema(invalid)


def test_set_battery_config_mode_options_match_work_modes() -> None:
    """The action's mode selector offers exactly the known battery work modes."""
    services_yaml = Path(services.__file__).with_name("services.yaml")
    definition = yaml.safe_load(services_yaml.read_text(encoding="utf-8"))
    options = definition["set_battery_config"]["fields"]["mode"]["selector"]["select"]["options"]
    assert options == BatteryWorkModes.names()
