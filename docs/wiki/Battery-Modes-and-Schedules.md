# Battery Modes and Schedules

Use the battery's **Work mode** entity to choose how it operates. Only select a mode supported by your inverter and battery documentation.

## Choose A Work Mode

| Mode | When to use it |
| --- | --- |
| Self-consumption mode | Use solar and battery energy to reduce normal grid consumption. |
| Reserve power mode | Keep more battery energy available as a reserve. |
| Custom mode | Follow charge and discharge periods that you define. |
| Off-grid mode | Operate according to the hardware's supported off-grid behaviour. Do not select this just to disconnect from the Solplanet cloud. |
| Time of use mode | Use the time-of-use settings configured by your system or Solplanet app. |

Our integration can select all five modes, but your hardware may not support every mode. It manages Custom mode schedule slots directly. It shows the Solplanet app's Time of use schedule and can replace one or more days of it.

## View A Custom Schedule

On the battery device page, open **Diagnostic > Custom schedule today**.
The value shows the number of periods for today. Open **Menu > Details** to see
the periods, weekly schedule and charging and discharging power settings.

The schedule is shown in every work mode, but it only runs in Custom mode. The sensor
updates the day at local midnight using the saved schedule, without a device read.
Use the **Set Schedule Slots**, **Replace Schedule Day** or **Clear Schedule**
actions to change the schedule. See the instructions below.

## View A Time Of Use Schedule

On the battery device page, open **Diagnostic > Time of use schedule today**.
The value shows the number of periods for today. Open **Menu > Details** to see
each period's power, target state of charge and grid charging setting, the energy
pattern and the weekly schedule.

The schedule is shown in every work mode, but it only runs in Time of use mode. The
sensor is only created once the dongle reports the schedule. It is read once an hour,
so a change made in the Solplanet app can take up to an hour to appear. The Time of
use schedule is separate from the Custom mode schedule.

## Change A Time Of Use Day

Use the **Solplanet: Replace Time Of Use Day** action to replace every period of one
or more days. Each selected day gets the same periods. Other days are not changed.
The schedule only runs in Time of use mode, but it can be saved in any mode.

1. Open **Developer Tools > Actions**.
2. Select **Solplanet: Replace Time Of Use Day**.
3. Target the battery's **Schedule Configured** binary sensor.
4. Select one or more days and the energy pattern.
5. Enter 1 to 6 periods that cover the day from `00:00` to `24:00` without a gap.

```yaml
action: solplanet.replace_time_of_use_day
target:
  entity_id: binary_sensor.battery_schedule_configured
data:
  day: Mon
  energy_pattern: battery_first
  periods:
    - start: "00:00"
      end: "07:00"
      power_w: 0
      target_soc: 100
      grid_charge: true
      grid_charge_power_w: 2000
    - start: "07:00"
      end: "24:00"
      power_w: 1000
      target_soc: 45
      grid_charge: false
```

The periods use the same fields as `periods_today` on the **Time of use schedule
today** sensor. `grid_charge_power_w` is required when `grid_charge` is on. Powers
cannot exceed the inverter's rated power.

The action writes each day separately and reads it back from the gateway. It fails
with **The battery operation failed** if the gateway does not show the new periods, and
the sensor updates when it does. Days written before a failure are not rolled back.

## Create A Custom Schedule

Custom mode is useful when you want to charge during a cheap tariff, discharge during an expensive period, or prepare the battery for a planned export window.

For the ASW008K/010K-SH, Solplanet documents that the inverter operates in Self-consumption mode outside configured charge and discharge periods. You do not need an automation to switch modes or set the schedule powers back to 0 at each boundary. Check the inverter manual for other models.

The ASW008K/010K-SH manual also says Custom mode requires the Ai-Dongle to maintain its normal network connection. App-only operation means Home Assistant is not required; it does not mean the dongle can be removed or left disconnected. Requirements for other models may differ.

1. Open the battery device in Home Assistant.
2. Set **Schedule Input Power** to the charging power you want in watts.
3. Set **Schedule Output Power** to the discharging power you want in watts.
4. Set **Work mode** to **Custom mode**.
5. Open **Developer Tools > Actions**.
6. Select **Solplanet: Set Schedule Slots**.
7. Target the battery's **Schedule Configured** binary sensor.
8. Choose the day, start time, duration, and whether the slot should charge or discharge.
9. Perform the action once for each slot you need.

Every schedule action, and every change to **Schedule input power** or **Schedule output power**, reads the current schedule from the inverter immediately before it writes, so slots you added in the Solplanet app are kept. If the schedule cannot be read, or the reply does not list all seven days and both powers, the change fails and nothing is written.

After the write, the integration reads the schedule back once and updates the schedule entities from it. It only falls back to a full metadata refresh if that read fails, is incomplete, or does not show the change. An incomplete reply during a refresh is ignored, so the entities keep the last complete schedule.

Each **Set Schedule Slots** call adds one slot to the schedule the inverter currently holds; it does not replace existing slots. You can add up to six non-overlapping slots per day. A slot can start on the hour or half-hour and last one to four whole hours. Keep every slot within one day and do not use a duration that carries it past midnight.

For automation-managed schedules, use **Replace Schedule Day** to send the complete list of slots for one day in one Home Assistant action. The integration reads the current schedule immediately before writing, keeps the other days, and can include optional Schedule Input Power (`pin`) and Schedule Output Power (`pout`) values in the same API write. Use an empty `slots` list to clear only the selected day. This removes the empty intermediate schedule created by separate clear-and-add actions. The integration makes one device write, but cannot guarantee that inverter firmware applies that write transactionally.

Each replacement slot has `start_hour` (0-23), `start_minute` (0 or 30), `duration` (1-4 whole hours), and `mode` (`charge` or `discharge`). A day can contain at most six non-overlapping slots; no slot may cross midnight. Optional power values are whole watts and may not exceed the inverter's rated power.

For example, the action data below replaces Monday with one charging and one discharging period:

```yaml
action: solplanet.replace_schedule_day
target:
  entity_id: binary_sensor.solplanet_schedule_configured
data:
  day: Mon
  slots:
    - start_hour: 3
      start_minute: 0
      duration: 2
      mode: charge
    - start_hour: 18
      start_minute: 30
      duration: 3
      mode: discharge
```

The current action labels Tuesday as `Tus` and Wednesday as `Wen`. These labels are expected by the dongle schedule format.

The Solplanet system exposes one schedule for the system. Targeting a battery identifies the correct integration, but it does not create a separate schedule for each battery attached to the same inverter.

To remove slots, run **Solplanet: Clear Schedule** against the same **Schedule Configured** entity. Select one day or `all`.

## Create The Same Schedule In The Solplanet App

If you prefer the app:

1. Select `+` and **Configure Parameters**.
2. Scan the dongle QR code, or load a saved photo.
3. Select **Network** or **Point-to-point**, as appropriate, while your phone can reach the dongle.
4. Select the inverter.
5. Open **Energy Storage Settings > Battery Settings > Custom Mode**.
6. Set the charging power and each charge period.
7. Set the discharging power and each discharge period.
8. Save the settings and confirm **Custom Mode** is the active work mode.

Some app versions and account types expose battery settings directly from the plant or inverter. You can use that route when available. Installer or local configuration permissions may be required for some settings, especially E-meter export control.

Saving a schedule does not activate it unless the battery is also in Custom mode.

Once the fixed schedule is saved and Custom mode is active, Home Assistant is not required to run it. Avoid duplicate boundary actions that change **Work mode**, **Schedule Input Power**, or **Schedule Output Power** for the same periods. A separate Power Limit Control automation remains appropriate when the export ceiling is intentionally temporary.

## Choose An App-Only Or Home Assistant Design

- **Fixed schedule only:** Configure charge and discharge periods in the app. Grid export varies with house load because Schedule Output Power is total battery output.
- **Fixed schedule plus permanent export ceiling:** Configure Custom mode in the app and a persistent E-meter export limit. This can hold net export near the target while allowing the battery to cover changing house load.
- **Home Assistant control:** Use it when the E-meter limit must change by time, when you want SOC or price conditions, or when a tested firmware issue requires a permitted temporary workaround.

If a permanent export ceiling works correctly during both grid charging and battery discharge, Home Assistant is not required for a fixed daily schedule.

## Understand Charge, Discharge, And Export

Scheduled battery discharge power is not the same as grid export. Your house usually consumes battery power first, and only the remainder reaches the grid. A changing house load therefore changes export even when the battery discharge setting stays fixed.

If you need to cap export, use [Power Limit Control](Power-Limit-Control) as well as the battery schedule.

When Power Limit Control is active, **Schedule Output Power** can be set high enough to cover both the house and the grid-export target, up to the lowest supported inverter, battery/BMS, and installation rating. Without Power Limit Control, lower the discharge power and tune it from observed meter export if you prefer a simpler approximate result.

## Reserve Battery Capacity

Use **SOC min** to keep part of the battery in reserve. For example, setting it to 45% should stop normal discharge near 45%, subject to the inverter's own safety behaviour. Lower it later when you want to make that capacity available again.

Use **SOC max** to limit the normal charging target. Do not use either value to override battery protection limits.

## Change Mode And SOC Limits Together

Work mode, SOC min and SOC max are stored together on the battery. When an automation changes more than one of them, use `solplanet.set_battery_config` instead of setting the entities one by one:

```yaml
action: solplanet.set_battery_config
target:
  entity_id: select.battery_work_mode
data:
  mode: Reserve power mode
  soc_min: 10
  soc_max: 95
```

Omitted fields keep their current value; SOC min must stay lower than SOC max once they are merged, so changing only one limit is checked against the other one stored on the battery and rejected before anything is written. The action sends one write with every requested field, so the inverter never runs an intermediate combination (for example, Reserve power mode with the previous SOC max). It then waits a moment, reads the battery configuration back once, and only succeeds if the battery reports the requested values; otherwise it raises an error you can handle in the automation. If the battery already matches, nothing is written. A write whose reply is lost (timeout, dropped connection or unreadable reply) is still checked by the read-back, so it does not count as a failure when the change was applied; a write the dongle rejects with an HTTP error fails straight away.

The Work Mode select and the SOC Min / SOC Max number entities use the same single write and read-back, so changing them no longer triggers a full metadata refresh.

## If A Schedule Does Not Work

- Confirm **Custom mode** is still selected.
- Confirm the slot was added to the intended day and did not overlap another slot.
- Check **Schedule Input Power** and **Schedule Output Power**.
- Check battery communication, warning, and error entities.
- If an optional temporary Power Limit Control setting appears to block charging, disable it and re-test. Do not remove an approved site export limit without installer or distributor guidance.
- Clear the affected day and recreate its slots if the app and Home Assistant disagree.

## Official References

- [ASW008K/010K-SH User Manual](https://solplanet.net/wp-content/uploads/2025/03/UM0060_ASW008K-010K-SH_EN_V01_0325.pdf)
- [Solplanet App User Manual](https://solplanet.net/wp-content/uploads/2025/11/UM0072_Solplanet-App_EN_V02.pdf)
