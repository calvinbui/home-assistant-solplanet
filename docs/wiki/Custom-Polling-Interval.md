# Custom Polling Interval

The integration polls live inverter, battery, meter, and dongle-warning data every 60 seconds. Device inventory, schedules, and other settings refresh every hour. These intervals are fixed and suit most systems.

If you need a different rate, use Home Assistant's own method: turn off the integration's automatic polling and trigger the updates from an automation. This is the approach Home Assistant documents under [Defining a custom polling interval](https://www.home-assistant.io/common-tasks/general/#defining-a-custom-polling-interval).

Earlier versions of this integration had a **Live data update interval** option. It was removed in favour of this method. If you had changed that option, Home Assistant shows a repair notice after the upgrade and the integration polls every 60 seconds until you follow the steps below.

## Before You Change It

- A shorter interval adds load to the dongle and can cause slow or failed updates. See [Avoid Overloading The Dongle](Advanced-Local-Access#avoid-overloading-the-dongle).
- Home Assistant refreshes each poller at most once every 10 seconds. Asking more often has no effect.
- Turning off automatic polling stops **every** poller, including the hourly settings refresh. Your automations must cover all the data you want to keep current.
- The integration's failure backoff (waiting 10 minutes after three failed updates) only applies to automatic polling. With your own automation, the dongle is asked as often as the automation runs.

## How Updates Are Grouped

The integration has five pollers. Updating any one entity refreshes its whole poller, so you need one entity from each poller you want to control.

| Poller | Refreshes | Example entity to update |
| --- | --- | --- |
| Inverter | Live inverter readings | Inverter **Power** |
| Battery | Live battery readings | **Battery state of charge** |
| Meter | Live meter readings | Select whichever main-meter sensor your system exposes: **Meter power** for the V2 app endpoint, or **Grid power** for the legacy endpoint on V1 and some V2 dongles |
| Dongle | Dongle warnings | Dongle **Warnings** |
| Settings | Device inventory, work mode, SOC limits, schedule, power-limit settings, and switches | Battery **Work mode**, or the meter **Power limit control** sensor |

Choose entities that are enabled. Home Assistant ignores an update request for a disabled entity. Skip a row if your system does not have that device.

## Turn Off Automatic Polling

1. Open **Settings > Devices & services > Solplanet**.
2. Open the three-dot menu on the integration entry and select **System options**.
3. Turn off **Enable polling for changes** and select **Update**.
4. Restart Home Assistant if it asks you to.

![The System options dialog for Solplanet with Enable polling for changes turned off](images/system-options.png)

The integration still reads everything once when it starts or reloads, and settings you change from Home Assistant still update straight away.

## Create The Automations

Create one automation for live data and one for settings. Open **Settings > Automations & scenes**, create an automation, and switch to YAML mode to paste an example. Replace the entity IDs with your own; yours will differ.

### Live Data

This example refreshes live data every 30 seconds.

```yaml
alias: Solplanet live data polling
triggers:
  - trigger: time_pattern
    seconds: "/30"
actions:
  - action: homeassistant.update_entity
    target:
      entity_id:
        - sensor.inverter_power
        - sensor.battery_state_of_charge
        - sensor.meter_power
        - sensor.dongle_warnings
mode: single
```

To poll less often, change the trigger. For example, `minutes: "/5"` with `seconds: 0` refreshes every five minutes.

### Settings

This example refreshes the device inventory and settings once an hour, matching the built-in behaviour.

```yaml
alias: Solplanet settings polling
triggers:
  - trigger: time_pattern
    minutes: 0
    seconds: 0
actions:
  - action: homeassistant.update_entity
    target:
      entity_id:
        - select.battery_work_mode
mode: single
```

Without this automation, changes made in the Solplanet app (work mode, SOC limits, schedules, power-limit settings) and newly added devices only appear after the integration reloads.

## Poll Only When It Matters

Because the schedule is an automation, you can add conditions. For example, add a **Sun** condition to poll the inverter only during daylight, or a second automation with a slower trigger for the night.

## Go Back To The Default

1. Open **System options** for the integration and turn **Enable polling for changes** back on.
2. Disable or delete the polling automations.

The integration returns to polling live data every 60 seconds and settings every hour.
