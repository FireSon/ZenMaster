# Appliances and EV

Appliances (dishwasher, washing machine, dryer or any other on/off load) and the electric vehicle (EV) in the modes Maximum, Ready by and Solar are planned outside the linear program of [The planner](https://github.com/FireSon/ZenMaster/wiki/The-Planner). Each planning run they are placed on top of the base load per phase (see [Solar, base load and phases](https://github.com/FireSon/ZenMaster/wiki/Solar-Base-Load-and-Phases)), in the cheapest quarters that still fit under the per-phase limit. That limit is the grid connection maximum divided by three.

How an appliance is linked and switched (plug, pause/resume, remote start, automation) is described on [Consumers](https://github.com/FireSon/ZenMaster/wiki/Consumers). This page covers how the cycle is learned and placed, and how the EV charger is planned.

## Appliances

### Learning the cycle

Once a week (and after a start) ZenMaster learns the cycle from the appliance's power entity:

1. Read 10 days of 5-minute mean statistics and average every three into a 15-minute value in kW.
2. Split the series into runs: consecutive quarters above 10 W.
3. Drop runs shorter than 2 quarters (blips). At least 3 runs are needed, otherwise nothing is learned.
4. The cycle length is the median run length. The power of quarter `j` is the mean of quarter `j` over all runs that are longer than `j`.

The learned profile replaces the configured duration and is kept across restarts.

Until a profile is learned, the cycle is flat: the power rating times the cycle duration from the expert settings, or, when those are not set, the default for its kind:

| Kind | Default power | Default length |
|---|---|---|
| Dishwasher | 0.9 kW | 7 quarters |
| Washing machine | 0.3 kW | 7 quarters |
| Dryer | 1.6 kW | 7 quarters |

### Quiet time

A rise in power counts as a new start only after the appliance has been quiet long enough; pauses inside a cycle must not look like a new start. The same calibration measures the longest silence that still sat inside one cycle (gaps of up to 6 quarters, 90 minutes, join two runs). The quiet time is twice that gap, but at least 45 minutes and at most 90 minutes.

### Program duration

When the appliance offers a duration sensor (device class duration, unit d, h, min or s) for the selected program, that length is used. The profile is stretched or shortened to `round(hours x 4)` quarters by linear interpolation; its power levels are kept.

### The deadline

| Situation | The cycle must be finished |
|---|---|
| Latest start time set | By the first time that start time comes by after the arming, plus the cycle length |
| Armed at or after 17:00, or before 08:00 | By 08:00 |
| Armed during the day | Within 4 hours of arming, and never after 17:00 |

A deadline that cannot be met any more starts the cycle at once. An armed cycle that still draws no power after its deadline, and at least one cycle length after the arming, is let go: the status goes to `aborted` and the program counts as declined. This happens, for example, when the appliance is offline and its start button cannot be pressed.

### A daily run

A load on a smart plug that has to run every day, such as a boiler without a temperature sensor, gets **Hours per day** (`daily_duration`, in steps of a quarter of an hour). At 0, the default, nothing changes. Above 0:

1. The first planning run of a day arms it. It is placed as one block in the cheapest window that finishes before midnight, or by the latest start time when that is set.
2. The plug goes on at the start of the block and off after the set hours, also when the thermostat of the load stopped earlier. The start is kept across a restart of Home Assistant.
3. The set hours win over the learned duration. The learned power is still used; until it is learned the plan needs the power rating, without it the block never starts.

A plug you switch on by hand counts as the run of that day and also goes off after the set hours. A run you skip or stop comes back the next day. ZenMaster does not know the temperature of the water, so it does not guard against legionella.

### A declined program

With pause/resume and remote start the appliance's own status arms the cycle. A program you stop or skip, or one that was let go at its deadline, is declined: it is not armed again while the appliance stays in that waiting state. The declining ends when the status changes to something else (remote start off, the pause over) or when you arm it by hand; `unavailable` and `unknown` leave it as it is. It survives a restart of Home Assistant.

### Placement

```mermaid
flowchart LR
    A[Armed cycle profile] --> B[Every start before the deadline]
    B --> C{Every quarter under<br/>the phase limit?}
    C -- no --> D[Count as ruled out]
    C -- yes --> E[Cost = sum of power x buy price]
    E --> F[Cheapest window]
    F --> G[Add to the phase loads]
```

For every possible start, from now to the last start that still finishes before the deadline, the window cost is the sum of power x buy price over the cycle. A window where any quarter would push a phase over its limit is skipped; an appliance on all phases puts a third of its power on each. The cheapest remaining window wins and its load is added to the phases, so the next consumer sees it. The explanation shows the average price of the chosen window, the deadline rule and how many cheaper windows a full phase ruled out.

### Shift savings

While the cycle runs, its measured energy is booked at the buy price of the quarter it was used in. A cycle ends after 600 s (10 minutes) without power. The saving is then:

```
saving = cycle kWh x (price of the quarter it was armed in - average price paid)
```

Positive when the plan moved the cycle to a cheaper moment, negative when it did not.

## EV charging

### Charge modes

| Mode | Behaviour |
|---|---|
| Maximum | Full charger power from now on, ignores price and solar |
| Ready by | Reach the departure target before the departure time, whatever the price |
| Price (default) | Charge while it pays, up to the charge compensation price, no deadline |
| Solar | Only the solar surplus, at least `min_power_kw` (default 4.2 kW) |
| V2H (vehicle to home) | Not built yet; plans like Price |

The mode holds for one session: when the cable is unplugged it goes back to Price.

A quarter without a plan stops the charger: ZenMaster writes a charge power of 0. A charger that refuses 0 gets a pause switch (`pause_switch`, on is paused): ZenMaster then turns that switch on instead, and off again before the next planned quarter.

The energy to charge is `(target % - current state of charge) x battery capacity`. A car without a state of charge sensor counts as empty: it is planned to the target and stops by itself when it is full. The target is the departure target (capped by the maximum state of charge) in Ready by, and the maximum state of charge in the other modes. The plan covers the quarters until the departure time, or until 08:00 when no departure time is set.

### Which car is on the cable

The plan only runs while the cable is connected. The charger tells that with its `connected_entity`; a car can tell it itself with `car_connected_entity`.

- The charger says the cable is out: nothing is planned.
- The charger says nothing (unknown or unavailable): a car that reports itself counts as connected.
- Two EVs with the same charge power entity share one charger. Of the cars that report themselves the one with the lowest state of charge is on the cable; when none reports, the lowest of all. A car without a state of charge counts as empty.

Only the car on the cable is planned and writes to the charger.

The solar surplus per quarter is the solar forecast minus the planned house load on the three phases, never below zero.

### Maximum and Solar

Quarters are filled in time order. Maximum asks for the full charger power, Solar for the solar surplus of that quarter (at most the charger power). In Solar the charger then follows the live surplus: every 30 seconds it gets its last power plus the mean surplus of those 30 seconds, between `min_power_kw` and the charger's maximum.

### Price: the planner chooses

In Price the car is part of the linear program of [The planner](https://github.com/FireSon/ZenMaster/wiki/The-Planner). A kWh in the car is worth the price limit (the compensation you get per kWh), and the solar, the grid and the home batteries compete for it:

- solar costs what exporting it would have brought;
- the grid costs the buy price;
- a home battery costs what that kWh is worth later on, plus its losses and wear.

So the home batteries charge the car when that brings more than keeping the energy for the house, and they do not when the house needs it for a higher price. With the strategy that minimizes consumption the car keeps to its price limit.

The wallbox cannot charge below `min_power_kw`. Where the planner gives a quarter less, ZenMaster compares charging at `min_power_kw`, with the rest from the grid, with not charging at all. With a price limit of 0.35, 2 kW of solar at 0.10 and 2.2 kW from the grid at 0.40 cost 0.26 per kWh: the quarter is used. The best quarters go first, and the planner then runs once more with those quarters on and the others off.

### Ready by: ranking the quarters

Every quarter until the departure time gets the full charger power. The blended price of a quarter values the solar part at the sell price and the grid part at the buy price:

```
price = (solar kWh x sell + grid kWh x buy) / total kWh
```

The quarters are sorted by this price, cheapest first, and filled until the energy is reached.

### Phase room and minimum power

Every quarter is capped by the phase room: the lowest headroom under the phase limit on the car's phase (times three for a car on all phases), as kWh per quarter. The wallbox cannot charge below `min_power_kw` (default 4.2 kW), so a quarter, or a remainder, below it is left out. The explanation marks whether a quarter was cut by a full phase.

**In the code:** `custom_components/zenmaster/solver/consumers/appliance.py`, `custom_components/zenmaster/solver/consumers/ev.py`, `custom_components/zenmaster/solver/solver.py`
