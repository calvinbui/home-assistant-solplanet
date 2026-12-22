# Entities and Actions

We organise your system into Home Assistant devices. Open **Settings > Devices & services > Solplanet** to see the devices and their entities.

## What You Will See

Your hardware and firmware determine which entities are available. Home Assistant may also generate different entity IDs if names already exist or you rename an entity.

Primary power, energy, state-of-charge, control, warning, and error entities are enabled by default. Detailed phase, MPPT, line, EPS, network, and other high-frequency diagnostic entities are created disabled on new installations to reduce dashboard and recorder noise. To use one, open the device's **Entities** list, include disabled entities in the filter, and enable it. Existing entity-registry choices are preserved when upgrading.

### Inverter

Use the inverter device to monitor power, production, frequency, temperatures, working hours, errors, and phase or MPPT values. Supported systems also have a **Power** configuration switch.

The **Warning** sensor shows the warning description and has the code as an
attribute. If the code has no known description, it shows the code. Missing readings
show **Unknown**.

Turning off **Power** can stop the inverter. Keep this switch away from general-purpose dashboards and automations unless you deliberately need it.

On V2 systems, **Grid status** shows whether the inverter is connected to the grid.
It is only created once the inverter reports it. If this reading is missing, you can enable **Modbus telemetry fallbacks** in the
integration's **Configure** options. This is off by default and does not affect
existing settings reads.

With the same option, inverters that have the line-to-line voltage registers also
provide diagnostic **AC line voltage** sensors for RS, RT and ST. These sensors are
only created once the inverter reports the line voltages.

The fallback adds one read per value to each inverter poll, each with an 8-second deadline.
After three consecutive failed reads, it pauses for 10 minutes. Each failed recovery
probe starts another 10-minute pause. Unsupported reads stop until the integration
is reloaded or the option is turned off and back on. Failed or skipped reads show
**Unknown**.

Off-grid mode can show disconnected even when utility power is available.
Short interruptions may also be missed between polls. If you use this fallback,
remove any separate polling of the same grid-status register to avoid duplicate reads.

### Battery

Use the battery device to monitor state of charge, state of health, charging or discharging power, current limits, communication status, warnings, and errors.

Common controls include:

- **Work mode**
- **SOC min** and **SOC max**
- **Schedule Input Power** and **Schedule Output Power**
- **Power** and **Sleep**
- **Schedule Configured**

**Schedule Input Power** and **Schedule Output Power** apply to **Custom mode**. To
view the schedule, open **Custom schedule today > Menu > Details** under
**Diagnostic** on the battery device page. Use the schedule actions under
**Developer Tools > Actions** to change it.

In **Time of use mode**, open **Time of use schedule today > Menu > Details** to view
the schedule saved in the Solplanet app. Use **Solplanet: Replace Time Of Use Day**
to replace one or more days of it.

Batteries that report their power limits also have diagnostic **Max charge power**
and **Max discharge power** sensors. These are the limits set under **Battery
settings** in the Solplanet app. They are separate from the Custom mode schedule powers.

Supported ASW5120-LB-G3 and RV5120-LB-G3 batteries also expose LED colour and brightness controls.

The inverter **Power** switch, the battery **Power** and **Sleep** switches, and the LED controls are
read over Modbus. Some inverter, battery and dongle combinations do not answer those reads, so these
entities are only created once a value has been read, and are added later if a read succeeds. Entities
that already exist are kept. If you have any that have always shown **Unknown**, you can disable them.

Changing **Power**, **Sleep**, or state-of-charge settings affects battery operation. Test changes while you can observe the system.

### Meter

Use the main meter device to monitor grid power, voltage, current, power factor, and imported or exported energy. On supported V2 systems, the diagnostic **Power limit control** entity shows whether control is **Disabled**, **Limit power**, **Limit current**, or **Zero power**.

Meters that report separate phase readings provide **AC phase voltage**,
**AC phase current** and **AC phase power**. Some meters also report **Frequency**.
These readings use the existing meter polling interval. If a sensor is disabled,
enable it from the meter's entity list. The phase readings include the meter's
timestamp in `meter_sample_time`. Missing or unsupported readings show **Unknown**.

The **Sample time** sensor shows the timestamp reported by an inverter, battery
or legacy main meter. If the sensor is disabled, enable it from the device's
entity list. Times without a timezone use Home Assistant's configured timezone.

A discovered sub-meter may appear as a device without entities. We currently expose live V2 readings and power-limit controls only for the main meter.

We do not create a house-load entity. Calculating house load from inverter, battery, and meter values can be inaccurate when readings arrive at different times or the installation has a different meter topology.

### Dongle

Supported V2 dongles expose network details such as IP address, Wi-Fi signal, and warnings. They can also provide **Sync time** and **Reboot** buttons.

When a dongle device exists, Home Assistant shows the inverter, battery, and meter as connected via the dongle, because every reading and setting passes through it.

## Actions

We use Home Assistant actions for battery schedules and meter power-limit control. To try one:

1. Open **Developer Tools > Actions**.
2. Search for **Solplanet**.
3. Select an action and complete its fields.
4. Select **Perform action**.

Available actions are:

| Action name | Action ID | Use |
| --- | --- | --- |
| Set Battery Configuration | `solplanet.set_battery_config` | Set work mode, SOC min and SOC max together in one verified write |
| Set Schedule Slots | `solplanet.set_schedule_slots` | Add one charge or discharge period |
| Replace Schedule Day | `solplanet.replace_schedule_day` | Replace one day's complete slot list in one API write, preserving the other days |
| Clear Schedule | `solplanet.clear_schedule` | Clear one day or the full schedule |
| Replace Time Of Use Day | `solplanet.replace_time_of_use_day` | Replace one or more days of the Time of use schedule with one verified write per day, leaving the other days unchanged |
| Enable power limit control (Limit power) | `solplanet.set_meter_limit_power` | Limit grid export by watts or percentage |
| Enable power limit control (Limit current) | `solplanet.set_meter_limit_current` | Limit inverter grid import and export current |
| Enable power limit control (Zero power) | `solplanet.set_meter_zero_power` | Ask the inverter to avoid grid export |
| Disable power limit control | `solplanet.disable_meter_power_limit` | Return power-limit control to disabled |
| Configure power limit control (404 compatibility) | `solplanet.set_compatibility_meter_power_limit` | A separate action for simpler percentage-based firmware; use only when the standard action returns HTTP 404 |

For **Set Battery Configuration**, target the battery's **Work mode** entity. For schedule actions, target the battery's **Schedule Configured** entity. For every power-limit action, select the **main meter device** in the **Meter device** field. These actions reject sub-meters because the power limit applies to the whole system. **Configure power limit control (404 compatibility)** is a separate Home Assistant action; run it only when the standard **Limit power** action fails with HTTP 404.

When you select several targets, the action checks every target before writing to any gateway. Each must belong to a loaded Solplanet entry, and for schedule and power-limit actions the dongle must still report its inverter or meter. A schedule action is sent once per gateway, and it is refused if any battery you selected on that gateway is no longer reported.

That check covers what is out of date when the action starts. Writes to different gateways are separate: if a later gateway rejects its write, goes offline, or stops reporting the device while the action runs, earlier writes are not rolled back.

See [Battery Modes and Schedules](Battery-Modes-and-Schedules) and [Power Limit Control](Power-Limit-Control) before using these actions in an automation.

## Dashboards And Automations

Start with a simple dashboard showing inverter power, battery state of charge, battery power, meter power, and any warning or error entities. Observe the sign and behaviour of your own meter values before using them as automation triggers.

Once a manual action works, add the same action to a Home Assistant script or automation. Include an explicit cleanup action when appropriate, such as disabling a temporary export limit at the end of an export window.
