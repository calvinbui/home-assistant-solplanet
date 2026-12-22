"""Tests for Solplanet polling coordinators."""

import asyncio
import logging
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock, call, patch

import pytest
from aiohttp import ClientResponseError
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.update_coordinator import UpdateFailed
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import MockConfigEntry, async_fire_time_changed

from custom_components.solplanet.client import (
    BatteryConfigNotAppliedError,
    BatterySchedule,
    BatteryWorkMode,
    GetBatteryInfoResponse,
    GetInverterDataResponse,
    GetInverterInfoItemResponse,
    GetMeterDataResponse,
    InvalidBatterySocRangeError,
    ScheduleSlot,
    SolplanetApiV2,
)
from custom_components.solplanet.const import (
    BATTERY_IDENTIFIER,
    CONF_MODBUS_TELEMETRY_FALLBACKS,
    DOMAIN,
    DONGLE_IDENTIFIER,
    INVERTER_IDENTIFIER,
    METER_IDENTIFIER,
)
from custom_components.solplanet.coordinator import (
    FAILED_UPDATE_INTERVAL,
    RECOVERY_REFRESH_COOLDOWN,
    SolplanetBatteryUpdateCoordinator,
    SolplanetDataUpdateCoordinator,
    SolplanetDongleUpdateCoordinator,
    SolplanetInverterUpdateCoordinator,
    SolplanetMetadataUpdateCoordinator,
    SolplanetMeterUpdateCoordinator,
    SolplanetRuntimeData,
    _is_enabled,
    _legacy_meter_payload_looks_valid,
    validate_meter_write_target,
)
from custom_components.solplanet.modbus import DataType


def _entry(*, modbus_telemetry_fallbacks: bool = False) -> MockConfigEntry:
    return MockConfigEntry(
        options={CONF_MODBUS_TELEMETRY_FALLBACKS: modbus_telemetry_fallbacks},
        domain="solplanet",
    )


def _api(version: str = "v2") -> SimpleNamespace:
    """Return an API double with the complete coordinator surface."""
    return SimpleNamespace(
        version=version,
        client=SimpleNamespace(get=AsyncMock(), post=AsyncMock()),
        get_inverter_info=AsyncMock(),
        get_inverter_data=AsyncMock(),
        get_grid_status=AsyncMock(return_value=1),
        get_line_voltages=AsyncMock(return_value=[3933, 3942, 3950]),
        get_battery_info=AsyncMock(),
        get_battery_data=AsyncMock(),
        get_meter_info=AsyncMock(),
        get_meter_data=AsyncMock(),
        get_schedule=AsyncMock(return_value={"raw": {}}),
        modbus_read_holding_registers=AsyncMock(return_value=[1]),
        modbus_read_input_registers=AsyncMock(return_value=1),
        modbus_write_single_holding_register=AsyncMock(),
        modbus_write_multiple_holding_registers=AsyncMock(),
        set_battery_config=AsyncMock(),
        set_schedule_slots=AsyncMock(),
        set_schedule_power=AsyncMock(),
        replace_time_of_use_day=AsyncMock(return_value={"periods": []}),
        set_schedule_pin=AsyncMock(),
        set_schedule_pout=AsyncMock(),
    )


def _base_coordinator(
    *, version: str = "v2"
) -> tuple[HomeAssistant, SimpleNamespace, SolplanetRuntimeData, SolplanetDataUpdateCoordinator]:
    hass = HomeAssistant("/tmp")
    api = _api(version)
    runtime = SolplanetRuntimeData(api)
    coordinator = SolplanetDataUpdateCoordinator(
        hass,
        runtime,
        _entry(),
        "test",
        timedelta(seconds=10),
    )
    runtime.metadata_coordinator = SimpleNamespace(
        async_request_refresh=AsyncMock(),
        async_request_recovery_refresh=Mock(),
        async_update_listeners=Mock(),
    )
    # A hybrid inverter and its battery share one serial, and the gateway lists it.
    runtime.data[INVERTER_IDENTIFIER] = {"bat": {}}
    return hass, api, runtime, coordinator


def _assert_translated_exception(
    error: HomeAssistantError,
    key: str,
    placeholders: dict[str, str] | None = None,
) -> None:
    """Assert an exception references the Solplanet translation catalog."""
    assert error.translation_domain == DOMAIN
    assert error.translation_key == key
    assert error.translation_placeholders == placeholders


@pytest.mark.asyncio
async def test_inverter_failure_only_marks_failed_device() -> None:
    """A failed device does not make healthy peers unavailable."""
    hass = HomeAssistant("/tmp")
    api = SimpleNamespace(get_inverter_data=AsyncMock(side_effect=[{"pac": 100}, RuntimeError("offline")]))
    runtime = SolplanetRuntimeData(api)
    runtime.data[INVERTER_IDENTIFIER] = {
        "inv-1": {"data": None},
        "inv-2": {"data": None},
    }
    coordinator = SolplanetInverterUpdateCoordinator(hass, runtime, _entry(), timedelta(seconds=10))

    await coordinator.async_refresh()

    assert coordinator.last_update_success
    assert coordinator.failed_device_ids == {"inv-2"}
    assert runtime.data[INVERTER_IDENTIFIER]["inv-1"]["data"] == {"pac": 100}
    assert runtime.data[INVERTER_IDENTIFIER]["inv-2"]["data"] is None


@pytest.mark.asyncio
async def test_single_device_failure_is_logged_once_and_once_on_recovery(caplog) -> None:
    """A device that fails while its peers update is reported once, then once when it returns."""
    hass = HomeAssistant("/tmp")
    offline = RuntimeError("offline")
    api = SimpleNamespace(
        get_inverter_data=AsyncMock(
            side_effect=[
                # inv-2 stops answering
                {"pac": 1},
                offline,
                # still failing: no second message
                {"pac": 2},
                TimeoutError(),
                # everything fails: Home Assistant reports the update instead
                offline,
                offline,
                # inv-1 is back with the update, inv-2 was already reported
                {"pac": 3},
                offline,
                # inv-2 answers again
                {"pac": 4},
                {"pac": 5},
                # nothing left to report
                {"pac": 6},
                {"pac": 7},
            ]
        )
    )
    runtime = SolplanetRuntimeData(api)
    runtime.data[INVERTER_IDENTIFIER] = {"inv-1": {"data": None}, "inv-2": {"data": None}}
    coordinator = SolplanetInverterUpdateCoordinator(hass, runtime, _entry(), timedelta(seconds=10))

    def device_messages() -> list[str]:
        return [
            record.getMessage()
            for record in caplog.records
            if record.levelno == logging.INFO and record.name == "custom_components.solplanet.coordinator"
        ]

    with (
        caplog.at_level(logging.INFO, logger="custom_components.solplanet.coordinator"),
        patch("custom_components.solplanet.coordinator.monotonic", return_value=1000.0) as clock,
    ):
        await coordinator.async_refresh()
        assert device_messages() == ["Solplanet inverter inv-2 is unavailable: offline"]

        await coordinator.async_refresh()
        assert len(device_messages()) == 1

        await coordinator.async_refresh()
        assert not coordinator.last_update_success
        assert coordinator.failed_device_ids == {"inv-1", "inv-2"}
        assert len(device_messages()) == 1

        await coordinator.async_refresh()
        assert coordinator.last_update_success
        assert coordinator.failed_device_ids == {"inv-2"}
        assert [message for message in device_messages() if "inv-1" in message] == []
        assert sum("is unavailable" in message for message in device_messages()) == 1

        # That was its third failed update beside a peer that answered, so it is asked
        # again once the retry interval has passed.
        clock.return_value += FAILED_UPDATE_INTERVAL.total_seconds()
        await coordinator.async_refresh()
        assert coordinator.failed_device_ids == set()
        assert device_messages()[-1] == "Solplanet inverter inv-2 is available again"

        await coordinator.async_refresh()
        assert sum("is available again" in message for message in device_messages()) == 1

        api.get_inverter_data.side_effect = [{"pac": 8}, offline, {"pac": 9}]
        await coordinator.async_refresh()
        assert device_messages()[-1] == "Solplanet inverter inv-2 is unavailable: offline"
        del runtime.data[INVERTER_IDENTIFIER]["inv-2"]
        await coordinator.async_refresh()
        assert sum("is available again" in message for message in device_messages()) == 1


class _ScriptedDevices:
    """Answer live requests per serial and record which serials each update asked."""

    def __init__(self, **answers: object) -> None:
        self.answers = answers
        self.asked: list[str] = []

    async def read(self, serial: str) -> object:
        self.asked.append(serial)
        answer = self.answers[serial]
        if isinstance(answer, Exception):
            raise answer
        return answer


def _scripted_poller(coordinator_class, device_type: str, devices: _ScriptedDevices):
    """Return a live poller for the scripted devices and a function that runs one update."""
    api = SimpleNamespace(version="v2", get_inverter_data=devices.read, get_battery_data=devices.read)
    runtime = SolplanetRuntimeData(api)
    runtime.data[device_type] = {serial: {"data": None} for serial in devices.answers}
    coordinator = coordinator_class(HomeAssistant("/tmp"), runtime, _entry(), timedelta(seconds=60))

    async def update() -> list[str]:
        devices.asked.clear()
        await coordinator._async_update_runtime_data()
        return list(devices.asked)

    return runtime, coordinator, update


def _device_messages(caplog) -> list[str]:
    return [
        record.getMessage()
        for record in caplog.records
        if record.levelno == logging.INFO and record.name == "custom_components.solplanet.coordinator"
    ]


RETRY_INTERVAL = FAILED_UPDATE_INTERVAL.total_seconds()
ZERO_FILLED_BATTERY = SimpleNamespace(cst=0, bst=0, vb=0, tb=0, soc=0, soh=0, cli=0, clo=0, pac=0)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("coordinator_class", "device_type", "reading"),
    [
        (SolplanetInverterUpdateCoordinator, INVERTER_IDENTIFIER, {"pac": 1}),
        (SolplanetBatteryUpdateCoordinator, BATTERY_IDENTIFIER, SimpleNamespace(soc=50)),
    ],
    ids=["inverter", "battery"],
)
async def test_device_that_keeps_failing_is_only_asked_again_every_ten_minutes(
    coordinator_class, device_type: str, reading: object, caplog
) -> None:
    """A serial the gateway no longer knows must not be requested every minute."""
    devices = _ScriptedDevices(good=reading, gone=RuntimeError("unknown serial"))
    _runtime, coordinator, update = _scripted_poller(coordinator_class, device_type, devices)

    with (
        caplog.at_level(logging.INFO, logger="custom_components.solplanet.coordinator"),
        patch("custom_components.solplanet.coordinator.monotonic", return_value=1000.0) as clock,
    ):
        for _ in range(3):
            assert await update() == ["good", "gone"]
            clock.return_value += 60

        # Backed off: not asked, not counted, still unavailable.
        for _ in range(2):
            assert await update() == ["good"]
            assert coordinator.failed_device_ids == {"gone"}
            clock.return_value += 60

        # Its one retry fails, so it waits again.
        clock.return_value += RETRY_INTERVAL
        assert await update() == ["good", "gone"]
        clock.return_value += 60
        assert await update() == ["good"]

        # The next retry answers, and it is back to every update.
        devices.answers["gone"] = reading
        clock.return_value += RETRY_INTERVAL
        assert await update() == ["good", "gone"]
        assert coordinator.failed_device_ids == set()
        clock.return_value += 60
        assert await update() == ["good", "gone"]

    source = coordinator_class.__name__.removeprefix("Solplanet").removesuffix("UpdateCoordinator").lower()
    assert _device_messages(caplog) == [
        f"Solplanet {source} gone is unavailable: unknown serial",
        f"Solplanet {source} gone is available again",
    ]
    assert coordinator._device_failure_counts == {}
    assert coordinator._device_retry_after == {}


@pytest.mark.asyncio
async def test_backed_off_inverter_stays_unavailable_when_the_last_answering_one_fails() -> None:
    """A skipped attempt is not a failure: the whole poller only counts what it asked."""
    devices = _ScriptedDevices(good={"pac": 1}, gone=RuntimeError("unknown serial"))
    _runtime, coordinator, update = _scripted_poller(
        SolplanetInverterUpdateCoordinator, INVERTER_IDENTIFIER, devices
    )
    with patch("custom_components.solplanet.coordinator.monotonic", return_value=1000.0):
        for _ in range(3):
            await update()
        assert coordinator._device_failure_counts == {"gone": 3}

        devices.answers["good"] = RuntimeError("offline")
        with pytest.raises(UpdateFailed):
            await coordinator._async_update_data()
        assert devices.asked[-1:] == ["good"]
        assert coordinator.failed_device_ids == {"good", "gone"}
        assert coordinator._device_failure_counts == {"gone": 3}
        assert coordinator._failed_update_count == 1

        # When the other inverter answers again, the backed-off one is still left alone.
        devices.answers["good"] = {"pac": 2}
        assert await update() == ["good"]
        assert coordinator.failed_device_ids == {"gone"}


@pytest.mark.asyncio
async def test_per_device_backoff_needs_another_device_to_ask() -> None:
    """When every device fails, the update fails and the whole poller backs off as before."""
    only = _ScriptedDevices(only=RuntimeError("offline"))
    _runtime, coordinator, update = _scripted_poller(
        SolplanetInverterUpdateCoordinator, INVERTER_IDENTIFIER, only
    )
    for _ in range(5):
        with pytest.raises(RuntimeError, match="offline"):
            await update()
        assert only.asked == ["only"]
    assert coordinator._device_retry_after == {}

    # A backed-off inverter is asked again once its peer has left the inventory.
    devices = _ScriptedDevices(good={"pac": 1}, gone=RuntimeError("unknown serial"))
    runtime, coordinator, update = _scripted_poller(
        SolplanetInverterUpdateCoordinator, INVERTER_IDENTIFIER, devices
    )
    with patch("custom_components.solplanet.coordinator.monotonic", return_value=1000.0):
        for _ in range(3):
            await update()
        assert await update() == ["good"]
        del runtime.data[INVERTER_IDENTIFIER]["good"]
        with pytest.raises(RuntimeError, match="unknown serial"):
            await update()
        assert devices.asked == ["gone"]

        # Nothing is remembered about a device that has left the inventory.
        runtime.data[INVERTER_IDENTIFIER] = {"good": {"data": None}}
        assert await update() == ["good"]
        assert coordinator._device_failure_counts == {}
        assert coordinator._device_retry_after == {}


@pytest.mark.asyncio
async def test_zero_filled_battery_reply_is_neither_a_failure_nor_a_recovery(caplog) -> None:
    """A battery that was failing stays unavailable through it, and is not counted against."""
    valid = SimpleNamespace(soc=50)
    devices = _ScriptedDevices(good=valid, flaky=RuntimeError("timeout"))
    _runtime, coordinator, update = _scripted_poller(
        SolplanetBatteryUpdateCoordinator, BATTERY_IDENTIFIER, devices
    )

    with (
        caplog.at_level(logging.INFO, logger="custom_components.solplanet.coordinator"),
        patch("custom_components.solplanet.coordinator.monotonic", return_value=1000.0) as clock,
    ):
        # Failure, then zeros, then valid data.
        await update()
        devices.answers["flaky"] = ZERO_FILLED_BATTERY
        await update()
        assert coordinator.failed_device_ids == {"flaky"}
        assert coordinator._device_failure_counts == {"flaky": 1}
        assert len(_device_messages(caplog)) == 1
        devices.answers["flaky"] = valid
        await update()
        assert coordinator.failed_device_ids == set()
        assert _device_messages(caplog) == [
            "Solplanet battery flaky is unavailable: timeout",
            "Solplanet battery flaky is available again",
        ]

        # A healthy battery that answers with zeros stays available.
        devices.answers["good"] = ZERO_FILLED_BATTERY
        await update()
        assert coordinator.failed_device_ids == set()
        devices.answers["good"] = valid

        # Zeros between failures neither add to the three that back a battery off nor clear them.
        for answer in (RuntimeError("timeout"), RuntimeError("timeout"), ZERO_FILLED_BATTERY):
            devices.answers["flaky"] = answer
            assert await update() == ["good", "flaky"]
        devices.answers["flaky"] = RuntimeError("timeout")
        assert await update() == ["good", "flaky"]
        assert await update() == ["good"]

        # The retry of a backed-off battery answers with zeros: still unavailable, and it waits again.
        devices.answers["flaky"] = ZERO_FILLED_BATTERY
        clock.return_value += RETRY_INTERVAL
        assert await update() == ["good", "flaky"]
        assert coordinator.failed_device_ids == {"flaky"}
        clock.return_value += 60
        assert await update() == ["good"]

        devices.answers["flaky"] = valid
        clock.return_value += RETRY_INTERVAL
        assert await update() == ["good", "flaky"]
        assert coordinator.failed_device_ids == set()
    assert _device_messages(caplog)[-1] == "Solplanet battery flaky is available again"
    assert sum("is unavailable" in message for message in _device_messages(caplog)) == 2


@pytest.mark.asyncio
async def test_inverter_backoff_after_three_full_failures_and_recovers() -> None:
    """A repeatedly unavailable endpoint backs off, then restores its cadence."""
    hass = HomeAssistant("/tmp")
    api = SimpleNamespace(get_inverter_data=AsyncMock(side_effect=RuntimeError("offline")))
    runtime = SolplanetRuntimeData(api)
    runtime.data[INVERTER_IDENTIFIER] = {"inv-1": {"data": None}}
    coordinator = SolplanetInverterUpdateCoordinator(hass, runtime, _entry(), timedelta(seconds=10))

    for _ in range(3):
        await coordinator.async_refresh()

    assert not coordinator.last_update_success
    assert coordinator.update_interval == timedelta(minutes=10)

    api.get_inverter_data.side_effect = None
    api.get_inverter_data.return_value = {"pac": 123}
    await coordinator.async_refresh()

    assert coordinator.last_update_success
    assert coordinator.update_interval == timedelta(seconds=10)


@pytest.mark.asyncio
async def test_battery_zero_filled_payloads_retain_data_and_back_off() -> None:
    """Transient zero-filled battery payloads do not overwrite good data."""
    hass = HomeAssistant("/tmp")
    zero_payload = SimpleNamespace(
        cst=0,
        bst=0,
        vb=0,
        tb=0,
        soc=0,
        soh=0,
        cli=0,
        clo=0,
        pac=0,
    )
    api = SimpleNamespace(get_battery_data=AsyncMock(return_value=zero_payload))
    runtime = SolplanetRuntimeData(api)
    runtime.data[BATTERY_IDENTIFIER] = {"bat-1": {"data": {"soc": 67, "pac": 42}}}
    coordinator = SolplanetBatteryUpdateCoordinator(hass, runtime, _entry(), timedelta(seconds=10))

    for _ in range(3):
        await coordinator.async_refresh()

    assert coordinator.last_update_success
    assert runtime.data[BATTERY_IDENTIFIER]["bat-1"]["data"] == {"soc": 67, "pac": 42}
    assert coordinator.update_interval == timedelta(minutes=10)


@pytest.mark.asyncio
async def test_battery_energy_reset_is_accepted_after_two_confirmations() -> None:
    """Confirmed counter resets are delayed without discarding live telemetry."""
    hass = HomeAssistant("/tmp")
    previous = SimpleNamespace(etdpv=297, ebi=356, ebo=258, pb=6436)
    updates = [
        SimpleNamespace(etdpv=0, ebi=0, ebo=0, pb=5148),
        SimpleNamespace(etdpv=1, ebi=1, ebo=1, pb=1050),
        SimpleNamespace(etdpv=2, ebi=2, ebo=2, pb=500),
    ]
    api = SimpleNamespace(get_battery_data=AsyncMock(side_effect=updates))
    runtime = SolplanetRuntimeData(api)
    runtime.data[BATTERY_IDENTIFIER] = {"bat-1": {"data": previous}}
    coordinator = SolplanetBatteryUpdateCoordinator(hass, runtime, _entry(), timedelta(seconds=10))

    await coordinator.async_refresh()
    first = runtime.data[BATTERY_IDENTIFIER]["bat-1"]["data"]
    assert (first.etdpv, first.ebi, first.ebo, first.pb) == (297, 356, 258, 5148)

    await coordinator.async_refresh()
    second = runtime.data[BATTERY_IDENTIFIER]["bat-1"]["data"]
    assert (second.etdpv, second.ebi, second.ebo, second.pb) == (297, 356, 258, 1050)

    await coordinator.async_refresh()
    third = runtime.data[BATTERY_IDENTIFIER]["bat-1"]["data"]
    assert (third.etdpv, third.ebi, third.ebo, third.pb) == (2, 2, 2, 500)
    assert coordinator._battery_energy_regression_candidates == {}


@pytest.mark.asyncio
async def test_battery_energy_transient_regression_recovers_without_reset() -> None:
    """A two-poll counter regression is discarded when the values recover."""
    hass = HomeAssistant("/tmp")
    previous = SimpleNamespace(etdpv=297, ebi=356, ebo=258)
    updates = [
        SimpleNamespace(etdpv=0, ebi=0, ebo=209),
        SimpleNamespace(etdpv=1, ebi=1, ebo=210),
        SimpleNamespace(etdpv=298, ebi=357, ebo=259),
    ]
    api = SimpleNamespace(get_battery_data=AsyncMock(side_effect=updates))
    runtime = SolplanetRuntimeData(api)
    runtime.data[BATTERY_IDENTIFIER] = {"bat-1": {"data": previous}}
    coordinator = SolplanetBatteryUpdateCoordinator(hass, runtime, _entry(), timedelta(seconds=10))

    await coordinator.async_refresh()
    await coordinator.async_refresh()
    await coordinator.async_refresh()

    data = runtime.data[BATTERY_IDENTIFIER]["bat-1"]["data"]
    assert (data.etdpv, data.ebi, data.ebo) == (298, 357, 259)
    assert coordinator._battery_energy_regression_candidates == {}


@pytest.mark.asyncio
async def test_coordinator_lock_serializes_endpoint_updates() -> None:
    """Endpoint coordinators share the runtime lock."""
    hass = HomeAssistant("/tmp")
    active = 0
    maximum = 0
    started = asyncio.Event()
    release = asyncio.Event()

    async def get_data(_device_id: str) -> dict[str, int]:
        nonlocal active, maximum
        active += 1
        maximum = max(maximum, active)
        started.set()
        await release.wait()
        active -= 1
        return {"pac": 1}

    api = SimpleNamespace(get_inverter_data=AsyncMock(side_effect=get_data))
    runtime = SolplanetRuntimeData(api)
    runtime.data[INVERTER_IDENTIFIER] = {"inv-1": {"data": None}}
    first_coordinator = SolplanetInverterUpdateCoordinator(hass, runtime, _entry(), timedelta(seconds=10))
    second_coordinator = SolplanetInverterUpdateCoordinator(hass, runtime, _entry(), timedelta(seconds=10))

    first = asyncio.create_task(first_coordinator.async_refresh())
    await started.wait()
    second = asyncio.create_task(second_coordinator.async_refresh())
    await asyncio.sleep(0)
    assert maximum == 1
    release.set()
    await asyncio.gather(first, second)

    assert maximum == 1


@pytest.mark.asyncio
async def test_runtime_routes_coordinators_and_requests_metadata_refresh() -> None:
    """Runtime data routes entities to endpoint coordinators."""
    runtime = SolplanetRuntimeData(_api())
    with pytest.raises(RuntimeError, match="not initialized"):
        _ = runtime.coordinator

    metadata = SimpleNamespace(async_request_refresh=AsyncMock())
    runtime.metadata_coordinator = metadata
    runtime.inverter_coordinator = inverter = Mock()
    runtime.battery_coordinator = battery = Mock()
    runtime.meter_coordinator = meter = Mock()
    runtime.dongle_coordinator = dongle = Mock()

    assert runtime.coordinator_for(INVERTER_IDENTIFIER, "data") is inverter
    assert runtime.coordinator_for(BATTERY_IDENTIFIER, "data") is battery
    assert runtime.coordinator_for(METER_IDENTIFIER, "data") is meter
    assert runtime.coordinator_for(METER_IDENTIFIER, "app_data") is meter
    assert runtime.coordinator_for(DONGLE_IDENTIFIER, "warnings") is dongle
    assert runtime.coordinator_for(INVERTER_IDENTIFIER, "info") is metadata

    runtime.inverter_coordinator = None
    assert runtime.coordinator_for(INVERTER_IDENTIFIER, "data") is metadata
    await runtime.async_request_metadata_refresh()
    metadata.async_request_refresh.assert_awaited_once()


@pytest.mark.asyncio
async def test_base_coordinator_helpers_and_update_contract() -> None:
    """The base coordinator exposes shared data, rates, and update failures."""
    _, api, runtime, coordinator = _base_coordinator()
    runtime.data[INVERTER_IDENTIFIER] = {
        "small": {"info": SimpleNamespace(rate=5000)},
        "large": {"info": SimpleNamespace(rate=12000)},
        "bad": {"info": SimpleNamespace(rate=-1)},
        "not-an-entry": None,
    }
    assert coordinator.api is api
    assert coordinator.get_max_inverter_rate_w() == 12000
    # A kept inverter may have been replaced, so a listed one decides the rating.
    runtime.unlisted_device_ids[INVERTER_IDENTIFIER] = {"large"}
    assert coordinator.get_max_inverter_rate_w() == 5000
    # With no listed rating the kept inverter is the same hardware in a reply that left it out.
    runtime.unlisted_device_ids[INVERTER_IDENTIFIER] = {"large", "small"}
    assert coordinator.get_max_inverter_rate_w() == 12000
    coordinator.data = None
    assert coordinator.get_max_inverter_rate_w() == 10000

    with pytest.raises(NotImplementedError):
        await coordinator._async_update_runtime_data()
    with pytest.raises(UpdateFailed) as exc_info:
        await coordinator._async_update_data()
    _assert_translated_exception(
        exc_info.value,
        "update_failed",
        {"source": "test", "error": "NotImplementedError"},
    )


@pytest.mark.parametrize("version", ["v1", "v2"])
@pytest.mark.asyncio
async def test_update_failure_names_bare_exceptions(version: str) -> None:
    """A bare exception with empty str (e.g. TimeoutError) still logs its type."""
    _, _, _, coordinator = _base_coordinator(version=version)
    coordinator._async_update_runtime_data = AsyncMock(side_effect=TimeoutError())

    with pytest.raises(UpdateFailed) as exc_info:
        await coordinator._async_update_data()

    _assert_translated_exception(
        exc_info.value,
        "update_failed",
        {"source": "test", "error": "TimeoutError"},
    )


@pytest.mark.asyncio
async def test_base_coordinator_resets_backoff_after_success() -> None:
    """A successful update resets a previous failure interval."""
    _, _, runtime, coordinator = _base_coordinator()
    coordinator._failed_update_count = 2
    coordinator.update_interval = timedelta(minutes=10)
    coordinator._async_update_runtime_data = AsyncMock()

    assert await coordinator._async_update_data() is runtime.data
    assert coordinator._failed_update_count == 0
    assert coordinator.update_interval == timedelta(seconds=10)


@pytest.mark.asyncio
async def test_inverter_power_write_and_v1_error() -> None:
    """Inverter power writes the documented register and normalizes V1 errors."""
    _, api, runtime, coordinator = _base_coordinator()
    await coordinator.set_inverter_power(True, sn="bat")
    api.modbus_write_single_holding_register.assert_awaited_once_with(
        data_type=DataType.U16,
        device_address=3,
        register_address=40201,
        value=1,
        dry_run=False,
    )
    runtime.coordinator.async_request_refresh.assert_awaited_once()

    api.modbus_write_single_holding_register.side_effect = NotImplementedError
    with pytest.raises(HomeAssistantError) as exc_info:
        await coordinator.set_inverter_power(False, sn="bat")
    _assert_translated_exception(exc_info.value, "modbus_unsupported_v1")

    api.modbus_write_single_holding_register.side_effect = RuntimeError("offline")
    with pytest.raises(HomeAssistantError) as exc_info:
        await coordinator.set_inverter_power(False, sn="bat")
    _assert_translated_exception(
        exc_info.value,
        "inverter_power_failed",
        {"error": "offline"},
    )


@pytest.mark.asyncio
async def test_dongle_operations() -> None:
    """Dongle operations validate protocol, payloads, refreshes, and errors."""
    _, api, runtime, coordinator = _base_coordinator()
    fixed_now = datetime(2026, 7, 19, 12, 34, 56)
    with patch("custom_components.solplanet.coordinator.dt_util.now", return_value=fixed_now):
        await coordinator.dongle_sync_time()
    api.client.post.assert_awaited_with(
        "setting.cgi",
        {"device": 1, "action": "settime", "value": {"time": "20260719123456"}},
    )
    runtime.coordinator.async_request_refresh.assert_awaited_once()

    await coordinator.dongle_reboot()
    api.client.post.assert_awaited_with(
        "setting.cgi",
        {"device": 1, "action": "operation", "value": {"reboot": 1}},
    )

    api.client.post.side_effect = RuntimeError("offline")
    with pytest.raises(HomeAssistantError) as exc_info:
        await coordinator.dongle_sync_time()
    _assert_translated_exception(
        exc_info.value,
        "sync_time_failed",
        {"error": "offline"},
    )
    with pytest.raises(HomeAssistantError) as exc_info:
        await coordinator.dongle_reboot()
    _assert_translated_exception(
        exc_info.value,
        "reboot_dongle_failed",
        {"error": "offline"},
    )

    _, _, _, v1_coordinator = _base_coordinator(version="v1")
    with pytest.raises(HomeAssistantError) as exc_info:
        await v1_coordinator.dongle_sync_time()
    _assert_translated_exception(exc_info.value, "dongle_operation_unsupported_v1")
    with pytest.raises(HomeAssistantError) as exc_info:
        await v1_coordinator.dongle_reboot()
    _assert_translated_exception(exc_info.value, "dongle_operation_unsupported_v1")


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["set_meter_power_limit", "set_compatibility_meter_power_limit"])
@pytest.mark.parametrize("retained", [False, True], ids=["removed", "retained"])
async def test_queued_meter_write_rechecks_target(method: str, retained: bool) -> None:
    """A refresh that replaces the main meter ahead of a queued write prevents the POST."""
    _, api, runtime, coordinator = _base_coordinator()
    meters = runtime.data[METER_IDENTIFIER]
    meters["old"] = {"app_info": {}, "app_role": "main", "app_data": {}}
    async with runtime.coordinator_lock:
        write = asyncio.create_task(getattr(coordinator, method)({"target": 500}, sn="old"))
        await asyncio.sleep(0)
        assert not write.done()
        meters["replacement"] = {}
        if retained:
            runtime.unlisted_device_ids[METER_IDENTIFIER] = {"old"}
        else:
            del meters["old"]

    with pytest.raises(ServiceValidationError) as exc_info:
        await write
    _assert_translated_exception(exc_info.value, "device_not_reported", {"serial": "old"})
    api.client.post.assert_not_awaited()
    runtime.coordinator.async_request_recovery_refresh.assert_called_once_with()


def _complete_schedule(pin: int = 1000, pout: int = 900) -> dict:
    raw = {**dict.fromkeys(BatterySchedule.DAYS, [0] * 6), "Pin": pin, "Pout": pout}
    return {"raw": raw, "slots": BatterySchedule.decode_schedule(raw), "Pin": pin, "Pout": pout}


GATEWAY_WIDE_WRITES = {
    "inverter-power": lambda coordinator, sn: coordinator.set_inverter_power(False, sn=sn),
    "battery-power": lambda coordinator, sn: coordinator.set_battery_power(False, sn=sn),
    "battery-sleep": lambda coordinator, sn: coordinator.set_battery_sleep_enabled(True, sn=sn),
    "led-colour": lambda coordinator, sn: coordinator.set_battery_led_color_index(3, sn=sn),
    "led-brightness": lambda coordinator, sn: coordinator.set_battery_led_brightness(75, sn=sn),
    "schedule-pin": lambda coordinator, sn: coordinator.set_battery_schedule_pin(sn, 2500),
    "schedule-pout": lambda coordinator, sn: coordinator.set_battery_schedule_pout(sn, 3000),
    "schedule-power": lambda coordinator, sn: coordinator.set_battery_schedule_power(1200, 2200, sn=sn),
    "schedule-slots": lambda coordinator, sn: coordinator.modify_battery_schedule(sn, lambda slots: slots),
    "schedule-day": lambda coordinator, sn: coordinator.replace_battery_schedule_day(sn, "Mon", []),
    "time-of-use-day": lambda coordinator, sn: coordinator.replace_time_of_use_day(sn, "Mon", {"plan": []}),
}


def _gateway_requests(api: SimpleNamespace) -> int:
    """Count every request a gateway-wide write could have sent."""
    return sum(
        getattr(api, name).await_count
        for name in (
            "modbus_write_single_holding_register",
            "modbus_write_multiple_holding_registers",
            "get_schedule",
            "set_schedule_pin",
            "set_schedule_pout",
            "set_schedule_power",
            "set_schedule_slots",
            "replace_time_of_use_day",
        )
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("write", GATEWAY_WIDE_WRITES.values(), ids=GATEWAY_WIDE_WRITES)
@pytest.mark.parametrize("kept", [True, False], ids=["kept", "deleted"])
async def test_gateway_wide_write_is_refused_through_a_device_whose_inverter_is_not_listed(
    write, kept: bool
) -> None:
    """These commands carry no serial, so through an old device they would reach its replacement."""
    _, api, runtime, coordinator = _base_coordinator()
    runtime.data[INVERTER_IDENTIFIER] = {"new": {}}
    if kept:
        runtime.data[INVERTER_IDENTIFIER]["old"] = {}
        runtime.data[BATTERY_IDENTIFIER]["old"] = {}
        runtime.unlisted_device_ids[INVERTER_IDENTIFIER] = {"old"}

    with pytest.raises(ServiceValidationError) as exc_info:
        await write(coordinator, "old")

    _assert_translated_exception(exc_info.value, "device_not_reported", {"serial": "old"})
    assert _gateway_requests(api) == 0
    runtime.coordinator.async_request_recovery_refresh.assert_called_once_with()
    await asyncio.sleep(0)
    runtime.coordinator.async_request_refresh.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("write", GATEWAY_WIDE_WRITES.values(), ids=GATEWAY_WIDE_WRITES)
async def test_gateway_wide_write_is_sent_while_only_the_battery_is_left_out(write) -> None:
    """Issue #42: the inverter is still listed, so its battery is the same hardware."""
    _, api, runtime, coordinator = _base_coordinator()
    runtime.data[BATTERY_IDENTIFIER]["bat"] = {}
    runtime.unlisted_device_ids[BATTERY_IDENTIFIER] = {"bat"}
    api.get_schedule.return_value = _complete_schedule()

    await write(coordinator, "bat")

    assert _gateway_requests(api) > 0
    runtime.coordinator.async_request_recovery_refresh.assert_not_called()


@pytest.mark.asyncio
async def test_queued_gateway_wide_write_rechecks_its_inverter() -> None:
    """A refresh that replaces the inverter ahead of a queued write prevents the write."""
    _, api, runtime, coordinator = _base_coordinator()
    async with runtime.coordinator_lock:
        write = asyncio.create_task(coordinator.set_inverter_power(False, sn="bat"))
        await asyncio.sleep(0)
        assert not write.done()
        runtime.data[INVERTER_IDENTIFIER]["replacement"] = {}
        runtime.unlisted_device_ids[INVERTER_IDENTIFIER] = {"bat"}

    with pytest.raises(ServiceValidationError) as exc_info:
        await write
    _assert_translated_exception(exc_info.value, "device_not_reported", {"serial": "bat"})
    api.modbus_write_single_holding_register.assert_not_awaited()


@pytest.mark.asyncio
async def test_meter_power_limit_write() -> None:
    """Meter power-limit writes validate both protocol and response."""
    _, api, runtime, coordinator = _base_coordinator()
    api.client.post.return_value = {"cmd": "set_meter_rsp", "status": 200}
    runtime.data[METER_IDENTIFIER]["main"] = {}
    await coordinator.set_meter_power_limit({"enable": 1}, sn="main")
    api.client.post.assert_awaited_once_with(
        "setting.cgi",
        {"cmd": "set_meter_req", "payload": {"enable": 1}},
    )
    await asyncio.sleep(0)
    runtime.coordinator.async_request_refresh.assert_awaited_once()

    api.client.post.return_value = {"status": 500}
    with pytest.raises(HomeAssistantError) as exc_info:
        await coordinator.set_meter_power_limit({}, sn="main")
    _assert_translated_exception(
        exc_info.value,
        "unexpected_meter_response",
        {"response": "{'status': 500}"},
    )
    api.client.post.side_effect = RuntimeError("offline")
    with pytest.raises(HomeAssistantError) as exc_info:
        await coordinator.set_meter_power_limit({}, sn="main")
    _assert_translated_exception(
        exc_info.value,
        "set_meter_power_limit_failed",
        {"error": "offline"},
    )

    api.client.post.side_effect = ClientResponseError(
        request_info=Mock(), history=(), status=404, message="Not Found"
    )
    with pytest.raises(HomeAssistantError) as exc_info:
        await coordinator.set_meter_power_limit({}, sn="main")
    _assert_translated_exception(exc_info.value, "meter_power_limit_unavailable")

    response_error = ClientResponseError(request_info=Mock(), history=(), status=500, message="Server Error")
    api.client.post.side_effect = response_error
    with pytest.raises(HomeAssistantError) as exc_info:
        await coordinator.set_meter_power_limit({}, sn="main")
    _assert_translated_exception(
        exc_info.value,
        "set_meter_power_limit_failed",
        {"error": str(response_error)},
    )

    _, _, _, v1_coordinator = _base_coordinator(version="v1")
    with pytest.raises(HomeAssistantError) as exc_info:
        await v1_coordinator.set_meter_power_limit({}, sn="main")
    _assert_translated_exception(exc_info.value, "meter_power_limit_unsupported_v1")


@pytest.mark.asyncio
async def test_compatibility_meter_power_limit_write() -> None:
    """Compatibility writes use setmeter and validate its response."""
    _, api, runtime, coordinator = _base_coordinator()
    payload = {"regulate": 10, "target": 500}
    api.client.post.return_value = {"dat": "ok"}

    runtime.data[METER_IDENTIFIER]["main"] = {}
    await coordinator.set_compatibility_meter_power_limit(payload, sn="main")

    api.client.post.assert_awaited_once_with(
        "setting.cgi",
        {"device": 3, "action": "setmeter", "value": payload},
    )
    await asyncio.sleep(0)
    runtime.coordinator.async_request_refresh.assert_awaited_once()

    api.client.post.return_value = {"dat": "error"}
    with pytest.raises(HomeAssistantError) as exc_info:
        await coordinator.set_compatibility_meter_power_limit(payload, sn="main")
    _assert_translated_exception(
        exc_info.value,
        "unexpected_meter_response",
        {"response": "{'dat': 'error'}"},
    )

    api.client.post.side_effect = RuntimeError("offline")
    with pytest.raises(HomeAssistantError) as exc_info:
        await coordinator.set_compatibility_meter_power_limit(payload, sn="main")
    _assert_translated_exception(
        exc_info.value,
        "set_meter_power_limit_failed",
        {"error": "offline"},
    )

    _, _, _, v1_coordinator = _base_coordinator(version="v1")
    with pytest.raises(HomeAssistantError) as exc_info:
        await v1_coordinator.set_compatibility_meter_power_limit(payload, sn="main")
    _assert_translated_exception(exc_info.value, "meter_power_limit_unsupported_v1")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method_name", "expected_offset", "argument", "expected_value"),
    [
        ("set_battery_power", 1500, True, 1),
        ("set_battery_sleep_enabled", 1501, True, 0),
        ("set_battery_led_color_index", 1502, 3, 3),
        ("set_battery_led_brightness", 1503, 75, 75),
    ],
)
async def test_battery_more_setting_writes(
    method_name: str,
    expected_offset: int,
    argument: object,
    expected_value: int,
) -> None:
    """Battery more-settings helpers map values to their Modbus registers."""
    _, api, runtime, coordinator = _base_coordinator()
    await getattr(coordinator, method_name)(argument, sn="bat")
    api.modbus_write_multiple_holding_registers.assert_awaited_once_with(
        device_address=3,
        register_address=40001 + expected_offset,
        values=[expected_value],
    )
    runtime.coordinator.async_request_refresh.assert_awaited_once()


@pytest.mark.asyncio
async def test_battery_more_setting_v1_error() -> None:
    """Unsupported battery Modbus writes surface a Home Assistant error."""
    _, api, _, coordinator = _base_coordinator(version="v1")
    api.modbus_write_multiple_holding_registers.side_effect = NotImplementedError
    with pytest.raises(HomeAssistantError) as exc_info:
        await coordinator.set_battery_power(False, sn="bat")
    _assert_translated_exception(exc_info.value, "modbus_unsupported_v1")

    api.modbus_write_multiple_holding_registers.side_effect = RuntimeError("offline")
    with pytest.raises(HomeAssistantError) as exc_info:
        await coordinator.set_battery_power(False, sn="bat")
    _assert_translated_exception(
        exc_info.value,
        "battery_operation_failed",
        {"error": "offline"},
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method_name", "api_method", "arguments", "expected_arguments"),
    [
        ("set_battery_schedule_pin", "set_schedule_pin", ("bat", 2500), (2500,)),
        ("set_battery_schedule_pout", "set_schedule_pout", ("bat", 3000), (3000,)),
    ],
)
async def test_battery_api_writes_and_errors(
    method_name: str,
    api_method: str,
    arguments: tuple[object, ...],
    expected_arguments: tuple[object, ...],
) -> None:
    """Schedule power setters delegate, publish the read-back, and normalize V1 errors."""
    _, api, runtime, coordinator = _base_coordinator()
    runtime.data[BATTERY_IDENTIFIER] = {"bat": {"schedule": {"Pin": 1000}}, "bat-2": {}}
    raw = {**dict.fromkeys(BatterySchedule.DAYS, [0] * 6), "Pin": 2500, "Pout": 3000}
    read_back = {"raw": raw, "slots": BatterySchedule.decode_schedule(raw), "Pin": 2500, "Pout": 3000}
    api.get_schedule.return_value = read_back

    await getattr(coordinator, method_name)(*arguments)

    getattr(api, api_method).assert_awaited_once_with(*expected_arguments)
    # Only the schedule is read again, and every battery of the gateway shares it.
    api.get_schedule.assert_awaited_once_with()
    assert runtime.data[BATTERY_IDENTIFIER]["bat"]["schedule"] is read_back
    assert runtime.data[BATTERY_IDENTIFIER]["bat-2"]["schedule"] is read_back
    runtime.coordinator.async_update_listeners.assert_called_once_with()
    await asyncio.sleep(0)
    runtime.coordinator.async_request_refresh.assert_not_awaited()

    getattr(api, api_method).side_effect = NotImplementedError
    with pytest.raises(HomeAssistantError) as exc_info:
        await getattr(coordinator, method_name)(*arguments)
    _assert_translated_exception(exc_info.value, "battery_operation_unsupported_v1")

    getattr(api, api_method).side_effect = RuntimeError("offline")
    with pytest.raises(HomeAssistantError) as exc_info:
        await getattr(coordinator, method_name)(*arguments)
    _assert_translated_exception(
        exc_info.value,
        "battery_operation_failed",
        {"error": "offline"},
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "raw",
    [
        {**dict.fromkeys(BatterySchedule.DAYS, [0] * 6), "Pin": 1000, "Pout": 900},
        {"Pin": 2500},
        RuntimeError("offline"),
    ],
    ids=["read-back-shows-the-old-value", "only-written-field-present", "read-back-fails"],
)
async def test_schedule_write_without_a_usable_read_back_requests_a_metadata_refresh(
    raw: dict | Exception,
) -> None:
    """The write still succeeds; the cache is left for a full refresh to bring up to date."""
    _, api, runtime, coordinator = _base_coordinator()
    cached = {"Pin": 1000}
    runtime.data[BATTERY_IDENTIFIER] = {"bat": {"schedule": cached}}
    api.client.get.side_effect = [raw]
    api.get_schedule = SolplanetApiV2(api.client).get_schedule

    await coordinator.set_battery_schedule_pin("bat", 2500)

    api.set_schedule_pin.assert_awaited_once_with(2500)
    assert runtime.data[BATTERY_IDENTIFIER]["bat"]["schedule"] is cached
    runtime.coordinator.async_update_listeners.assert_not_called()
    await asyncio.sleep(0)
    runtime.coordinator.async_request_refresh.assert_awaited_once()


@pytest.mark.asyncio
async def test_partial_schedule_read_back_and_fallback_preserve_last_complete_schedule() -> None:
    hass, api, runtime, coordinator = _base_coordinator()
    metadata = SolplanetMetadataUpdateCoordinator(hass, runtime, _entry())
    storage = GetInverterInfoItemResponse(isn="bat", mty=11)
    api.get_battery_info.return_value = GetBatteryInfoResponse(type=1, mod_r=2)
    raw = {**dict.fromkeys(BatterySchedule.DAYS, [0] * 6), "Pin": 1000, "Pout": 900}
    raw["Mon"] = [ScheduleSlot(8, 0, 1, "charge").to_raw(), 0, 0, 0, 0, 0]
    api.client.get.side_effect = [raw, {"Pin": 2500}, {"Pin": 2500}, {**raw, "Pin": 2500}]
    api.get_schedule = SolplanetApiV2(api.client).get_schedule
    await metadata._async_update_battery_metadata([storage])
    cached = runtime.data[BATTERY_IDENTIFIER]["bat"]["schedule"]
    assert cached["raw"] == raw

    async def fallback():
        await metadata._async_update_battery_metadata([storage])

    runtime.coordinator.async_request_refresh.side_effect = fallback
    await coordinator.set_battery_schedule_pin("bat", 2500)
    await hass.async_block_till_done()
    runtime.coordinator.async_request_refresh.assert_awaited_once()
    assert runtime.data[BATTERY_IDENTIFIER]["bat"]["schedule"] is cached

    await metadata._async_update_battery_metadata([storage])
    assert runtime.data[BATTERY_IDENTIFIER]["bat"]["schedule"]["raw"] == {**raw, "Pin": 2500}


@pytest.mark.asyncio
async def test_battery_schedule_writes() -> None:
    """Schedule changes start from a fresh read and preserve the current power values."""
    _, api, runtime, coordinator = _base_coordinator()
    monday = ScheduleSlot(1, 0, 1, "charge")
    wednesday = ScheduleSlot(18, 30, 2, "discharge")
    raw = {
        **{day: [0] * 6 for day in BatterySchedule.DAYS},
        "Mon": [monday.to_raw(), 0, 0, 0, 0, 0],
        "Wen": [wednesday.to_raw(), 0, 0, 0, 0, 0],
        "Pin": 1000,
        "Pout": 2000,
    }
    fresh_slots = BatterySchedule.decode_schedule(raw)
    added = ScheduleSlot(8, 0, 1, "charge")
    written_raw = {**raw, "Tus": [added.to_raw(), 0, 0, 0, 0, 0]}
    after_write = {
        "raw": written_raw,
        "slots": BatterySchedule.decode_schedule(written_raw),
        "Pin": 1000,
        "Pout": 2000,
    }
    api.get_schedule.side_effect = [{"raw": raw, "slots": fresh_slots}, after_write]
    runtime.data[BATTERY_IDENTIFIER] = {"bat": {}}
    seen: dict[str, list[ScheduleSlot]] = {}

    def add_tuesday(slots: dict[str, list[ScheduleSlot]]) -> dict[str, list[ScheduleSlot]]:
        seen.update(slots)
        slots["Mon"].clear()
        return {**slots, "Mon": [monday], "Tus": [added]}

    await coordinator.modify_battery_schedule("bat", add_tuesday)

    # The change is based on what the inverter holds now, not on the hourly cache.
    assert api.get_schedule.await_count == 2
    assert seen == {day: [] for day in BatterySchedule.DAYS} | {"Mon": [], "Wen": [wednesday]}
    assert fresh_slots == BatterySchedule.decode_schedule(raw)
    api.set_schedule_slots.assert_awaited_once_with(
        {
            "Mon": [monday.to_raw()],
            "Tus": [added.to_raw()],
            "Wen": [wednesday.to_raw()],
            "Pin": 1000,
            "Pout": 2000,
        }
    )

    # The schedule read back after the write is what the entities now show.
    assert runtime.data[BATTERY_IDENTIFIER]["bat"]["schedule"] is after_write

    after_power = {**after_write, "Pin": 1200, "Pout": 2200}
    api.get_schedule.side_effect = [after_power, after_power]
    await coordinator.set_battery_schedule_power(1200, 2200, sn="bat")
    api.set_schedule_power.assert_awaited_once_with(1200, 2200)
    assert runtime.data[BATTERY_IDENTIFIER]["bat"]["schedule"] is after_power
    await coordinator.set_battery_schedule_power(pout=2200, sn="bat")
    api.set_schedule_power.assert_awaited_with(None, 2200)

    assert runtime.coordinator.async_update_listeners.call_count == 3
    await asyncio.sleep(0)
    runtime.coordinator.async_request_refresh.assert_not_awaited()


@pytest.mark.asyncio
async def test_battery_schedule_change_is_not_written_when_it_cannot_be_based_on_a_fresh_read() -> None:
    """A failed read or a rejected change never reaches the inverter."""
    _, api, _, coordinator = _base_coordinator()
    modify = Mock(side_effect=lambda slots: slots)

    api.get_schedule.side_effect = NotImplementedError
    with pytest.raises(HomeAssistantError) as exc_info:
        await coordinator.modify_battery_schedule("bat", modify)
    _assert_translated_exception(exc_info.value, "battery_operation_unsupported_v1")

    api.get_schedule.side_effect = RuntimeError("offline")
    with pytest.raises(HomeAssistantError) as exc_info:
        await coordinator.modify_battery_schedule("bat", modify)
    _assert_translated_exception(
        exc_info.value,
        "battery_operation_failed",
        {"error": "offline"},
    )
    modify.assert_not_called()

    api.get_schedule.side_effect = None
    raw = {"Pin": 1000, "Pout": 2000}
    api.get_schedule.return_value = {"raw": raw, "slots": BatterySchedule.decode_schedule(raw)}
    with pytest.raises(HomeAssistantError) as exc_info:
        await coordinator.modify_battery_schedule("bat", modify)
    _assert_translated_exception(
        exc_info.value,
        "battery_operation_failed",
        {"error": "The inverter returned an empty or malformed schedule"},
    )
    modify.assert_not_called()

    raw = {**raw, **{day: [0] * 6 for day in BatterySchedule.DAYS}}
    api.get_schedule.return_value = {"raw": raw, "slots": BatterySchedule.decode_schedule(raw)}
    rejection = ServiceValidationError(translation_domain=DOMAIN, translation_key="schedule_slot_limit")
    with pytest.raises(ServiceValidationError) as exc_info:
        await coordinator.modify_battery_schedule("bat", Mock(side_effect=rejection))
    assert exc_info.value is rejection

    api.set_schedule_slots.assert_not_awaited()

    api.set_schedule_power.side_effect = NotImplementedError
    with pytest.raises(HomeAssistantError) as exc_info:
        await coordinator.set_battery_schedule_power(sn="bat")
    _assert_translated_exception(exc_info.value, "battery_operation_unsupported_v1")

    api.set_schedule_power.side_effect = RuntimeError("offline")
    with pytest.raises(HomeAssistantError) as exc_info:
        await coordinator.set_battery_schedule_power(sn="bat")
    _assert_translated_exception(
        exc_info.value,
        "battery_operation_failed",
        {"error": "offline"},
    )


@pytest.mark.asyncio
async def test_replace_battery_schedule_day_uses_fresh_schedule_and_publishes_the_read_back() -> None:
    """Replacement preserves the live schedule and publishes the schedule read after one write."""
    _, api, runtime, coordinator = _base_coordinator()
    monday_slot = ScheduleSlot(1, 0, 1, "charge")
    wednesday_slot = ScheduleSlot(18, 30, 2, "discharge")
    raw_schedule = {
        **{schedule_day: [0, 0, 0, 0, 0, 0] for schedule_day in BatterySchedule.DAYS},
        "Mon": [monday_slot.to_raw(), 0, 0, 0, 0, 0],
        "Wen": [wednesday_slot.to_raw(), 0, 0, 0, 0, 0],
        "Pin": 1000,
        "Pout": 2000,
    }
    replacement = [ScheduleSlot(8, 0, 1, "charge")]
    written_raw = {**raw_schedule, "Tus": [replacement[0].to_raw(), 0, 0, 0, 0, 0], "Pin": 3000}
    after_write = {
        "raw": written_raw,
        "slots": BatterySchedule.decode_schedule(written_raw),
        "Pin": 3000,
        "Pout": 2000,
    }
    api.get_schedule.side_effect = [
        {
            "raw": raw_schedule,
            "slots": BatterySchedule.decode_schedule(raw_schedule),
            "Pin": 1000,
            "Pout": 2000,
        },
        after_write,
    ]
    runtime.data[BATTERY_IDENTIFIER] = {"bat": {}}

    await coordinator.replace_battery_schedule_day(
        "bat",
        "Tus",
        replacement,
        pin=3000,
    )

    assert api.get_schedule.await_count == 2
    api.set_schedule_slots.assert_awaited_once_with(
        {
            "Mon": [ScheduleSlot(1, 0, 1, "charge").to_raw()],
            "Tus": [ScheduleSlot(8, 0, 1, "charge").to_raw()],
            "Wen": [ScheduleSlot(18, 30, 2, "discharge").to_raw()],
            "Pin": 3000,
            "Pout": 2000,
        }
    )
    assert runtime.data[BATTERY_IDENTIFIER]["bat"]["schedule"] is after_write
    await asyncio.sleep(0)
    runtime.coordinator.async_request_refresh.assert_not_awaited()


@pytest.mark.asyncio
async def test_replace_battery_schedule_day_accepts_empty_schedule_reply() -> None:
    """A zero-filled inverter reply is recognized as a valid empty schedule."""
    _, api, runtime, coordinator = _base_coordinator()
    empty_raw_schedule = {
        "Pin": 0,
        "Pout": 0,
        "Sun": [0, 0, 0, 0, 0, 0],
        "Mon": [0, 0, 0, 0, 0, 0],
        "Tus": [0, 0, 0, 0, 0, 0],
        "Wen": [0, 0, 0, 0, 0, 0],
        "Thu": [0, 0, 0, 0, 0, 0],
        "Fri": [0, 0, 0, 0, 0, 0],
        "Sat": [0, 0, 0, 0, 0, 0],
    }
    api.get_schedule.return_value = {
        "raw": empty_raw_schedule,
        "slots": BatterySchedule.decode_schedule(empty_raw_schedule),
        "Pin": 0,
        "Pout": 0,
    }

    replacement = [ScheduleSlot(8, 0, 1, "charge")]
    await coordinator.replace_battery_schedule_day("bat", "Mon", replacement)

    api.set_schedule_slots.assert_awaited_once_with({"Mon": [replacement[0].to_raw()], "Pin": 0, "Pout": 0})
    await asyncio.sleep(0)
    runtime.coordinator.async_request_refresh.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "raw_schedule",
    [
        {},
        {"Pin": 0, "Pout": 0, "Mon": [0, 0, 0, 0, 0, 0]},
        {
            "Pin": 0,
            "Pout": 0,
            **{
                schedule_day: [0] * (5 if schedule_day == "Mon" else 6)
                for schedule_day in BatterySchedule.DAYS
            },
        },
        {
            "Pin": 0,
            "Pout": 0,
            **{
                schedule_day: [True, 0, 0, 0, 0, 0] if schedule_day == "Mon" else [0] * 6
                for schedule_day in BatterySchedule.DAYS
            },
        },
        {
            "Pin": "0",
            "Pout": 0,
            **{schedule_day: [0] * 6 for schedule_day in BatterySchedule.DAYS},
        },
    ],
    ids=["empty", "missing-days", "short-day-array", "boolean-slot", "invalid-power"],
)
async def test_replace_battery_schedule_day_rejects_incomplete_raw_reply(
    raw_schedule: dict,
) -> None:
    """Empty, partial, or truncated raw replies cannot erase days or power settings."""
    _, api, _runtime, coordinator = _base_coordinator()
    api.get_schedule.return_value = {
        "raw": raw_schedule,
        "slots": BatterySchedule.decode_schedule(raw_schedule),
        "Pin": raw_schedule.get("Pin", 0),
        "Pout": raw_schedule.get("Pout", 0),
    }

    with pytest.raises(HomeAssistantError) as exc_info:
        await coordinator.replace_battery_schedule_day("bat", "Mon", [])

    _assert_translated_exception(
        exc_info.value,
        "battery_operation_failed",
        {"error": "The inverter returned an empty or malformed schedule"},
    )
    api.set_schedule_slots.assert_not_awaited()


@pytest.mark.asyncio
async def test_replace_battery_schedule_day_rejects_non_dict_reply_and_v1() -> None:
    """A non-dict reply is rejected and V1 reports the operation as unsupported."""
    _, api, _runtime, coordinator = _base_coordinator()
    api.get_schedule.return_value = {
        "raw": None,
        "slots": BatterySchedule.decode_schedule({}),
        "Pin": 0,
        "Pout": 0,
    }
    with pytest.raises(HomeAssistantError) as exc_info:
        await coordinator.replace_battery_schedule_day("bat", "Mon", [])
    _assert_translated_exception(
        exc_info.value,
        "battery_operation_failed",
        {"error": "The inverter returned an empty or malformed schedule"},
    )

    api.get_schedule.side_effect = NotImplementedError
    with pytest.raises(HomeAssistantError) as exc_info:
        await coordinator.replace_battery_schedule_day("bat", "Mon", [])
    _assert_translated_exception(exc_info.value, "battery_operation_unsupported_v1")
    api.set_schedule_slots.assert_not_awaited()


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        (None, False),
        (SimpleNamespace(tim="2026-07-19 12:00:00", pac=0), True),
        (SimpleNamespace(tim="", pac=1), True),
        (SimpleNamespace(tim="", pac=0, itd=0, otd=0, iet=0, oet=0), False),
    ],
)
def test_legacy_meter_payload_validation(payload: object, expected: bool) -> None:
    assert _legacy_meter_payload_looks_valid(payload) is expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (1, True),
        ("1", True),
        ("0", False),
        (None, False),
        ("invalid", False),
    ],
)
def test_meter_enabled_flag_validation(value: object, expected: bool) -> None:
    """Meter enable flags accept integers and numeric strings."""
    assert _is_enabled(value) is expected


@pytest.mark.asyncio
async def test_metadata_refresh_dispatches_new_devices() -> None:
    """Metadata refresh primes live data and dispatches newly discovered IDs."""
    hass = HomeAssistant("/tmp")
    runtime = SolplanetRuntimeData(_api())
    coordinator = SolplanetMetadataUpdateCoordinator(hass, runtime, _entry())
    live = SimpleNamespace(async_refresh=AsyncMock())
    runtime.inverter_coordinator = live
    coordinator._new_device_ids = {
        INVERTER_IDENTIFIER: {"inv"},
        BATTERY_IDENTIFIER: {"bat"},
    }
    coordinator._async_update_runtime_data = AsyncMock()

    with patch("custom_components.solplanet.coordinator.async_dispatcher_send") as dispatch:
        assert await coordinator._async_update_data() is runtime.data

    live.async_refresh.assert_awaited_once()
    assert dispatch.call_count == 2
    assert coordinator._new_device_ids == {}


@pytest.mark.asyncio
async def test_metadata_refresh_primes_each_available_live_coordinator() -> None:
    """Every newly discovered device refreshes its corresponding coordinator."""
    hass = HomeAssistant("/tmp")
    runtime = SolplanetRuntimeData(_api())
    coordinator = SolplanetMetadataUpdateCoordinator(hass, runtime, _entry())
    live_coordinators = {
        INVERTER_IDENTIFIER: SimpleNamespace(async_refresh=AsyncMock()),
        BATTERY_IDENTIFIER: SimpleNamespace(async_refresh=AsyncMock()),
        METER_IDENTIFIER: SimpleNamespace(async_refresh=AsyncMock()),
        DONGLE_IDENTIFIER: SimpleNamespace(async_refresh=AsyncMock()),
    }
    runtime.inverter_coordinator = live_coordinators[INVERTER_IDENTIFIER]
    runtime.battery_coordinator = live_coordinators[BATTERY_IDENTIFIER]
    runtime.meter_coordinator = live_coordinators[METER_IDENTIFIER]
    runtime.dongle_coordinator = live_coordinators[DONGLE_IDENTIFIER]
    coordinator._new_device_ids = {device_type: {f"{device_type}-1"} for device_type in live_coordinators}
    coordinator._async_update_runtime_data = AsyncMock()

    with patch("custom_components.solplanet.coordinator.async_dispatcher_send") as dispatch:
        assert await coordinator._async_update_data() is runtime.data

    for live_coordinator in live_coordinators.values():
        live_coordinator.async_refresh.assert_awaited_once()
    assert dispatch.call_count == len(live_coordinators)


@pytest.mark.asyncio
async def test_metadata_inventory_orchestration_and_empty_inventory() -> None:
    """Metadata updates each endpoint family and records newly seen devices."""
    hass = HomeAssistant("/tmp")
    api = _api()
    inverter = SimpleNamespace(isn="inv", isStorage=lambda: False)
    api.get_inverter_info.return_value = SimpleNamespace(inv=[inverter])
    runtime = SolplanetRuntimeData(api)
    coordinator = SolplanetMetadataUpdateCoordinator(hass, runtime, _entry())

    async def update_inverters(_inventory: list[object]) -> None:
        runtime.data[INVERTER_IDENTIFIER] = {"inv": {}}

    with (
        patch.object(coordinator, "_async_update_dongle_metadata", AsyncMock()) as dongle,
        patch.object(
            coordinator,
            "_async_update_inverter_metadata",
            AsyncMock(side_effect=update_inverters),
        ) as update_inv,
        patch.object(coordinator, "_async_update_battery_metadata", AsyncMock()) as update_bat,
        patch.object(coordinator, "_async_update_meter_metadata", AsyncMock()) as update_meter,
    ):
        await coordinator._async_update_runtime_data()

    dongle.assert_awaited_once()
    update_inv.assert_awaited_once_with([inverter])
    update_bat.assert_awaited_once_with([inverter])
    update_meter.assert_awaited_once_with([inverter])
    assert coordinator._new_device_ids == {INVERTER_IDENTIFIER: {"inv"}}

    api.get_inverter_info.return_value = SimpleNamespace(inv=[])
    with pytest.raises(RuntimeError, match="No inverters"):
        await coordinator._async_update_runtime_data()

    api.version = "v1"
    api.get_inverter_info.return_value = SimpleNamespace(inv=[inverter])
    with patch.object(coordinator, "_async_update_dongle_metadata", AsyncMock()) as dongle:
        await coordinator._async_update_runtime_data()
    dongle.assert_not_awaited()


def _inventory_reader(api: SimpleNamespace, coordinator: SolplanetMetadataUpdateCoordinator):
    """Return a helper that feeds one inventory reply through a metadata refresh."""
    api.client.post.side_effect = RuntimeError("no app protocol")
    api.get_meter_info.side_effect = RuntimeError("no meter")
    api.get_battery_info.return_value = GetBatteryInfoResponse(type=1, mod_r=2)

    async def read(*inverters: GetInverterInfoItemResponse) -> None:
        api.get_inverter_info.return_value = SimpleNamespace(inv=list(inverters))
        await coordinator._async_update_runtime_data()

    return read


@pytest.mark.asyncio
async def test_metadata_keeps_a_battery_the_inventory_stops_listing(caplog) -> None:
    """A reply that does not flag the hybrid inverter as storage must not drop the battery."""
    caplog.set_level(logging.INFO)
    api = _api()
    runtime = SolplanetRuntimeData(api)
    coordinator = SolplanetMetadataUpdateCoordinator(HomeAssistant("/tmp"), runtime, _entry())
    read = _inventory_reader(api, coordinator)
    hybrid = GetInverterInfoItemResponse(isn="inv", mty=11)
    not_flagged_as_storage = GetInverterInfoItemResponse(isn="inv")

    await read(hybrid)
    assert coordinator._new_device_ids == {INVERTER_IDENTIFIER: {"inv"}, BATTERY_IDENTIFIER: {"inv"}}
    battery = runtime.data[BATTERY_IDENTIFIER]["inv"]
    assert runtime.is_listed(BATTERY_IDENTIFIER, "inv")
    runtime.known_entity_ids["sensor", BATTERY_IDENTIFIER, "inv"].add("unique-id")
    runtime.known_entity_ids["sensor", INVERTER_IDENTIFIER, "inv"].add("unique-id")

    # However many replies leave it out, the battery keeps its entry and is not a new device.
    for _ in range(4):
        await read(not_flagged_as_storage)
        assert runtime.data[BATTERY_IDENTIFIER]["inv"] is battery
        assert runtime.unlisted_device_ids[BATTERY_IDENTIFIER] == {"inv"}
        assert not runtime.is_listed(BATTERY_IDENTIFIER, "inv")
        assert runtime.is_listed(INVERTER_IDENTIFIER, "inv")
        assert coordinator._new_device_ids == {}
    assert caplog.text.count("Solplanet battery inv is missing from the inventory") == 1

    await read(hybrid)
    assert runtime.is_listed(BATTERY_IDENTIFIER, "inv")
    assert coordinator._new_device_ids == {}
    assert caplog.text.count("Solplanet battery inv is listed in the inventory again") == 1

    # Deleting it in Home Assistant is what drops it, together with the entities to add again.
    await read(not_flagged_as_storage)
    runtime.forget_device(BATTERY_IDENTIFIER, "inv")
    assert runtime.data[BATTERY_IDENTIFIER] == {}
    assert runtime.unlisted_device_ids[BATTERY_IDENTIFIER] == set()
    assert set(runtime.known_entity_ids) == {("sensor", INVERTER_IDENTIFIER, "inv")}
    assert not runtime.is_listed(BATTERY_IDENTIFIER, "inv")

    # It stays deleted while it is left out, and is announced as new when it is listed again.
    await read(not_flagged_as_storage)
    assert runtime.data[BATTERY_IDENTIFIER] == {}
    assert coordinator._new_device_ids == {}
    await read(hybrid)
    assert coordinator._new_device_ids == {BATTERY_IDENTIFIER: {"inv"}}
    assert caplog.text.count("is listed in the inventory again") == 1

    # A device that was never kept can be forgotten too.
    runtime.forget_device(METER_IDENTIFIER, "unknown")


@pytest.mark.asyncio
async def test_kept_devices_stay_listed_while_the_refresh_is_still_reading() -> None:
    """A kept device must not vanish from the cache part-way through a refresh.

    Home Assistant silently skips a service call to an entity that is unavailable at that moment.
    """
    api = _api()
    runtime = SolplanetRuntimeData(api)
    coordinator = SolplanetMetadataUpdateCoordinator(HomeAssistant("/tmp"), runtime, _entry())
    read = _inventory_reader(api, coordinator)
    hybrid = GetInverterInfoItemResponse(isn="inv-1", mty=11)
    other = GetInverterInfoItemResponse(isn="inv-2", mty=11)
    listed: dict[str, list[bool]] = {"inverter": [], "battery": []}

    async def reading_the_schedule() -> dict:
        listed["inverter"].append("inv-1" in runtime.data[INVERTER_IDENTIFIER])
        return {"raw": {}}

    async def reading_the_meters(*_args: object) -> None:
        listed["battery"].append("inv-1" in runtime.data[BATTERY_IDENTIFIER])
        raise RuntimeError("no app protocol")

    api.get_schedule.side_effect = reading_the_schedule
    api.client.post.side_effect = reading_the_meters

    await read(hybrid, other)
    # The first inverter has no serial in this reply, so it and its battery are kept.
    await read(GetInverterInfoItemResponse(mty=11), other)
    assert listed == {"inverter": [True, True], "battery": [True, True]}


@pytest.mark.asyncio
async def test_metadata_keeps_an_inverter_missing_from_one_inventory_read() -> None:
    """An inverter left out of a reply keeps its entry, and so does its battery, after the new ones."""
    api = _api()
    runtime = SolplanetRuntimeData(api)
    coordinator = SolplanetMetadataUpdateCoordinator(HomeAssistant("/tmp"), runtime, _entry())
    read = _inventory_reader(api, coordinator)
    first = GetInverterInfoItemResponse(isn="inv-1", mty=11)
    second = GetInverterInfoItemResponse(isn="inv-2", mty=11)

    await read(first, second)
    inverter = runtime.data[INVERTER_IDENTIFIER]["inv-1"]
    battery = runtime.data[BATTERY_IDENTIFIER]["inv-1"]

    # A reply without a serial for the first inverter lists only the second one.
    await read(GetInverterInfoItemResponse(mty=11), second)
    assert list(runtime.data[INVERTER_IDENTIFIER]) == ["inv-2", "inv-1"]
    assert list(runtime.data[BATTERY_IDENTIFIER]) == ["inv-2", "inv-1"]
    assert runtime.data[INVERTER_IDENTIFIER]["inv-1"] is inverter
    assert runtime.data[BATTERY_IDENTIFIER]["inv-1"] is battery
    assert coordinator._new_device_ids == {}

    await read(first, second)
    assert runtime.unlisted_device_ids == {INVERTER_IDENTIFIER: set(), BATTERY_IDENTIFIER: set()}


def _metadata_coordinator(hass: HomeAssistant):
    """Return a metadata coordinator on a running Home Assistant, with its API double."""
    api = _api()
    api.client.post.side_effect = RuntimeError("no app protocol")
    api.get_meter_info.side_effect = RuntimeError("no meter")
    api.get_battery_info.return_value = GetBatteryInfoResponse(type=1, mod_r=2)
    api.get_schedule.return_value = _complete_schedule()
    runtime = SolplanetRuntimeData(api)
    entry = _entry()
    entry.add_to_hass(hass)
    coordinator = SolplanetMetadataUpdateCoordinator(hass, runtime, entry)
    runtime.metadata_coordinator = coordinator
    return api, runtime, coordinator


def _list_hybrids(api: SimpleNamespace, *serials: str) -> None:
    """Make the inventory list these hybrid inverters, each with its battery."""
    api.get_inverter_info.return_value = SimpleNamespace(
        inv=[GetInverterInfoItemResponse(isn=serial, mty=11) for serial in serials]
    )


async def _refresh(hass: HomeAssistant, coordinator: SolplanetMetadataUpdateCoordinator) -> None:
    await coordinator.async_refresh()
    await hass.async_block_till_done()


async def test_one_follow_up_refresh_however_many_devices_an_inventory_leaves_out(hass) -> None:
    """A device that goes missing is looked for again at once, instead of an hour later."""
    api, runtime, coordinator = _metadata_coordinator(hass)
    _list_hybrids(api, "old-1", "old-2")
    await _refresh(hass, coordinator)
    assert api.get_inverter_info.await_count == 1

    # Two inverters and their two batteries go missing in one reply.
    _list_hybrids(api, "new")
    await _refresh(hass, coordinator)
    assert runtime.unlisted_device_ids[INVERTER_IDENTIFIER] == {"old-1", "old-2"}
    assert runtime.unlisted_device_ids[BATTERY_IDENTIFIER] == {"old-1", "old-2"}
    assert api.get_inverter_info.await_count == 3

    # Devices that were already unlisted ask for nothing more.
    await _refresh(hass, coordinator)
    assert api.get_inverter_info.await_count == 4
    assert coordinator._cancel_deferred_recovery_refresh is None
    await coordinator.async_shutdown()


async def test_follow_up_refresh_starts_after_the_refresh_that_asked_for_it_has_finished(hass) -> None:
    """Metadata refreshes never overlap, even while the first one is still announcing devices."""
    api, runtime, coordinator = _metadata_coordinator(hass)
    events: list[str] = []
    read_inventory = coordinator._async_update_runtime_data

    async def traced_read() -> None:
        events.append("read starts")
        await read_inventory()
        events.append("read ends")

    async def refresh_new_inverter() -> None:
        # Announcing a new device yields to the event loop before the refresh is complete.
        events.append("discovery starts")
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        events.append("discovery ends")

    coordinator._async_update_runtime_data = traced_read
    runtime.inverter_coordinator = SimpleNamespace(async_refresh=refresh_new_inverter)
    remove_listener = coordinator.async_add_listener(lambda: events.append("listeners notified"))
    _list_hybrids(api, "old")
    await _refresh(hass, coordinator)

    events.clear()
    _list_hybrids(api, "new")
    await _refresh(hass, coordinator)

    assert events == [
        "read starts",
        "read ends",
        "discovery starts",
        "discovery ends",
        "listeners notified",
        "read starts",
        "read ends",
        "listeners notified",
    ]
    remove_listener()
    await coordinator.async_shutdown()


async def test_follow_up_refresh_is_requested_when_the_refresh_that_lost_a_device_fails(hass) -> None:
    """The device still went missing, so the inventory is read again all the same."""
    api, _runtime, coordinator = _metadata_coordinator(hass)
    _list_hybrids(api, "old")
    await _refresh(hass, coordinator)

    _list_hybrids(api, "new")
    with patch.object(
        coordinator, "_async_update_meter_metadata", AsyncMock(side_effect=[RuntimeError("boom"), None])
    ):
        await _refresh(hass, coordinator)
    assert api.get_inverter_info.await_count == 3
    assert coordinator.last_update_success
    await coordinator.async_shutdown()


async def _lose_a_device_during_the_cooldown(hass: HomeAssistant, clock: Mock):
    """Lose one device, which starts the cooldown, then two more while it is running."""
    api, runtime, coordinator = _metadata_coordinator(hass)
    _list_hybrids(api, "a", "b", "c")
    await _refresh(hass, coordinator)
    _list_hybrids(api, "b", "c")
    await _refresh(hass, coordinator)
    assert api.get_inverter_info.await_count == 3

    clock.return_value += 60
    _list_hybrids(api, "c")
    await _refresh(hass, coordinator)
    pending = coordinator._cancel_deferred_recovery_refresh
    assert pending is not None
    clock.return_value += 60
    _list_hybrids(api, "d")
    await _refresh(hass, coordinator)
    # Both disappearances share the one check, and neither read the inventory again yet.
    assert coordinator._cancel_deferred_recovery_refresh is pending
    assert api.get_inverter_info.await_count == 5
    assert runtime.unlisted_device_ids[INVERTER_IDENTIFIER] == {"a", "b", "c"}
    return api, coordinator


async def test_device_that_goes_missing_during_the_cooldown_is_checked_when_it_ends(hass) -> None:
    """Deferred, not dropped: it would otherwise wait for the next hourly refresh."""
    with patch("custom_components.solplanet.coordinator.monotonic", return_value=1000.0) as clock:
        api, coordinator = await _lose_a_device_during_the_cooldown(hass, clock)

        clock.return_value = 1000.0 + RECOVERY_REFRESH_COOLDOWN.total_seconds()
        async_fire_time_changed(hass, dt_util.utcnow() + RECOVERY_REFRESH_COOLDOWN)
        await hass.async_block_till_done()

        assert api.get_inverter_info.await_count == 6
        assert coordinator._cancel_deferred_recovery_refresh is None
        await coordinator.async_shutdown()


async def test_unloading_cancels_a_recovery_check_that_is_waiting(hass) -> None:
    """Nothing reads the inventory after the entry is unloaded."""
    with patch("custom_components.solplanet.coordinator.monotonic", return_value=1000.0) as clock:
        api, coordinator = await _lose_a_device_during_the_cooldown(hass, clock)

        await coordinator.async_shutdown()
        assert coordinator._cancel_deferred_recovery_refresh is None

        clock.return_value = 1000.0 + RECOVERY_REFRESH_COOLDOWN.total_seconds()
        async_fire_time_changed(hass, dt_util.utcnow() + RECOVERY_REFRESH_COOLDOWN)
        await hass.async_block_till_done()
        assert api.get_inverter_info.await_count == 5


async def test_refused_write_requests_a_recovery_refresh_once_per_cooldown(hass) -> None:
    """A replaced inverter must not put the dongle back on an inventory read every minute."""
    api, runtime, coordinator = _metadata_coordinator(hass)
    runtime.data[INVERTER_IDENTIFIER] = {"new": {}, "old": {}}
    runtime.unlisted_device_ids[INVERTER_IDENTIFIER] = {"old"}

    async def refused_write() -> None:
        with pytest.raises(ServiceValidationError):
            await coordinator.set_battery_schedule_pin("old", 2500)
        await hass.async_block_till_done()

    with (
        patch("custom_components.solplanet.coordinator.monotonic", return_value=1000.0) as clock,
        patch.object(coordinator, "async_request_refresh", AsyncMock()) as request_refresh,
    ):
        await refused_write()
        assert request_refresh.await_count == 1

        for elapsed in (60, RECOVERY_REFRESH_COOLDOWN.total_seconds() - 1):
            clock.return_value = 1000.0 + elapsed
            await refused_write()
        assert request_refresh.await_count == 1
        assert coordinator._cancel_deferred_recovery_refresh is None

        clock.return_value = 1000.0 + RECOVERY_REFRESH_COOLDOWN.total_seconds()
        await refused_write()
        assert request_refresh.await_count == 2
    api.set_schedule_pin.assert_not_awaited()
    await coordinator.async_shutdown()


async def test_write_goes_through_as_soon_as_the_inventory_lists_its_inverter_again(hass) -> None:
    """The refused write is not replayed; the next one succeeds without waiting for the cooldown."""
    api, runtime, coordinator = _metadata_coordinator(hass)
    _list_hybrids(api, "inv")
    await _refresh(hass, coordinator)
    # One reply left the inverter out, and the follow-up read did too.
    runtime.unlisted_device_ids[INVERTER_IDENTIFIER] = {"inv"}
    runtime.unlisted_device_ids[BATTERY_IDENTIFIER] = {"inv"}
    api.get_schedule.return_value = _complete_schedule(pin=2500)

    with patch("custom_components.solplanet.coordinator.monotonic", return_value=1000.0) as clock:
        with pytest.raises(ServiceValidationError):
            await coordinator.set_battery_schedule_pin("inv", 2500)
        api.set_schedule_pin.assert_not_awaited()
        await hass.async_block_till_done()
        assert api.get_inverter_info.await_count == 2
        assert runtime.is_listed(INVERTER_IDENTIFIER, "inv")

        clock.return_value += 60
        await coordinator.set_battery_schedule_pin("inv", 2500)
    api.set_schedule_pin.assert_awaited_once_with(2500)
    await coordinator.async_shutdown()


@pytest.mark.asyncio
async def test_dongle_metadata_success_and_fallbacks() -> None:
    """Dongle metadata preserves diagnostics when network reads fail."""
    hass = HomeAssistant("/tmp")
    api = _api()
    runtime = SolplanetRuntimeData(api)
    runtime.data[DONGLE_IDENTIFIER] = {"dongle": {"network": {"old": True}, "warnings": {"warn": 1}}}
    coordinator = SolplanetMetadataUpdateCoordinator(hass, runtime, _entry())

    api.client.get.side_effect = [
        {"psn": "dongle", "nam": "Gateway"},
        RuntimeError("network offline"),
    ]
    await coordinator._async_update_dongle_metadata()
    assert runtime.data[DONGLE_IDENTIFIER]["dongle"] == {
        "data": {"psn": "dongle", "nam": "Gateway"},
        "network": {"old": True},
        "warnings": {"warn": 1},
    }

    api.client.get.reset_mock(side_effect=True)
    api.client.get.side_effect = RuntimeError("offline")
    before = runtime.data[DONGLE_IDENTIFIER]
    await coordinator._async_update_dongle_metadata()
    assert runtime.data[DONGLE_IDENTIFIER] is before

    api.client.get.side_effect = None
    api.client.get.return_value = ["unexpected"]
    await coordinator._async_update_dongle_metadata()
    assert runtime.data[DONGLE_IDENTIFIER] is before


@pytest.mark.asyncio
async def test_inverter_metadata_success_and_read_failure() -> None:
    """Inverter metadata retains telemetry and tolerates setting-read failures."""
    hass = HomeAssistant("/tmp")
    api = _api()
    runtime = SolplanetRuntimeData(api)
    runtime.data[INVERTER_IDENTIFIER] = {"inv": {"data": {"pac": 5}}}
    coordinator = SolplanetMetadataUpdateCoordinator(hass, runtime, _entry())
    info = SimpleNamespace(isn="inv")

    api.modbus_read_holding_registers.return_value = [1]
    await coordinator._async_update_inverter_metadata([SimpleNamespace(isn=None), info])
    assert runtime.data[INVERTER_IDENTIFIER]["inv"] == {
        "data": {"pac": 5},
        "info": info,
        "more_settings": {"power_on": True},
    }

    api.modbus_read_holding_registers.side_effect = RuntimeError("unsupported")
    await coordinator._async_update_inverter_metadata([info])
    assert runtime.data[INVERTER_IDENTIFIER]["inv"]["more_settings"] == {"power_on": True}

    api.modbus_read_holding_registers.side_effect = None
    api.modbus_read_holding_registers.return_value = 0
    await coordinator._async_update_inverter_metadata([info])
    assert runtime.data[INVERTER_IDENTIFIER]["inv"]["more_settings"] == {"power_on": False}

    api.modbus_read_holding_registers.return_value = []
    await coordinator._async_update_inverter_metadata([info])
    assert runtime.data[INVERTER_IDENTIFIER]["inv"]["more_settings"] == {"power_on": False}


@pytest.mark.asyncio
async def test_battery_metadata_protocol_inventory_and_success() -> None:
    """Battery metadata handles protocol limits and populates storage devices."""
    hass = HomeAssistant("/tmp")
    api = _api(version="v1")
    runtime = SolplanetRuntimeData(api)
    coordinator = SolplanetMetadataUpdateCoordinator(hass, runtime, _entry())
    storage = SimpleNamespace(isn="bat", isStorage=lambda: True)
    nonstorage = SimpleNamespace(isn="inv", isStorage=lambda: False)

    runtime.data[BATTERY_IDENTIFIER] = {"old": {}}
    await coordinator._async_update_battery_metadata([storage])
    assert runtime.data[BATTERY_IDENTIFIER] == {}

    api.version = "v2"
    await coordinator._async_update_battery_metadata([nonstorage])
    assert runtime.data[BATTERY_IDENTIFIER] == {}

    battery_info = SimpleNamespace(type=1, mod_r=2)
    api.get_schedule.return_value = {"raw": {"Pin": 1}}
    api.modbus_read_holding_registers.return_value = [1, 0, 4, 80]
    api.get_battery_info.return_value = battery_info
    modes = Mock()
    modes.get_all_modes.return_value = ["self-use"]
    modes.get_mode.return_value = "self-use"
    with patch("custom_components.solplanet.coordinator.BatteryWorkModes", return_value=modes):
        await coordinator._async_update_battery_metadata([storage])

    entry = runtime.data[BATTERY_IDENTIFIER]["bat"]
    assert entry["info"] is battery_info
    assert entry["work_modes"] == {"all": ["self-use"], "selected": "self-use"}
    assert entry["more_settings"] == {
        "power_on": True,
        "sleep_enabled": True,
        "led_color_index": 4,
        "led_brightness": 80,
    }

    api.modbus_read_holding_registers.return_value = [1]
    with patch("custom_components.solplanet.coordinator.BatteryWorkModes", return_value=modes):
        await coordinator._async_update_battery_metadata([storage])
    assert runtime.data[BATTERY_IDENTIFIER]["bat"]["more_settings"] == entry["more_settings"]


@pytest.mark.asyncio
async def test_battery_metadata_preserves_previous_values_on_failures() -> None:
    """Metadata endpoint failures do not erase known battery settings."""
    hass = HomeAssistant("/tmp")
    api = _api()
    runtime = SolplanetRuntimeData(api)
    previous = {
        "data": {"soc": 50},
        "info": None,
        "work_modes": {"all": [], "selected": None},
        "schedule": {"old": True},
        "more_settings": {"power_on": True},
        "time_of_use": {"old": True},
    }
    runtime.data[BATTERY_IDENTIFIER] = {"bat": previous}
    coordinator = SolplanetMetadataUpdateCoordinator(hass, runtime, _entry())
    storage = SimpleNamespace(isn="bat", isStorage=lambda: True)
    api.get_schedule.side_effect = RuntimeError("offline")
    api.modbus_read_holding_registers.side_effect = RuntimeError("unsupported")
    api.get_battery_info.side_effect = RuntimeError("offline")

    await coordinator._async_update_battery_metadata([storage])
    assert runtime.data[BATTERY_IDENTIFIER]["bat"] == previous


@pytest.mark.asyncio
async def test_replace_time_of_use_day_publishes_the_read_back_of_a_known_week() -> None:
    _, api, runtime, coordinator = _base_coordinator()
    known = {"Mon": {"periods": ["old"]}, "Tus": {"periods": ["kept"]}}
    runtime.data[BATTERY_IDENTIFIER] = {"bat": {"time_of_use": known}, "unread": {"time_of_use": {}}}

    await coordinator.replace_time_of_use_day("bat", "Mon", {"plan": []})

    api.replace_time_of_use_day.assert_awaited_once_with("Mon", {"plan": []})
    assert runtime.data[BATTERY_IDENTIFIER]["bat"]["time_of_use"] == {
        "Mon": {"periods": []},
        "Tus": {"periods": ["kept"]},
    }
    # A week that was never read stays empty instead of showing one day.
    assert runtime.data[BATTERY_IDENTIFIER]["unread"]["time_of_use"] == {}
    runtime.coordinator.async_update_listeners.assert_called_once_with()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failure", "key"),
    [
        (NotImplementedError(), "battery_operation_unsupported_v1"),
        (RuntimeError("not shown"), "battery_operation_failed"),
    ],
)
async def test_replace_time_of_use_day_failure_keeps_the_known_week(failure: Exception, key: str) -> None:
    _, api, runtime, coordinator = _base_coordinator()
    runtime.data[BATTERY_IDENTIFIER] = {"bat": {"time_of_use": {"Mon": {"periods": ["old"]}}}}
    api.replace_time_of_use_day.side_effect = failure

    with pytest.raises(HomeAssistantError) as exc_info:
        await coordinator.replace_time_of_use_day("bat", "Mon", {"plan": []})

    assert exc_info.value.translation_key == key
    assert runtime.data[BATTERY_IDENTIFIER]["bat"]["time_of_use"] == {"Mon": {"periods": ["old"]}}


@pytest.mark.asyncio
async def test_time_of_use_schedule_is_read_only_in_time_of_use_mode() -> None:
    """The weekly plan costs seven requests, so other modes do not ask for it."""
    hass = HomeAssistant("/tmp")
    api = _api()
    api.get_time_of_use_schedule = AsyncMock(return_value={"Mon": {"periods": []}})
    runtime = SolplanetRuntimeData(api)
    coordinator = SolplanetMetadataUpdateCoordinator(hass, runtime, _entry())
    storage = SimpleNamespace(isn="bat", isStorage=lambda: True)

    api.get_battery_info.return_value = SimpleNamespace(type=1, mod_r=4)
    await coordinator._async_update_battery_metadata([storage])
    api.get_time_of_use_schedule.assert_not_awaited()
    assert runtime.data[BATTERY_IDENTIFIER]["bat"]["time_of_use"] == {}

    api.get_battery_info.return_value = SimpleNamespace(type=1, mod_r=5)
    await coordinator._async_update_battery_metadata([storage])
    api.get_time_of_use_schedule.assert_awaited_once_with()
    assert runtime.data[BATTERY_IDENTIFIER]["bat"]["time_of_use"] == {"Mon": {"periods": []}}

    # A partial or failed read keeps the last complete plan.
    api.get_time_of_use_schedule.return_value = None
    await coordinator._async_update_battery_metadata([storage])
    api.get_time_of_use_schedule.side_effect = RuntimeError("offline")
    await coordinator._async_update_battery_metadata([storage])
    assert runtime.data[BATTERY_IDENTIFIER]["bat"]["time_of_use"] == {"Mon": {"periods": []}}


@pytest.mark.asyncio
async def test_meter_metadata_prefers_app_inventory_and_falls_back() -> None:
    """V2 meter discovery prefers app data and otherwise uses legacy metadata."""
    hass = HomeAssistant("/tmp")
    api = _api()
    runtime = SolplanetRuntimeData(api)
    coordinator = SolplanetMetadataUpdateCoordinator(hass, runtime, _entry())
    app_meters = {"meter": {"app_info": {}}}

    with (
        patch.object(
            coordinator,
            "_async_get_app_meter_inventory",
            AsyncMock(return_value=(app_meters, "meter")),
        ),
        patch.object(coordinator, "_async_update_legacy_meter_metadata", AsyncMock()) as legacy,
    ):
        await coordinator._async_update_meter_metadata([])
    assert runtime.data[METER_IDENTIFIER] == app_meters
    assert runtime.app_main_meter_id == "meter"
    legacy.assert_not_awaited()

    # Without an app inventory, the legacy one is only read when no app-protocol meter is known.
    for known_meters, legacy_reads in ((app_meters, 0), ({"meter": {"info": object()}}, 1), ({}, 1)):
        runtime.data[METER_IDENTIFIER] = known_meters
        with (
            patch.object(
                coordinator,
                "_async_get_app_meter_inventory",
                AsyncMock(return_value=None),
            ),
            patch.object(coordinator, "_async_update_legacy_meter_metadata", AsyncMock()) as legacy,
        ):
            await coordinator._async_update_meter_metadata([])
        assert legacy.await_count == legacy_reads
        assert runtime.data[METER_IDENTIFIER] is known_meters


@pytest.mark.asyncio
async def test_app_meter_inventory_success_and_failures() -> None:
    """App meter discovery validates responses and preserves existing data."""
    hass = HomeAssistant("/tmp")
    api = _api()
    runtime = SolplanetRuntimeData(api)
    coordinator = SolplanetMetadataUpdateCoordinator(hass, runtime, _entry())
    previous = {"main": {"app_data": {"pac": 1}}}
    api.client.post.side_effect = [
        {
            "status": 200,
            "payload": {
                "mainMeter": [{"sn": "main", "equipModel": 1}],
                "subMeter": [{"address": 2}, "invalid"],
            },
        },
        {"status": 200, "payload": {"enabled": 1}},
    ]
    result = await coordinator._async_get_app_meter_inventory(previous)
    assert result == (
        {
            "main": {
                "app_data": {"pac": 1},
                "app_info": {"sn": "main", "equipModel": 1},
                "app_role": "main",
                "meter_req": {"enabled": 1},
            },
            "addr_2": {"app_info": {"address": 2}, "app_role": "sub"},
        },
        "main",
    )

    api.client.post.reset_mock(side_effect=True)
    api.client.post.side_effect = RuntimeError("offline")
    assert await coordinator._async_get_app_meter_inventory({}) is None

    # A reply that carries neither meter list says nothing about the meters.
    api.client.post.side_effect = None
    for reply in (
        {"status": 500},
        {"status": 200},
        {"status": 200, "payload": {}},
        {"status": 200, "payload": ["mainMeter"]},
        {"status": 200, "payload": {"mainMeter": "none", "subMeter": None}},
    ):
        api.client.post.return_value = reply
        assert await coordinator._async_get_app_meter_inventory({}) is None


@pytest.mark.asyncio
async def test_app_meter_configuration_failure_is_nonfatal() -> None:
    """A meter can be discovered even when its settings endpoint fails."""
    hass = HomeAssistant("/tmp")
    api = _api()
    runtime = SolplanetRuntimeData(api)
    coordinator = SolplanetMetadataUpdateCoordinator(hass, runtime, _entry())
    api.client.post.side_effect = [
        {
            "status": 200,
            "payload": {"mainMeter": [{"address": 7}], "subMeter": []},
        },
        RuntimeError("unsupported"),
    ]
    result = await coordinator._async_get_app_meter_inventory({})
    assert result == (
        {"addr_7": {"app_info": {"address": 7}, "app_role": "main", "app_data": None}},
        "addr_7",
    )

    api.client.post.side_effect = [
        {
            "status": 200,
            "payload": {"mainMeter": [{"address": 7}], "subMeter": []},
        },
        {"status": 500},
    ]
    result = await coordinator._async_get_app_meter_inventory({})
    assert result == (
        {"addr_7": {"app_info": {"address": 7}, "app_role": "main", "app_data": None}},
        "addr_7",
    )


@pytest.mark.asyncio
async def test_indexed_meter_discovery_uses_three_phase_get_payloads() -> None:
    """V2 fallback discovery creates main and sub-meter entries from indexed GETs."""
    hass = HomeAssistant("/tmp")
    api = _api()
    runtime = SolplanetRuntimeData(api)
    coordinator = SolplanetMetadataUpdateCoordinator(hass, runtime, _entry())
    info = SimpleNamespace(
        sn=None,
        manufactory=None,
        name=None,
        mod=6,
        sec_enb=1,
        sec_mod=7,
    )
    api.get_meter_info.return_value = info
    api.client.post.side_effect = RuntimeError("404 from getting.cgi")
    main = GetMeterDataResponse(
        tim="2026-07-23 23:14:25",
        pac=0,
        itd=9,
        otd=9,
        iet=6,
        oet=136,
        mod=6,
        meter_general={"prc": -707, "sac": 804, "avg_v": 2402},
        prc_phs=[-443, -146, -120],
    )
    sub = GetMeterDataResponse(
        tim="2026-07-23 23:15:06",
        pac=0,
        itd=3864,
        otd=0,
        iet=448,
        oet=0,
        mod=7,
        meter_general={"prc": 156, "sac": 158, "avg_v": 2409},
        prc_phs=[103, 24, 28],
    )
    api.get_meter_data.side_effect = [main, sub]

    await coordinator._async_update_meter_metadata([SimpleNamespace(isn="INVERTER-SERIAL")])

    assert runtime.data[METER_IDENTIFIER] == {
        "INVERTER-SERIAL": {
            "info": info,
            "data": main,
            "model_name": "EASTRON SEM3-M-2L-CT1 (Grid)",
        },
        "INVERTER-SERIAL_sub1": {
            "info": info,
            "data": sub,
            "model_name": "EASTRON SEM3-M-2L-CT2",
            "submeter_index": 1,
            "is_submeter": True,
        },
    }
    api.client.post.assert_awaited_once_with(
        "getting.cgi",
        {"cmd": "get_app_dev_info_req", "payload": {"type": [4]}},
    )
    assert api.get_meter_data.await_args_list == [
        call(submeter=None),
        call(submeter=1),
    ]


@pytest.mark.asyncio
async def test_indexed_meter_discovery_ignores_failed_submeter_probe() -> None:
    """A failed secondary probe does not discard the available main meter."""
    hass = HomeAssistant("/tmp")
    api = _api()
    runtime = SolplanetRuntimeData(api)
    coordinator = SolplanetMetadataUpdateCoordinator(hass, runtime, _entry())
    info = SimpleNamespace(sn="meter", mod=6, sec_enb="1", sec_mod=7)
    main = GetMeterDataResponse(tim="now", pac=1)
    api.get_meter_info.return_value = info
    api.get_meter_data.side_effect = [main, RuntimeError("offline")]

    await coordinator._async_update_legacy_meter_metadata([], {})

    assert runtime.data[METER_IDENTIFIER] == {
        "meter": {
            "info": info,
            "data": main,
            "model_name": "EASTRON SEM3-M-2L-CT1 (Grid)",
        }
    }
    assert api.get_meter_data.await_args_list == [
        call(submeter=None),
        call(submeter=1),
    ]


@pytest.mark.asyncio
async def test_legacy_meter_metadata_paths() -> None:
    """Legacy meter discovery handles new, existing, invalid, and missing meters."""
    hass = HomeAssistant("/tmp")
    api = _api(version="v1")
    runtime = SolplanetRuntimeData(api)
    coordinator = SolplanetMetadataUpdateCoordinator(hass, runtime, _entry())
    inverter = SimpleNamespace(isn="fallback")
    info = SimpleNamespace(sn="meter")
    data = SimpleNamespace(tim="now")
    api.get_meter_info.return_value = info
    api.get_meter_data.return_value = data

    await coordinator._async_update_legacy_meter_metadata([inverter], {})
    assert runtime.data[METER_IDENTIFIER] == {"meter": {"info": info, "data": data}}

    await coordinator._async_update_legacy_meter_metadata([inverter], {"meter": {"data": data}})
    assert api.get_meter_data.await_count == 1

    api.get_meter_info.side_effect = RuntimeError("offline")
    before = runtime.data[METER_IDENTIFIER]
    await coordinator._async_update_legacy_meter_metadata([inverter], {})
    assert runtime.data[METER_IDENTIFIER] is before

    api.get_meter_info.side_effect = None
    api.get_meter_info.return_value = SimpleNamespace(sn=None)
    await coordinator._async_update_legacy_meter_metadata([], {})
    assert runtime.data[METER_IDENTIFIER] is before

    api.get_meter_info.return_value = info
    api.get_meter_data.side_effect = RuntimeError("offline")
    await coordinator._async_update_legacy_meter_metadata([inverter], {})
    assert runtime.data[METER_IDENTIFIER] is before

    api.version = "v2"
    api.get_meter_data.side_effect = None
    api.get_meter_data.return_value = SimpleNamespace(tim="", pac=0, itd=0, otd=0, iet=0, oet=0)
    await coordinator._async_update_legacy_meter_metadata([inverter], {})
    assert runtime.data[METER_IDENTIFIER] is before


@pytest.mark.asyncio
async def test_legacy_meter_metadata_reuses_existing_entry_without_probe() -> None:
    """Existing legacy meters preserve telemetry until their live coordinator polls."""
    hass = HomeAssistant("/tmp")
    api = _api(version="v1")
    runtime = SolplanetRuntimeData(api)
    coordinator = SolplanetMetadataUpdateCoordinator(hass, runtime, _entry())
    info = SimpleNamespace(sn="meter")
    existing_data = SimpleNamespace(tim="previous")
    api.get_meter_info.return_value = info

    await coordinator._async_update_legacy_meter_metadata([], {"meter": {"data": existing_data}})

    assert runtime.data[METER_IDENTIFIER] == {"meter": {"info": info, "data": existing_data}}
    api.get_meter_data.assert_not_awaited()


@pytest.mark.asyncio
async def test_battery_success_resets_zero_payload_backoff() -> None:
    """Valid battery telemetry restores the configured polling interval."""
    hass = HomeAssistant("/tmp")
    api = _api()
    api.get_battery_data.return_value = SimpleNamespace(soc=50, pac=100)
    runtime = SolplanetRuntimeData(api)
    runtime.data[BATTERY_IDENTIFIER] = {"bat": {"data": None}}
    coordinator = SolplanetBatteryUpdateCoordinator(hass, runtime, _entry(), timedelta(seconds=10))
    coordinator._zero_filled_update_count = 2
    coordinator.update_interval = timedelta(minutes=10)

    await coordinator._async_update_runtime_data()
    assert coordinator._zero_filled_update_count == 0
    assert coordinator.update_interval == timedelta(seconds=10)
    assert runtime.data[BATTERY_IDENTIFIER]["bat"]["data"].soc == 50

    await coordinator._async_update_runtime_data()
    assert coordinator._zero_filled_update_count == 0


@pytest.mark.asyncio
async def test_battery_all_failures_raise_and_empty_inventory_succeeds() -> None:
    """Battery transport failures fail the endpoint without penalizing no-battery sites."""
    hass = HomeAssistant("/tmp")
    api = _api()
    api.get_battery_data.side_effect = RuntimeError("offline")
    runtime = SolplanetRuntimeData(api)
    runtime.data[BATTERY_IDENTIFIER] = {"bat": {"data": None}}
    coordinator = SolplanetBatteryUpdateCoordinator(hass, runtime, _entry(), timedelta(seconds=10))

    with pytest.raises(RuntimeError, match="offline"):
        await coordinator._async_update_runtime_data()
    assert coordinator.failed_device_ids == {"bat"}

    runtime.data[BATTERY_IDENTIFIER] = {}
    await coordinator._async_update_runtime_data()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "missed_reply",
    [
        RuntimeError("app protocol offline"),
        {"status": 500},
        {"status": 200},
        {"status": 200, "payload": {}},
        {"status": 200, "payload": {"mainMeter": "none"}},
    ],
    ids=["request-fails", "error-status", "no-payload", "no-meter-lists", "malformed-list"],
)
async def test_known_app_meter_is_kept_when_one_app_inventory_is_missed(
    missed_reply: dict | Exception,
) -> None:
    """A missed app inventory must not describe the same meter again through the legacy endpoint.

    The legacy endpoint answers for the same hardware. Reading it here gave the meter a second
    set of entities, which froze at their last value once the app inventory answered again.
    """
    hass = HomeAssistant("/tmp")
    api = _api()
    runtime = SolplanetRuntimeData(api)
    metadata = SolplanetMetadataUpdateCoordinator(hass, runtime, _entry())
    live = SolplanetMeterUpdateCoordinator(hass, runtime, _entry(), timedelta(seconds=10))
    read = _inventory_reader(api, metadata)
    inverter = GetInverterInfoItemResponse(isn="inv")
    app_inventory = {"status": 200, "payload": {"mainMeter": [{"sn": "app"}]}}
    api.client.post.side_effect = [app_inventory, {"status": 200}]
    await read(inverter)
    meters = runtime.data[METER_IDENTIFIER]
    assert meters == {
        "app": {"app_info": {"sn": "app"}, "app_role": "main", "app_data": None, "meter_req": {}}
    }

    # The legacy endpoint would answer for the same serial.
    api.get_meter_info.side_effect = None
    api.get_meter_info.return_value = SimpleNamespace(sn="app")
    api.get_meter_data.return_value = GetMeterDataResponse(tim="legacy", pac=100)
    api.client.post.side_effect = [missed_reply]
    await read(inverter)

    api.get_meter_info.assert_not_awaited()
    api.get_meter_data.assert_not_awaited()
    assert runtime.data[METER_IDENTIFIER] is meters
    assert set(meters["app"]) == {"app_info", "app_role", "app_data", "meter_req"}
    assert metadata._new_device_ids == {}
    assert not runtime.unlisted_device_ids.get(METER_IDENTIFIER)

    # The meter is still read through the app protocol.
    api.client.post.side_effect = [{"status": 200, "payload": {"power": 300}}]
    await live._async_update_runtime_data()
    assert meters["app"]["app_data"] == {"power": 300}
    assert live.failed_device_ids == set()


def _app_meter_coordinators():
    """Return the metadata and live meter coordinators of one gateway, with an inventory reader."""
    hass = HomeAssistant("/tmp")
    api = _api()
    runtime = SolplanetRuntimeData(api)
    metadata = SolplanetMetadataUpdateCoordinator(hass, runtime, _entry())
    live = SolplanetMeterUpdateCoordinator(hass, runtime, _entry(), timedelta(seconds=10))
    runtime.metadata_coordinator = SimpleNamespace(async_request_recovery_refresh=Mock())
    read_inventory = _inventory_reader(api, metadata)

    async def read(payload: dict, *, meter_settings: bool = True) -> None:
        """Answer the app meter inventory, and the settings request a listed main meter adds."""
        replies = [{"status": 200, "payload": payload}]
        if meter_settings:
            replies.append({"status": 200, "payload": {"regulate": 10}})
        api.client.post.reset_mock()
        api.client.post.side_effect = replies
        await read_inventory(GetInverterInfoItemResponse(isn="inv"))
        assert api.client.post.await_count == len(replies)

    async def poll(reading: dict | None) -> None:
        """Run one live poll; `reading` is what the gateway would answer, None if not asked."""
        api.client.post.reset_mock()
        api.client.post.side_effect = [{"status": 200, "payload": reading}]
        await live._async_update_runtime_data()
        assert api.client.post.await_count == (0 if reading is None else 1)

    return api, runtime, metadata, live, read, poll


@pytest.mark.asyncio
async def test_app_inventory_that_lists_no_meters_stops_reading_and_writing_the_known_meter() -> None:
    """An inventory that answers with empty lists is evidence; a missed one is not."""
    api, runtime, metadata, live, read, poll = _app_meter_coordinators()
    await read({"mainMeter": [{"sn": "app"}]})
    validate_meter_write_target(runtime, "app")
    metadata._device_went_missing = False

    # The legacy endpoint would answer for the same serial, but it is not asked.
    api.get_meter_info.side_effect = None
    api.get_meter_info.return_value = SimpleNamespace(sn="app")
    await read({"mainMeter": [], "subMeter": []}, meter_settings=False)

    assert set(runtime.data[METER_IDENTIFIER]) == {"app"}
    assert runtime.unlisted_device_ids[METER_IDENTIFIER] == {"app"}
    assert metadata._device_went_missing
    api.get_meter_info.assert_not_awaited()

    await poll(None)
    assert live.failed_device_ids == {"app"}
    with pytest.raises(ServiceValidationError) as exc_info:
        await live.set_meter_power_limit({"target": 500}, sn="app")
    _assert_translated_exception(exc_info.value, "device_not_reported", {"serial": "app"})
    api.client.post.assert_not_awaited()
    runtime.coordinator.async_request_recovery_refresh.assert_called_once_with()

    await read({"mainMeter": [{"sn": "app"}], "subMeter": []})
    assert not runtime.unlisted_device_ids[METER_IDENTIFIER]
    validate_meter_write_target(runtime, "app")
    await poll({"power": 300})
    assert runtime.data[METER_IDENTIFIER]["app"]["app_data"] == {"power": 300}
    assert live.failed_device_ids == set()


@pytest.mark.asyncio
async def test_each_app_meter_list_only_speaks_for_its_own_role() -> None:
    """A missing or malformed list is no evidence that its meters are gone."""
    _api_double, runtime, _metadata, _live, read, poll = _app_meter_coordinators()
    await read({"mainMeter": [{"sn": "main"}], "subMeter": [{"sn": "sub"}]})

    def unlisted() -> set[str]:
        return runtime.unlisted_device_ids[METER_IDENTIFIER]

    # No main meter is listed, and nothing is said about sub-meters.
    await read({"mainMeter": []}, meter_settings=False)
    assert unlisted() == {"main"}
    assert set(runtime.data[METER_IDENTIFIER]) == {"sub", "main"}

    # An entry that cannot be read makes the sub-meter list no evidence either.
    await read({"mainMeter": [{"sn": "main"}], "subMeter": ["unreadable"]})
    assert unlisted() == set()

    await read({"mainMeter": [{"sn": "main"}], "subMeter": []})
    assert unlisted() == {"sub"}

    # A meter that is already unlisted is not listed again by a reply that leaves its list out.
    await read({"mainMeter": [{"sn": "main"}]})
    assert unlisted() == {"sub"}
    assert runtime.data[METER_IDENTIFIER]["sub"]["app_role"] == "sub"

    # A reply that says nothing about main meters leaves the main meter in its place.
    await read({"subMeter": [{"sn": "sub"}]})
    assert unlisted() == set()
    assert runtime.app_main_meter_id == "main"
    await poll({"power": 300})
    assert runtime.data[METER_IDENTIFIER]["main"]["app_data"] == {"power": 300}

    # Unless that reply names it as a sub-meter.
    await read({"subMeter": [{"sn": "sub"}, {"sn": "main"}]}, meter_settings=False)
    assert runtime.app_main_meter_id is None
    await poll(None)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "record",
    [{}, {"sn": ""}, {"sn": None, "address": None}, {"address": True}, {"address": ""}, "invalid"],
    ids=["empty", "blank-serial", "null-identity", "boolean-address", "blank-address", "not-a-record"],
)
async def test_meter_record_without_an_identity_is_neither_a_meter_nor_evidence(record: object) -> None:
    """It must not become a device that takes the reading and accepts a power-limit write."""
    _api_double, runtime, metadata, _live, read, poll = _app_meter_coordinators()
    await read({"mainMeter": [{"sn": "a"}]})
    metadata._device_went_missing = False

    await read({"mainMeter": [record]}, meter_settings=False)

    assert set(runtime.data[METER_IDENTIFIER]) == {"a"}
    assert runtime.is_listed(METER_IDENTIFIER, "a")
    assert not metadata._device_went_missing
    assert runtime.app_main_meter_id == "a"
    await poll({"power": 300})
    assert runtime.data[METER_IDENTIFIER]["a"]["app_data"] == {"power": 300}
    validate_meter_write_target(runtime, "a")

    # With a readable sub-meter beside it, the reply is an inventory, but not of main meters.
    await read({"mainMeter": [record], "subMeter": [{"address": "2"}]})
    assert set(runtime.data[METER_IDENTIFIER]) == {"addr_2", "a"}
    assert runtime.app_main_meter_id == "a"
    assert not runtime.unlisted_device_ids[METER_IDENTIFIER]


@pytest.mark.asyncio
async def test_main_meter_kept_beside_its_replacement_gets_no_reading_and_accepts_no_write() -> None:
    """One serial owns the gateway's settings, readings and writes: the main meter the reply names."""
    api, runtime, _metadata, live, read, poll = _app_meter_coordinators()
    await read({"mainMeter": [{"sn": "a"}]})
    await poll({"power": 300})

    # The list cannot be read in full, so the old main meter stays listed beside the new one.
    await read({"mainMeter": [{"sn": "b"}, "invalid"]})
    meters = runtime.data[METER_IDENTIFIER]
    assert list(meters) == ["b", "a"]
    assert runtime.is_listed(METER_IDENTIFIER, "a")
    assert runtime.app_main_meter_id == "b"
    assert meters["b"]["meter_req"] == {"regulate": 10}
    assert "app_data" not in meters["a"]
    assert "meter_req" not in meters["a"]

    await poll({"power": 500})
    assert meters["b"]["app_data"] == {"power": 500}
    assert "app_data" not in meters["a"]

    api.client.post.reset_mock(side_effect=True)
    with pytest.raises(ServiceValidationError) as exc_info:
        await live.set_meter_power_limit({"target": 500}, sn="a")
    _assert_translated_exception(exc_info.value, "invalid_action_target", {"target": "a"})
    api.client.post.assert_not_awaited()

    api.client.post.side_effect = [{"status": 200}]
    live.hass.async_create_task = lambda coro: coro.close()
    runtime.metadata_coordinator.async_request_refresh = AsyncMock()
    await live.set_meter_power_limit({"target": 500}, sn="b")
    api.client.post.assert_awaited_once_with(
        "setting.cgi", {"cmd": "set_meter_req", "payload": {"target": 500}}
    )


@pytest.mark.asyncio
async def test_meter_that_moves_from_main_to_sub_gets_no_reading_and_accepts_no_write() -> None:
    """Cached fields outlive a role, so only the list that named the meter decides."""
    api, runtime, _metadata, live, read, poll = _app_meter_coordinators()
    meters = runtime.data
    await read({"mainMeter": [{"sn": "x"}]})
    await poll({"power": 300})
    assert meters[METER_IDENTIFIER]["x"]["app_data"] == {"power": 300}
    assert meters[METER_IDENTIFIER]["x"]["meter_req"] == {"regulate": 10}

    await read({"mainMeter": [], "subMeter": [{"sn": "x"}]}, meter_settings=False)
    former_main = meters[METER_IDENTIFIER]["x"]
    assert runtime.is_listed(METER_IDENTIFIER, "x")
    assert former_main["app_role"] == "sub"
    assert "app_data" not in former_main
    assert "meter_req" not in former_main

    await poll(None)
    assert live.failed_device_ids == set()
    with pytest.raises(ServiceValidationError) as exc_info:
        await live.set_meter_power_limit({"target": 500}, sn="x")
    _assert_translated_exception(exc_info.value, "invalid_action_target", {"target": "x"})
    api.client.post.assert_not_awaited()

    # A new main meter takes the reading, and a serial named in both lists is a main meter.
    await read({"mainMeter": [{"sn": "y"}], "subMeter": [{"sn": "x"}, {"sn": "y"}]})
    await poll({"power": 500})
    assert meters[METER_IDENTIFIER]["y"]["app_data"] == {"power": 500}
    assert meters[METER_IDENTIFIER]["y"]["app_role"] == "main"
    assert "app_data" not in meters[METER_IDENTIFIER]["x"]


@pytest.mark.asyncio
async def test_live_meter_polling_skips_an_app_meter_kept_from_an_earlier_inventory() -> None:
    """A meter left out of the latest app inventory gets no reading and is unavailable."""
    hass = HomeAssistant("/tmp")
    api = _api()
    runtime = SolplanetRuntimeData(api)
    metadata = SolplanetMetadataUpdateCoordinator(hass, runtime, _entry())
    live = SolplanetMeterUpdateCoordinator(hass, runtime, _entry(), timedelta(seconds=10))
    read = _inventory_reader(api, metadata)
    inverter = GetInverterInfoItemResponse(isn="inv")
    both = {"status": 200, "payload": {"mainMeter": [{"sn": "old"}], "subMeter": [{"sn": "sub"}]}}
    replaced = {"status": 200, "payload": {"mainMeter": [{"sn": "new"}], "subMeter": [{"sn": "sub"}]}}
    api.client.post.side_effect = [both, {"status": 200}, replaced, {"status": 200}]
    await read(inverter)
    await read(inverter)
    assert set(runtime.data[METER_IDENTIFIER]) == {"new", "sub", "old"}
    assert runtime.unlisted_device_ids[METER_IDENTIFIER] == {"old"}

    api.client.post.side_effect = [{"status": 200, "payload": {"power": 300}}]
    await live._async_update_runtime_data()
    assert runtime.data[METER_IDENTIFIER]["new"]["app_data"] == {"power": 300}
    assert runtime.data[METER_IDENTIFIER]["old"]["app_data"] is None
    assert live.failed_device_ids == {"old"}


@pytest.mark.asyncio
async def test_live_meter_polling_skips_a_legacy_meter_kept_from_an_earlier_inventory() -> None:
    """A legacy reading belongs to the meter the gateway lists now, not to a kept serial."""
    hass = HomeAssistant("/tmp")
    api = _api()
    runtime = SolplanetRuntimeData(api)
    metadata = SolplanetMetadataUpdateCoordinator(hass, runtime, _entry())
    live = SolplanetMeterUpdateCoordinator(hass, runtime, _entry(), timedelta(seconds=10))
    read = _inventory_reader(api, metadata)
    inverter = GetInverterInfoItemResponse(isn="inv")
    api.get_meter_info.side_effect = None
    api.get_meter_info.return_value = SimpleNamespace(sn="old")
    api.get_meter_data.return_value = GetMeterDataResponse(tim="first", pac=100)
    await read(inverter)
    api.get_meter_info.return_value = SimpleNamespace(sn="new")
    await read(inverter)
    assert set(runtime.data[METER_IDENTIFIER]) == {"new", "old"}

    api.get_meter_data.reset_mock()
    api.get_meter_data.return_value = GetMeterDataResponse(tim="next", pac=200)
    await live._async_update_runtime_data()
    api.get_meter_data.assert_awaited_once_with(submeter=None)
    assert runtime.data[METER_IDENTIFIER]["new"]["data"].pac == 200
    assert runtime.data[METER_IDENTIFIER]["old"]["data"].pac == 100
    assert live.failed_device_ids == {"old"}


@pytest.mark.asyncio
async def test_meter_live_polling_paths() -> None:
    """Meter polling supports app and legacy protocols and validates payloads."""
    hass = HomeAssistant("/tmp")
    api = _api()
    runtime = SolplanetRuntimeData(api)
    coordinator = SolplanetMeterUpdateCoordinator(hass, runtime, _entry(), timedelta(seconds=10))

    runtime.data[METER_IDENTIFIER] = {
        "sub": {"app_info": {}, "app_role": "sub"},
        "main": {"app_info": {}, "app_role": "main", "app_data": None},
    }
    runtime.app_main_meter_id = "main"
    api.client.post.return_value = {"status": 200, "payload": {"pac": 12}}
    await coordinator._async_update_runtime_data()
    assert runtime.data[METER_IDENTIFIER]["main"]["app_data"] == {"pac": 12}

    api.client.post.return_value = {"status": 500}
    with pytest.raises(RuntimeError, match="Unexpected get_meter_data"):
        await coordinator._async_update_runtime_data()

    runtime.data[METER_IDENTIFIER] = {
        "main": {"data": None},
        "sub": {"submeter_index": 1, "data": None},
    }
    main = GetMeterDataResponse(tim="now", meter_general={"prc": -707})
    sub = GetMeterDataResponse(tim="now", meter_general={"prc": 156})
    api.get_meter_data.side_effect = [main, sub]
    await coordinator._async_update_runtime_data()
    assert runtime.data[METER_IDENTIFIER]["main"]["data"] is main
    assert runtime.data[METER_IDENTIFIER]["sub"]["data"] is sub
    assert api.get_meter_data.await_args_list[-2:] == [
        call(submeter=None),
        call(submeter=1),
    ]
    assert coordinator.failed_device_ids == set()

    api.get_meter_data.side_effect = [RuntimeError("main offline"), sub]
    await coordinator._async_update_runtime_data()
    assert coordinator.failed_device_ids == {"main"}
    assert runtime.data[METER_IDENTIFIER]["sub"]["data"] is sub

    runtime.data[METER_IDENTIFIER] = {}
    api.get_meter_data.side_effect = None
    await coordinator._async_update_runtime_data()

    runtime.data[METER_IDENTIFIER] = {"legacy": {"data": None}}
    api.get_meter_data.return_value = SimpleNamespace(tim="now")
    await coordinator._async_update_runtime_data()
    assert runtime.data[METER_IDENTIFIER]["legacy"]["data"].tim == "now"

    api.get_meter_data.return_value = SimpleNamespace(tim="", pac=0, itd=0, otd=0, iet=0, oet=0)
    with pytest.raises(RuntimeError, match="zero-filled"):
        await coordinator._async_update_runtime_data()


@pytest.mark.asyncio
async def test_dongle_live_polling_paths() -> None:
    """Dongle warnings accept success and 404 while propagating other errors."""
    hass = HomeAssistant("/tmp")
    api = _api()
    runtime = SolplanetRuntimeData(api)
    coordinator = SolplanetDongleUpdateCoordinator(hass, runtime, _entry(), timedelta(seconds=10))

    await coordinator._async_update_runtime_data()

    runtime.data[DONGLE_IDENTIFIER] = {"dongle": {"warnings": None}}
    api.client.get.return_value = {"warning": 1}
    await coordinator._async_update_runtime_data()
    assert runtime.data[DONGLE_IDENTIFIER]["dongle"]["warnings"] == {"warning": 1}

    api.client.get.side_effect = ClientResponseError(Mock(), (), status=404)
    await coordinator._async_update_runtime_data()
    assert runtime.data[DONGLE_IDENTIFIER]["dongle"]["warnings"] == {}

    api.client.get.side_effect = ClientResponseError(Mock(), (), status=500)
    with pytest.raises(ClientResponseError):
        await coordinator._async_update_runtime_data()


@pytest.mark.parametrize("status", [0, 1])
async def test_grid_status_modbus_fallback(status: int) -> None:
    """Use the actual discovered slave and preserve fresh JSON telemetry."""
    api = _api()
    data = GetInverterDataResponse(pac=456)
    api.get_inverter_data.return_value = data
    api.get_grid_status.return_value = status
    runtime = SolplanetRuntimeData(api)
    runtime.data[INVERTER_IDENTIFIER] = {"inv": {"info": GetInverterInfoItemResponse(add=7)}}
    coordinator = SolplanetInverterUpdateCoordinator(
        HomeAssistant("/tmp"), runtime, _entry(modbus_telemetry_fallbacks=True), timedelta(seconds=60)
    )
    await coordinator.async_refresh()
    result = runtime.data[INVERTER_IDENTIFIER]["inv"]["data"]
    assert (result.grid_sts, result.pac) == (status, 456)
    assert data.grid_sts is None
    assert coordinator.last_update_success
    api.get_grid_status.assert_awaited_once_with(7)
    api.modbus_write_single_holding_register.assert_not_awaited()
    api.modbus_write_multiple_holding_registers.assert_not_awaited()


@pytest.mark.parametrize("response", [None, 2, 65535, True, "1", [1], {"exception_code": 2}])
async def test_grid_status_invalid_modbus_result_is_unknown(response: object) -> None:
    """Invalid results cannot become a connected or disconnected state."""
    api = _api()
    api.get_inverter_data.return_value = GetInverterDataResponse(pac=123)
    api.get_grid_status.return_value = response
    runtime = SolplanetRuntimeData(api)
    runtime.data[INVERTER_IDENTIFIER] = {"inv": {"info": SimpleNamespace(add=3)}}
    coordinator = SolplanetInverterUpdateCoordinator(
        HomeAssistant("/tmp"), runtime, _entry(modbus_telemetry_fallbacks=True), timedelta(seconds=60)
    )
    await coordinator.async_refresh()
    result = runtime.data[INVERTER_IDENTIFIER]["inv"]["data"]
    assert result.grid_sts is None
    assert result.pac == 123
    assert coordinator.last_update_success


async def test_grid_status_failed_read_clears_previous_state_and_recovers() -> None:
    """A timeout clears the fallback state without losing other live telemetry."""
    api = _api()
    api.get_inverter_data.side_effect = [
        GetInverterDataResponse(pac=100),
        GetInverterDataResponse(pac=200),
        GetInverterDataResponse(pac=300),
    ]
    api.get_grid_status.side_effect = [1, TimeoutError("offline"), 0]
    runtime = SolplanetRuntimeData(api)
    runtime.data[INVERTER_IDENTIFIER] = {"inv": {"info": SimpleNamespace(add=3)}}
    coordinator = SolplanetInverterUpdateCoordinator(
        HomeAssistant("/tmp"), runtime, _entry(modbus_telemetry_fallbacks=True), timedelta(seconds=60)
    )
    with patch("custom_components.solplanet.coordinator.monotonic", return_value=1000) as clock:
        for status, power in [(1, 100), (None, 200), (0, 300)]:
            await coordinator.async_refresh()
            result = runtime.data[INVERTER_IDENTIFIER]["inv"]["data"]
            assert (result.grid_sts, result.pac) == (status, power)
            assert coordinator.last_update_success
            assert not coordinator.failed_device_ids
            clock.return_value += FAILED_UPDATE_INTERVAL.total_seconds()


@pytest.mark.parametrize("address", [None, 0, -1, 248, True, "3"])
async def test_grid_status_does_not_guess_unknown_slave(address: object) -> None:
    api = _api()
    api.get_inverter_data.return_value = GetInverterDataResponse()
    runtime = SolplanetRuntimeData(api)
    runtime.data[INVERTER_IDENTIFIER] = {"inv": {"info": SimpleNamespace(add=address)}}
    coordinator = SolplanetInverterUpdateCoordinator(
        HomeAssistant("/tmp"), runtime, _entry(modbus_telemetry_fallbacks=True), timedelta(seconds=60)
    )
    await coordinator.async_refresh()
    api.get_grid_status.assert_not_awaited()
    assert runtime.data[INVERTER_IDENTIFIER]["inv"]["data"].grid_sts is None


@pytest.mark.parametrize("version, status", [("v1", None), ("v2", 0), ("v2", 1), ("v2", 2)])
async def test_grid_status_preserves_native_json_and_skips_v1(version: str, status: int | None) -> None:
    api = _api(version)
    api.get_inverter_data.return_value = GetInverterDataResponse(grid_sts=status)
    runtime = SolplanetRuntimeData(api)
    runtime.data[INVERTER_IDENTIFIER] = {"inv": {"info": SimpleNamespace(add=3)}}
    coordinator = SolplanetInverterUpdateCoordinator(
        HomeAssistant("/tmp"), runtime, _entry(modbus_telemetry_fallbacks=True), timedelta(seconds=60)
    )
    await coordinator.async_refresh()
    api.get_grid_status.assert_not_awaited()
    assert runtime.data[INVERTER_IDENTIFIER]["inv"]["data"].grid_sts == status


async def test_grid_status_is_read_for_each_discovered_inverter_under_shared_lock() -> None:
    """Two inverters get independent states using their inventory addresses."""
    api = _api()
    api.get_inverter_data.side_effect = [GetInverterDataResponse(), GetInverterDataResponse()]
    runtime = SolplanetRuntimeData(api)
    runtime.data[INVERTER_IDENTIFIER] = {
        "first": {"info": SimpleNamespace(add=3)},
        "second": {"info": SimpleNamespace(add=7)},
    }

    async def read_register(device_address: int) -> int:
        assert runtime.coordinator_lock.locked()
        return 1 if device_address == 7 else 0

    api.get_grid_status.side_effect = read_register
    coordinator = SolplanetInverterUpdateCoordinator(
        HomeAssistant("/tmp"), runtime, _entry(modbus_telemetry_fallbacks=True), timedelta(seconds=60)
    )
    await coordinator.async_refresh()
    assert runtime.data[INVERTER_IDENTIFIER]["first"]["data"].grid_sts == 0
    assert runtime.data[INVERTER_IDENTIFIER]["second"]["data"].grid_sts == 1
    assert api.get_grid_status.await_count == 2


async def test_grid_status_unsupported_register_stops_until_reload() -> None:
    """Unsupported reads stop while JSON telemetry continues, until a new coordinator."""
    api = _api()
    api.get_inverter_data.side_effect = [GetInverterDataResponse(pac=n) for n in range(4)]
    api.get_grid_status.side_effect = [NotImplementedError("unsupported"), 1]
    runtime = SolplanetRuntimeData(api)
    runtime.data[INVERTER_IDENTIFIER] = {"inv": {"info": SimpleNamespace(add=7)}}
    entry = _entry(modbus_telemetry_fallbacks=True)
    hass = HomeAssistant("/tmp")
    coordinator = SolplanetInverterUpdateCoordinator(hass, runtime, entry, timedelta(seconds=60))
    with patch("custom_components.solplanet.coordinator.monotonic", return_value=1000) as clock:
        for n, now in enumerate((1000, 1600, 100000)):
            clock.return_value = now
            await coordinator.async_refresh()
            result = runtime.data[INVERTER_IDENTIFIER]["inv"]["data"]
            assert (result.grid_sts, result.pac) == (None, n)
            assert coordinator.last_update_success
        api.get_grid_status.assert_awaited_once_with(7)

        reloaded = SolplanetInverterUpdateCoordinator(hass, runtime, entry, timedelta(seconds=60))
        await reloaded.async_refresh()
        result = runtime.data[INVERTER_IDENTIFIER]["inv"]["data"]
        assert (result.grid_sts, result.pac) == (1, 3)
        assert api.get_grid_status.await_count == 2


async def test_grid_status_backoff_is_per_address_and_native_json_takes_priority() -> None:
    api = _api()
    api.get_inverter_data.side_effect = [
        GetInverterDataResponse(),
        GetInverterDataResponse(),
        GetInverterDataResponse(grid_sts=0),
        GetInverterDataResponse(),
        GetInverterDataResponse(),
        GetInverterDataResponse(),
    ]
    api.get_grid_status.side_effect = [NotImplementedError("unsupported"), 1, 0, 1]
    runtime = SolplanetRuntimeData(api)
    runtime.data[INVERTER_IDENTIFIER] = {
        "first": {"info": SimpleNamespace(add=3)},
        "second": {"info": SimpleNamespace(add=7)},
    }
    coordinator = SolplanetInverterUpdateCoordinator(
        HomeAssistant("/tmp"), runtime, _entry(modbus_telemetry_fallbacks=True), timedelta(seconds=60)
    )
    with patch("custom_components.solplanet.coordinator.monotonic", return_value=1000):
        await coordinator.async_refresh()
        assert runtime.data[INVERTER_IDENTIFIER]["first"]["data"].grid_sts is None
        assert runtime.data[INVERTER_IDENTIFIER]["second"]["data"].grid_sts == 1
        await coordinator.async_refresh()
    assert runtime.data[INVERTER_IDENTIFIER]["first"]["data"].grid_sts == 0
    assert runtime.data[INVERTER_IDENTIFIER]["second"]["data"].grid_sts == 0
    await coordinator.async_refresh()
    assert runtime.data[INVERTER_IDENTIFIER]["first"]["data"].grid_sts is None
    assert runtime.data[INVERTER_IDENTIFIER]["second"]["data"].grid_sts == 1
    assert [c.args[0] for c in api.get_grid_status.await_args_list] == [3, 7, 7, 7]


@pytest.mark.parametrize(
    "failure", [TimeoutError("temporary"), ValueError("CRC error"), None, 65535, {"exception_code": 4}]
)
async def test_grid_status_transient_failure_retries_on_next_poll(failure: object) -> None:
    """A temporary read error must not suppress the next outage reading."""
    api = _api()
    api.get_inverter_data.side_effect = [GetInverterDataResponse() for _ in range(3)]
    api.get_grid_status.side_effect = [1, failure, 0]
    runtime = SolplanetRuntimeData(api)
    runtime.data[INVERTER_IDENTIFIER] = {"inv": {"info": SimpleNamespace(add=7)}}
    coordinator = SolplanetInverterUpdateCoordinator(
        HomeAssistant("/tmp"), runtime, _entry(modbus_telemetry_fallbacks=True), timedelta(seconds=60)
    )
    with patch("custom_components.solplanet.coordinator.monotonic", return_value=1000) as clock:
        for expected in (1, None, 0):
            await coordinator.async_refresh()
            assert runtime.data[INVERTER_IDENTIFIER]["inv"]["data"].grid_sts == expected
            assert coordinator.last_update_success
            clock.return_value += coordinator.update_interval.total_seconds()
    assert api.get_grid_status.await_count == 3


def _line_voltage_coordinator(
    api: SimpleNamespace, *, fallbacks: bool = True
) -> tuple[SolplanetRuntimeData, SolplanetInverterUpdateCoordinator]:
    """Return a coordinator for one inverter at Modbus address 7."""
    runtime = SolplanetRuntimeData(api)
    runtime.data[INVERTER_IDENTIFIER] = {"inv": {"info": GetInverterInfoItemResponse(add=7)}}
    coordinator = SolplanetInverterUpdateCoordinator(
        HomeAssistant("/tmp"), runtime, _entry(modbus_telemetry_fallbacks=fallbacks), timedelta(seconds=60)
    )
    return runtime, coordinator


async def test_line_voltages_modbus_fallback() -> None:
    """Line-to-line voltages are read from the discovered slave without changing JSON telemetry."""
    api = _api()
    data = GetInverterDataResponse(pac=456, vac=[2283, 2261, 2298])
    api.get_inverter_data.return_value = data
    runtime, coordinator = _line_voltage_coordinator(api)
    await coordinator.async_refresh()
    result = runtime.data[INVERTER_IDENTIFIER]["inv"]["data"]
    assert (result.vll, result.vac, result.pac) == ([3933, 3942, 3950], [2283, 2261, 2298], 456)
    assert data.vll is None
    api.get_line_voltages.assert_awaited_once_with(7)
    api.modbus_write_single_holding_register.assert_not_awaited()
    api.modbus_write_multiple_holding_registers.assert_not_awaited()


@pytest.mark.parametrize(
    "response", [None, 3933, [3933, 3942], [3933, 65535, 3950], [3933, True, 3950], {"exception_code": 2}]
)
async def test_line_voltages_invalid_modbus_result_is_unknown(response: object) -> None:
    api = _api()
    api.get_inverter_data.return_value = GetInverterDataResponse(pac=123)
    api.get_line_voltages.return_value = response
    runtime, coordinator = _line_voltage_coordinator(api)
    await coordinator.async_refresh()
    result = runtime.data[INVERTER_IDENTIFIER]["inv"]["data"]
    assert (result.vll, result.grid_sts, result.pac) == (None, 1, 123)
    assert coordinator.last_update_success


async def test_line_voltages_unsupported_registers_stop_without_stopping_grid_status() -> None:
    """An inverter without the registers is asked once; the grid status read keeps running."""
    api = _api()
    api.get_inverter_data.side_effect = [GetInverterDataResponse(pac=n) for n in range(3)]
    api.get_line_voltages.side_effect = NotImplementedError("unsupported")
    runtime, coordinator = _line_voltage_coordinator(api)
    for n in range(3):
        await coordinator.async_refresh()
        result = runtime.data[INVERTER_IDENTIFIER]["inv"]["data"]
        assert (result.vll, result.grid_sts, result.pac) == (None, 1, n)
    api.get_line_voltages.assert_awaited_once_with(7)
    assert api.get_grid_status.await_count == 3


@pytest.mark.parametrize(("version", "fallbacks"), [("v1", True), ("v2", False)])
async def test_line_voltages_are_not_read_for_v1_or_without_opt_in(version: str, fallbacks: bool) -> None:
    api = _api(version)
    api.get_inverter_data.return_value = GetInverterDataResponse(pac=123)
    runtime, coordinator = _line_voltage_coordinator(api, fallbacks=fallbacks)
    await coordinator.async_refresh()
    api.get_line_voltages.assert_not_awaited()
    assert runtime.data[INVERTER_IDENTIFIER]["inv"]["data"].vll is None


@pytest.mark.parametrize("configured", [None, False])
async def test_modbus_telemetry_fallbacks_requires_opt_in(configured: bool | None) -> None:
    api = _api()
    api.get_inverter_data.return_value = GetInverterDataResponse(pac=123)
    entry = MockConfigEntry(
        domain=DOMAIN, options=({} if configured is None else {CONF_MODBUS_TELEMETRY_FALLBACKS: configured})
    )
    runtime = SolplanetRuntimeData(api)
    runtime.data[INVERTER_IDENTIFIER] = {"inv": {"info": SimpleNamespace(add=7)}}
    coordinator = SolplanetInverterUpdateCoordinator(
        HomeAssistant("/tmp"), runtime, entry, timedelta(seconds=60)
    )
    await coordinator.async_refresh()
    api.get_grid_status.assert_not_awaited()
    assert runtime.data[INVERTER_IDENTIFIER]["inv"]["data"].pac == 123
    assert runtime.data[INVERTER_IDENTIFIER]["inv"]["data"].grid_sts is None


@pytest.mark.parametrize("failure", [TimeoutError(), ValueError("CRC"), None])
async def test_grid_status_repeated_failures_back_off_and_recover(failure: object) -> None:
    api = _api()
    api.get_inverter_data.side_effect = [GetInverterDataResponse(pac=n) for n in range(9)]
    api.get_grid_status.side_effect = [failure, failure, failure, failure, 1, failure, 0]
    runtime = SolplanetRuntimeData(api)
    runtime.data[INVERTER_IDENTIFIER] = {"inv": {"info": SimpleNamespace(add=7)}}
    coordinator = SolplanetInverterUpdateCoordinator(
        HomeAssistant("/tmp"), runtime, _entry(modbus_telemetry_fallbacks=True), timedelta(seconds=60)
    )
    with patch("custom_components.solplanet.coordinator.monotonic", return_value=1000) as clock:
        for n in range(3):
            await coordinator.async_refresh()
            clock.return_value += 60
        assert api.get_grid_status.await_count == 3
        await coordinator.async_refresh()
        assert api.get_grid_status.await_count == 3
        assert runtime.data[INVERTER_IDENTIFIER]["inv"]["data"].pac == 3
        assert runtime.data[INVERTER_IDENTIFIER]["inv"]["data"].grid_sts is None
        assert coordinator.last_update_success
        assert coordinator.update_interval == timedelta(seconds=60)
        clock.return_value = 1720
        await coordinator.async_refresh()
        clock.return_value = 1780
        await coordinator.async_refresh()
        assert api.get_grid_status.await_count == 4
        clock.return_value = 2320
        await coordinator.async_refresh()
        assert runtime.data[INVERTER_IDENTIFIER]["inv"]["data"].grid_sts == 1
        clock.return_value += 60
        await coordinator.async_refresh()
        clock.return_value += 60
        await coordinator.async_refresh()
        assert runtime.data[INVERTER_IDENTIFIER]["inv"]["data"].grid_sts == 0
        assert api.get_grid_status.await_count == 7


async def test_native_grid_status_resets_failure_history_without_known_address() -> None:
    api = _api()
    runtime = SolplanetRuntimeData(api)
    coordinator = SolplanetInverterUpdateCoordinator(
        HomeAssistant("/tmp"), runtime, _entry(modbus_telemetry_fallbacks=True), timedelta(seconds=60)
    )
    data = GetInverterDataResponse(grid_sts=1)
    assert await coordinator._async_add_grid_status(data, None) is data
    coordinator._grid_status_failures[7] = 2
    coordinator._grid_status_retry_after[7] = 9999
    await coordinator._async_add_grid_status(data, SimpleNamespace(add=7))
    assert not coordinator._grid_status_failures
    assert not coordinator._grid_status_retry_after
    api.get_grid_status.assert_not_awaited()


@pytest.mark.asyncio
async def test_set_battery_config_stores_verified_read_back() -> None:
    """The verified configuration updates only this battery, without a metadata refresh."""
    _, api, runtime, coordinator = _base_coordinator()
    runtime.data[BATTERY_IDENTIFIER]["bat"] = {"info": None, "work_modes": {"all": [], "selected": None}}
    runtime.coordinator.async_update_listeners = MagicMock()
    verified = GetBatteryInfoResponse(type=1, mod_r=3, discharge_max=10, charge_max=95, muf=3, mod=4, num=1)
    api.set_battery_config.return_value = verified

    await coordinator.set_battery_config("bat", mode=BatteryWorkMode("Reserve power mode", 3, 1), soc_max=95)

    api.set_battery_config.assert_awaited_once_with(
        "bat", mode=BatteryWorkMode("Reserve power mode", 3, 1), soc_min=None, soc_max=95
    )
    entry = runtime.data[BATTERY_IDENTIFIER]["bat"]
    assert entry["info"] is verified
    assert entry["work_modes"]["selected"] == BatteryWorkMode("Reserve power mode", 3, 1)
    runtime.coordinator.async_update_listeners.assert_called_once()
    runtime.coordinator.async_request_refresh.assert_not_awaited()

    # Entering Time of use mode reads its plan, which is not read in other modes; staying in it does not.
    time_of_use = GetBatteryInfoResponse(type=1, mod_r=5, discharge_max=10, charge_max=95)
    api.set_battery_config.return_value = time_of_use
    for _ in range(2):
        await coordinator.set_battery_config("bat", mode=BatteryWorkMode("Time of use mode", 5, 1))
        await asyncio.sleep(0)
        runtime.coordinator.async_request_refresh.assert_awaited_once()


@pytest.mark.asyncio
async def test_set_battery_config_ignores_unknown_battery() -> None:
    """A verified configuration for a battery not in the metadata is not stored."""
    _, api, runtime, coordinator = _base_coordinator()
    runtime.data[BATTERY_IDENTIFIER].pop("unknown", None)
    runtime.coordinator.async_update_listeners = MagicMock()
    api.set_battery_config.return_value = GetBatteryInfoResponse(
        type=1, mod_r=2, discharge_max=10, charge_max=100, muf=3, mod=4, num=1
    )

    await coordinator.set_battery_config("unknown", soc_min=10)

    assert "unknown" not in runtime.data[BATTERY_IDENTIFIER]
    runtime.coordinator.async_update_listeners.assert_not_called()


@pytest.mark.asyncio
async def test_set_battery_config_maps_errors() -> None:
    """V1, inverted SOC ranges, unverified writes and other failures surface as translated errors."""
    _, api, _runtime, coordinator = _base_coordinator()

    api.set_battery_config.side_effect = NotImplementedError
    with pytest.raises(HomeAssistantError) as exc_info:
        await coordinator.set_battery_config("bat", soc_max=95)
    _assert_translated_exception(exc_info.value, "battery_operation_unsupported_v1")

    api.set_battery_config.side_effect = InvalidBatterySocRangeError(95, 90)
    with pytest.raises(ServiceValidationError) as exc_info:
        await coordinator.set_battery_config("bat", soc_min=95)
    _assert_translated_exception(
        exc_info.value, "battery_soc_range_invalid", {"soc_min": "95", "soc_max": "90"}
    )

    stale = GetBatteryInfoResponse(type=1, mod_r=2, discharge_max=10, charge_max=90, muf=3, mod=4, num=1)
    api.set_battery_config.side_effect = BatteryConfigNotAppliedError((1, 2, 10, 95), stale, TimeoutError())
    with pytest.raises(HomeAssistantError) as exc_info:
        await coordinator.set_battery_config("bat", soc_max=95)
    _assert_translated_exception(
        exc_info.value,
        "battery_config_not_applied",
        {
            "expected": "type=1 mod_r=2 soc_min=10 soc_max=95",
            "actual": "type=1 mod_r=2 soc_min=10 soc_max=90",
        },
    )

    api.set_battery_config.side_effect = RuntimeError("offline")
    with pytest.raises(HomeAssistantError) as exc_info:
        await coordinator.set_battery_config("bat", soc_max=95)
    _assert_translated_exception(exc_info.value, "battery_operation_failed", {"error": "offline"})
