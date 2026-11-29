# Supported Devices

The integration talks to the Solplanet smart dongle, not to the inverter directly. A system is supported when its dongle is on your network and answers the local API. The inverter, battery, and meter behind it are then read through the dongle.

Setup detects the protocol automatically, so you do not need to know which one your dongle uses. If you are unsure whether your system will work, run the three commands in [Advanced Local Access](Advanced-Local-Access#test-the-connection). A reply from any of them means the integration can connect.

## Dongles

| Dongle protocol | How the integration connects | Support |
| --- | --- | --- |
| V2 | HTTPS on port 443, or HTTP on port 8484 | Full: inverter, battery, meter, and dongle devices, with controls and actions |
| V1 | HTTP on port 8484 | Limited: inverter and meter devices only |

Solplanet systems are also sold under other brands, including AISWEI and VoltX. They work when they use the same dongle.

Dongles reported working are the **Ai-Dongle LAN/WLAN (BA1300-30)**, the **B51312-30**, and the **ASW-WLAN-G1**. Compatibility depends on the firmware's API rather than the model name printed on the dongle.

Newer dongles that use AISWEI's registered network hardware range are discovered automatically. Older dongles work but must be added by IP address or hostname.

## Systems Reported Working

These combinations have been reported by users of this integration in its issues and pull requests. All of them use a V2 dongle. The list only includes hardware someone has confirmed; many more systems work. An empty cell means the report did not name that part.

| Inverter | Battery | Meter | Dongle | Notes | Reported in |
| --- | --- | --- | --- | --- | --- |
| ASW5000H-S2 | ASW5120-LB-G3 | | | Work mode and SOC limit changes tested on real hardware | [#20](https://github.com/calvinbui/home-assistant-solplanet/pull/20) |
| ASW08kH-T2 | Ai-HB G2 series | | | Battery schedule actions tested on real hardware | [#11](https://github.com/calvinbui/home-assistant-solplanet/pull/11) |
| ASW010K-SH | ASW5120-LB-G3 (named in #3; inferred from entity IDs in #6) | EASTRON SEM1-M-2L-Grid | B51312-30 | A second EASTRON SEM1-M-2L-PV meter is discovered without readings; see [Not Supported](#not-supported) | [#3](https://github.com/calvinbui/home-assistant-solplanet/issues/3), [#6](https://github.com/calvinbui/home-assistant-solplanet/issues/6) |
| ASW010K-SH | None connected | | | | [#18](https://github.com/calvinbui/home-assistant-solplanet/issues/18) |
| ASW10kH-T3 (three-phase) | | EASTRON SEM3-M-2L-CT1 (Grid) and SEM3-M-2L-CT2 | BA1300-30 | Readings from both meters work | [#1](https://github.com/calvinbui/home-assistant-solplanet/issues/1) |
| ASW12kH-T3 (three-phase) | Ai-HB G2 series | | Ai-Dongle LAN/WLAN (BA1300-30) | **Grid status** is missing from the live data, and the Modbus fallback worked on one system but was rejected on another. The battery **Power** and **Sleep** switches are not available | [#7](https://github.com/calvinbui/home-assistant-solplanet/pull/7), [#23](https://github.com/calvinbui/home-assistant-solplanet/pull/23) |

If your system works and is not listed, or does not work, please [open an issue](https://github.com/calvinbui/home-assistant-solplanet/issues) with your inverter, battery, meter, and dongle models and the integration's diagnostics download.

## Inverters

Single-phase and three-phase Solplanet inverters are supported. The integration reads whatever the dongle reports, so it does not keep a list of inverter models.

A battery device is created only for hybrid (storage) inverters. A solar-only inverter has no battery device, battery controls, or schedule actions.

## Batteries

The integration shows the battery's model name when it recognises the model the inverter reports. A battery that is not in this table still works; it is simply named **Battery**. Recognised means the name is known, not that every model has been tested.

| Manufacturer | Recognised models |
| --- | --- |
| Solplanet | ASW2.5S-LB-G1, ASW2.5-LB-G1, ASW5.0-LB-G1, ASW7.5S-LB-G1, ASW10.0S-LB-G1, Ai-LB 5K, Ai-LB 10K, Ai-HB 2.56LG series, Ai-HB G2 series, Ai-LB 5K Pro, Ai-LB 10K Pro, ASW5120-LB-G3 |
| Alpha | SMILE-BAT-5P, SMILE-BAT-8.2PH |
| BYD | Battery-Box pro 2.5, Battery-Box HVS, Battery-Box HVM |
| CFE | CFE5100/5100S/2400 |
| Dowell | iPack |
| DYNESS | Powerbox F-2.5, Powerbox F-5.0, Powerbox F-7.5, Powerbox F-10.0, DYNESS-L, DYNESS-HV/TOWER |
| FEB | FEB HV series, FEB LV series |
| HAIDI | Powerbox F7/F10 |
| HanchuESS | LV Series, HV Series |
| HOENERGY | iBAT-R-2.56H6 |
| IBC Storage | 7.5 AS-HV1, 10.0 AS-HV1, 12.5 AS-HV1, 15.0 AS-HV1, 17.5 AS-HV1, 20.0 AS-HV1 |
| KNOX | H-U4850G |
| LG | RESU3.3, RESU6.5, RESU10, RESU13 |
| Lithium Valley | LV-BST-H2.56Aa series, LV-BAT-W5.12Ac series |
| Magneto | Magneto 100/200Ah |
| Midea | AL-E0 series, AH-E0 series |
| Narada | 51.2NESR 100, NPFC series |
| NOVGEN | NOVGEN-HB 2.56 series V1, NOVGEN-HB 2.56 series V2 |
| Poweroad | H-U4850G |
| Pylontech | US2000, PYLON_LV, PYLON_HV, PYLON_HV-V2 |
| Rahvolt | RV-LB 10K, RV-HB 075~200A, RV5120-LB-G3 |
| SEC POWER | SPLFP 5,12 E |
| SOLUNA | Soluna 5K/10K LV |
| Sunwoda | SunESS, Atrix |
| TAICO | TEVO 51.2v 100AH |
| Tensite | Tensite-A |
| UZ Energy | Power Lite, BL051100-A1, BL051200-A1, PLPA-L1-5k1/10k2 |
| VREMT | VR-PF0501N |
| Wintersun | WTS Energy-Core 1.0, WTS Power-Core 1.0 |

Generic lead-acid batteries and the inverter's generic low-voltage and high-voltage battery profiles are recognised as well.

LED colour and brightness controls are available only on the **ASW5120-LB-G3** and **RV5120-LB-G3**.

## Meters

The integration names the meter when it recognises the model the dongle reports. An unrecognised meter still works and is named **Meter** or **Energy meter**.

- EASTRON SDM630MCT V2
- EASTRON SDM630-Modbus V2
- EASTRON SDM230-Modbus V1
- EASTRON SDM 220
- EASTRON SDM120CT(40mA)
- EASTRON SEM3-M-2L-CT1 (Grid)
- EASTRON SEM3-M-2L-CT2
- EASTRON SEM1-M-2L-Grid
- EASTRON SEM1-M-2L-PV
- SolplanetCT
- CT-STMHALL
- CHINT DDSU666
- CHINT DTSU666
- CatchPower
- WND-WR-MB

## Not Supported

- **Systems without a local dongle API.** The integration does not use the Solplanet cloud. If the dongle cannot be reached on your network, or none of the test commands returns data, the system cannot be added.
- **Batteries, dongle entities, and actions on V1 dongles.** V1 systems get inverter and meter devices only. Battery devices, the dongle device, battery schedule actions, and power-limit actions need a V2 dongle.
- **Readings from some additional meters.** On some V2 firmware a second meter, such as a PV meter, appears as a device without entities. Power-limit control always applies to the main meter only.
- **Time of Use schedules.** The integration can select Time of use mode but does not expose the Solplanet app's Time of Use configuration. It manages Custom mode schedule slots instead.
- **Firmware updates.** The integration does not install inverter, battery, or dongle firmware.
- **A house-load sensor.** See [Entities and Actions](Entities-and-Actions#meter) for why this is not calculated.

Features also vary with firmware. Some inverter, battery, and dongle combinations do not answer the Modbus reads behind the **Power** and **Sleep** switches or the LED controls; those entities are only created once a value has been read.
