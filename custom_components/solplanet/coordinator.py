"""Solplanet data coordinator."""

from __future__ import annotations

import asyncio
import logging
from collections import defaultdict
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from time import monotonic
from typing import Any, NoReturn, TypeGuard, cast, override

from aiohttp import ClientResponseError
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .api_adapter import SolplanetApiAdapter
from .client import (
    BatteryConfigNotAppliedError,
    BatterySchedule,
    BatteryWorkMode,
    BatteryWorkModes,
    GetBatteryInfoResponse,
    GetInverterDataResponse,
    GetInverterInfoItemResponse,
    GetMeterInfoResponse,
    InvalidBatterySocRangeError,
    RawTimeOfUseDay,
    ScheduleSlot,
    TimeOfUseDay,
    TimeOfUseWeek,
    format_battery_config,
    is_grid_status,
    is_line_voltages,
    runs_schedule,
)
from .const import (
    BATTERY_IDENTIFIER,
    CONF_MODBUS_TELEMETRY_FALLBACKS,
    DISCOVERY_SIGNAL,
    DOMAIN,
    DONGLE_IDENTIFIER,
    INVERTER_IDENTIFIER,
    METER_IDENTIFIER,
    METER_MODEL_NAMES,
)
from .modbus import DataType
from .validation import (
    is_zero_filled_battery_payload,
    retain_previous_battery_energy_values,
)

_LOGGER = logging.getLogger(__name__)


def error_detail(err: Exception) -> str:
    """Return a non-empty detail for an exception, even when str(err) is empty."""
    return str(err) or type(err).__name__


LIVE_UPDATE_INTERVAL = timedelta(seconds=60)
METADATA_UPDATE_INTERVAL = timedelta(hours=1)
FAILED_UPDATE_INTERVAL = timedelta(minutes=10)
# One extra inventory read per gateway in this time, after a device goes missing from the
# inventory or a command is refused because its device is not reported.
RECOVERY_REFRESH_COOLDOWN = FAILED_UPDATE_INTERVAL
MAX_FAILED_UPDATES = 3

# Which list of the app meter inventory named a meter. Each list only speaks for its own role.
APP_METER_ROLE = "app_role"
APP_METER_MAIN = "main"
APP_METER_SUB = "sub"

type SolplanetData = dict[str, dict[str, dict[str, Any]]]
type ScheduleSlots = dict[str, list[ScheduleSlot]]
type ScheduleModifier = Callable[[ScheduleSlots], ScheduleSlots]


def _empty_data() -> SolplanetData:
    """Return the shared data structure used by all endpoint coordinators."""
    return {
        DONGLE_IDENTIFIER: {},
        INVERTER_IDENTIFIER: {},
        BATTERY_IDENTIFIER: {},
        METER_IDENTIFIER: {},
    }


@dataclass(slots=True)
class SolplanetRuntimeData:
    """Runtime state shared by all coordinators for one Solplanet gateway."""

    api: SolplanetApiAdapter
    data: SolplanetData = field(default_factory=_empty_data)
    # Unique IDs each platform has created, keyed by (platform, device type, serial), so a
    # deleted device can be forgotten as a whole, including its disabled entities.
    known_entity_ids: defaultdict[tuple[str, str, str], set[str]] = field(
        default_factory=lambda: defaultdict(set), init=False
    )
    # Known devices that the latest inventory of their type left out. They keep their entry.
    unlisted_device_ids: dict[str, set[str]] = field(default_factory=dict, init=False)
    # The one app-protocol meter the gateway's live reading, power-limit settings and
    # power-limit commands belong to. Cached fields must not decide this: they outlive it.
    app_main_meter_id: str | None = field(default=None, init=False)
    coordinator_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    metadata_coordinator: SolplanetMetadataUpdateCoordinator | None = field(default=None, init=False)
    inverter_coordinator: SolplanetDataUpdateCoordinator | None = field(default=None, init=False)
    battery_coordinator: SolplanetDataUpdateCoordinator | None = field(default=None, init=False)
    meter_coordinator: SolplanetDataUpdateCoordinator | None = field(default=None, init=False)
    dongle_coordinator: SolplanetDataUpdateCoordinator | None = field(default=None, init=False)

    @property
    def coordinator(self) -> SolplanetMetadataUpdateCoordinator:
        """Return the metadata coordinator used as the integration controller."""
        if self.metadata_coordinator is None:
            raise RuntimeError("Solplanet metadata coordinator is not initialized")
        return self.metadata_coordinator

    def coordinator_for(self, device_type: str, data_type: str) -> SolplanetDataUpdateCoordinator:
        """Return the coordinator responsible for an entity's data endpoint."""
        coordinator: SolplanetDataUpdateCoordinator | None = None

        if device_type == INVERTER_IDENTIFIER and data_type == "data":
            coordinator = self.inverter_coordinator
        elif device_type == BATTERY_IDENTIFIER and data_type == "data":
            coordinator = self.battery_coordinator
        elif device_type == METER_IDENTIFIER and data_type in {"data", "app_data"}:
            coordinator = self.meter_coordinator
        elif device_type == DONGLE_IDENTIFIER and data_type == "warnings":
            coordinator = self.dongle_coordinator

        return coordinator or self.coordinator

    def is_listed(self, device_type: str, device_id: str) -> bool:
        """Return whether the latest inventory lists a device."""
        return device_id in self.data[device_type] and device_id not in self.unlisted_device_ids.get(
            device_type, ()
        )

    def forget_device(self, device_type: str, device_id: str) -> None:
        """Drop a device that is being deleted from Home Assistant.

        Its entities go with it, so the platforms must add them again if it is listed later.
        """
        self.data[device_type].pop(device_id, None)
        self.unlisted_device_ids.get(device_type, set()).discard(device_id)
        for key in [key for key in self.known_entity_ids if key[1:] == (device_type, device_id)]:
            del self.known_entity_ids[key]

    def store_battery_info(self, sn: str, info: GetBatteryInfoResponse) -> None:
        """Store a verified battery configuration and notify its entities."""
        batteries = self.data.get(BATTERY_IDENTIFIER, {})
        if sn not in batteries:
            return
        entry = dict(batteries[sn])
        entry["info"] = info
        modes = BatteryWorkModes()
        entry["work_modes"] = {
            "all": modes.get_all_modes(info.type, info.mod_r),
            "selected": modes.get_mode(info.type, info.mod_r),
        }
        batteries[sn] = entry
        self.coordinator.async_update_listeners()

    def store_battery_schedule(self, schedule: dict[str, Any]) -> None:
        """Store a schedule read back after a write and notify the battery entities.

        The schedule belongs to the gateway, so every battery shares it.
        """
        for entry in self.data[BATTERY_IDENTIFIER].values():
            entry["schedule"] = schedule
        self.coordinator.async_update_listeners()

    def store_time_of_use_day(self, day: str, plan: TimeOfUseDay) -> None:
        """Store a weekday read back after a write and notify the battery entities.

        Only a plan that is already known is updated, so a partial week is never shown.
        """
        for entry in self.data[BATTERY_IDENTIFIER].values():
            if entry.get("time_of_use"):
                entry["time_of_use"] = {**entry["time_of_use"], day: plan}
        self.coordinator.async_update_listeners()

    async def async_request_metadata_refresh(self) -> None:
        """Refresh settings and metadata after a write."""
        await self.coordinator.async_request_refresh()


type SolplanetConfigEntry = ConfigEntry[SolplanetRuntimeData]


def _refuse_unreported_device(runtime: SolplanetRuntimeData, sn: str) -> NoReturn:
    """Refuse a command through a device the gateway does not report, and look for it again."""
    runtime.coordinator.async_request_recovery_refresh()
    raise ServiceValidationError(
        translation_domain=DOMAIN,
        translation_key="device_not_reported",
        translation_placeholders={"serial": sn},
    )


@contextmanager
def _schedule_write_errors(passthrough: type[HomeAssistantError] = ServiceValidationError) -> Iterator[None]:
    """Report a failed schedule write as a translated error, keeping errors that already are one."""
    try:
        yield
    except NotImplementedError as err:
        raise HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="battery_operation_unsupported_v1",
        ) from err
    except passthrough:
        raise
    except Exception as err:
        raise HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="battery_operation_failed",
            translation_placeholders={"error": error_detail(err)},
        ) from err


def validate_gateway_write_target(runtime: SolplanetRuntimeData, sn: str) -> None:
    """Only send a command that carries no serial through a device whose inverter is listed.

    Such a command acts on whatever hardware the gateway has now, so sending it through a
    device kept from an earlier inventory could reach its replacement. A battery is stored
    under the serial of its inverter, so the same check covers both. A battery that is left
    out while its inverter is still listed is the same hardware and stays writable.
    """
    if not runtime.is_listed(INVERTER_IDENTIFIER, sn):
        _refuse_unreported_device(runtime, sn)


def validate_meter_write_target(runtime: SolplanetRuntimeData, sn: str) -> None:
    """Gateway-wide meter commands may only target a currently listed main meter."""
    meter = runtime.data[METER_IDENTIFIER].get(sn)
    if meter is None or not runtime.is_listed(METER_IDENTIFIER, sn):
        _refuse_unreported_device(runtime, sn)
    if meter.get("is_submeter") or ("app_info" in meter and sn != runtime.app_main_meter_id):
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="invalid_action_target",
            translation_placeholders={"target": sn},
        )


class SolplanetDataUpdateCoordinator(DataUpdateCoordinator[SolplanetData]):
    """Base coordinator for one Solplanet endpoint family."""

    config_entry: SolplanetConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        runtime: SolplanetRuntimeData,
        config_entry: SolplanetConfigEntry,
        name: str,
        update_interval: timedelta,
        error_interval: timedelta = FAILED_UPDATE_INTERVAL,
    ) -> None:
        """Initialize an endpoint coordinator."""
        self.runtime = runtime
        self.__api = runtime.api
        self.config_entry_id = config_entry.entry_id
        self._default_interval = update_interval
        self._error_interval = max(update_interval, error_interval)
        self._failed_update_count = 0
        self._source_name = name
        self.failed_device_ids: set[str] = set()
        self._logged_unavailable_device_ids: set[str] = set()
        self._device_failure_counts: dict[str, int] = {}
        self._device_retry_after: dict[str, float] = {}

        super().__init__(
            hass,
            _LOGGER,
            config_entry=config_entry,
            name=f"{DOMAIN}_{name}",
            update_interval=update_interval,
        )
        # All endpoint coordinators expose the same merged cache to entities.
        self.data = runtime.data

    @property
    def api(self) -> SolplanetApiAdapter:
        """Return the API adapter for this gateway."""
        return self.__api

    def get_max_inverter_rate_w(self) -> int:
        """Return the maximum inverter rated power (W) for this config entry.

        This is sourced from `getdev.cgi?device=2` -> `inv[].rate`.
        Some features (export limits, schedule power) should scale to the inverter rating
        rather than using hard-coded defaults.
        """
        # An inverter kept from an earlier inventory may have been replaced by a smaller one,
        # so its rating only counts while no listed inverter reports one.
        listed: list[int] = []
        kept: list[int] = []
        invs = self.data.get(INVERTER_IDENTIFIER, {}) if isinstance(self.data, dict) else {}
        for serial, inv_entry in invs.items():
            info = inv_entry.get("info") if isinstance(inv_entry, dict) else None
            rate = getattr(info, "rate", None)
            if isinstance(rate, int) and rate > 0:
                (listed if self.runtime.is_listed(INVERTER_IDENTIFIER, serial) else kept).append(rate)

        return max(listed or kept, default=10000)

    @override
    async def _async_update_data(self) -> SolplanetData:
        """Fetch one endpoint family while serializing access to the gateway."""
        async with self.runtime.coordinator_lock:
            try:
                await self._async_update_runtime_data()
            except Exception as err:
                self._failed_update_count += 1
                if self._failed_update_count == MAX_FAILED_UPDATES:
                    self.update_interval = self._error_interval
                raise UpdateFailed(
                    translation_domain=DOMAIN,
                    translation_key="update_failed",
                    translation_placeholders={
                        "source": self._source_name,
                        "error": error_detail(err),
                    },
                ) from err

        if self._failed_update_count:
            self._failed_update_count = 0
            self.update_interval = self._default_interval

        return self.runtime.data

    async def _async_update_runtime_data(self) -> None:
        """Update this endpoint family's section of the shared cache."""
        raise NotImplementedError

    def _backed_off_device_ids(self, device_ids: set[str]) -> set[str]:
        """Return the devices to leave out of this update because they keep failing.

        A device that failed MAX_FAILED_UPDATES updates in a row while another one answered is
        only asked again every FAILED_UPDATE_INTERVAL, so a serial the gateway no longer knows
        is not requested every minute. If that would leave no device to ask, all are asked:
        when every device fails, the update fails and the whole poller backs off instead.
        """
        now = monotonic()
        backed_off = {
            device_id for device_id in device_ids if now < self._device_retry_after.get(device_id, 0)
        }
        return set() if backed_off == device_ids else backed_off

    def _set_failed_devices(
        self,
        failures: dict[str, Exception],
        successful_ids: set[str],
        *,
        skipped_ids: set[str] | frozenset[str] = frozenset(),
        stub_ids: set[str] | frozenset[str] = frozenset(),
    ) -> None:
        """Record what this update learned about each device and log each change once.

        `failures` were asked and failed; `successful_ids` answered with usable data. Devices in
        `skipped_ids` were not asked because they are backed off, and those in `stub_ids`
        answered with nothing usable. Neither is a failure or a recovery, so they stay as they
        were: unavailable if they were failing, available if they were not.

        A device that stops answering while its peers update is logged once, and once more when it
        answers again. When every device that was asked fails, the update itself fails and Home
        Assistant logs that instead.
        """
        still_failed = (skipped_ids | stub_ids) & self.failed_device_ids
        self.failed_device_ids = set(failures) | still_failed
        seen_ids = failures.keys() | successful_ids | skipped_ids | stub_ids
        for state in (self._device_failure_counts, self._device_retry_after):
            for device_id in state.keys() - seen_ids:
                del state[device_id]

        if failures and not successful_ids and not stub_ids:
            self._logged_unavailable_device_ids.intersection_update(self.failed_device_ids)
            return

        retry_after = monotonic() + FAILED_UPDATE_INTERVAL.total_seconds()
        for device_id, err in failures.items():
            if device_id not in self._logged_unavailable_device_ids:
                _LOGGER.info(
                    "Solplanet %s %s is unavailable: %s", self._source_name, device_id, error_detail(err)
                )
            failed_updates = self._device_failure_counts.get(device_id, 0) + 1
            self._device_failure_counts[device_id] = failed_updates
            if failed_updates >= MAX_FAILED_UPDATES:
                self._device_retry_after[device_id] = retry_after
        for device_id in stub_ids & self._device_retry_after.keys():
            # The retry of a backed-off device said nothing either way, so it waits again.
            self._device_retry_after[device_id] = retry_after
        for device_id in successful_ids:
            if device_id in self._logged_unavailable_device_ids:
                _LOGGER.info("Solplanet %s %s is available again", self._source_name, device_id)
            self._device_failure_counts.pop(device_id, None)
            self._device_retry_after.pop(device_id, None)
        self._logged_unavailable_device_ids = set(failures) | (
            still_failed & self._logged_unavailable_device_ids
        )

    async def set_inverter_power(self, on: bool, *, sn: str) -> None:
        """Set inverter power (offset 200). 1=on, 0=off."""
        try:
            async with self.runtime.coordinator_lock:
                validate_gateway_write_target(self.runtime, sn)
                await self.__api.modbus_write_single_holding_register(
                    data_type=DataType.U16,
                    device_address=3,
                    register_address=40201,  # 40001 + 200
                    value=1 if on else 0,
                    dry_run=False,
                )
            await self.runtime.async_request_metadata_refresh()
        except NotImplementedError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="modbus_unsupported_v1",
            ) from err
        except ServiceValidationError:
            raise
        except Exception as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="inverter_power_failed",
                translation_placeholders={"error": error_detail(err)},
            ) from err

    async def dongle_sync_time(self) -> None:
        """Sync dongle time (device=1, action=settime) using Home Assistant local time."""
        if self.__api.version != "v2":
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="dongle_operation_unsupported_v1",
            )

        now = dt_util.now()
        payload = {
            "device": 1,
            "action": "settime",
            "value": {"time": now.strftime("%Y%m%d%H%M%S")},
        }

        try:
            async with self.runtime.coordinator_lock:
                await self.__api.client.post("setting.cgi", payload)
            await self.runtime.async_request_metadata_refresh()
        except Exception as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="sync_time_failed",
                translation_placeholders={"error": error_detail(err)},
            ) from err

    async def dongle_reboot(self) -> None:
        """Reboot dongle (device=1, action=operation, reboot=1)."""
        if self.__api.version != "v2":
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="dongle_operation_unsupported_v1",
            )

        payload = {
            "device": 1,
            "action": "operation",
            "value": {"reboot": 1},
        }

        try:
            async with self.runtime.coordinator_lock:
                await self.__api.client.post("setting.cgi", payload)
        except Exception as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="reboot_dongle_failed",
                translation_placeholders={"error": error_detail(err)},
            ) from err

    async def set_meter_power_limit(self, payload: dict, *, sn: str) -> None:
        """Set meter power limit / zero export configuration (V2 app-protocol).

        This is a generic wrapper around:
          POST setting.cgi {"cmd":"set_meter_req","payload":{...}}
        """
        if self.__api.version != "v2":
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="meter_power_limit_unsupported_v1",
            )

        async with self.runtime.coordinator_lock:
            validate_meter_write_target(self.runtime, sn)
            try:
                rsp = await self.__api.client.post(
                    "setting.cgi",
                    {"cmd": "set_meter_req", "payload": payload},
                )
            except ClientResponseError as err:
                if err.status == 404:
                    raise HomeAssistantError(
                        translation_domain=DOMAIN,
                        translation_key="meter_power_limit_unavailable",
                    ) from err
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="set_meter_power_limit_failed",
                    translation_placeholders={"error": error_detail(err)},
                ) from err
            except Exception as err:
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="set_meter_power_limit_failed",
                    translation_placeholders={"error": error_detail(err)},
                ) from err

        # Expected success response:
        # {"cmd": "set_meter_rsp", "status": 200}
        if not isinstance(rsp, dict) or rsp.get("status") != 200:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="unexpected_meter_response",
                translation_placeholders={"response": str(rsp)},
            )

        self.hass.async_create_task(self.runtime.async_request_metadata_refresh())

    async def set_compatibility_meter_power_limit(self, payload: dict, *, sn: str) -> None:
        """Set the simpler meter power-limit configuration used by some V2 firmware."""
        if self.__api.version != "v2":
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="meter_power_limit_unsupported_v1",
            )

        async with self.runtime.coordinator_lock:
            validate_meter_write_target(self.runtime, sn)
            try:
                rsp = await self.__api.client.post(
                    "setting.cgi",
                    {"device": 3, "action": "setmeter", "value": payload},
                )
            except Exception as err:
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="set_meter_power_limit_failed",
                    translation_placeholders={"error": error_detail(err)},
                ) from err

        if not isinstance(rsp, dict) or rsp.get("dat") != "ok":
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="unexpected_meter_response",
                translation_placeholders={"response": str(rsp)},
            )

        self.hass.async_create_task(self.runtime.async_request_metadata_refresh())

    async def _write_battery_more_setting(self, register_offset: int, value: int, sn: str) -> None:
        """Write a battery "More Settings" register via Modbus (function 0x10)."""
        try:
            async with self.runtime.coordinator_lock:
                validate_gateway_write_target(self.runtime, sn)
                await self.__api.modbus_write_multiple_holding_registers(
                    device_address=3,
                    register_address=40001 + register_offset,
                    values=[value],
                )
            await self.runtime.async_request_metadata_refresh()
        except NotImplementedError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="modbus_unsupported_v1",
            ) from err
        except ServiceValidationError:
            raise
        except Exception as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="battery_operation_failed",
                translation_placeholders={"error": error_detail(err)},
            ) from err

    async def set_battery_power(self, on: bool, *, sn: str) -> None:
        """Set battery power (offset 1500). 1=on, 0=shutdown."""
        await self._write_battery_more_setting(register_offset=1500, value=1 if on else 0, sn=sn)

    async def set_battery_sleep_enabled(self, enabled: bool, *, sn: str) -> None:
        """Set battery sleep enabled flag (offset 1501). 0=enabled, 1=disabled."""
        await self._write_battery_more_setting(register_offset=1501, value=0 if enabled else 1, sn=sn)

    async def set_battery_led_color_index(self, index: int, *, sn: str) -> None:
        """Set battery LED color index (offset 1502)."""
        await self._write_battery_more_setting(register_offset=1502, value=int(index), sn=sn)

    async def set_battery_led_brightness(self, brightness: int, *, sn: str) -> None:
        """Set battery LED brightness percent (offset 1503)."""
        await self._write_battery_more_setting(register_offset=1503, value=int(brightness), sn=sn)

    async def set_battery_config(
        self,
        sn: str,
        *,
        mode: BatteryWorkMode | None = None,
        soc_min: int | None = None,
        soc_max: int | None = None,
    ) -> None:
        """Set work mode and SOC limits in one verified write.

        Used by the work mode select, the SOC number entities and the
        `set_battery_config` action. The write and its read-back run in a single
        gateway turn, so no poll can slip in between. Only this battery's
        configuration is refreshed from the verified read-back; no full metadata
        refresh is needed.
        """
        try:
            async with self.runtime.coordinator_lock:
                info = await self.__api.set_battery_config(sn, mode=mode, soc_min=soc_min, soc_max=soc_max)
        except NotImplementedError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="battery_operation_unsupported_v1",
            ) from err
        except InvalidBatterySocRangeError as err:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="battery_soc_range_invalid",
                translation_placeholders={"soc_min": str(err.soc_min), "soc_max": str(err.soc_max)},
            ) from err
        except BatteryConfigNotAppliedError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="battery_config_not_applied",
                translation_placeholders={
                    "expected": format_battery_config(err.expected),
                    "actual": format_battery_config(err.actual),
                },
            ) from err
        except Exception as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="battery_operation_failed",
                translation_placeholders={"error": error_detail(err)},
            ) from err
        was_time_of_use = runs_schedule(
            self.runtime.data[BATTERY_IDENTIFIER].get(sn, {}).get("info"), "time_of_use"
        )
        self.runtime.store_battery_info(sn, info)
        # The plan is only read while its mode runs, so the last one known may be missing or old.
        if runs_schedule(info, "time_of_use") and not was_time_of_use:
            self.hass.async_create_task(self.runtime.async_request_metadata_refresh())

    async def _async_read_back_schedule(self, written: dict[str, Any]) -> dict[str, Any] | None:
        """Return the schedule read straight after a write, if it shows what was written.

        Runs in the same gateway turn as the write, so only the schedule is read again instead
        of the whole inventory and every setting. `written` holds the values the write set,
        keyed like the result of `get_schedule`. None means the read failed or does not show
        those values, and the caller falls back to a full metadata refresh.
        """
        try:
            schedule = await self.__api.get_schedule()
        except Exception as err:
            _LOGGER.debug("Failed reading back the battery schedule: %s", err, exc_info=True)
            return None
        # The decoder fills missing days and powers with empty slots and zero.
        # Only publish those defaults if the dongle actually reported them.
        if not BatterySchedule.is_complete(schedule.get("raw")):
            _LOGGER.debug("Battery schedule read-back is incomplete")
            return None
        if any(schedule.get(key) != value for key, value in written.items()):
            _LOGGER.debug("Battery schedule read-back does not show the written values: %s", written)
            return None
        return schedule

    def _publish_schedule_read_back(self, schedule: dict[str, Any] | None) -> None:
        """Store a schedule read-back, or request a metadata refresh when there is none."""
        if schedule is None:
            self.hass.async_create_task(self.runtime.async_request_metadata_refresh())
            return
        self.runtime.store_battery_schedule(schedule)

    async def modify_battery_schedule(self, sn: str, modify: ScheduleModifier) -> None:
        """Apply a change to a freshly read schedule and write the result once.

        The schedule is read and written in one gateway turn, so the change is based
        on what the inverter holds now rather than on the hourly cache. `modify`
        receives a copy of the current slots per day and returns the slots to write;
        it may raise a Home Assistant error to reject the change before anything is
        written.
        """
        with _schedule_write_errors(HomeAssistantError):
            async with self.runtime.coordinator_lock:
                validate_gateway_write_target(self.runtime, sn)
                current = await self.__api.get_schedule()
                raw = current.get("raw")
                if not BatterySchedule.is_complete(raw):
                    raise ValueError("The inverter returned an empty or malformed schedule")
                slots = modify({day: list(current["slots"][day]) for day in BatterySchedule.DAYS})
                _LOGGER.debug("Setting schedule slots for %s: %s", sn, slots)
                raw_schedule = BatterySchedule.encode_schedule(
                    slots,
                    pin=raw["Pin"],
                    pout=raw["Pout"],
                )
                _LOGGER.debug("Encoded schedule: %s", raw_schedule)
                await self.__api.set_schedule_slots(raw_schedule)
                schedule = await self._async_read_back_schedule(
                    {
                        "slots": {day: slots.get(day, []) for day in BatterySchedule.DAYS},
                        "Pin": raw["Pin"],
                        "Pout": raw["Pout"],
                    }
                )
            self._publish_schedule_read_back(schedule)

    async def replace_battery_schedule_day(
        self,
        sn: str,
        day: str,
        slots: list[ScheduleSlot],
        pin: int | None = None,
        pout: int | None = None,
    ) -> None:
        """Replace one day using a fresh schedule and write the full update once."""
        with _schedule_write_errors():
            async with self.runtime.coordinator_lock:
                validate_gateway_write_target(self.runtime, sn)
                current = await self.__api.get_schedule()
                current_slots = current["slots"]
                raw_schedule = current.get("raw")
                if not BatterySchedule.is_complete(raw_schedule):
                    raise ValueError("The inverter returned an empty or malformed schedule")

                new_slots = {
                    schedule_day: list(current_slots[schedule_day]) for schedule_day in BatterySchedule.DAYS
                }
                new_slots[day] = list(slots)

                encoded_schedule = BatterySchedule.encode_schedule(
                    new_slots,
                    pin=pin if pin is not None else current["Pin"],
                    pout=pout if pout is not None else current["Pout"],
                )
                _LOGGER.debug("Replacing schedule day %s for %s", day, sn)
                await self.__api.set_schedule_slots(encoded_schedule)
                schedule = await self._async_read_back_schedule(
                    {"slots": new_slots, "Pin": encoded_schedule["Pin"], "Pout": encoded_schedule["Pout"]}
                )
            self._publish_schedule_read_back(schedule)

    async def replace_time_of_use_day(self, sn: str, day: str, plan: RawTimeOfUseDay) -> None:
        """Replace one weekday of the Time of use plan and publish the verified read-back."""
        with _schedule_write_errors():
            async with self.runtime.coordinator_lock:
                validate_gateway_write_target(self.runtime, sn)
                written = await self.__api.replace_time_of_use_day(day, plan)
            self.runtime.store_time_of_use_day(day, written)

    async def set_battery_schedule_power(
        self, pin: int | None = None, pout: int | None = None, *, sn: str
    ) -> None:
        """Set battery schedule power settings."""
        with _schedule_write_errors():
            async with self.runtime.coordinator_lock:
                validate_gateway_write_target(self.runtime, sn)
                await self.__api.set_schedule_power(pin, pout)
                schedule = await self._async_read_back_schedule(
                    {key: value for key, value in (("Pin", pin), ("Pout", pout)) if value is not None}
                )
            self._publish_schedule_read_back(schedule)

    async def set_battery_schedule_pin(self, sn: str, pin: int) -> None:
        """Set battery schedule pin."""
        with _schedule_write_errors():
            async with self.runtime.coordinator_lock:
                validate_gateway_write_target(self.runtime, sn)
                await self.__api.set_schedule_pin(pin)
                schedule = await self._async_read_back_schedule({"Pin": pin})
            self._publish_schedule_read_back(schedule)

    async def set_battery_schedule_pout(self, sn: str, pout: int) -> None:
        """Set battery schedule pout."""
        with _schedule_write_errors():
            async with self.runtime.coordinator_lock:
                validate_gateway_write_target(self.runtime, sn)
                await self.__api.set_schedule_pout(pout)
                schedule = await self._async_read_back_schedule({"Pout": pout})
            self._publish_schedule_read_back(schedule)


def _legacy_meter_payload_looks_valid(meter_data: object) -> bool:
    """Return whether legacy meter data is real rather than a zero-filled stub."""
    if meter_data is None:
        return False

    timestamp = getattr(meter_data, "tim", None)
    if isinstance(timestamp, str) and timestamp.strip():
        return True

    return any(
        isinstance(value := getattr(meter_data, attribute, None), int | float) and value != 0
        for attribute in ("pac", "itd", "otd", "iet", "oet")
    )


def _app_meter_id(meter: object) -> str | None:
    """Return the ID of an app-protocol meter record, or None when it cannot be identified."""
    if not isinstance(meter, dict):
        return None
    serial = meter.get("sn")
    if isinstance(serial, str) and serial:
        return serial
    address = meter.get("address")
    if (isinstance(address, int) and not isinstance(address, bool)) or (isinstance(address, str) and address):
        return f"addr_{address}"
    return None


def _is_enabled(value: object) -> bool:
    """Return whether a firmware enable flag is set, accepting numeric strings."""
    if isinstance(value, int):
        return value == 1
    if not isinstance(value, str):
        return False
    try:
        return int(value) == 1
    except ValueError:
        return False


class SolplanetMetadataUpdateCoordinator(SolplanetDataUpdateCoordinator):
    """Poll device inventory, settings, and other slowly changing data."""

    def __init__(
        self,
        hass: HomeAssistant,
        runtime: SolplanetRuntimeData,
        config_entry: SolplanetConfigEntry,
    ) -> None:
        """Initialize the hourly metadata coordinator."""
        self._new_device_ids: dict[str, set[str]] = {}
        self._device_went_missing = False
        self._recovery_refresh_allowed_at = 0.0
        self._cancel_deferred_recovery_refresh: CALLBACK_TYPE | None = None
        super().__init__(
            hass,
            runtime,
            config_entry,
            name="metadata",
            update_interval=METADATA_UPDATE_INTERVAL,
            error_interval=METADATA_UPDATE_INTERVAL,
        )

    @override
    async def _async_update_data(self) -> SolplanetData:
        """Refresh metadata, then announce devices first seen by this update."""
        try:
            data = await super()._async_update_data()

            coordinators = {
                INVERTER_IDENTIFIER: self.runtime.inverter_coordinator,
                BATTERY_IDENTIFIER: self.runtime.battery_coordinator,
                METER_IDENTIFIER: self.runtime.meter_coordinator,
                DONGLE_IDENTIFIER: self.runtime.dongle_coordinator,
            }
            for device_type, device_ids in self._new_device_ids.items():
                if coordinator := coordinators[device_type]:
                    await coordinator.async_refresh()
                async_dispatcher_send(
                    self.hass,
                    DISCOVERY_SIGNAL,
                    self.config_entry_id,
                    device_type,
                    device_ids,
                )

            self._new_device_ids = {}
            return data
        finally:
            if self._device_went_missing:
                # However many devices this inventory left out, one follow-up read is enough.
                self._device_went_missing = False
                self.async_request_recovery_refresh(defer=True)

    @callback
    def async_request_recovery_refresh(self, *, defer: bool = False) -> None:
        """Read the inventory again soon, at most once per cooldown for this gateway.

        One odd reply can leave a device out of the inventory, and it then stays unlisted
        until the next hourly refresh. This is requested when a device goes missing and when
        a command is refused because its device is not reported, so a reply that lists the
        device again is picked up without waiting that long.

        A request during the cooldown is dropped, unless `defer` is set: then one check is
        scheduled for the end of the cooldown. The refresh never overlaps the one that asks
        for it: Home Assistant runs a coordinator's refreshes one at a time.
        """
        remaining = self._recovery_refresh_allowed_at - monotonic()
        if remaining <= 0:
            self._async_start_recovery_refresh()
        elif defer and self._cancel_deferred_recovery_refresh is None:
            self._cancel_deferred_recovery_refresh = async_call_later(
                self.hass, remaining, self._async_start_recovery_refresh
            )

    @callback
    def _async_start_recovery_refresh(self, _now: datetime | None = None) -> None:
        """Request the inventory read and start the cooldown."""
        self._async_cancel_deferred_recovery_refresh()
        self._recovery_refresh_allowed_at = monotonic() + RECOVERY_REFRESH_COOLDOWN.total_seconds()
        # Started on the next loop iteration, once a refresh that asked for this has finished.
        # Home Assistant would otherwise find that refresh still running and wait out its
        # request cooldown before reading the inventory.
        self.hass.async_create_task(self.async_request_refresh(), eager_start=False)

    @callback
    def _async_cancel_deferred_recovery_refresh(self) -> None:
        """Drop a check that is waiting for the cooldown to end."""
        if self._cancel_deferred_recovery_refresh is not None:
            self._cancel_deferred_recovery_refresh()
            self._cancel_deferred_recovery_refresh = None

    @override
    async def async_shutdown(self) -> None:
        """Stop polling, including a recovery check that is still waiting."""
        self._async_cancel_deferred_recovery_refresh()
        await super().async_shutdown()

    @override
    async def _async_update_runtime_data(self) -> None:
        """Refresh inventory and configuration data."""
        previous = self.runtime.data.copy()
        inverter_info = await self.api.get_inverter_info()
        if not inverter_info.inv:
            raise RuntimeError("No inverters returned by the inventory endpoint")

        if self.api.version == "v2":
            await self._async_update_dongle_metadata()

        # Kept devices are restored as soon as their inventory is rebuilt, so they never
        # disappear from the cache while the requests that follow are awaited.
        await self._async_update_inverter_metadata(inverter_info.inv)
        self._keep_devices_missing_from_inventory(INVERTER_IDENTIFIER, previous)
        await self._async_update_battery_metadata(inverter_info.inv)
        self._keep_devices_missing_from_inventory(BATTERY_IDENTIFIER, previous)
        await self._async_update_meter_metadata(inverter_info.inv)
        self._keep_devices_missing_from_inventory(METER_IDENTIFIER, previous)
        self._new_device_ids = {
            device_type: devices.keys() - previous[device_type].keys()
            for device_type, devices in self.runtime.data.items()
            if devices.keys() - previous[device_type].keys()
        }

    def _keep_devices_missing_from_inventory(self, device_type: str, previous: SolplanetData) -> None:
        """Keep a known device that a fresh inventory leaves out.

        The dongle can answer the inventory request with a reply that omits a device, or that
        does not mark a hybrid inverter as a storage model. Such a reply is no proof that the
        hardware is gone, so the device keeps its entry and its entities until it is deleted
        in Home Assistant. Inverters and batteries can still be polled by serial. Meter endpoints
        lack a serial selector, so only meters in the latest inventory receive live readings.
        """
        current = self.runtime.data[device_type]
        if current is previous[device_type]:
            # No fresh inventory for this endpoint; its devices stay as they are.
            return
        was_unlisted = self.runtime.unlisted_device_ids.get(device_type, set())
        for device_id in was_unlisted & current.keys():
            _LOGGER.info("Solplanet %s %s is listed in the inventory again", device_type, device_id)
        unlisted: set[str] = set()
        for device_id, entry in previous[device_type].items():
            if device_id in current:
                continue
            if device_id not in was_unlisted:
                _LOGGER.info(
                    "Solplanet %s %s is missing from the inventory; keeping it until it is deleted",
                    device_type,
                    device_id,
                )
                self._device_went_missing = True
            unlisted.add(device_id)
            current[device_id] = entry
        self.runtime.unlisted_device_ids[device_type] = unlisted

    async def _async_update_dongle_metadata(self) -> None:
        """Refresh dongle identity and network information."""
        previous = self.runtime.data[DONGLE_IDENTIFIER]
        try:
            dongle_info = await self.api.client.get("getdev.cgi")
        except Exception as err:
            _LOGGER.debug("Failed fetching dongle metadata: %s", err, exc_info=True)
            return
        if not isinstance(dongle_info, dict):
            _LOGGER.debug("Ignoring unexpected dongle metadata: %r", dongle_info)
            return

        dongle_id = (
            dongle_info.get("psn") or dongle_info.get("ethmac") or dongle_info.get("wlanmac") or "unknown"
        )
        previous_entry = previous.get(dongle_id, {})

        try:
            network_info = await self.api.client.get("wlanget.cgi?info=2")
        except Exception as err:
            _LOGGER.debug("Failed fetching dongle network info: %s", err, exc_info=True)
            network_info = previous_entry.get("network")

        self.runtime.data[DONGLE_IDENTIFIER] = {
            dongle_id: {
                "data": dongle_info,
                "network": network_info,
                "warnings": previous_entry.get("warnings"),
            }
        }

    async def _async_update_inverter_metadata(self, inverter_info: list[GetInverterInfoItemResponse]) -> None:
        """Refresh inverter inventory and configuration."""
        previous = self.runtime.data[INVERTER_IDENTIFIER]
        power_on: bool | None = None

        try:
            power_register = await self.api.modbus_read_holding_registers(
                data_type=DataType.U16,
                device_address=3,
                register_address=40201,
                register_count=1,
            )
            if isinstance(power_register, list):
                power_register = power_register[0] if power_register else None
            if isinstance(power_register, int):
                power_on = power_register == 1
        except Exception as err:
            _LOGGER.debug("Failed reading inverter power setting: %s", err, exc_info=True)

        updated: dict[str, dict[str, Any]] = {}
        for info in inverter_info:
            if not info.isn:
                continue
            entry = dict(previous.get(info.isn, {}))
            entry.setdefault("data", None)
            entry["info"] = info
            if power_on is not None:
                entry["more_settings"] = {"power_on": power_on}
            else:
                entry.setdefault("more_settings", {})
            updated[info.isn] = entry

        self.runtime.data[INVERTER_IDENTIFIER] = updated

    async def _async_update_battery_metadata(self, inverter_info: list[GetInverterInfoItemResponse]) -> None:
        """Refresh battery inventory, schedule, and configuration."""
        if self.api.version != "v2":
            self.runtime.data[BATTERY_IDENTIFIER] = {}
            return

        battery_ids = [info.isn for info in inverter_info if info.isn and info.isStorage()]
        previous = self.runtime.data[BATTERY_IDENTIFIER]
        if not battery_ids:
            self.runtime.data[BATTERY_IDENTIFIER] = {}
            return

        schedule: dict[str, Any] | None = None
        try:
            schedule = await self.api.get_schedule()
            if not BatterySchedule.is_complete(schedule.get("raw")):
                _LOGGER.debug("Ignoring incomplete battery schedule from metadata refresh")
                schedule = None
        except Exception as err:
            _LOGGER.debug("Failed fetching battery schedule: %s", err, exc_info=True)

        more_settings: dict[str, Any] | None = None
        try:
            registers = await self.api.modbus_read_holding_registers(
                data_type=DataType.U16,
                device_address=3,
                register_address=41501,
                register_count=4,
            )
            if isinstance(registers, list) and len(registers) >= 4:
                more_settings = {
                    "power_on": int(registers[0] or 0) == 1,
                    "sleep_enabled": int(registers[1] or 0) == 0,
                    "led_color_index": int(registers[2] or 0),
                    "led_brightness": int(registers[3] or 0),
                }
        except Exception as err:
            _LOGGER.debug("Failed reading battery settings: %s", err, exc_info=True)

        updated: dict[str, dict[str, Any]] = {}
        for battery_id in battery_ids:
            previous_entry = previous.get(battery_id, {})
            entry = dict(previous_entry)
            entry.setdefault("data", None)

            info: GetBatteryInfoResponse | None
            try:
                info = await self.api.get_battery_info(battery_id)
            except Exception as err:
                _LOGGER.debug(
                    "Failed fetching battery metadata for %s: %s",
                    battery_id,
                    err,
                    exc_info=True,
                )
                info = cast(GetBatteryInfoResponse | None, previous_entry.get("info"))

            entry["info"] = info
            if info is not None:
                entry["work_modes"] = {
                    "all": BatteryWorkModes().get_all_modes(info.type, info.mod_r),
                    "selected": BatteryWorkModes().get_mode(info.type, info.mod_r),
                }
            else:
                entry.setdefault("work_modes", {"all": [], "selected": None})

            if schedule is not None:
                entry["schedule"] = schedule
            else:
                entry.setdefault("schedule", {})

            if more_settings is not None:
                entry["more_settings"] = more_settings
            else:
                entry.setdefault("more_settings", {})

            updated[battery_id] = entry

        time_of_use = await self._async_get_time_of_use_schedule(updated)
        for entry in updated.values():
            if time_of_use is not None:
                entry["time_of_use"] = time_of_use
            else:
                entry.setdefault("time_of_use", {})

        self.runtime.data[BATTERY_IDENTIFIER] = updated

    async def _async_get_time_of_use_schedule(
        self, batteries: dict[str, dict[str, Any]]
    ) -> TimeOfUseWeek | None:
        """Return the Time of use plan while a battery uses it, otherwise None.

        The plan costs one request per weekday, so it is only read in Time of use mode. A
        failed or partial read returns None and the last complete plan stays in place.
        """
        if not any(runs_schedule(entry.get("info"), "time_of_use") for entry in batteries.values()):
            return None
        try:
            return await self.api.get_time_of_use_schedule()
        except Exception as err:
            _LOGGER.debug("Failed fetching Time of use schedule: %s", err, exc_info=True)
            return None

    async def _async_update_meter_metadata(self, inverter_info: list[GetInverterInfoItemResponse]) -> None:
        """Refresh meter inventory and its power-limit configuration."""
        previous = self.runtime.data[METER_IDENTIFIER]

        if self.api.version == "v2":
            inventory = await self._async_get_app_meter_inventory(previous)
            app_meter_known = any("app_info" in entry for entry in previous.values())
            if inventory is not None and (inventory[0] or app_meter_known):
                # An inventory that lists no meters is still an inventory: the known ones it
                # leaves out are kept, but they are no longer listed.
                self.runtime.data[METER_IDENTIFIER], self.runtime.app_main_meter_id = inventory
                return
            if app_meter_known:
                # The legacy endpoint describes the same hardware through another protocol.
                # Asking it after one missed app inventory would add a second set of entities
                # for a meter that is already known, so the known meters are left as they are.
                return

        await self._async_update_legacy_meter_metadata(inverter_info, previous)

    async def _async_get_app_meter_inventory(
        self, previous: dict[str, dict[str, Any]]
    ) -> tuple[dict[str, dict[str, Any]], str | None] | None:
        """Return the app-protocol meters the gateway lists and which one is its main meter.

        None means the reply says nothing about the meters.

        The reply names main meters and sub-meters in separate lists, and each list is only
        evidence for its own role. An empty `mainMeter` list means no main meter is listed; a
        missing list, or one with a record that cannot be identified, means nothing, so the
        known meters of that role stay listed. A reply without either list is no inventory.

        The gateway's live reading, its power-limit settings and its power-limit commands all
        belong to one meter: the first main meter the reply names. A meter that is merely kept
        listed because its list was unusable does not take that place.
        """
        try:
            response = await self.api.client.post(
                "getting.cgi",
                {"cmd": "get_app_dev_info_req", "payload": {"type": [4]}},
            )
        except Exception as err:
            _LOGGER.debug("App meter inventory is unavailable: %s", err, exc_info=True)
            return None

        if not isinstance(response, dict) or response.get("status") != 200:
            return None
        payload = response.get("payload")
        if not isinstance(payload, dict):
            return None

        updated: dict[str, dict[str, Any]] = {}
        complete_roles: set[str] = set()
        main_id: str | None = None
        for role, key in ((APP_METER_MAIN, "mainMeter"), (APP_METER_SUB, "subMeter")):
            records = payload.get(key)
            if not isinstance(records, list):
                continue
            complete = True
            for meter in records:
                meter_id = _app_meter_id(meter)
                if meter_id is None:
                    # Not a device, and its list is no longer proof that another meter is gone.
                    complete = False
                    continue
                if meter_id in updated:
                    continue
                entry = dict(previous.get(meter_id, {}))
                entry["app_info"] = meter
                entry[APP_METER_ROLE] = role
                updated[meter_id] = entry
                if role == APP_METER_MAIN and main_id is None:
                    main_id = meter_id
            if complete:
                complete_roles.add(role)
        if not updated and not complete_roles:
            return None

        for meter_id, entry in previous.items():
            if (
                meter_id not in updated
                and "app_info" in entry
                and entry.get(APP_METER_ROLE) not in complete_roles
                and self.runtime.is_listed(METER_IDENTIFIER, meter_id)
            ):
                # Its list was missing or unusable, which is no evidence that it is gone.
                updated[meter_id] = entry

        kept_main_id = self.runtime.app_main_meter_id
        if (
            main_id is None
            and APP_METER_MAIN not in complete_roles
            and kept_main_id in updated
            and updated[kept_main_id][APP_METER_ROLE] == APP_METER_MAIN
        ):
            # The reply named no main meter and did not say there is none.
            main_id = kept_main_id

        for meter_id, entry in updated.items():
            if meter_id != main_id:
                # The reading and settings cached here now belong to another meter, or to none.
                updated[meter_id] = {
                    key: value for key, value in entry.items() if key not in ("app_data", "meter_req")
                }
        if main_id is None:
            return updated, None
        updated[main_id].setdefault("app_data", None)

        try:
            response = await self.api.client.post("getting.cgi", {"cmd": "get_meter_req"})
            if isinstance(response, dict) and response.get("status") == 200:
                updated[main_id]["meter_req"] = response.get("payload") or {}
        except Exception as err:
            _LOGGER.debug("Failed fetching meter configuration: %s", err, exc_info=True)

        return updated, main_id

    async def _async_update_legacy_meter_metadata(
        self,
        inverter_info: list[GetInverterInfoItemResponse],
        previous: dict[str, dict[str, Any]],
    ) -> None:
        """Refresh V1 or fallback V2 meter metadata, including a secondary meter."""
        fallback_id = next((info.isn for info in inverter_info if info.isn), None)
        try:
            info = await self.api.get_meter_info()
        except Exception as err:
            _LOGGER.debug("Failed fetching legacy meter metadata: %s", err, exc_info=True)
            return

        meter_id = info.sn or fallback_id
        if meter_id is None:
            return

        main_entry = await self._build_legacy_meter_entry(
            meter_id, info, previous.get(meter_id), submeter_index=None
        )
        if main_entry is None:
            return

        updated: dict[str, dict[str, Any]] = {meter_id: main_entry}
        if self.api.version == "v2" and _is_enabled(getattr(info, "sec_enb", None)):
            sub_id = f"{meter_id}_sub1"
            sub_entry = await self._build_legacy_meter_entry(
                sub_id, info, previous.get(sub_id), submeter_index=1
            )
            if sub_entry is not None:
                sub_entry["is_submeter"] = True
                updated[sub_id] = sub_entry

        self.runtime.data[METER_IDENTIFIER] = updated

    async def _build_legacy_meter_entry(
        self,
        meter_id: str,
        info: GetMeterInfoResponse,
        previous_entry: dict[str, Any] | None,
        *,
        submeter_index: int | None,
    ) -> dict[str, Any] | None:
        """Build one legacy meter entry, probing live data on first discovery."""
        entry = dict(previous_entry or {})
        entry["info"] = info
        model_code = (
            getattr(info, "sec_mod", None) if submeter_index is not None else getattr(info, "mod", None)
        )
        if isinstance(model_code, int):
            entry["model_name"] = METER_MODEL_NAMES.get(model_code, "")
        if submeter_index is not None:
            entry["submeter_index"] = submeter_index

        if previous_entry is None:
            try:
                data = await self.api.get_meter_data(submeter=submeter_index)
            except Exception as err:
                _LOGGER.debug(
                    "Failed probing legacy meter data for %s: %s",
                    meter_id,
                    err,
                    exc_info=True,
                )
                return None
            if self.api.version == "v2" and not _legacy_meter_payload_looks_valid(data):
                return None
            entry["data"] = data
        else:
            entry.setdefault("data", None)

        return entry


class SolplanetInverterUpdateCoordinator(SolplanetDataUpdateCoordinator):
    """Poll live inverter telemetry."""

    def __init__(
        self,
        hass: HomeAssistant,
        runtime: SolplanetRuntimeData,
        config_entry: SolplanetConfigEntry,
        update_interval: timedelta,
    ) -> None:
        """Initialize the inverter coordinator."""
        self._modbus_telemetry_fallbacks = (
            config_entry.options.get(CONF_MODBUS_TELEMETRY_FALLBACKS, False) is True
        )
        self._grid_status_retry_after: dict[int, float] = {}
        self._grid_status_failures: dict[int, int] = {}
        self._grid_status_unsupported: set[int] = set()
        self._line_voltages_retry_after: dict[int, float] = {}
        self._line_voltages_failures: dict[int, int] = {}
        self._line_voltages_unsupported: set[int] = set()
        super().__init__(
            hass,
            runtime,
            config_entry,
            name="inverter",
            update_interval=update_interval,
        )

    @override
    async def _async_update_runtime_data(self) -> None:
        """Refresh live telemetry for all discovered inverters."""
        entries = self.runtime.data[INVERTER_IDENTIFIER]
        skipped_ids = self._backed_off_device_ids(set(entries))
        failures: dict[str, Exception] = {}

        for inverter_id, entry in entries.items():
            if inverter_id in skipped_ids:
                continue
            try:
                data = await self.api.get_inverter_data(inverter_id)
                if (
                    self._modbus_telemetry_fallbacks
                    and isinstance(data, GetInverterDataResponse)
                    and self.api.version == "v2"
                ):
                    info = entry.get("info")
                    data = await self._async_add_grid_status(data, info)
                    data = await self._async_add_line_voltages(data, info)
                entry["data"] = data
            except Exception as err:
                failures[inverter_id] = err
                _LOGGER.debug(
                    "Failed fetching inverter data for %s: %s",
                    inverter_id,
                    err,
                    exc_info=True,
                )
        successful_ids = entries.keys() - failures.keys() - skipped_ids
        self._set_failed_devices(failures, successful_ids, skipped_ids=skipped_ids)
        if failures and not successful_ids:
            raise next(reversed(failures.values()))

    async def _async_add_grid_status(
        self, data: GetInverterDataResponse, info: GetInverterInfoItemResponse | None
    ) -> GetInverterDataResponse:
        """Read grid connection status when V2 JSON omits it."""
        status = await self._async_read_modbus_fallback(
            data.grid_sts,
            getattr(info, "add", None),
            self.api.get_grid_status,
            is_grid_status,
            self._grid_status_failures,
            self._grid_status_retry_after,
            self._grid_status_unsupported,
        )
        return data if status is None else replace(data, grid_sts=status)

    async def _async_add_line_voltages(
        self, data: GetInverterDataResponse, info: GetInverterInfoItemResponse | None
    ) -> GetInverterDataResponse:
        """Read line-to-line voltages, which V2 JSON does not report."""
        voltages = await self._async_read_modbus_fallback(
            data.vll,
            getattr(info, "add", None),
            self.api.get_line_voltages,
            is_line_voltages,
            self._line_voltages_failures,
            self._line_voltages_retry_after,
            self._line_voltages_unsupported,
        )
        return data if voltages is None else replace(data, vll=voltages)

    async def _async_read_modbus_fallback[T](
        self,
        reported: object,
        address: object,
        read: Callable[[int], Awaitable[object]],
        is_valid: Callable[[object], TypeGuard[T]],
        failures: dict[int, int],
        retry_after: dict[int, float],
        unsupported: set[int],
    ) -> T | None:
        """Read one value over Modbus, or return None when it is reported, unsupported or backed off."""
        if reported is not None:
            if type(address) is int:
                failures.pop(address, None)
                retry_after.pop(address, None)
            return None

        if type(address) is not int or not 1 <= address <= 247:
            return None

        if address in unsupported:
            return None

        if monotonic() < retry_after.get(address, 0):
            return None

        try:
            value = await read(address)
        except NotImplementedError:
            unsupported.add(address)
            return None
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("Failed reading %s at address %s: %s", read.__name__, address, err)
            value = None

        if is_valid(value):
            failures.pop(address, None)
            retry_after.pop(address, None)
            return value

        failed = failures.get(address, 0) + 1
        failures[address] = failed
        if failed >= MAX_FAILED_UPDATES:
            retry_after[address] = monotonic() + FAILED_UPDATE_INTERVAL.total_seconds()
        return None


class SolplanetBatteryUpdateCoordinator(SolplanetDataUpdateCoordinator):
    """Poll live battery telemetry."""

    def __init__(
        self,
        hass: HomeAssistant,
        runtime: SolplanetRuntimeData,
        config_entry: SolplanetConfigEntry,
        update_interval: timedelta,
    ) -> None:
        """Initialize the battery coordinator."""
        super().__init__(
            hass,
            runtime,
            config_entry,
            name="battery",
            update_interval=update_interval,
        )
        self._zero_filled_update_count = 0
        self._battery_energy_regression_candidates: dict[str, dict[str, tuple[float | int, int]]] = {}

    @override
    async def _async_update_runtime_data(self) -> None:
        """Refresh live telemetry for all discovered batteries."""
        entries = self.runtime.data[BATTERY_IDENTIFIER]
        skipped_ids = self._backed_off_device_ids(set(entries))
        zero_filled_ids: set[str] = set()
        failures: dict[str, Exception] = {}

        for battery_id, entry in entries.items():
            if battery_id in skipped_ids:
                continue
            try:
                data = await self.api.get_battery_data(battery_id)
                if is_zero_filled_battery_payload(data):
                    zero_filled_ids.add(battery_id)
                    _LOGGER.debug(
                        "Ignoring transient zero-filled battery data for %s",
                        battery_id,
                    )
                    continue
                candidates = self._battery_energy_regression_candidates.setdefault(battery_id, {})
                retained_fields, confirmed_fields = retain_previous_battery_energy_values(
                    data, entry.get("data"), candidates
                )
                if not candidates:
                    self._battery_energy_regression_candidates.pop(battery_id)
                if retained_fields:
                    _LOGGER.debug(
                        "Retaining previous battery energy values pending confirmation for %s: %s",
                        battery_id,
                        ", ".join(retained_fields),
                    )
                if confirmed_fields:
                    _LOGGER.debug(
                        "Accepted confirmed battery energy reset for %s: %s",
                        battery_id,
                        ", ".join(confirmed_fields),
                    )
                entry["data"] = data
            except Exception as err:
                failures[battery_id] = err
                _LOGGER.debug(
                    "Failed fetching battery data for %s: %s",
                    battery_id,
                    err,
                    exc_info=True,
                )
        # A zero-filled reply is neither a failure nor a recovery: the battery stays as it was.
        successful_ids = entries.keys() - failures.keys() - skipped_ids - zero_filled_ids
        self._set_failed_devices(failures, successful_ids, skipped_ids=skipped_ids, stub_ids=zero_filled_ids)
        if successful_ids:
            if self._zero_filled_update_count:
                self._zero_filled_update_count = 0
                self.update_interval = self._default_interval
            return

        if zero_filled_ids:
            self._zero_filled_update_count += 1
            if self._zero_filled_update_count == MAX_FAILED_UPDATES:
                self.update_interval = self._error_interval
            return

        if failures:
            raise next(reversed(failures.values()))


class SolplanetMeterUpdateCoordinator(SolplanetDataUpdateCoordinator):
    """Poll live meter telemetry."""

    def __init__(
        self,
        hass: HomeAssistant,
        runtime: SolplanetRuntimeData,
        config_entry: SolplanetConfigEntry,
        update_interval: timedelta,
    ) -> None:
        """Initialize the meter coordinator."""
        super().__init__(
            hass,
            runtime,
            config_entry,
            name="meter",
            update_interval=update_interval,
        )

    @override
    async def _async_update_runtime_data(self) -> None:
        """Refresh app-protocol or legacy meter telemetry."""
        # Both protocols address the current meter(s), not a retained serial.
        # Never route a fresh reading to a device omitted by the last inventory.
        retained = self.runtime.unlisted_device_ids.get(METER_IDENTIFIER, set())
        entries = {
            sn: entry for sn, entry in self.runtime.data[METER_IDENTIFIER].items() if sn not in retained
        }
        app_meter_ids = [meter_id for meter_id, entry in entries.items() if "app_info" in entry]

        if app_meter_ids:
            # The reading is the main meter's. Without a listed main meter it belongs to none.
            target_id = self.runtime.app_main_meter_id
            if target_id not in entries:
                target_id = None
            if target_id is not None:
                response = await self.api.client.post("getting.cgi", {"cmd": "get_meter_data_req"})
                if not isinstance(response, dict) or response.get("status") != 200:
                    raise RuntimeError(f"Unexpected get_meter_data response: {response}")
                entries[target_id]["app_data"] = response.get("payload") or {}
            self._set_failed_devices({}, set() if target_id is None else {target_id})
            self.failed_device_ids.update(retained)
            return

        failures: dict[str, Exception] = {}
        for meter_id, entry in entries.items():
            try:
                data = await self.api.get_meter_data(submeter=entry.get("submeter_index"))
                if self.api.version == "v2" and not _legacy_meter_payload_looks_valid(data):
                    raise RuntimeError("legacy meter returned an empty or zero-filled payload")
            except Exception as err:
                failures[meter_id] = err
                _LOGGER.debug("Failed fetching meter data for %s: %s", meter_id, err, exc_info=True)
            else:
                entry["data"] = data

        successful_ids = entries.keys() - failures.keys()
        self._set_failed_devices(failures, successful_ids)
        self.failed_device_ids.update(retained)
        if failures and not successful_ids:
            raise next(reversed(failures.values()))


class SolplanetDongleUpdateCoordinator(SolplanetDataUpdateCoordinator):
    """Poll changing dongle diagnostics separately from static metadata."""

    def __init__(
        self,
        hass: HomeAssistant,
        runtime: SolplanetRuntimeData,
        config_entry: SolplanetConfigEntry,
        update_interval: timedelta,
    ) -> None:
        """Initialize the dongle diagnostics coordinator."""
        super().__init__(
            hass,
            runtime,
            config_entry,
            name="dongle",
            update_interval=update_interval,
        )

    @override
    async def _async_update_runtime_data(self) -> None:
        """Refresh dongle warnings; HTTP 404 means there are no warnings."""
        entries = self.runtime.data[DONGLE_IDENTIFIER]
        if not entries:
            return

        try:
            warnings = await self.api.client.get("getdevdata.cgi?device=1")
        except ClientResponseError as err:
            if err.status != 404:
                raise
            warnings = {}

        next(iter(entries.values()))["warnings"] = warnings
