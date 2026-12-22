"""Solplanet API Adapter - automatically detects and uses V1 or V2 protocol."""

import logging
from typing import Literal, cast

from .client import (
    BatteryWorkMode,
    GetBatteryDataResponse,
    GetBatteryInfoResponse,
    GetInverterDataResponse,
    GetInverterInfoResponse,
    GetMeterDataResponse,
    GetMeterInfoResponse,
    RawTimeOfUseDay,
    SolplanetApiV1,
    SolplanetApiV2,
    SolplanetClient,
    TimeOfUseDay,
    TimeOfUseWeek,
)
from .modbus import DataType, ModbusResponse

__author__ = "Zbigniew Motyka"
__copyright__ = "Zbigniew Motyka"
__license__ = "MIT"

_LOGGER = logging.getLogger(__name__)

type ApiVersion = Literal["v1", "v2"]
type ApiScheme = Literal["http", "https"]
type ApiConfig = tuple[ApiVersion, str, ApiScheme, int]


class SolplanetApiAdapter:
    """Adapter that automatically detects protocol version and delegates to appropriate client.

    This adapter provides a unified interface for both V1 and V2 protocols.
    It automatically detects which protocol version the inverter supports
    and delegates all API calls to the appropriate client implementation.
    """

    def __init__(self, client: SolplanetClient, api: SolplanetApiV1 | SolplanetApiV2) -> None:
        """Initialize the adapter with detected API client.

        Args:
            client: HTTP client instance
            api: Either V1 or V2 API client instance

        """
        self.client = client
        self._api = api
        self._version: ApiVersion = "v2" if isinstance(api, SolplanetApiV2) else "v1"

    @classmethod
    async def create(cls, client: SolplanetClient) -> SolplanetApiAdapter:
        """Create adapter instance with automatic protocol version detection.

        Args:
            client: HTTP client instance

        Returns:
            SolplanetApiAdapter instance configured for detected protocol version

        """
        version = await cls._detect_protocol_version(client)
        _LOGGER.info("Detected Solplanet protocol version: %s", version)

        api: SolplanetApiV1 | SolplanetApiV2
        if version == "v2":
            api = SolplanetApiV2(client)
        else:
            api = SolplanetApiV1(client)

        return cls(client, api)

    @staticmethod
    async def _detect_protocol_version(
        client: SolplanetClient,
    ) -> ApiVersion:
        """Detect which protocol version the inverter supports."""

        # API version configurations: (version_name, endpoint, scheme, port)
        api_configs: list[ApiConfig] = [
            ("v2", "getdev.cgi?device=2", "https", 443),
            ("v2", "getdev.cgi?device=2", "http", 8484),
            ("v1", "invinfo.cgi", "http", 8484),
        ]

        for version, endpoint, scheme, port in api_configs:
            client.scheme = scheme
            client.port = port
            try:
                _LOGGER.debug("Attempting to detect %s protocol...", version)
                await client.get(endpoint)
                _LOGGER.debug("%s protocol detected successfully", version)
                return version
            except Exception as e:  # noqa: BLE001
                _LOGGER.debug("%s protocol detection failed: %s", version, e)

        raise RuntimeError("Failed to detect any supported protocol version")

    @property
    def version(self) -> ApiVersion:
        """Get detected protocol version."""
        return self._version

    def _v2_api(self) -> SolplanetApiV2:
        """Return the V2 API or reject operations unsupported by V1."""
        if self._version != "v2":
            raise NotImplementedError("This operation is not supported in V1 protocol")
        return cast(SolplanetApiV2, self._api)

    # ========================================================================
    # Delegated API methods - Common to both V1 and V2
    # ========================================================================

    async def get_inverter_data(self, sn: str) -> GetInverterDataResponse:
        """Get inverter data.

        Args:
            sn: Inverter serial number

        Returns:
            GetInverterDataResponse: Inverter data
        """
        return await self._api.get_inverter_data(sn)

    async def get_inverter_info(self) -> GetInverterInfoResponse:
        """Get inverter info.

        Returns:
            GetInverterInfoResponse: Inverter info
        """
        return await self._api.get_inverter_info()

    async def get_meter_data(self, submeter: int | None = None) -> GetMeterDataResponse:
        """Get meter data.

        Indexed sub-meter reads are available only with the V2 protocol.

        Returns:
            GetMeterDataResponse: Meter data
        """
        if submeter is not None:
            return await self._v2_api().get_meter_data(submeter)
        return await self._api.get_meter_data()

    async def get_meter_info(self) -> GetMeterInfoResponse:
        """Get meter info.

        Returns:
            GetMeterInfoResponse: Meter info
        """
        return await self._api.get_meter_info()

    # ========================================================================
    # Battery operations - V2 only
    # ========================================================================

    async def get_battery_data(self, sn: str) -> GetBatteryDataResponse:
        """Get battery data.

        Args:
            sn: Battery serial number

        Returns:
            GetBatteryDataResponse: Battery data

        Raises:
            NotImplementedError: If battery operations are not supported (V1 protocol)
        """
        return await self._v2_api().get_battery_data(sn)

    async def get_battery_info(self, sn: str) -> GetBatteryInfoResponse:
        """Get battery info.

        Args:
            sn: Battery serial number

        Returns:
            GetBatteryInfoResponse: Battery info

        Raises:
            NotImplementedError: If battery operations are not supported (V1 protocol)
        """
        return await self._v2_api().get_battery_info(sn)

    async def set_battery_config(
        self,
        sn: str,
        *,
        mode: BatteryWorkMode | None = None,
        soc_min: int | None = None,
        soc_max: int | None = None,
    ) -> GetBatteryInfoResponse:
        """Set work mode and SOC limits in one write and return the verified configuration.

        Raises:
            NotImplementedError: If battery operations are not supported (V1 protocol)
        """
        return await self._v2_api().set_battery_config(sn, mode=mode, soc_min=soc_min, soc_max=soc_max)

    async def get_schedule(self) -> dict:
        """Get battery schedule configuration.

        Raises:
            NotImplementedError: If battery operations are not supported (V1 protocol)
        """
        return await self._v2_api().get_schedule()

    async def get_time_of_use_schedule(self) -> TimeOfUseWeek | None:
        """Get the Time of use plan of every weekday.

        Raises:
            NotImplementedError: If battery operations are not supported (V1 protocol)
        """
        return await self._v2_api().get_time_of_use_schedule()

    async def replace_time_of_use_day(self, day: str, plan: RawTimeOfUseDay) -> TimeOfUseDay:
        """Write one weekday's Time of use plan and return it as read back.

        Raises:
            NotImplementedError: If battery operations are not supported (V1 protocol)
        """
        return await self._v2_api().replace_time_of_use_day(day, plan)

    async def set_schedule_power(self, pin: int | None = None, pout: int | None = None) -> None:
        """Set battery schedule power configuration.

        Raises:
            NotImplementedError: If battery operations are not supported (V1 protocol)
        """
        await self._v2_api().set_schedule_power(pin, pout)

    async def set_schedule_pin(self, pin: int) -> None:
        """Set battery schedule pin configuration.

        Raises:
            NotImplementedError: If battery operations are not supported (V1 protocol)
        """
        await self._v2_api().set_schedule_pin(pin)

    async def set_schedule_pout(self, pout: int) -> None:
        """Set battery schedule pout configuration.

        Raises:
            NotImplementedError: If battery operations are not supported (V1 protocol)
        """
        await self._v2_api().set_schedule_pout(pout)

    async def set_schedule_slots(self, schedule: dict) -> None:
        """Set battery schedule configuration directly with raw schedule.

        Raises:
            NotImplementedError: If battery operations are not supported (V1 protocol)
        """
        await self._v2_api().set_schedule_slots(schedule)

    async def get_grid_status(self, device_address: int) -> int | None:
        """Fetch V2 inverter grid connection status."""
        return await self._v2_api().get_grid_status(device_address)

    async def get_line_voltages(self, device_address: int) -> list[int] | None:
        """Fetch V2 inverter line-to-line voltages RS, RT and ST in 0.1 V."""
        return await self._v2_api().get_line_voltages(device_address)

    # ========================================================================
    # Modbus methods (delegated to underlying API)
    # ========================================================================

    async def modbus_read_holding_registers(
        self,
        data_type: DataType,
        device_address: int,
        register_address: int,
        register_count: int = 1,
    ) -> ModbusResponse:
        """Read modbus holding registers."""
        return await self._api.modbus_read_holding_registers(
            data_type, device_address, register_address, register_count
        )

    async def modbus_write_single_holding_register(
        self,
        data_type: DataType,
        device_address: int,
        register_address: int,
        value: int,
        dry_run: bool = False,
    ) -> ModbusResponse:
        """Write modbus single holding register."""
        return await self._api.modbus_write_single_holding_register(
            data_type, device_address, register_address, value, dry_run
        )

    async def modbus_write_multiple_holding_registers(
        self,
        device_address: int,
        register_address: int,
        values: list[int],
        dry_run: bool = False,
    ) -> ModbusResponse:
        """Write multiple modbus holding registers (function 0x10)."""
        return await self._api.modbus_write_multiple_holding_registers(
            device_address=device_address,
            register_address=register_address,
            values=values,
            dry_run=dry_run,
        )

    async def modbus_read_input_registers(
        self,
        data_type: DataType,
        device_address: int,
        register_address: int,
        register_count: int = 1,
    ) -> ModbusResponse:
        """Read modbus input registers."""
        return await self._api.modbus_read_input_registers(
            data_type, device_address, register_address, register_count
        )
