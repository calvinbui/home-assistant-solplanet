"""Custom schedule editing without mode changes or premature writes."""

from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import probatio
import pytest
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError
from pytest_homeassistant.common import MockConfigEntry

from custom_components.solplanet.client import BatterySchedule, ScheduleSlot
from custom_components.solplanet.config_flow import SolplanetOptionsFlow
from custom_components.solplanet.const import BATTERY_IDENTIFIER, DOMAIN
from tests.test_coordinator import _base_coordinator


def schedule():
    raw = {day: [0] * 6 for day in BatterySchedule.DAYS}
    raw.update(Pin=3000, Pout=12000)
    raw["Mon"] = [ScheduleSlot(0, 0, 4, "charge").to_raw(), 0, 0, 0, 0, 0]
    return {"raw": raw, "slots": BatterySchedule.decode_schedule(raw), "Pin": 3000, "Pout": 12000}


def editor(hass):
    entry = MockConfigEntry(domain=DOMAIN, data={}, options={"keep": True})
    controller = Mock()
    controller.get_battery_schedule = AsyncMock(return_value=schedule())
    controller.get_max_inverter_rate_w.return_value = 12000
    controller.replace_battery_schedule_day = AsyncMock()
    entry.runtime_data = SimpleNamespace(
        api=SimpleNamespace(version="v2"), data={BATTERY_IDENTIFIER: {"battery": {}}}, coordinator=controller
    )
    entry.add_to_hass(hass)
    flow = SolplanetOptionsFlow()
    flow.handler = entry.entry_id
    flow.hass = hass
    return flow, controller


@pytest.mark.parametrize(
    "version,batteries,visible",
    [("v2", {"battery": {}}, True), ("v1", {"battery": {}}, False), ("v2", {}, False)],
)
async def test_schedule_menu_only_for_supported_inventory(hass, version, batteries, visible):
    flow, _ = editor(hass)
    flow.config_entry.runtime_data.api.version = version
    flow.config_entry.runtime_data.data[BATTERY_IDENTIFIER] = batteries
    result = await flow.async_step_init()
    assert ("custom_schedule" in result["menu_options"]) is visible


async def test_editor_loads_existing_values_and_waits_for_confirmation(hass):
    flow, controller = editor(hass)
    day_form = await flow.async_step_custom_schedule()
    assert day_form["data_schema"]({}) == {"day": "mon"}
    form = await flow.async_step_custom_schedule({"day": "mon"})
    values = form["data_schema"]({})
    assert values == {
        "slots": [{"start": "00:00", "duration": "4", "mode": "charge"}],
        "pin": 3000,
        "pout": 12000,
        "copy_to": [],
    }
    controller.replace_battery_schedule_day.assert_not_awaited()
    values["copy_to"] = ["tus"]
    result = await flow.async_step_edit_schedule(values)
    assert result["step_id"] == "confirm_schedule"
    controller.replace_battery_schedule_day.assert_not_awaited()
    assert result["description_placeholders"]["days"] == "Mon, Tus"
    result = await flow.async_step_confirm_schedule({})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"] == {"keep": True}
    controller.replace_battery_schedule_day.assert_awaited_once_with(
        "battery",
        "Mon",
        [ScheduleSlot(0, 0, 4, "charge")],
        3000,
        12000,
        copy_to=["Tus"],
        expected=schedule()["raw"],
    )


@pytest.mark.parametrize(
    "slots",
    [
        [{"start": "22:30", "duration": "2", "mode": "charge"}],
        [
            {"start": "00:00", "duration": "4", "mode": "charge"},
            {"start": "01:00", "duration": "1", "mode": "discharge"},
        ],
        [{"start": "00:00", "duration": "1", "mode": "charge"}] * 7,
    ],
)
async def test_invalid_periods_keep_the_entered_values_without_writing(hass, slots):
    flow, controller = editor(hass)
    await flow.async_step_custom_schedule({"day": "mon"})
    values = {"slots": slots, "pin": 3000, "pout": 12000, "copy_to": []}
    result = await flow.async_step_edit_schedule(values)
    assert result["errors"] == {"base": "invalid_schedule"}
    assert result["data_schema"]({}) == values
    controller.replace_battery_schedule_day.assert_not_awaited()


@pytest.mark.parametrize("power", [-1, 12001])
async def test_editor_rejects_invalid_power(hass, power):
    flow, _ = editor(hass)
    form = await flow.async_step_custom_schedule({"day": "mon"})
    with pytest.raises(probatio.Invalid):
        form["data_schema"]({"pin": power})


async def test_editor_empty_list_clears_selected_day_and_reports_write_failure(hass):
    flow, controller = editor(hass)
    await flow.async_step_custom_schedule({"day": "mon"})
    confirmation = await flow.async_step_edit_schedule({"slots": [], "pin": 3000, "pout": 12000})
    assert "clear selected days" in confirmation["description_placeholders"]["slots"]
    controller.replace_battery_schedule_day.side_effect = HomeAssistantError("failed")
    assert (await flow.async_step_confirm_schedule({}))["reason"] == "schedule_save_failed"


@pytest.mark.parametrize("error", [TimeoutError(), ValueError("malformed"), NotImplementedError()])
async def test_read_failure_never_opens_empty_editor(hass, error):
    flow, controller = editor(hass)
    controller.get_battery_schedule.side_effect = error
    result = await flow.async_step_custom_schedule({"day": "mon"})
    assert result["reason"] == "schedule_unavailable"
    controller.replace_battery_schedule_day.assert_not_awaited()


async def test_coordinator_reads_complete_schedule():
    _, api, _, controller = _base_coordinator()
    api.get_schedule.return_value = schedule()
    assert await controller.get_battery_schedule() == schedule()
    api.get_schedule.return_value = {"raw": {}}
    with pytest.raises(ValueError, match="malformed"):
        await controller.get_battery_schedule()


async def test_confirmed_write_copies_days_preserves_others_and_reads_back():
    _, api, runtime, controller = _base_coordinator()
    before = schedule()
    after = deepcopy(before)
    after["raw"]["Tus"] = list(before["raw"]["Mon"])
    after["slots"]["Tus"] = list(before["slots"]["Mon"])
    api.get_schedule.side_effect = [before, after]
    await controller.replace_battery_schedule_day(
        "battery", "Mon", before["slots"]["Mon"], copy_to=["Tus"], expected=before["raw"]
    )
    assert api.get_schedule.await_count == 2
    written = api.set_schedule_slots.await_args.args[0]
    assert written["Tus"] == written["Mon"]
    assert written["Pin"] == 3000 and written["Pout"] == 12000
    api.set_battery_config.assert_not_awaited()
    assert not runtime.coordinator_lock.locked()


async def test_schedule_changed_elsewhere_refuses_to_overwrite():
    _, api, _, controller = _base_coordinator()
    api.get_schedule.return_value = schedule()
    expected = deepcopy(schedule()["raw"])
    expected["Pin"] = 1000
    with pytest.raises(HomeAssistantError):
        await controller.replace_battery_schedule_day("battery", "Mon", [], expected=expected)
    api.set_schedule_slots.assert_not_awaited()


@pytest.mark.parametrize("mismatch", ["raw", "slots", "power"])
async def test_readback_mismatch_is_not_reported_as_success(mismatch):
    _, api, _, controller = _base_coordinator()
    before = schedule()
    verified = deepcopy(before)
    if mismatch == "raw":
        verified["raw"] = {}
    elif mismatch == "slots":
        verified["slots"]["Mon"] = []
    else:
        verified["Pin"] = 2000
    api.get_schedule.side_effect = [before, verified]
    with pytest.raises(HomeAssistantError):
        await controller.replace_battery_schedule_day(
            "battery", "Mon", before["slots"]["Mon"], expected=before["raw"]
        )
    api.set_schedule_slots.assert_awaited_once()


@pytest.mark.parametrize("power", [3000.5, True])
async def test_editor_rejects_fractional_or_boolean_watts_before_saving(hass, power):
    flow, controller = editor(hass)
    await flow.async_step_custom_schedule({"day": "mon"})
    result = await flow.async_step_edit_schedule({"slots": [], "pin": power, "pout": 12000, "copy_to": []})
    assert result["errors"] == {"base": "invalid_power"}
    controller.replace_battery_schedule_day.assert_not_awaited()


async def test_editor_forms_serialize_for_home_assistant_frontend(hass):
    from homeassistant.helpers import config_validation as cv

    flow, _ = editor(hass)
    day = await flow.async_step_custom_schedule()
    edit = await flow.async_step_custom_schedule({"day": "mon"})
    confirm = await flow.async_step_edit_schedule(edit["data_schema"]({}))
    for result in [day, edit, confirm]:
        probatio.to_field_list(result["data_schema"], custom_serializer=cv.custom_serializer)
    fields = probatio.to_field_list(edit["data_schema"], custom_serializer=cv.custom_serializer)
    periods = next(field for field in fields if field["name"] == "slots")["selector"]["object"]
    assert periods["translation_key"] == "schedule_slot"
    assert all("label" not in field for field in periods["fields"].values())
    assert periods["fields"]["mode"]["selector"]["select"]["translation_key"] == "schedule_operation"


@pytest.mark.parametrize("day", BatterySchedule.DAYS)
async def test_lowercase_day_selector_preserves_device_day_codes(hass, day):
    flow, controller = editor(hass)
    picker = await flow.async_step_custom_schedule()
    values = picker["data_schema"]({"day": day.lower()})
    form = await flow.async_step_custom_schedule(values)
    assert flow._day == day
    assert (await flow.async_step_custom_schedule())["data_schema"]({}) == values
    fields = probatio.to_field_list(form["data_schema"], custom_serializer=lambda value: value.serialize())
    copy_days = next(field for field in fields if field["name"] == "copy_to")["selector"]["select"]["options"]
    assert copy_days == [other.lower() for other in BatterySchedule.DAYS if other != day]
    controller.replace_battery_schedule_day.assert_not_awaited()
