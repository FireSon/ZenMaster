# Battery model

Every battery is its own unit in the [planner](https://github.com/FireSon/ZenMaster/wiki/The-Planner). The planner sees each pack's power limits, its usable capacity, its losses and its wear, and decides per quarter what each one does. This page explains how a battery is described in the linear program (LP) and how ZenMaster books the money it saves.

## Columns per battery

Per battery and per quarter there are five columns:

| Column | Meaning | Upper bound |
| --- | --- | --- |
| AC charge | power taken from the house grid into the pack | rated charge power; for a Zendure the `charge_max_power` you set |
| AC discharge | power delivered from the pack to the house | rated discharge power |
| DC solar in | the battery's own panels charging the pack | own solar forecast |
| DC solar out | the battery's own panels delivered through its inverter | own solar forecast |
| SoC | state of charge, 0 to 1 over the usable window | 1 |

The **state of charge (SoC)** is scaled to the usable window between the battery's `soc_min` and `soc_max`, so 0 means "at soc_min" and 1 means "at soc_max". The usable capacity is `kwh * (soc_max - soc_min) / 100`.

Two rows tie the solar and inverter together per quarter:

- `DC solar in + DC solar out <= own solar forecast`
- `AC discharge + DC solar out <= rated discharge power` (the inverter carries both)

A battery that is offline, not under control, or has no pack gets zero capacity: all its flows are pinned to 0 and it drops out of the plan. The flows in the last quarter of the horizon are also pinned to 0, because nothing after it would account for them.

## Round-trip loss in the SoC row

The SoC moves from one quarter to the next by this row:

```
SoC[t+1] = SoC[t] + gain * (AC_IN * charge[t] + DC_IN * solar_in[t]) - gain * discharge[t]
gain = 0.25 / usable capacity in kWh
```

| Constant | Value | Meaning |
| --- | --- | --- |
| `AC_IN` | 0.84 | of what a pack takes in over AC, this share comes back out |
| `DC_IN` | 0.95 | of what a pack takes in from its own panels, this share comes back out |

The whole round-trip loss sits on the way in. Charging 1 kWh over AC adds 0.84 kWh that can be delivered later. That is why the plan only charges from the grid when the price difference covers the loss: a charge at price `p` is worth it only if a later kWh is worth more than `p / 0.84`.

Quarter 0 is pinned to the live SoC. A pack that reads above its window only has to stop charging, it is not forced to discharge the excess. A reading under `soc_min` never forces a charge.

## Wear

Every kWh discharged over AC costs wear. For a pack that has worked as much as the fleet average this is `WEAR_EUR = 0.03` EUR per kWh. A pack that has worked more pays more, one that has worked less pays less:

```
wear cost per kWh = WEAR_EUR * (1 + 0.6 * (wear / fleet mean wear - 1))
```

`wear` is the number of equivalent full cycles over the last 7 days (see below). The factor 0.6 is `WEAR_BIAS`. Only packs that are online and have capacity count in the fleet mean. The average cost over the fleet stays `WEAR_EUR`, but the plan turns to the less used packs first.

## Value at the end of the plan

Energy left in a pack at the end of the 48 hours is not worthless. The last SoC column gets a negative cost (a reward):

```
end value per kWh = mean sell price of the 4 hours after the horizon + CALIBRATE_EUR * due days
```

Using the sell price, not the buy price, keeps the plan from buying energy just to hoard it.

## Start price

What is in a pack when the plan starts was paid for: the fleet's stock has an average cost per kWh (see "How savings are computed"). That price goes into the plan. Per pack a column `held` follows what it started with and still holds:

- it starts at the SoC of the start and is never more than the SoC;
- it only goes down, and only by a discharge, so a later charge is new stock at the price of its own quarter;
- what is still held at the end of the plan is worth the start price there, not the sell price.

So the stock of the start leaves where the price it avoids beats what it cost plus the wear, or where the plan can buy it back cheaper later. A stock without a price yet (a new installation) is planned without this.

## Calibration discount

A battery's SoC reading drifts when the pack never reaches 100 %. A Zendure SolarFlow battery therefore asks for a full charge now and then. The due days count from the last day the SoC reached 100 % (read from the recorder at start, and updated live):

| Days without 100 % | Due days |
| --- | --- |
| up to 23 | 0 |
| 24 | 1 |
| 30 or more | 7 |

Each due day adds `CALIBRATE_EUR = 0.02` EUR per kWh to the end value of that pack, so the plan prefers to leave it full at the end of the horizon. A kWh that is charged and discharged again earns no discount.

While a calibration is due the device's own upper SoC limit is set to 100 %, and the user's `soc_max` is kept for afterwards. On the last day (30 days), above 80 % SoC, the battery leaves the fleet and charges on at full power until it is full. Once it has reached 100 % the user's `soc_max` goes back and the battery rejoins the fleet at rest. Batteries of other brands report no due days.

## Tail of a charge to full

The last percents of a charge take more energy and more time than the SoC shows: the SoC hangs on one value while the battery keeps charging at a lower power. ZenMaster learns this tail per battery from the recorder:

| Learned | Meaning |
| --- | --- |
| Level | the percent, from 95 % on, in which a charge to 100 % took the most energy |
| Energy | the kWh over AC from that percent to 100 % |
| Power | the kW while the battery charged there |

Of the charges to 100 % in the last 10 days the one with the most energy counts. The tail is learned after a start and after a day in which the battery got full, and it shows in the events of the Diagnostics tab. Only Zendure batteries report when they got full; other brands learn after a start only.

In the plan a quarter is shared between full power below the level and the learned power above it, and what goes in above the level counts for the learned energy. A charge to full therefore starts earlier. A battery whose upper SoC limit lies at or below the level, or that has not reached 100 % in those 10 days, is planned without a tail.

## Battery delivery cap

Some countries cap what plug-in batteries may deliver to the house, for example 800 W in Germany. The distribution setting `max_output` (in W, 0 is no cap) adds one row per quarter. A consumer on a battery's [off-grid socket](https://github.com/FireSon/ZenMaster/wiki/Zendure#off-grid-socket) is not fed into the house, so what it is planned to draw in that quarter comes on top:

```
sum(AC discharge + DC solar out over all batteries)       <= max_output + load of the linked consumers
the same sum without a linked battery, per linked battery <= max_output + load of the other linked consumers
AC charge of a linked battery                             <= its AC input - load of its consumer
```

Each battery also stays within its own maximum output. The linked consumer is an ordinary consumer: its load is in the balance, and the battery earns the buy price it avoids by covering it. The load is the consumer's own placement in the same run (EV, appliance, boiler); a consumer that is an LP column itself (space heating) counts with its result of the previous run. With three or more linked batteries these rows no longer hold the cap exactly.

The same cap applies to the live setpoint, see [Real-time control](https://github.com/FireSon/ZenMaster/wiki/Real-Time-Control).

## Weekly cycles and measured efficiency

Once a day ZenMaster reads 7 days of hourly statistics of each battery's kWh counters:

```
wear = (kWh in + kWh out) / (2 * pack kWh)                  equivalent full cycles per week
RTE  = (kWh out + SoC shift over the window) / kWh in * 100   in %, kept between 0 and 100
```

The **round-trip efficiency (RTE)** is published as a sensor on each battery so you can compare it with the 0.84 the plan assumes. The plan itself uses the fixed `AC_IN`.

## How savings are computed

ZenMaster treats the energy in the fleet as stock with a **weighted average cost**:

- A charge adds kWh at the price of that quarter: grid energy at the buy price, own solar at the sell price (the export income given up). The average cost of the stock is updated. What a pack's own panels bring beyond what its inverter delivers in that quarter is such a charge of solar.
- A discharge saves the difference between the price it avoids and the average cost: the buy price for what the house uses, the sell price for what goes to the grid.
- After every quarter the stock is the content the packs measure (`available_kwh`), so it is never more than the fleet can hold. What a charge lost on the way in goes into the average cost: the money stays, the kWh are fewer. That loss is never more than the charge of that quarter, so a battery that leaves the count or comes back into it does not move the average cost. A discharge or a quarter at rest leaves the average cost as it is.
- A stored stock above the fleet's capacity is dropped: it starts again at the measured content, at the price the cost log has for it.

```
saving = (discharge - to grid) * (buy - average cost) + to grid * (sell - average cost)
```

This is settled once per quarter from the fleet's kWh counters, at the price of the quarter the energy was measured in. The result is the `savings` sensor (total, never reset). `savings_today` is the realised part since midnight plus the saving the plan expects over the rest of the day, so it moves from forecast at 00:00 to fact at 24:00.

Shifted consumers add their own saving to the same total:

- **Heating:** the energy used, at the price of its quarter, against the average buy price of the coming 24 hours.
- **Appliances:** the energy of a cycle at the price when it was armed, against what the cycle really cost.

## Cost log

ZenMaster also books every quarter three costs from the kWh counters: what the quarter cost as measured, what it would have cost without the batteries, and what it would have cost without batteries and solar. The differences are the battery saving and the solar saving.

- Without the batteries their AC flows are gone and their own panels feed the house directly. Without solar as well, the whole house comes from the grid.
- A pack's own panels feed its inverter first; the rest goes into the pack.
- What goes into a pack is kept as two pools, solar and grid, each with its cost. AC charging that would otherwise have been exported counts as solar, at the sell price it gave up. What comes out takes both pools in proportion, so stored solar counts as solar saving when it leaves the pack. Conversion losses come off the pools; solar lost there counts against the solar saving.

The sensors `cost_today` and `cost_expected` (booked plus the plan for the rest of today) show it, and the History tab shows it per day. Day totals are kept for good, quarters for 24 months; the past 30 days are filled once from the recorder's hourly statistics.

In the code: `custom_components/zenmaster/solver/battery.py`, `custom_components/zenmaster/distribution.py`, `custom_components/zenmaster/zendure/solarflow.py`, `custom_components/zenmaster/device.py`, `custom_components/zenmaster/solver/heating.py`, `custom_components/zenmaster/solver/consumers/appliance.py`
