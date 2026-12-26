"""Services for Solplanet integration."""

from __future__ import annotations

from collections.abc import Callable, Mapping

import probatio
from homeassistant.core import HomeAssistant, ServiceCall, callback
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from .client import BatterySchedule, BatteryWorkModes, ScheduleSlot, TimeOfUseSchedule
from .const import BATTERY_IDENTIFIER, DOMAIN, METER_IDENTIFIER
from .coordinator import (
    ScheduleSlots,
    SolplanetConfigEntry,
    SolplanetDataUpdateCoordinator,
    error_detail,
    validate_gateway_write_target,
    validate_meter_write_target,
)

type ServiceTarget = Mapping[str, str | list[str]]
type MeterPayload = dict[str, int]
type MeterPayloadValidator = Callable[[SolplanetDataUpdateCoordinator, MeterPayload], None]


def _coerce_schedule_int(value: object) -> int:
    """Coerce integral schedule values without truncating fractions or accepting booleans."""
    if isinstance(value, bool):
        raise probatio.Invalid("Expected an integer")
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str):
        try:
            return int(value)
        except ValueError as err:
            raise probatio.Invalid("Expected an integer") from err
    raise probatio.Invalid("Expected an integer")


_REPLACE_SCHEDULE_SLOT_SCHEMA = probatio.Schema(
    {
        probatio.Required("start_hour"): probatio.All(_coerce_schedule_int, probatio.Range(min=0, max=23)),
        probatio.Required("start_minute"): probatio.All(_coerce_schedule_int, probatio.In([0, 30])),
        probatio.Required("duration"): probatio.All(_coerce_schedule_int, probatio.Range(min=1, max=4)),
        probatio.Required("mode"): probatio.In(["charge", "discharge"]),
    }
)

_SCHEDULE_POWER_SCHEMA = probatio.All(
    _coerce_schedule_int,
    probatio.Range(min=0, max=10000),
)

# The readable form of a Time of use period, as the schedule sensor shows it.
_TIME_OF_USE_POWER_SCHEMA = probatio.All(_coerce_schedule_int, probatio.Range(min=0))
_TIME_OF_USE_PERIOD_SCHEMA = probatio.Schema(
    {
        probatio.Required("start"): probatio.Match(r"^([01]\d|2[0-3]):[0-5]\d$"),
        probatio.Required("end"): probatio.Match(r"^(([01]\d|2[0-3]):[0-5]\d|24:00)$"),
        probatio.Required("power_w"): _TIME_OF_USE_POWER_SCHEMA,
        probatio.Required("target_soc"): probatio.All(_coerce_schedule_int, probatio.Range(min=0, max=100)),
        probatio.Required("grid_charge"): bool,
        probatio.Optional("grid_charge_power_w"): probatio.Any(None, _TIME_OF_USE_POWER_SCHEMA),
    }
)


def _build_target(call: ServiceCall) -> ServiceTarget:
    """
    Extract entity_id/device_id from call.data.

    Home Assistant merges any `target:` fields into `call.data` before the
    handler runs; `ServiceCall` itself has no `target` attribute.
    """
    target: dict[str, str | list[str]] = {}
    if "entity_id" in call.data:
        target["entity_id"] = call.data["entity_id"]
    if "device_id" in call.data:
        target["device_id"] = call.data["device_id"]
    return target


def _invalid_target(target_id: str) -> ServiceValidationError:
    """Explain which requested entity or device cannot receive this action."""
    return ServiceValidationError(
        translation_domain=DOMAIN,
        translation_key="invalid_action_target",
        translation_placeholders={"target": target_id},
    )


def _resolve_targets(
    hass: HomeAssistant, target: ServiceTarget, device_type: str
) -> list[tuple[SolplanetDataUpdateCoordinator, str]]:
    """Resolve every requested device against its own loaded gateway before writing."""
    entries: list[SolplanetConfigEntry] = hass.config_entries.async_loaded_entries(DOMAIN)
    loaded = {entry.entry_id: entry.runtime_data.coordinator for entry in entries}
    device_ids = target.get("device_id", [])
    selected = dict.fromkeys([device_ids] if isinstance(device_ids, str) else device_ids)
    entity_ids = target.get("entity_id", [])
    for entity_id in [entity_ids] if isinstance(entity_ids, str) else entity_ids:
        entity = er.async_get(hass).async_get(entity_id)
        if entity is None or entity.device_id is None:
            raise _invalid_target(entity_id)
        selected[entity.device_id] = None

    if not selected:
        raise ServiceValidationError(
            translation_domain=DOMAIN, translation_key=f"no_valid_{device_type}_targets"
        )

    resolved: list[tuple[SolplanetDataUpdateCoordinator, str]] = []
    prefix = f"{device_type}_"
    for device_id in selected:
        device = dr.async_get(hass).async_get(device_id)
        if device is None:
            raise _invalid_target(device_id)
        identifiers = [
            value.removeprefix(prefix)
            for domain, value in device.identifiers
            if domain == DOMAIN and value.startswith(prefix)
        ]
        if not identifiers:
            raise _invalid_target(device_id)
        coordinator = loaded.get(device.config_entry_id)
        for isn in identifiers:
            if coordinator is not None and isn in coordinator.data[device_type]:
                resolved.append((coordinator, isn))
                break
        else:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key=f"{device_type}_coordinator_not_found",
                translation_placeholders={"identifiers": ", ".join(sorted(identifiers))},
            )
    return resolved


def _resolve_schedule_gateways(
    hass: HomeAssistant, target: ServiceTarget
) -> dict[SolplanetDataUpdateCoordinator, str]:
    """Resolve the gateways whose schedule the targeted batteries share.

    A schedule write addresses the gateway rather than one battery, so it is sent once per
    gateway. Every targeted battery is checked before one is picked for its gateway: a battery
    the gateway no longer reports must stop the action, whichever order the targets come in.
    """
    targets = _resolve_targets(hass, target, BATTERY_IDENTIFIER)
    for coordinator, isn in targets:
        validate_gateway_write_target(coordinator.runtime, isn)
    return dict(targets)


def _validate_rated_power(
    gateways: dict[SolplanetDataUpdateCoordinator, str], powers: list[int | None]
) -> None:
    """Refuse a power above the rating of any targeted gateway's inverters."""
    for coordinator in gateways:
        max_rate = coordinator.get_max_inverter_rate_w()
        if any(power is not None and power > max_rate for power in powers):
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="target_exceeds_rated_power",
                translation_placeholders={"max_rate": str(max_rate)},
            )


def _invalid_schedule(err: ValueError) -> ServiceValidationError:
    return ServiceValidationError(
        translation_domain=DOMAIN,
        translation_key="invalid_schedule",
        translation_placeholders={"error": error_detail(err)},
    )


@callback
def async_setup_services(hass: HomeAssistant) -> None:
    """Set up services for Solplanet integration."""

    async def replace_schedule_day(call: ServiceCall) -> None:
        """Replace every slot for one day in a single schedule write."""
        target = _build_target(call)
        gateways = _resolve_schedule_gateways(hass, target)

        try:
            slots = [ScheduleSlot.from_dict(slot_data) for slot_data in call.data["slots"]]
            ScheduleSlot.validate_slots(slots)
        except ValueError as err:
            raise _invalid_schedule(err) from err

        _validate_rated_power(gateways, [call.data.get("pin"), call.data.get("pout")])
        for coordinator, isn in gateways.items():
            await coordinator.replace_battery_schedule_day(
                isn, call.data["day"], slots, pin=call.data.get("pin"), pout=call.data.get("pout")
            )

    async def replace_time_of_use_day(call: ServiceCall) -> None:
        """Replace the Time of use plan of each selected weekday with the same periods."""
        gateways = _resolve_schedule_gateways(hass, _build_target(call))
        periods = call.data["periods"]
        try:
            plan = TimeOfUseSchedule.encode_day(periods, call.data["energy_pattern"])
        except ValueError as err:
            raise _invalid_schedule(err) from err

        _validate_rated_power(
            gateways,
            [power for period in periods for power in (period["power_w"], period.get("grid_charge_power_w"))],
        )
        for coordinator, isn in gateways.items():
            for day in call.data["day"]:
                await coordinator.replace_time_of_use_day(isn, day, plan)

    async def set_battery_config(call: ServiceCall) -> None:
        """Set work mode and SOC limits with a single gateway write."""
        mode_name = call.data.get("mode")
        soc_min = call.data.get("soc_min")
        soc_max = call.data.get("soc_max")
        if mode_name is None and soc_min is None and soc_max is None:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="battery_config_empty",
            )
        if soc_min is not None and soc_max is not None and soc_min >= soc_max:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="battery_soc_range_invalid",
                translation_placeholders={"soc_min": str(soc_min), "soc_max": str(soc_max)},
            )
        mode = BatteryWorkModes.by_name(mode_name) if mode_name is not None else None

        target = _build_target(call)
        for coordinator, isn in _resolve_targets(hass, target, BATTERY_IDENTIFIER):
            await coordinator.set_battery_config(isn, mode=mode, soc_min=soc_min, soc_max=soc_max)

    async def set_schedule_slots(call: ServiceCall) -> None:
        """Handle set_schedule_slots service."""
        target = _build_target(call)

        day: str = call.data["day"]
        slot = ScheduleSlot(
            start_hour=call.data["start_hour"],
            start_minute=call.data["start_minute"],
            duration=call.data["duration"],
            mode=call.data["mode"],
        )

        def add_slot(slots: ScheduleSlots) -> ScheduleSlots:
            """Append the slot to the day as the inverter currently holds it."""
            day_slots = [*slots[day], slot]
            if len(day_slots) > 6:
                raise ServiceValidationError(
                    translation_domain=DOMAIN,
                    translation_key="schedule_slot_limit",
                )
            try:
                ScheduleSlot.validate_slots(day_slots)
            except ValueError as err:
                # Overlaps and slots that cross midnight.
                raise ServiceValidationError(
                    translation_domain=DOMAIN,
                    translation_key="invalid_schedule",
                    translation_placeholders={"error": error_detail(err)},
                ) from err
            return {**slots, day: day_slots}

        for coordinator, isn in _resolve_schedule_gateways(hass, target).items():
            await coordinator.modify_battery_schedule(isn, add_slot)

    async def clear_schedule(call: ServiceCall) -> None:
        """Handle clear_schedule service."""
        target = _build_target(call)

        day: str = call.data["day"]

        def clear_slots(slots: ScheduleSlots) -> ScheduleSlots:
            """Empty one day, or every day, of the schedule the inverter currently holds."""
            if day == "all":
                return {schedule_day: [] for schedule_day in BatterySchedule.DAYS}
            return {**slots, day: []}

        for coordinator, isn in _resolve_schedule_gateways(hass, target).items():
            await coordinator.modify_battery_schedule(isn, clear_slots)

    async def _apply_meter_payload(
        target: ServiceTarget,
        payload: MeterPayload,
        validator: MeterPayloadValidator | None = None,
        *,
        compatibility: bool = False,
    ) -> None:
        """Apply a meter payload to the targeted main meter device(s)."""
        meters = _resolve_targets(hass, target, METER_IDENTIFIER)
        for coordinator, isn in meters:
            if coordinator.api.version != "v2":
                raise ServiceValidationError(
                    translation_domain=DOMAIN, translation_key="meter_power_limit_unsupported_v1"
                )
            validate_meter_write_target(coordinator.runtime, isn)
            if validator is not None:
                validator(coordinator, payload)
        for coordinator, isn in dict(meters).items():
            if compatibility:
                await coordinator.set_compatibility_meter_power_limit(payload, sn=isn)
            else:
                await coordinator.set_meter_power_limit(payload, sn=isn)

    async def set_meter_limit_power(call: ServiceCall) -> None:
        """Configure meter power limit mode (ctrlType=0)."""
        target = _build_target(call)

        limit_type = int(call.data["limitType"])
        payload: MeterPayload = {
            "regulate": 10,
            "ctrlType": 0,
            "abs": int(call.data["abs"]),
            "limitType": limit_type,
            "lostTime": int(call.data["lostTime"]),
            "lostPowerMax": int(call.data["lostPowerMax"]),
            "powerDiff": int(call.data["powerDiff"]),
        }

        if limit_type == 0:
            if call.data.get("target") is None:
                raise ServiceValidationError(
                    translation_domain=DOMAIN,
                    translation_key="absolute_power_target_required",
                )
            payload["target"] = int(call.data["target"])
        else:
            if call.data.get("targetPer") is None:
                raise ServiceValidationError(
                    translation_domain=DOMAIN,
                    translation_key="percentage_power_target_required",
                )
            payload["targetPer"] = int(call.data["targetPer"])

        def _validate_power_limits(
            coordinator: SolplanetDataUpdateCoordinator, payload: MeterPayload
        ) -> None:
            max_rate = coordinator.get_max_inverter_rate_w()

            # If using absolute W targets, constrain to inverter rated power.
            if payload.get("limitType") == 0:
                target_w = int(payload.get("target") or 0)
                if target_w > max_rate:
                    raise ServiceValidationError(
                        translation_domain=DOMAIN,
                        translation_key="target_exceeds_rated_power",
                        translation_placeholders={"max_rate": str(max_rate)},
                    )

            lost_w = int(payload.get("lostPowerMax") or 0)
            if lost_w > max_rate:
                raise ServiceValidationError(
                    translation_domain=DOMAIN,
                    translation_key="lost_power_exceeds_rated_power",
                    translation_placeholders={"max_rate": str(max_rate)},
                )

        await _apply_meter_payload(target, payload, validator=_validate_power_limits)

    async def set_meter_limit_current(call: ServiceCall) -> None:
        """Configure meter current limit mode (ctrlType=1)."""
        target = _build_target(call)

        payload: MeterPayload = {
            "regulate": 10,
            "ctrlType": 1,
            # Keep vendor defaults explicitly in the payload (these were observed in the app).
            "failSafe": 1,
            "usageType": 0,
            "lostTime": int(call.data["lostTime"]),
            "lostCurrMax": int(call.data["lostCurrMax"]),
            "maxOutCurr": int(call.data["maxOutCurr"]),
            "maxInCurr": int(call.data["maxInCurr"]),
            "currDiff": int(call.data["currDiff"]),
        }

        # The inverter expects lostCurrMax in range [0..maxOutCurr].
        if payload["lostCurrMax"] > payload["maxOutCurr"]:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="lost_current_exceeds_output_current",
            )

        await _apply_meter_payload(target, payload)

    async def set_meter_zero_power(call: ServiceCall) -> None:
        """Configure meter zero power mode (ctrlType=2)."""
        target = _build_target(call)

        payload: MeterPayload = {
            "regulate": 10,
            "ctrlType": 2,
            "lostTime": int(call.data["lostTime"]),
        }

        await _apply_meter_payload(target, payload)

    async def disable_meter_power_limit(call: ServiceCall) -> None:
        """Disable meter power limit control (regulate=5)."""
        target = _build_target(call)

        await _apply_meter_payload(target, {"regulate": 5})

    async def set_compatibility_meter_power_limit(call: ServiceCall) -> None:
        """Configure the simpler setmeter power-limit protocol."""
        target = _build_target(call)
        payload: MeterPayload = {
            "enb": 1,
            "mod": 1,
            "regulate": 10 if call.data["enabled"] else 5,
            "power_limit_mode": 0,
            "com_interruption_enable_g100": 1 if call.data["fail_safe"] else 0,
            "billing_method": 0,
            "offset": 0,
            "target": round(float(call.data["target_percentage"]) * 100),
            "abs": 0,
        }
        await _apply_meter_payload(target, payload, compatibility=True)

    # Service schemas stay the same
    hass.services.async_register(
        DOMAIN,
        "replace_schedule_day",
        replace_schedule_day,
        schema=probatio.Schema(
            {
                probatio.Optional("entity_id"): probatio.Any(str, [str]),
                probatio.Optional("device_id"): probatio.Any(str, [str]),
                probatio.Required("day"): probatio.In(BatterySchedule.DAYS),
                probatio.Required("slots"): probatio.All(
                    [_REPLACE_SCHEDULE_SLOT_SCHEMA], probatio.Length(max=6)
                ),
                probatio.Optional("pin"): _SCHEDULE_POWER_SCHEMA,
                probatio.Optional("pout"): _SCHEDULE_POWER_SCHEMA,
            }
        ),
    )

    hass.services.async_register(
        DOMAIN,
        "replace_time_of_use_day",
        replace_time_of_use_day,
        schema=probatio.Schema(
            {
                probatio.Optional("entity_id"): probatio.Any(str, [str]),
                probatio.Optional("device_id"): probatio.Any(str, [str]),
                probatio.Required("day"): probatio.All(
                    cv.ensure_list, [probatio.In(BatterySchedule.DAYS)], probatio.Length(min=1)
                ),
                probatio.Required("energy_pattern"): probatio.In(list(TimeOfUseSchedule.MODES.values())),
                probatio.Required("periods"): [_TIME_OF_USE_PERIOD_SCHEMA],
            }
        ),
    )

    hass.services.async_register(
        DOMAIN,
        "set_battery_config",
        set_battery_config,
        schema=probatio.Schema(
            {
                probatio.Optional("entity_id"): probatio.Any(str, [str]),
                probatio.Optional("device_id"): probatio.Any(str, [str]),
                probatio.Optional("mode"): probatio.In(BatteryWorkModes.names()),
                probatio.Optional("soc_min"): probatio.All(
                    probatio.Coerce(int), probatio.Range(min=5, max=100)
                ),
                probatio.Optional("soc_max"): probatio.All(
                    probatio.Coerce(int), probatio.Range(min=10, max=100)
                ),
            }
        ),
    )

    hass.services.async_register(
        DOMAIN,
        "set_schedule_slots",
        set_schedule_slots,
        schema=probatio.Schema(
            {
                probatio.Optional("entity_id"): probatio.Any(str, [str]),
                probatio.Optional("device_id"): probatio.Any(str, [str]),
                probatio.Required("day"): probatio.In(BatterySchedule.DAYS),
                probatio.Required("start_hour"): probatio.All(
                    probatio.Coerce(int), probatio.Range(min=0, max=23)
                ),
                probatio.Required("start_minute"): probatio.In([0, 30]),
                probatio.Required("duration"): probatio.All(
                    probatio.Coerce(int), probatio.Range(min=1, max=4)
                ),
                probatio.Required("mode"): probatio.In(["charge", "discharge"]),
            }
        ),
    )

    hass.services.async_register(
        DOMAIN,
        "clear_schedule",
        clear_schedule,
        schema=probatio.Schema(
            {
                probatio.Optional("entity_id"): probatio.Any(str, [str]),
                probatio.Optional("device_id"): probatio.Any(str, [str]),
                probatio.Required("day"): probatio.In(["all"] + BatterySchedule.DAYS),
            }
        ),
    )

    hass.services.async_register(
        DOMAIN,
        "set_meter_limit_power",
        set_meter_limit_power,
        schema=probatio.Schema(
            {
                probatio.Required("device_id"): probatio.Any(str, [str]),
                probatio.Optional("entity_id"): probatio.Any(str, [str]),
                # UI selectors in services.yaml send strings; accept both and coerce to int.
                probatio.Required("abs"): probatio.All(probatio.Coerce(int), probatio.In([0, 1])),
                probatio.Required("limitType"): probatio.All(probatio.Coerce(int), probatio.In([0, 1])),
                # Actual upper bound depends on inverter `rate`; validated in the handler.
                probatio.Optional("target"): probatio.All(
                    probatio.Coerce(int), probatio.Range(min=0, max=50000)
                ),
                probatio.Optional("targetPer"): probatio.All(
                    probatio.Coerce(int), probatio.Range(min=0, max=100)
                ),
                probatio.Required("powerDiff"): probatio.All(
                    probatio.Coerce(int), probatio.Range(min=-1000, max=1000)
                ),
                probatio.Required("lostTime"): probatio.All(
                    probatio.Coerce(int), probatio.Range(min=1, max=60)
                ),
                # Actual upper bound depends on inverter `rate`; validated in the handler.
                probatio.Required("lostPowerMax"): probatio.All(
                    probatio.Coerce(int), probatio.Range(min=0, max=50000)
                ),
            }
        ),
    )

    hass.services.async_register(
        DOMAIN,
        "set_meter_limit_current",
        set_meter_limit_current,
        schema=probatio.Schema(
            {
                probatio.Required("device_id"): probatio.Any(str, [str]),
                probatio.Optional("entity_id"): probatio.Any(str, [str]),
                probatio.Required("maxOutCurr"): probatio.All(
                    probatio.Coerce(int), probatio.Range(min=0, max=3000)
                ),
                probatio.Required("maxInCurr"): probatio.All(
                    probatio.Coerce(int), probatio.Range(min=0, max=3000)
                ),
                probatio.Required("currDiff"): probatio.All(
                    probatio.Coerce(int), probatio.Range(min=-10, max=10)
                ),
                probatio.Required("lostTime"): probatio.All(
                    probatio.Coerce(int), probatio.Range(min=1, max=60)
                ),
                # Actual upper bound depends on maxOutCurr; validated in the handler.
                probatio.Required("lostCurrMax"): probatio.All(
                    probatio.Coerce(int), probatio.Range(min=0, max=3000)
                ),
            }
        ),
    )

    hass.services.async_register(
        DOMAIN,
        "set_meter_zero_power",
        set_meter_zero_power,
        schema=probatio.Schema(
            {
                probatio.Required("device_id"): probatio.Any(str, [str]),
                probatio.Optional("entity_id"): probatio.Any(str, [str]),
                probatio.Required("lostTime"): probatio.All(
                    probatio.Coerce(int), probatio.Range(min=1, max=60)
                ),
            }
        ),
    )

    hass.services.async_register(
        DOMAIN,
        "disable_meter_power_limit",
        disable_meter_power_limit,
        schema=probatio.Schema(
            {
                probatio.Required("device_id"): probatio.Any(str, [str]),
                probatio.Optional("entity_id"): probatio.Any(str, [str]),
            }
        ),
    )

    hass.services.async_register(
        DOMAIN,
        "set_compatibility_meter_power_limit",
        set_compatibility_meter_power_limit,
        schema=probatio.Schema(
            {
                probatio.Required("device_id"): probatio.Any(str, [str]),
                probatio.Optional("entity_id"): probatio.Any(str, [str]),
                probatio.Required("enabled"): bool,
                probatio.Required("target_percentage"): probatio.All(
                    probatio.Coerce(float), probatio.Range(min=-1, max=10)
                ),
                probatio.Required("fail_safe"): bool,
            }
        ),
    )
