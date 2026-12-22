"""Solplanet client for solplanet integration.

This module contains:
- SolplanetClient: HTTP client for communication with Solplanet inverters
- ModbusApiMixin: Mixin providing Modbus operations (shared by V1 and V2 APIs)
- Helper classes: BatteryWorkMode, BatteryWorkModes, ScheduleSlot, BatterySchedule
- Model aliases: Import V2 models as default models for backward compatibility
"""

import asyncio
import base64
import json
import logging
import time
from dataclasses import asdict, dataclass, fields, is_dataclass
from typing import Any, ClassVar, NotRequired, TypedDict, TypeGuard, cast

from aiohttp import ClientError, ClientResponse, ClientResponseError, ClientSession, ClientTimeout

from .modbus import DataType, ModbusResponse, ModbusRtuFrameGenerator

__author__ = "Zbigniew Motyka"
__copyright__ = "Zbigniew Motyka"
__license__ = "MIT"

_LOGGER = logging.getLogger(__name__)

# Pause before the single read-back that verifies a battery configuration write,
# giving the inverter a moment to apply it.
BATTERY_CONFIG_VERIFY_DELAY = 2.0

BatteryConfigKey = tuple[int | None, int | None, int | None, int | None]


def format_battery_config(config: BatteryConfigKey) -> str:
    """Describe a battery configuration as labelled values, e.g. ``soc_max=95``."""
    return " ".join(
        f"{label}={value}"
        for label, value in zip(("type", "mod_r", "soc_min", "soc_max"), config, strict=True)
    )


class BatteryConfigNotAppliedError(Exception):
    """The battery did not report the requested configuration after a write."""

    def __init__(
        self,
        expected: BatteryConfigKey,
        actual: GetBatteryInfoResponse,
        write_error: Exception | None,
    ) -> None:
        """Store what was requested, what was read back and any write error."""
        self.expected = expected
        self.actual = _battery_config_key(actual)
        self.write_error = write_error
        super().__init__(
            f"expected {format_battery_config(expected)}, read {format_battery_config(self.actual)}"
            + (f" (write error: {write_error})" if write_error else "")
        )


class InvalidBatterySocRangeError(ValueError):
    """The resulting SOC min would not be lower than the resulting SOC max."""

    def __init__(self, soc_min: int | None, soc_max: int | None) -> None:
        """Store the SOC limits the write would have produced."""
        self.soc_min = soc_min
        self.soc_max = soc_max
        super().__init__(f"SOC min {soc_min} must be lower than SOC max {soc_max}")


def _battery_config_key(info: GetBatteryInfoResponse) -> BatteryConfigKey:
    """Return the fields written by a battery configuration request."""
    return (info.type, info.mod_r, info.discharge_max, info.charge_max)


# ============================================================================
# HTTP Client
# ============================================================================


def is_grid_status(value: object) -> TypeGuard[int]:
    """Return whether a register value is a grid connection status (1=connected, 0=disconnected)."""
    return type(value) is int and value in (0, 1)


def is_line_voltages(value: object) -> TypeGuard[list[int]]:
    """Return whether register values are the three line-to-line voltages in 0.1 V."""
    return (
        isinstance(value, list)
        and len(value) == 3
        and all(type(voltage) is int and 0 <= voltage < 0xFFFF for voltage in value)
    )


class SolplanetClient:
    """Solplanet HTTP client."""

    def __init__(
        self,
        host: str,
        session: ClientSession,
        scheme: str = "http",
        port: int = 8484,
        request_timeout: float = 15.0,
        request_retries: int = 1,
    ) -> None:
        """Create instance of solplanet http client.

        `request_timeout` and `request_retries` are tuned for embedded inverter dongles that
        can be slow to respond and may temporarily refuse concurrent connections.
        """
        self.host = host
        self.scheme = scheme
        self.port = port
        self.session = session
        self.request_timeout = request_timeout
        self.request_retries = request_retries

    def get_url(self, endpoint: str) -> str:
        """Get URL for specified endpoint."""
        return f"{self.scheme}://{self.host}:{self.port}/{endpoint}"

    async def get(self, endpoint: str) -> Any:
        """Make GET request to specified endpoint."""
        return await self._request("GET", endpoint)

    async def post(self, endpoint: str, data: Any) -> Any:
        """Make POST request to specified endpoint."""
        # Allow dataclass request models
        payload: Any = asdict(data) if is_dataclass(data) and not isinstance(data, type) else data
        return await self._request("POST", endpoint, json_payload=payload)

    async def _request(
        self,
        method: str,
        endpoint: str,
        json_payload: Any | None = None,
    ) -> Any:
        """Perform an HTTP request with timeout/retry handling."""
        url = self.get_url(endpoint)
        kwargs: dict[str, Any] = {}

        # Many of these dongles use a self-signed certificate on https
        if self.scheme == "https":
            kwargs["ssl"] = False

        # Use per-request timeout so we can tune for slow responses.
        kwargs["timeout"] = ClientTimeout(total=self.request_timeout)

        last_err: Exception | None = None
        for attempt in range(self.request_retries + 1):
            try:
                if method == "GET":
                    async with self.session.get(url, **kwargs) as resp:
                        return await self._parse_response(resp)
                if method == "POST":
                    async with self.session.post(url, json=json_payload, **kwargs) as resp:
                        return await self._parse_response(resp)
                raise RuntimeError(f"Unsupported method: {method}")
            except (TimeoutError, ClientError, json.JSONDecodeError) as err:
                last_err = err
                if attempt >= self.request_retries:
                    if isinstance(err, TimeoutError) and not str(err):
                        raise TimeoutError(
                            f"{method} {url} timed out after {attempt + 1} attempt(s) of {self.request_timeout:g}s"
                        ) from err
                    raise
                # Small backoff to avoid hammering the dongle.
                await asyncio.sleep(0.25 * (attempt + 1))

        # Should be unreachable, but keeps type-checkers happy
        raise RuntimeError(f"HTTP request failed: {last_err}")

    async def _parse_response(self, response: ClientResponse) -> Any:
        """Parse response from inverter endpoints."""
        response.raise_for_status()
        content = await response.read()

        # Only do expensive base64 encoding when debug logging is enabled
        if _LOGGER.isEnabledFor(logging.DEBUG):
            _LOGGER.debug(
                "Received from %s:\nheaders: %s,\ncontent: %s",
                response.request_info.url,
                response.raw_headers,
                base64.b64encode(content),
            )

        text = content.strip().decode(response.get_encoding(), "replace")
        return json.loads(s=text, strict=False)


# ============================================================================
# Modbus API Mixin
# ============================================================================


class ModbusApiMixin:
    """Mixin providing Modbus operations for Solplanet API clients.

    This mixin is used by both V1 and V2 API clients to avoid code duplication.
    It requires the class to have a 'client' attribute of type SolplanetClient.
    """

    client: SolplanetClient  # Type hint for mixin

    async def modbus_read_holding_registers(
        self,
        data_type: DataType,
        device_address: int,
        register_address: int,
        register_count: int = 1,
    ) -> ModbusResponse:
        """Read modbus holding registers."""
        frame = ModbusRtuFrameGenerator().generate_read_holding_register_frame(
            device_id=device_address,
            register_address=register_address,
            register_length=register_count,
        )
        return await self._send_modbus(frame=frame, data_type=data_type)

    async def modbus_write_single_holding_register(
        self,
        data_type: DataType,
        device_address: int,
        register_address: int,
        value: int,
        dry_run: bool = False,
    ) -> ModbusResponse:
        """Write modbus single holding register (function 0x06)."""
        frame = ModbusRtuFrameGenerator().generate_write_single_holding_register_frame(
            device_id=device_address,
            register_address=register_address,
            value=value,
            data_type=data_type,
        )
        _LOGGER.debug(
            "Generated frame for write single holding register (device_address: %s, data_type: %s, register_address: %s, value: %s, dry_run: %s): %s",
            device_address,
            data_type,
            register_address,
            value,
            dry_run,
            frame,
        )
        if dry_run:
            return frame
        return await self._send_modbus(frame=frame, data_type=data_type)

    async def modbus_write_multiple_holding_registers(
        self,
        device_address: int,
        register_address: int,
        values: list[int],
        dry_run: bool = False,
    ) -> ModbusResponse:
        """Write modbus multiple holding registers (function 0x10).

        The official app uses 0x10 even for single-register writes for the battery "More Settings"
        (power, sleep, LED color, LED brightness).
        """
        frame = ModbusRtuFrameGenerator().generate_write_multiple_holding_registers_frame(
            device_id=device_address,
            register_address=register_address,
            values=values,
        )
        _LOGGER.debug(
            "Generated frame for write multiple holding registers (device_address: %s, register_address: %s, values: %s, dry_run: %s): %s",
            device_address,
            register_address,
            values,
            dry_run,
            frame,
        )
        if dry_run:
            return frame
        # Decode will return an ack dict for 0x10
        return await self._send_modbus(frame=frame, data_type=DataType.U16)

    async def modbus_read_input_registers(
        self,
        data_type: DataType,
        device_address: int,
        register_address: int,
        register_count: int = 1,
    ) -> ModbusResponse:
        """Read modbus input registers."""
        frame = ModbusRtuFrameGenerator().generate_read_input_register_frame(
            device_id=device_address,
            register_address=register_address,
            register_length=register_count,
        )
        return await self._send_modbus(frame=frame, data_type=data_type)

    async def _send_modbus(
        self,
        frame: str,
        data_type: DataType,
    ) -> ModbusResponse:
        """Send modbus frame via fdbg.cgi endpoint."""
        start_time = time.time()
        response = await self.client.post("fdbg.cgi", {"data": frame})
        end_time = time.time()
        elapsed_time = end_time - start_time

        _LOGGER.debug("Modbus RTU request frame: %s", frame)
        _LOGGER.debug("Modbus RTU response frame: %s", response)
        _LOGGER.debug("Modbus RTU request time: %.2f seconds", elapsed_time)

        if not isinstance(response, dict) or "data" not in response:
            raise RuntimeError(f"Unexpected Modbus response from fdbg.cgi: {response!r}")

        response_frame = cast(str, response["data"])
        request = bytes.fromhex(frame)
        reply = bytes.fromhex(response_frame)
        if request[1] in (0x03, 0x04):
            if len(reply) < 2 or reply[0] != request[0]:
                raise ValueError("Modbus read response has an unexpected device address")
            if reply[1] != (request[1] | 0x80):
                expected_bytes = int.from_bytes(request[4:6], "big") * 2
                if reply[1] != request[1] or len(reply) != expected_bytes + 5 or reply[2] != expected_bytes:
                    raise ValueError("Modbus read response does not match the requested registers")

        data = ModbusRtuFrameGenerator().decode_response(response_hex=response_frame, data_type=data_type)
        _LOGGER.debug("Modbus RTU response decoded: %s", data)

        return data


# ============================================================================
# Helper Classes
# ============================================================================


@dataclass
class BatteryWorkMode:
    """Represent data for battery work mode.

    Attributes:
        name: Display name of the work mode
        mod_r: Mode register value
        type: Battery system type

    """

    name: str
    mod_r: int
    type: int


CUSTOM_MODE = BatteryWorkMode("Custom mode", 4, 1)
TIME_OF_USE_MODE = BatteryWorkMode("Time of use mode", 5, 1)


class BatteryWorkModes:
    """Helper to for BatteryWorkMode."""

    _battery_modes: ClassVar[list[BatteryWorkMode]] = [
        BatteryWorkMode("Self-consumption mode", 2, 1),
        BatteryWorkMode("Reserve power mode", 3, 1),
        CUSTOM_MODE,
        BatteryWorkMode("Off-grid mode", 1, 2),
        TIME_OF_USE_MODE,
    ]

    def get_all_modes(self, battery_type: int, mod_r: int) -> list[BatteryWorkMode]:
        """Get all possible battery work modes."""
        selected = next(
            (x for x in self._battery_modes if x.mod_r == mod_r and x.type == battery_type),
            None,
        )
        result = []
        result.extend(self._battery_modes)

        if selected is None:
            result.append(
                BatteryWorkMode(f"Unknown (mod_r: {mod_r}, type: {battery_type})", mod_r, battery_type)
            )

        return result

    @classmethod
    def names(cls) -> list[str]:
        """Return the names of all known battery work modes."""
        return [mode.name for mode in cls._battery_modes]

    @classmethod
    def by_name(cls, name: str) -> BatteryWorkMode | None:
        """Return the known battery work mode with the given name."""
        return next((mode for mode in cls._battery_modes if mode.name == name), None)

    def get_mode(self, battery_type: int, mod_r: int) -> BatteryWorkMode | None:
        """Get battery work mode by type and mod_r."""
        return next(
            (
                x
                for x in self.get_all_modes(battery_type, mod_r)
                if x.type == battery_type and x.mod_r == mod_r
            ),
            None,
        )


@dataclass
class ScheduleSlot:
    """Represent a battery schedule time slot."""

    start_hour: int
    start_minute: int
    duration: int
    mode: str

    @classmethod
    def from_raw(cls, code: int) -> ScheduleSlot | None:
        """Create slot from raw inverter code."""
        if code == 0:
            return None

        discharge_bit = code & 0x1
        duration_bits = (code >> 14) & 0x3
        half_hour_bit = (code >> 17) & 0x1
        hour_bits = code >> 24

        return cls(
            start_hour=hour_bits,
            start_minute=30 if half_hour_bit else 0,
            duration=duration_bits + 1,
            mode="discharge" if discharge_bit else "charge",
        )

    @classmethod
    def from_time(cls, start: str, duration: int, mode: str) -> ScheduleSlot:
        """Create slot from time string (HH:MM), duration and mode."""
        hour, minute = map(int, start.split(":"))
        if minute not in [0, 30]:
            raise ValueError("Minutes must be 0 or 30")
        if not 0 <= hour <= 23:
            raise ValueError("Hour must be between 0 and 23")
        if not 1 <= duration <= 4:
            raise ValueError("Duration must be between 1 and 4 hours")
        if mode not in ["charge", "discharge"]:
            raise ValueError("Mode must be 'charge' or 'discharge'")

        return cls(start_hour=hour, start_minute=minute, duration=duration, mode=mode)

    @classmethod
    def from_dict(cls, data: dict) -> ScheduleSlot:
        """Create slot from dictionary with start, duration, mode."""
        if isinstance(data.get("start"), str):
            return cls.from_time(data["start"], data["duration"], data["mode"])
        return cls(
            start_hour=data["start_hour"],
            start_minute=data["start_minute"],
            duration=data["duration"],
            mode=data["mode"],
        )

    def to_raw(self) -> int:
        """Convert slot to raw inverter format."""
        if self.start_minute not in [0, 30]:
            raise ValueError("Minutes must be 0 or 30")

        BASE = 0x3C02
        HOUR = 0x1000000
        HALF = 0x1E0000
        DURATION = 0x3C00

        return (
            BASE
            + (self.start_hour * HOUR)
            + ((self.start_minute // 30) * HALF)
            + ((self.duration - 1) * DURATION)
            + (1 if self.mode == "discharge" else 0)
        )

    def to_dict(self) -> dict:
        """Convert slot to dictionary format."""
        return {
            "start_hour": self.start_hour,
            "start_minute": self.start_minute,
            "duration": self.duration,
            "mode": self.mode,
        }

    def human_readable(self, fmt: str = "{start} - {end} ({mode})") -> str:
        """Convert slot to human readable string.

        Args:
            fmt: Format string with {start}, {end}, {mode} placeholders
        """
        end_hour = (self.start_hour + self.duration) % 24
        return fmt.format(
            start=f"{self.start_hour:02d}:{self.start_minute:02d}",
            end=f"{end_hour:02d}:{self.start_minute:02d}",
            mode=self.mode,
        )

    def validate_duration(self) -> None:
        """Validate slot duration doesn't cross midnight."""
        end_minutes = (self.start_hour + self.duration) * 60 + self.start_minute
        if end_minutes > 24 * 60:
            raise ValueError("Slot crosses midnight; split it into periods on separate days")

    @staticmethod
    def validate_slots(slots: list[ScheduleSlot]) -> None:
        """Validate a list of slots."""
        if len(slots) > 6:
            raise ValueError("Maximum 6 slots per day allowed")

        sorted_slots = sorted(slots, key=lambda x: (x.start_hour, x.start_minute))

        for i, slot in enumerate(sorted_slots):
            slot.validate_duration()

            if i < len(sorted_slots) - 1:
                next_slot = sorted_slots[i + 1]
                current_end = slot.start_hour + slot.duration
                current_end_mins = slot.start_minute
                next_start = next_slot.start_hour
                next_start_mins = next_slot.start_minute

                if (current_end > next_start) or (
                    current_end == next_start and current_end_mins > next_start_mins
                ):
                    raise ValueError(
                        f"Slot {slot.human_readable()} overlaps with {next_slot.human_readable()}"
                    )


class BatterySchedule:
    """Helper for battery schedule operations."""

    DAYS: ClassVar[list[str]] = ["Mon", "Tus", "Wen", "Thu", "Fri", "Sat", "Sun"]

    @staticmethod
    def is_complete(raw: object) -> TypeGuard[dict[str, Any]]:
        """Return whether the inverter supplied both powers and every slot for all seven days."""
        if not isinstance(raw, dict):
            return False
        return (
            {"Pin", "Pout", *BatterySchedule.DAYS}.issubset(raw)
            and all(
                isinstance(raw[day], list)
                and len(raw[day]) == 6
                and all(isinstance(code, int) and not isinstance(code, bool) for code in raw[day])
                for day in BatterySchedule.DAYS
            )
            and all(isinstance(raw[key], int) and not isinstance(raw[key], bool) for key in ("Pin", "Pout"))
        )

    @staticmethod
    def decode_schedule(raw_schedule: dict) -> dict[str, list[ScheduleSlot]]:
        """Decode raw schedule into slots."""
        return {
            day: [
                slot
                for code in raw_schedule.get(day, [])[:6]  # Limit to 6 slots
                if (slot := ScheduleSlot.from_raw(code)) is not None
            ]
            for day in BatterySchedule.DAYS
        }

    @staticmethod
    def encode_schedule(slots: dict[str, list[ScheduleSlot]], pin: int = 0, pout: int = 0) -> dict:
        """Encode slots into raw schedule."""
        # Validate slots for each day
        for day_slots in slots.values():
            if day_slots:  # Only validate if there are slots
                ScheduleSlot.validate_slots(day_slots)

        return {
            **{
                day: [slot.to_raw() for slot in day_slots]
                for day, day_slots in slots.items()
                if day_slots  # Only include days with slots
            },
            "Pin": pin,
            "Pout": pout,
        }


# Each saved schedule only runs in its own work mode, keyed by where its data is stored.
SCHEDULE_WORK_MODES = {"schedule": CUSTOM_MODE, "time_of_use": TIME_OF_USE_MODE}


def runs_schedule(battery_info: object, schedule: str) -> bool:
    """Return whether the battery's work mode runs the given saved schedule."""
    mode = SCHEDULE_WORK_MODES[schedule]
    return (getattr(battery_info, "type", None), getattr(battery_info, "mod_r", None)) == (
        mode.type,
        mode.mod_r,
    )


class TimeOfUsePeriod(TypedDict):
    """One period of a Time of use day in readable form."""

    start: str
    end: str
    power_w: int
    target_soc: int
    grid_charge: bool
    grid_charge_power_w: NotRequired[int | None]


class TimeOfUseDay(TypedDict):
    """One weekday of the Time of use plan in readable form.

    An energy pattern the integration has no name for stays visible as the gateway's code.
    """

    energy_pattern: object
    periods: list[TimeOfUsePeriod]


type TimeOfUseWeek = dict[str, TimeOfUseDay]


class RawTimeOfUsePeriod(TypedDict):
    """One period as the gateway stores it; `gp` is only sent with grid charging."""

    s: str
    e: str
    p: int
    o: int
    g: int
    gp: NotRequired[int]


class RawTimeOfUseDay(TypedDict):
    """One weekday of the Time of use plan as the gateway stores it."""

    plan: list[RawTimeOfUsePeriod]
    mode: int


class TimeOfUseSchedule:
    """Helper for the Time of use plan that the gateway stores per weekday."""

    MODES: ClassVar[dict[int, str]] = {1: "battery_first", 2: "load_first"}
    MAX_PERIODS: ClassVar[int] = 6

    @staticmethod
    def day_number(day: str) -> int:
        """Return the gateway's number of a weekday, from 1 for Monday."""
        return BatterySchedule.DAYS.index(day) + 1

    @staticmethod
    def decode_day(raw: object) -> TimeOfUseDay | None:
        """Return one weekday's plan in readable form, or None when the reply is not a plan."""
        if not isinstance(raw, dict) or not isinstance(raw.get("plan"), list):
            return None
        periods: list[TimeOfUsePeriod] = []
        for period in raw["plan"]:
            if not isinstance(period, dict):
                return None
            start, end = period.get("s"), period.get("e")
            power, target_soc, grid_charge = period.get("p"), period.get("o"), period.get("g")
            if not isinstance(start, str) or not isinstance(end, str):
                return None
            if type(power) is not int or type(target_soc) is not int or type(grid_charge) is not int:
                return None
            # Without grid charging the power means nothing, so a value echoed for it is not shown.
            grid_charge_power = period.get("gp") if grid_charge == 1 else None
            periods.append(
                {
                    "start": start,
                    "end": end,
                    "power_w": power,
                    "target_soc": target_soc,
                    "grid_charge": grid_charge == 1,
                    "grid_charge_power_w": grid_charge_power if isinstance(grid_charge_power, int) else None,
                }
            )
        mode = raw.get("mode")
        energy_pattern = TimeOfUseSchedule.MODES.get(mode, mode) if type(mode) is int else mode
        return {"energy_pattern": energy_pattern, "periods": periods}

    @staticmethod
    def encode_day(periods: list[TimeOfUsePeriod], energy_pattern: str) -> RawTimeOfUseDay:
        """Encode one weekday's plan from the readable form that `decode_day` returns.

        Raises:
            ValueError: Unless 1 to 6 periods cover the day from 00:00 to 24:00 without a gap.
        """
        if not 1 <= len(periods) <= TimeOfUseSchedule.MAX_PERIODS:
            raise ValueError(f"A day needs 1 to {TimeOfUseSchedule.MAX_PERIODS} periods")
        plan: list[RawTimeOfUsePeriod] = []
        expected_start = "00:00"
        for period in periods:
            start, end = period["start"], period["end"]
            if start != expected_start:
                raise ValueError(f"Period {start} - {end} must start at {expected_start}")
            if end <= start:
                raise ValueError(f"Period {start} - {end} must end after it starts")
            raw: RawTimeOfUsePeriod = {
                "g": int(period["grid_charge"]),
                "p": period["power_w"],
                "o": period["target_soc"],
                "s": start,
                "e": end,
            }
            if period["grid_charge"]:
                grid_charge_power = period.get("grid_charge_power_w")
                if grid_charge_power is None:
                    raise ValueError(f"Period {start} - {end} needs a grid charging power")
                raw["gp"] = grid_charge_power
            plan.append(raw)
            expected_start = end
        if expected_start != "24:00":
            raise ValueError("The last period must end at 24:00")
        modes = {name: code for code, name in TimeOfUseSchedule.MODES.items()}
        return {"plan": plan, "mode": modes[energy_pattern]}


# ============================================================================
# Response Models (shared by both V1 and V2 APIs)
# ============================================================================


@dataclass
class GetInverterDataResponse:
    """Get inverter data response model.

    Attributes:
        flg: Inverter status code
        tim: Timestamp of data
        tmp: Inverter temperature in 0.1°C
        fac: AC frequency in 0.01 Hz
        pac: Total active power output in W
        sac: Total apparent power in VA
        qac: Total reactive power in VAr
        eto: Total energy production in 0.1 kWh # codespell:ignore eto
        etd: Today's energy production in 0.1 kWh
        hto: Total working hours in h
        pf: Power factor in 0.01
        wan: Warning code
        err: Error code
        vac: AC phase voltages in 0.1 V
        iac: AC phase currents in 0.1 A
        vpv: PV input voltages per MPPT in 0.1 V
        ipv: PV input currents per MPPT in 0.01 A
        str: String values
        stu: Status value
        pac1: Phase 1 active power in W
        qac1: Phase 1 reactive power in VAr
        pac2: Phase 2 active power in W
        qac2: Phase 2 reactive power in VAr
        pac3: Phase 3 active power in W
        qac3: Phase 3 reactive power in VAr
        grid_sts: Grid connection status (1=connected, 0=disconnected)
        vll: AC line-to-line voltages RS, RT and ST in 0.1 V (read over Modbus)

    """

    flg: int | None = None
    tim: str | None = None
    tmp: int | None = None
    fac: int | None = None
    pac: int | None = None
    sac: int | None = None
    qac: int | None = None
    eto: int | None = None  # codespell:ignore eto
    etd: int | None = None
    hto: int | None = None
    pf: int | None = None
    wan: int | None = None
    err: int | None = None
    vac: list[int] | None = None
    iac: list[int] | None = None
    vpv: list[int] | None = None
    ipv: list[int] | None = None
    str: list[int] | None = None
    stu: int | None = None
    pac1: int | None = None
    qac1: int | None = None
    pac2: int | None = None
    qac2: int | None = None
    pac3: int | None = None
    qac3: int | None = None
    grid_sts: int | None = None
    vll: list[int] | None = None


@dataclass
class GetInverterInfoItemResponse:
    """Get inverter info item response.

    Attributes:
        isn: Inverter serial number
        add: Address value
        safety: Safety code
        rate: Rate value
        msw: Main software version
        ssw: Slave software version
        tsw: Third software version
        pac: Current power output in W
        etd: Today's energy production in 0.1 kWh
        eto: Total energy production in 0.1 kWh # codespell:ignore eto
        err: Error code
        cmv: Communication version
        mty: Device model type code
        model: Device model name

    """

    isn: str | None = None
    add: int | None = None
    safety: int | None = None
    rate: int | None = None
    msw: str | None = None
    ssw: str | None = None
    tsw: str | None = None
    pac: int | None = None
    etd: int | None = None
    eto: int | None = None  # codespell:ignore eto
    err: int | None = None
    cmv: str | None = None
    mty: int | None = None
    model: str | None = None

    def isStorage(self) -> bool:
        """Check if device supports battery."""
        return self.mty in (11, 12, 13, 14, 15, 16, 17, 18, 19, 20) or (
            self.isn is not None and self.isn.startswith("BE")
        )


@dataclass
class GetInverterInfoResponse:
    """Get inverter info response.

    Attributes:
        inv: List of inverter info items
        num: Number of inverters

    """

    inv: list[GetInverterInfoItemResponse]
    num: int | None = None


@dataclass
class GetMeterDataResponse:
    """Get meter data response model.

    Attributes:
        flg: Meter status flag
        tim: Timestamp of data
        pac: Grid power in W (positive: import, negative: export)
        itd: Today's imported energy in 0.01 kWh
        otd: Today's exported energy in 0.01 kWh
        iet: Total imported energy in 0.1 kWh
        oet: Total exported energy in 0.1 kWh
        mod: Meter operating mode
        enb: Meter enabled status
        meter_general: Aggregate meter telemetry used by newer three-phase firmware
        vac_phs: Raw per-phase voltage readings
        iac_phs: Raw per-phase current readings
        vac_line: Raw line-voltage readings
        pac_phs: Raw per-phase PAC readings
        prc_phs: Raw per-phase active-power readings
        sac_phs: Raw per-phase apparent-power readings
        pf_phs: Raw per-phase power-factor readings
        ang_phs: Raw per-phase angle readings

    """

    flg: int | None = None
    tim: str | None = None
    pac: int | None = None
    itd: int | None = None
    otd: int | None = None
    iet: int | None = None
    oet: int | None = None
    mod: int | None = None
    enb: int | None = None
    meter_general: dict[str, int | float | None] | None = None
    vac_phs: list[int] | None = None
    iac_phs: list[int] | None = None
    vac_line: list[int] | None = None
    pac_phs: list[int] | None = None
    prc_phs: list[int] | None = None
    sac_phs: list[int] | None = None
    pf_phs: list[int] | None = None
    ang_phs: list[int] | None = None


@dataclass
class GetMeterInfoResponse:
    """Get meter info response.

    Attributes:
        mod: Meter mode
        enb: Meter enabled status
        exp_m: Export mode
        regulate: Regulation value
        enb_PF: Power Factor enabled status
        target_PF: Target Power Factor value
        total_pac: Total active power in W
        total_fac: Total frequency in 0.01 Hz
        meter_pac: Meter power in W
        sn: Meter serial number
        manufactory: Manufacturer name
        type: Meter type
        name: Meter name
        model: Meter model code
        abs: Absolute value flag
        offset: Offset value
        sec_enb: Secondary meter enabled status
        sec_mod: Secondary meter model code

    """

    mod: int | None = None
    enb: int | None = None
    exp_m: int | None = None
    regulate: int | None = None
    enb_PF: int | None = None
    target_PF: int | None = None
    total_pac: int | None = None
    total_fac: int | None = None
    meter_pac: int | None = None
    sn: str | None = None
    manufactory: str | None = None
    type: str | None = None
    name: str | None = None
    model: int | None = None
    abs: int | None = None
    offset: int | None = None
    sec_enb: int | None = None
    sec_mod: int | None = None


@dataclass
class GetBatteryDataResponse:
    """Get battery data response model.

    Attributes:
        flg: Battery status flag
        tim: Timestamp of data
        ppv: PV power in W
        etdpv: PV energy today in 0.1 kWh
        etopv: PV energy total in 0.1 kWh
        cst: Communication status code
        bst: Battery status code
        eb1: Battery error code group 1
        eb2: Battery error code group 2
        eb3: Battery error code group 3
        eb4: Battery error code group 4
        wb1: Battery warning code group 1
        wb2: Battery warning code group 2
        wb3: Battery warning code group 3
        wb4: Battery warning code group 4
        vb: Battery voltage in 0.01 V
        cb: Battery current in 0.1 A
        pb: Battery power in W
        tb: Battery temperature in 0.1°C
        soc: State of charge in %
        soh: State of health in %
        cli: Current limit for charging in 0.1 A
        clo: Current limit for discharging in 0.1 A
        ebi: Battery energy for charging in 0.1 kWh
        ebo: Battery energy for discharging in 0.1 kWh
        eaci: AC energy for charging in 0.1 kWh
        eaco: AC energy for discharging in 0.1 kWh
        vesp: EPS voltage in 0.1 V
        cesp: EPS current in 0.1 A
        fesp: EPS frequency in 0.01 Hz
        pesp: EPS power in W
        rpesp: EPS reactive power in VAr
        etdesp: EPS energy today in 0.1 kWh
        etoesp: EPS energy total in 0.1 kWh
        vl1esp: EPS phase 1 voltage in 0.1 V
        il1esp: EPS phase 1 current in 0.1 A
        pac1esp: EPS phase 1 power in W
        qac1esp: EPS phase 1 reactive power in VAr
        vl2esp: EPS phase 2 voltage in 0.1 V
        il2esp: EPS phase 2 current in 0.1 A
        pac2esp: EPS phase 2 power in W
        qac2esp: EPS phase 2 reactive power in VAr
        vl3esp: EPS phase 3 voltage in 0.1 V
        il3esp: EPS phase 3 current in 0.1 A
        pac3esp: EPS phase 3 power in W
        qac3esp: EPS phase 3 reactive power in VAr

    """

    flg: int | None = None
    tim: str | None = None
    ppv: int | None = None
    etdpv: int | None = None
    etopv: int | None = None
    cst: int | None = None
    bst: int | None = None
    eb1: int = 65535
    eb2: int = 65535
    eb3: int = 65535
    eb4: int = 65535
    wb1: int = 65535
    wb2: int = 65535
    wb3: int = 65535
    wb4: int = 65535
    vb: int | None = None
    cb: int | None = None
    pb: int | None = None
    tb: int | None = None
    soc: int | None = None
    soh: int | None = None
    cli: int | None = None
    clo: int | None = None
    ebi: int | None = None
    ebo: int | None = None
    eaci: int | None = None
    eaco: int | None = None
    vesp: int | None = None
    cesp: int | None = None
    fesp: int | None = None
    pesp: int | None = None
    rpesp: int | None = None
    etdesp: int | None = None
    etoesp: int | None = None
    vl1esp: int | None = None
    il1esp: int | None = None
    pac1esp: int | None = None
    qac1esp: int | None = None
    vl2esp: int | None = None
    il2esp: int | None = None
    pac2esp: int | None = None
    qac2esp: int | None = None
    vl3esp: int | None = None
    il3esp: int | None = None
    pac3esp: int | None = None
    qac3esp: int | None = None


@dataclass
class GetBatteryInfoItemResponse:
    """Get battery info item response.

    Attributes:
        bid: Battery ID
        devtype: Device type
        manufactoty: Manufacturer name
        partno: Part number
        model1sn: Model 1 serial number
        model2sn: Model 2 serial number
        model3sn: Model 3 serial number
        model4sn: Model 4 serial number
        model5sn: Model 5 serial number
        model6sn: Model 6 serial number
        model7sn: Model 7 serial number
        model8sn: Model 8 serial number
        modeltotal: Total number of models
        monomertotoal: Total number of monomers
        monomerinmodel: Monomers per model
        ratedvoltage: Rated voltage
        capacity: Battery capacity
        hardwarever: Hardware version
        softwarever: Software version

    """

    bid: int | None = None
    devtype: str | None = None
    manufactoty: str | None = None
    partno: str | None = None
    model1sn: str | None = None
    model2sn: str | None = None
    model3sn: str | None = None
    model4sn: str | None = None
    model5sn: str | None = None
    model6sn: str | None = None
    model7sn: str | None = None
    model8sn: str | None = None
    modeltotal: int | None = None
    monomertotoal: int | None = None
    monomerinmodel: int | None = None
    ratedvoltage: int | None = None
    capacity: int | None = None
    hardwarever: str | None = None
    softwarever: str | None = None


@dataclass
class GetBatteryInfoResponse:
    """Get battery data response model.

    Attributes:
        type: Battery system type
        mod_r: Battery work mode
        battery: Battery detail information
        isn: Battery serial number
        stu_r: Status register
        muf: Manufacturer code
        mod: Battery model code
        num: Number of batteries
        fir_r: Firmware register
        charging: Charging status
        charge_max: Max state of charge in %
        discharge_max: Min state of charge in %
        charge_max_p: Max charging power in W
        discharge_max_p: Max discharging power in W

    """

    type: int
    mod_r: int
    battery: GetBatteryInfoItemResponse | None = None
    isn: str | None = None
    stu_r: int | None = None
    muf: int | None = None
    mod: int | None = None
    num: int | None = None
    fir_r: int | None = None
    charging: int | None = None
    charge_max: int | None = None
    discharge_max: int | None = None
    charge_max_p: int | None = None
    discharge_max_p: int | None = None


@dataclass
class SetBatteryConfigValueRequest:
    """Set battery config value request.

    Attributes:
        type: Battery system type
        mod_r: Battery work mode
        sn: Battery serial number
        discharge_max: Min state of charge in %
        charge_max: Max state of charge in %
        muf: Manufacturer code
        mod: Battery model code
        num: Number of batteries

    """

    type: int
    mod_r: int
    sn: str | None
    discharge_max: int | None
    charge_max: int | None
    muf: int | None
    mod: int | None
    num: int | None


@dataclass
class SetBatteryConfigRequest:
    """Set battery config request.

    Attributes:
        value: Battery configuration values
        device: Device type ID (4 for battery)
        action: Action to perform (setbattery)

    """

    value: SetBatteryConfigValueRequest
    device: int = 4
    action: str = "setbattery"


@dataclass
class SetScheduleRequest:
    """Set schedule request."""

    value: dict[str, Any]
    device: int = 4
    action: str = "setdefine"


# ============================================================================
# API Clients
# ============================================================================


class SolplanetApiV1(ModbusApiMixin):
    """Solplanet API v1 client."""

    def __init__(self, client: SolplanetClient) -> None:
        """Create instance of solplanet api v1."""
        _LOGGER.debug("Creating api v1 instance")
        self.client = client

    async def get_inverter_data(self, sn: str) -> GetInverterDataResponse:
        """Get inverter data (V1 endpoint).

        Returns:
            GetInverterDataResponse: Inverter data
        """
        _LOGGER.debug("Getting inverter (%s) data (V1)", sn)
        response = await self.client.get("invdata.cgi?sn=" + sn)
        return self._create_class_from_dict(GetInverterDataResponse, response)

    async def get_inverter_info(self) -> GetInverterInfoResponse:
        """Get inverter info (V1 endpoint).

        Returns:
            GetInverterInfoResponse: Inverter info
        """
        _LOGGER.debug("Getting inverter info (V1)")
        response = await self.client.get("invinfo.cgi")
        response["inv"] = [
            self._create_class_from_dict(GetInverterInfoItemResponse, item) for item in response["inv"]
        ]
        return self._create_class_from_dict(GetInverterInfoResponse, response)

    async def get_meter_data(self) -> GetMeterDataResponse:
        """Get meter data (V1 endpoint).

        Returns:
            GetMeterDataResponse: Meter data
        """
        _LOGGER.debug("Getting meter data (V1)")
        response = await self.client.get("emeter.cgi")
        return self._create_class_from_dict(GetMeterDataResponse, response)

    async def get_meter_info(self) -> GetMeterInfoResponse:
        """Get meter info (V1 endpoint).

        Returns:
            GetMeterInfoResponse: Meter info
        """
        _LOGGER.debug("Getting meter info (V1)")
        response = await self.client.get("pwrlim.cgi")
        return self._create_class_from_dict(GetMeterInfoResponse, response)

    def _create_class_from_dict[T](self, cls: type[T], data: dict[str, Any]) -> T:
        """Create dataclass instance from dict."""
        allowed = {f.name for f in fields(cast(Any, cls))}
        return cls(**{k: v for k, v in data.items() if k in allowed})


class SolplanetApiV2(ModbusApiMixin):
    """Solplanet API v2 client."""

    def __init__(self, client: SolplanetClient) -> None:
        """Create instance of solplanet api v2."""
        _LOGGER.debug("Creating api v2 instance")
        self.client = client

    async def _read_optional_input_registers(
        self, name: str, device_address: int, register_address: int, register_count: int = 1
    ) -> ModbusResponse:
        """Read U16 input registers that only some V2 inverters have."""
        # A gateway can take several seconds to pass a Modbus read on to the inverter.
        async with asyncio.timeout(8):
            response = await self.modbus_read_input_registers(
                data_type=DataType.U16,
                device_address=device_address,
                register_address=register_address,
                register_count=register_count,
            )
        if isinstance(response, dict) and response.get("exception_code") in (1, 2):
            raise NotImplementedError(f"{name} is not supported")
        return response

    async def get_grid_status(self, device_address: int) -> int | None:
        """Read the V2 inverter's grid connection status from input register 31391."""
        status = await self._read_optional_input_registers("Grid status register", device_address, 31391)
        return status if is_grid_status(status) else None

    async def get_line_voltages(self, device_address: int) -> list[int] | None:
        """Read the V2 inverter's line-to-line voltages RS, RT and ST from input registers 31365-31367."""
        voltages = await self._read_optional_input_registers(
            "Line voltage registers", device_address, 31365, register_count=3
        )
        return voltages if is_line_voltages(voltages) else None

    async def get_inverter_data(self, sn: str) -> GetInverterDataResponse:
        """Get inverter data."""
        _LOGGER.debug("Getting inverter (%s) data", sn)
        response = await self.client.get("getdevdata.cgi?device=2&sn=" + sn)
        return self._create_class_from_dict(GetInverterDataResponse, response)

    async def get_inverter_info(self) -> GetInverterInfoResponse:
        """Get inverter info."""
        _LOGGER.debug("Getting inverter info")
        response = await self.client.get("getdev.cgi?device=2")
        response["inv"] = [
            self._create_class_from_dict(GetInverterInfoItemResponse, item) for item in response["inv"]
        ]
        return self._create_class_from_dict(GetInverterInfoResponse, response)

    async def get_meter_data(self, submeter: int | None = None) -> GetMeterDataResponse:
        """Get meter data."""
        endpoint = "getdevdata.cgi?device=3"
        if submeter is not None:
            endpoint += f"&submeter={submeter}"
        _LOGGER.debug("Getting meter data (submeter=%s)", submeter)
        response = await self.client.get(endpoint)
        return self._create_class_from_dict(GetMeterDataResponse, response)

    async def get_meter_info(self) -> GetMeterInfoResponse:
        """Get meter info."""
        _LOGGER.debug("Getting meter info")
        response = await self.client.get("getdev.cgi?device=3")
        return self._create_class_from_dict(GetMeterInfoResponse, response)

    async def get_battery_data(self, sn: str) -> GetBatteryDataResponse:
        """Get battery data."""
        _LOGGER.debug("Getting battery (%s) data", sn)
        response = await self.client.get("getdevdata.cgi?device=4&sn=" + sn)
        return self._create_class_from_dict(GetBatteryDataResponse, response)

    async def get_battery_info(self, sn: str) -> GetBatteryInfoResponse:
        """Get battery info."""
        _LOGGER.debug("Getting battery (%s) info", sn)
        response = await self.client.get("getdev.cgi?device=4&sn=" + sn)
        if "battery" in response and response["battery"] is not None:
            response["battery"] = self._create_class_from_dict(
                GetBatteryInfoItemResponse, response["battery"]
            )
        return self._create_class_from_dict(GetBatteryInfoResponse, response)

    async def set_battery_config(
        self,
        sn: str,
        *,
        mode: BatteryWorkMode | None = None,
        soc_min: int | None = None,
        soc_max: int | None = None,
    ) -> GetBatteryInfoResponse:
        """Write work mode and SOC limits together and verify them by reading back.

        Work mode, SOC min and SOC max share one `setbattery` request that always
        carries the full battery configuration, so they are written together and
        the inverter never sees an intermediate combination. The write is then
        confirmed by re-reading only the battery configuration once, after a short
        pause because the inverter may take a moment to apply it. A write whose
        reply is lost (timeout, dropped connection, unreadable body) is still
        verified, since the read-back tells whether it applied; an HTTP error
        status fails straight away. Nothing is written when the battery already
        matches.

        Returns the verified battery configuration.

        Raises:
            InvalidBatterySocRangeError: SOC min would not be lower than SOC max once
                the request is merged with the current configuration.
            BatteryConfigNotAppliedError: The read-back did not match the request.
        """
        battery_info = await self.get_battery_info(sn)
        target = (
            mode.type if mode is not None else battery_info.type,
            mode.mod_r if mode is not None else battery_info.mod_r,
            soc_min if soc_min is not None else battery_info.discharge_max,
            soc_max if soc_max is not None else battery_info.charge_max,
        )
        # A partial request is merged with the limits read from the battery, so the
        # range can only be checked here.
        if target[2] is not None and target[3] is not None and target[2] >= target[3]:
            raise InvalidBatterySocRangeError(target[2], target[3])
        if _battery_config_key(battery_info) == target:
            _LOGGER.debug("Battery (%s) configuration already up to date", sn)
            return battery_info

        battery_type, mod_r, discharge_max, charge_max = target
        _LOGGER.debug(
            "Setting battery (%s) type=%s mod_r=%s soc_min=%s soc_max=%s",
            sn,
            battery_type,
            mod_r,
            discharge_max,
            charge_max,
        )
        request = SetBatteryConfigRequest(
            value=SetBatteryConfigValueRequest(
                type=battery_type,
                mod_r=mod_r,
                sn=sn,
                discharge_max=discharge_max,
                charge_max=charge_max,
                muf=battery_info.muf,
                mod=battery_info.mod,
                num=battery_info.num,
            )
        )
        write_error: Exception | None = None
        try:
            await self.client.post("setting.cgi", request)
        except ClientResponseError:
            # The dongle answered and rejected the write: nothing to verify.
            raise
        except (TimeoutError, ClientError, json.JSONDecodeError) as err:
            # The dongle may have applied the write before the reply was lost.
            _LOGGER.debug("Battery (%s) write got no valid reply (%s); verifying by read-back", sn, err)
            write_error = err

        await asyncio.sleep(BATTERY_CONFIG_VERIFY_DELAY)
        read_back = await self.get_battery_info(sn)
        if _battery_config_key(read_back) != target:
            raise BatteryConfigNotAppliedError(target, read_back, write_error)
        return read_back

    async def get_schedule(self) -> dict:
        """Get battery schedule configuration."""
        _LOGGER.debug("Getting battery schedule")
        raw_response = await self.client.get("getdefine.cgi")
        slots = BatterySchedule.decode_schedule(raw_response)
        return {
            "raw": raw_response,  # Store raw API response as-is
            "slots": slots,  # Store decoded schedule
            "Pin": raw_response.get("Pin", 0),
            "Pout": raw_response.get("Pout", 0),
        }

    async def get_time_of_use_schedule(self) -> TimeOfUseWeek | None:
        """Get the Time of use plan of every weekday.

        The gateway keeps this plan itself and returns one weekday per request, numbered from
        1 for Monday. It is separate from the Custom mode schedule. None means that at least
        one weekday was not returned as a plan, so a partial week is never shown.
        """
        _LOGGER.debug("Getting Time of use schedule")
        week: TimeOfUseWeek = {}
        for day in BatterySchedule.DAYS:
            decoded = await self._get_time_of_use_day(day)
            if decoded is None:
                return None
            week[day] = decoded
        return week

    async def _get_time_of_use_day(self, day: str) -> TimeOfUseDay | None:
        """Get one weekday's Time of use plan, or None when the gateway does not return a plan."""
        number = TimeOfUseSchedule.day_number(day)
        return TimeOfUseSchedule.decode_day(await self.client.get(f"getchargeplan.cgi?date={number}"))

    async def replace_time_of_use_day(self, day: str, plan: RawTimeOfUseDay) -> TimeOfUseDay:
        """Write one weekday's encoded Time of use plan and return it as read back.

        Other weekdays are stored separately on the gateway and are not sent.

        Raises:
            RuntimeError: The gateway rejected the write or the read-back does not show it.
        """
        _LOGGER.debug("Setting Time of use plan for %s: %s", day, plan)
        value = {**plan, "date": TimeOfUseSchedule.day_number(day)}
        await self._write_schedule(SetScheduleRequest(value=value, action="setchargeplan"))
        await asyncio.sleep(BATTERY_CONFIG_VERIFY_DELAY)
        read_back = await self._get_time_of_use_day(day)
        if read_back is None or read_back != TimeOfUseSchedule.decode_day(plan):
            raise RuntimeError(f"The gateway does not show the written Time of use plan: {read_back}")
        return read_back

    async def set_schedule_power(self, pin: int | None = None, pout: int | None = None) -> None:
        """Set battery schedule power configuration."""
        current = await self.get_schedule()
        if not BatterySchedule.is_complete(current.get("raw")):
            raise ValueError("The inverter returned an empty or malformed schedule")
        schedule = BatterySchedule.encode_schedule(
            current["slots"],
            pin=pin if pin is not None else current["Pin"],
            pout=pout if pout is not None else current["Pout"],
        )
        await self._write_schedule(SetScheduleRequest(value=schedule))

    async def set_schedule_pin(self, pin: int) -> None:
        """Set battery schedule pin configuration."""
        await self.set_schedule_power(pin=pin)

    async def set_schedule_pout(self, pout: int) -> None:
        """Set battery schedule pout configuration."""
        await self.set_schedule_power(pout=pout)

    async def set_schedule_slots(self, schedule: dict) -> None:
        """Set battery schedule."""
        _LOGGER.debug("Setting battery schedule: %s", schedule)
        await self._write_schedule(SetScheduleRequest(value=schedule))

    async def _write_schedule(self, request: SetScheduleRequest) -> None:
        """Send a schedule write and fail only when the gateway explicitly rejects it.

        Firmware replies vary: HTTP 200 with {"dat": "ok"}, or {"status": 200, ...}.
        """
        rsp = await self.client.post("setting.cgi", request)
        if isinstance(rsp, dict):
            if rsp.get("status") is not None and rsp.get("status") != 200:
                raise RuntimeError(f"Schedule update failed: {rsp}")
            if rsp.get("dat") is not None and rsp.get("dat") != "ok":
                raise RuntimeError(f"Schedule update failed: {rsp}")

    def _create_class_from_dict[T](self, cls: type[T], data: dict[str, Any]) -> T:
        """Create dataclass instance from dict."""
        allowed = {f.name for f in fields(cast(Any, cls))}
        return cls(**{k: v for k, v in data.items() if k in allowed})


# Alias for backward compatibility
SolplanetApi = SolplanetApiV2

__all__ = [
    "CUSTOM_MODE",
    "SCHEDULE_WORK_MODES",
    "TIME_OF_USE_MODE",
    "BatterySchedule",
    "BatteryWorkMode",
    "BatteryWorkModes",
    "GetBatteryDataResponse",
    "GetBatteryInfoItemResponse",
    "GetBatteryInfoResponse",
    "GetInverterDataResponse",
    "GetInverterInfoItemResponse",
    "GetInverterInfoResponse",
    "GetMeterDataResponse",
    "GetMeterInfoResponse",
    "ModbusApiMixin",
    "RawTimeOfUseDay",
    "RawTimeOfUsePeriod",
    "ScheduleSlot",
    "SetBatteryConfigRequest",
    "SetBatteryConfigValueRequest",
    "SetScheduleRequest",
    "SolplanetApi",
    "SolplanetApiV1",
    "SolplanetApiV2",
    "SolplanetClient",
    "TimeOfUseDay",
    "TimeOfUsePeriod",
    "TimeOfUseSchedule",
    "TimeOfUseWeek",
    "runs_schedule",
]
