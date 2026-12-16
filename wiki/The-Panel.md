# The panel

ZenMaster adds its own panel to the Home Assistant sidebar, with five tabs: **Planning**, **Devices**, **Solar**, **History** and **Settings**, and a sixth, **Diagnostics**, that you turn on yourself.

![The planning tab](https://raw.githubusercontent.com/FireSon/ZenMaster/main/docs/planning.png)

## Header

| Tile | Shows |
|---|---|
| **P1** | Grid import (+, red) or export (-, green) now, in total and per phase (L1, L2, L3), each phase in its own colour |
| **Power** | What the batteries deliver (+) or take (-) now |
| **Solar** | Solar production now |
| **Costs** | What today cost so far, what it is expected to cost (booked plus the plan for the rest of today), and the savings |
| **Consumers** | What the managed consumers draw now |

Both signs read from the house: a plus is power coming into the house, from the grid on the P1 tile and from the batteries on the Power tile.

The round button top right switches the optimisation on or off. On, the battery mode follows the plan every quarter; off, the fleet goes back to its own behaviour.

## Planning chart

The chart shows the plan for the coming 48 hours per quarter:

- **Solar**, **Export**, **House load**, **Consumers** and **Grid import** as bars, in kW.
- **Buy price** and **Sell price** as lines, in EUR/kWh, with the current price marked. Where the day-ahead prices end, the line continues dashed on the [price model](https://github.com/FireSon/ZenMaster/wiki/Price-Model).
- **SoC** (state of charge) of the fleet as a dotted line, between its min and max.
- **Outside temperature** as a line, on the axis on the left in °C.

### Earlier days

With the arrows above the controls you step back through earlier days. The first step back is today as it went, from midnight until now; the steps after it are the days before. The chart and the lanes then show what really happened that day, per quarter, from the Home Assistant recorder: solar, export, house load, consumers, grid import, the prices, the SoC of the fleet and every battery and consumer on its own, with the outside temperature from Open-Meteo. **Today** brings back the live plan.

> [!NOTE]
> The recorder keeps 5-minute values for about ten days; older days show hourly values. See [Recorder](https://github.com/FireSon/ZenMaster/wiki/Recorder).

## Controls

| Control | What it does |
|---|---|
| **Mode** | Off, manual, smart, smart charging, smart discharging, store solar, or individual, where every battery gets its own setpoint from the plan |
| **Manual** | The fleet setpoint in manual mode, in W |
| **Max grid** | The connection limit in kW. The plan keeps every phase under its third of it |
| **Correction** | A fixed offset on the setpoint, in W |

## History

The History tab shows per day the cost, the battery saving and the solar saving, see [Battery model](https://github.com/FireSon/ZenMaster/wiki/Battery-Model#cost-log).

## Device and consumer lanes

Under the chart each battery and each consumer has its own lane with its plan per quarter, or on an earlier day what it really did. Hover a bar to see its time and power. Each row shows its phase, its power now and, for a battery, its state of charge. A battery with its own panels shows their power under its net power. Hover a consumer's name to see its control buttons.

- **Add** opens the Add dialog.
- **All devices** toggles between all and only the online devices.
- **Pair** connects a new Zendure battery over Bluetooth.

## Adding devices

**Add** under the lanes opens the Add dialog, with a tab for consumers, devices and solar panels. On the left are the ones you already have; pick one to edit or remove it. On the right are the tiles of what you can add: pick a tile, fill in the form and press **Add**. Zendure devices are also found automatically, Anker devices over mDNS and Victron GX devices over SSDP; the other brands are added by hand.

![Adding a device](https://raw.githubusercontent.com/FireSon/ZenMaster/main/docs/add-devices.png)

## Languages

The panel and the settings are available in Dutch, English, German, French and Polish.

## Diagnostics

The **Diagnostics** tab is hidden until you turn on *Diagnostics* on the ZenMaster card of the Settings tab. A selector at the top right switches between four parts: events, writes, plan and log. The log holds the last 2000 log lines of ZenMaster, newest first, with a button that copies them for an issue.

The **events** are: the solver ran, the mode was set by you or by the solver, a Zendure battery went offline or came back, is still offline, got a new address, was found or moved to the own broker, the MQTT connection opened or closed, the tail of a battery's charge to full was learned, and which entities of the P1 meter were taken for the grid total and the phases. Events are always kept, whatever the log level.

**Writes** is a table of the last 24 hours per Zendure device: the commands sent over zenSDK, how many the device rejected, the failed zenSDK rounds, the commands sent over MQTT and over Bluetooth, and the last error. MQTT and Bluetooth have no answer, so there only what was sent is counted. The counts start again after a restart of Home Assistant.

**Plan against reality** holds per day what the plan at midnight expected of that day next to what was measured: house use, solar, import, export and cost, with the difference. It fills from the first midnight after the update, and a day on which Home Assistant started later has no plan.

For an issue there is also a download: *Settings*, *Devices & services*, ZenMaster, the menu of the entry, *Download diagnostics*. It holds the settings, the counts, the events and the log lines. Passwords, tokens, account names and serial numbers are left out, also where a serial number stands in a log line; IP addresses stay in.

*Log level*, under the same setting, decides what ZenMaster logs: *default* leaves it to Home Assistant (warnings and errors), *info* and *debug* log more. The level is kept over a restart, and the extra lines also go to the Home Assistant log file, so set it back to *default* when you are done.
