# Real-time control

The [planner](https://github.com/FireSon/ZenMaster/wiki/The-Planner) decides per quarter of an hour. Between two plans the house changes every second: a kettle switches on, a cloud passes. Real-time control follows the P1 meter (the smart electricity meter) on every reading and turns the fleet's target into a power setpoint for each battery.

## From plan to mode

With the optimize switch on, every solve sets the fleet mode from the plan for the current quarter:

| Plan for this quarter | Solar probe | Mode |
| --- | --- | --- |
| batteries charge, grid buy planned | | Individual |
| batteries charge, no grid buy | | Smart charging, or Smart when the stock is cheaper than buying |
| batteries discharge, grid sell planned | | Individual |
| batteries discharge, no grid sell | stored | Smart |
| batteries discharge, no grid sell | sold | Smart discharging |
| nothing | stored | Smart charging, or Smart when the stock is cheaper than buying |
| nothing | sold | Off (every battery held at 0 W) |

The stock is cheaper than buying when its price plus the wear of a discharge is below the buy price of the quarter. Then the batteries also cover the house when the sun stays away.

With the switch `allow_export` off, a discharge with grid sell planned is Smart discharging too: the batteries follow the meter and never deliver to the grid.

In **Individual** mode each battery gets its own planned AC setpoint for the quarter. In the smart modes the fleet follows the meter: Smart charging and Smart discharging in one direction, Smart in both. The plan also hands over its own ranking of the batteries (see below).

**The solar probe.** The forecast can miss the sun. To know what real surplus should do, the plan adds 0.01 kWh of extra sun to every quarter with daylight, and has to either store it in a battery or sell it. It stores it when a kWh in the battery is worth more later than selling it now. Then real surplus may charge the batteries, also in a quarter the plan discharges: Smart covers a shortage from the batteries and stores a surplus. When the plan sells the probe, a surplus goes to the grid as before.

## The fleet setpoint

On every P1 reading the demand is what the meter shows plus what the fleet delivers now (plus an optional `setpoint_correction`), minus what the [short loads](https://github.com/FireSon/ZenMaster/wiki/Consumers#short-load) draw now. Positive means the house needs power (discharge), negative means there is a surplus (charge). The mode then shapes it:

| Mode | Setpoint |
| --- | --- |
| Manual | the `manual_power` knob |
| Smart | demand, both ways |
| Smart discharging | demand, never below 0 |
| Smart charging | demand, never above 0 |
| Store solar | charging only, and only while the panels produce |

The battery delivery cap `max_output` (for example 800 W in Germany) is applied to every mode. A setpoint of 50 W or less holds the fleet at 0.

In Individual mode a battery's planned setpoint includes what it delivers to its [off-grid socket](https://github.com/FireSon/ZenMaster/wiki/Zendure#off-grid-socket). While smartMode 1 is wanted and the battery delivers, the device takes what the socket draws now off that setpoint on every reading, so its grid side stays within the plan.

## Reversal hysteresis

Flipping between charging and discharging costs a stop and a cold start, so the fleet does not follow every short swing. When the demand points the other way, the fleet holds at 0 W while a budget of **3000 watt-seconds** of opposite demand counts down. Only when it is used up does the direction flip.

Flipping back to charging shortly after the last switch to charging costs more: the budget is multiplied by `5 - minutes since that switch`, at least 1. A flip back within the first minute needs five times as much opposite demand.

## The ranking

Every 10 minutes, and at once when a battery joins or drops out, the batteries are ranked per direction. A battery is left out when it is full (for charging) or empty (for discharging), by its own report or by its SoC, when it has no pack, or when it is not under ZenMaster's control. The score is:

```
score = headroom^2 * fit / (1 + 0.6 * wear / fleet mean wear)
```

| Factor | Meaning |
| --- | --- |
| headroom | the share of its SoC window still free in this direction; the SoC (state of charge) is rounded down to 10 % steps so the ranking only moves on a real difference |
| fit | how well the expected demand matches the battery's efficient band (30 % to 95 % of its rated power): `min(1, demand / band low, band high / demand)`; the demand is a moving average over about 15 minutes |
| wear | equivalent full cycles over the last 7 days, see [Battery model](https://github.com/FireSon/ZenMaster/wiki/Battery-Model) |

On an equal SoC step the current leader keeps its place: a swap for a small fit or wear difference would cost a stop and a start.

With optimize on, the plan's own order wins: first the batteries planned for this quarter (largest first), then those planned later (earliest first), then the rest in score order.

## Splitting the setpoint

The setpoint is shared over the batteries that already run in this direction. A battery running the other way is stopped.

```
share = setpoint * weight / sum of weights
weight = rated power * (100 - SoC)      when charging
weight = rated power * SoC              when discharging
```

So the emptiest pack takes the most when charging and the fullest when discharging, and the SoC values drift together. No battery gets more than its rating.

**Start rule.** With optimize on, the first battery in the plan's order always starts, also when another one already runs. One more battery joins when two things hold: the running ones together are above 40 % of what they can deliver or take, and with the new one each battery still gets at least 15 % of its own maximum. If the next in the order does not fit, for example a large battery beside a small one, the one after it is tried. The load has to stay above 40 % for 20 seconds; the higher it is the shorter the wait, and when the running batteries cannot carry the demand the next one starts at once. Without optimize the emptiest goes first when charging and the fullest first when discharging. A battery starts at its minimum power: 8 % of its rating for charging, 7.5 % for discharging, never under 50 W. The first one starts from 80 W of demand when discharging, and from its minimum when charging.

**Stop rule.** The last running battery in that order stops when its share stays under 15 % of its maximum and the others can carry the demand. How long that may last depends on how far it is under: 60 seconds just under 15 %, going down to 40 seconds at 7.5 % and lower. Back at 15 % the time starts again. A battery that runs alone stops on the same times, but only under 80 W when discharging or under its minimum when charging.

The bars in the panel use the same rule for who runs. They do not know what ran before: after a peak an extra battery can run on for as long as it gets 15 %, while the bars no longer show it.

```mermaid
flowchart TD
    P[P1 reading] --> S[Fleet setpoint from mode, cap and hysteresis]
    S --> G{Every phase under its limit?}
    G -- yes --> D[Split over running batteries, start and stop rules]
    G -- no --> PG[Phase guard: per phase share by room]
    PG --> D
    D --> B[Setpoint per battery]
```

## Phase guard

The connection limit per phase is `max_kw / 3`; on a one-phase connection the whole `max_kw` is the limit on L1. Normally the whole fleet shares one setpoint. The phase guard takes over when a phase reads over its limit, or when the total demand would not fit with a margin of 230 W (1 A at 230 V) per phase.

- **Room per phase:** the limit minus 230 W minus the house load on that phase (the meter plus what the batteries on it deliver now).
- **A phase over its limit** is limited: its own batteries deliver (or stop charging) to bring it 1 A under the limit, as far as they can. If that is not enough, the three-phase batteries help, a third of their power landing on each phase.
- **A limited phase stays limited** until it reads 2 A (460 W) under its limit. In that band its batteries keep what they do.
- **The free phases** share the rest of the setpoint in proportion to their room, never past it.

In Individual mode every battery follows its own planned setpoint, and the phase guard still steps in: on a phase over its limit all its batteries land it 1 A under, and a free phase whose batteries together would charge past its room is held at that room.

In the code: `custom_components/zenmaster/distribution.py`, `custom_components/zenmaster/solver/battery.py`, `custom_components/zenmaster/device.py`
