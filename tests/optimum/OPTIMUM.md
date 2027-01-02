# Distribution minimums and stop rule: how the settings were chosen

This note records how the per-battery minimum power and the stop rule of the distribution were tuned (issue #63), what was
measured, what came out, and how to repeat or extend the search with `optimum.py`. It is meant for whoever wants to improve
these settings later or experiment with their own fleet.

## Why

Large battery inverters lose much more at low power than small ones. A measurement of one Zendure SolarFlow 3000 AC+
([marzocchi.net, 2026-09](https://marzocchi.net/wp/2026/09/zendure-solarflow-3000-ac-efficiency-measurements-and-tips/))
gives, one way and corrected:

| AC power | charge | discharge |
|---|---|---|
| 100 W | 57.2 % | 74.4 % |
| 150 W | 68.7 % | 80.2 % |
| 250 W | 80.9 % | 86.5 % |
| 500 W | 88.9 % | 91.7 % |
| 1000 W | 92.4 % | 93.7 % |

At a 50 W charge setpoint nothing reached that battery. These are figures for one unit of one model; other models were not measured.

Before this change every battery could start at 50 W (`RANGE_MIN`), and while charging no battery was ever stopped: five
batteries could share a 100 W surplus at 20 W each.

## The settings

All in `custom_components/zenmaster/`.

| setting | where | value | meaning |
|---|---|---|---|
| `MIN_DISCHARGE` | `distribution.py` | 7.5 % | the least a battery runs at while discharging, as a percentage of its rated discharge power, never under `RANGE_MIN` (50 W) |
| `LAST_DISCHARGE` | `distribution.py` | 80 W | the least the only discharging battery runs at, whatever its rating: it starts from this demand and stops under it |
| `MIN_CHARGE` | `distribution.py` | 8 % | the same while charging |
| start rule | `distribution.py`, `distribute_power` | | a standing battery starts at its own minimum, and only when the excess the running set cannot carry is at least that minimum |
| `STOP_MULTI` | `distribution.py` | 2 | stop threshold with several batteries running, in times a battery's own minimum; a battery running alone stops at 1x when charging, at `LAST_DISCHARGE` when discharging |
| `RUN_MIN_S` | `distribution.py` | 150 s | a started battery runs at least this long before the stop rule may stop it |
| `STOP_CHARGE` | `distribution.py` | 4 | the stop rule's count limit while charging, in times the rated power (watt-ticks) |
| `STOP_DISCHARGE` | `distribution.py` | 3 | the same while discharging |

The stop rule looks only at the first running battery in the existing SoC order (the emptiest when discharging, the fullest
when charging). Every tick it adds how far that battery's share sits under its threshold to a counter; when the counter
passes the count limit and the battery has run `RUN_MIN_S`, it stops. Far under the threshold it stops quickly, just under
it slowly. Before this change the rule only worked while discharging, with a fixed threshold of 1.5 x 10 % of the rated power
and a count limit of a quarter of the rated power.

## What was measured

Every candidate went through three sets; all of them live in this repository.

- **Sweep**: a 2400 W and an 800 W battery (`FakeDevice` from `tests/distribution`) through a demand ramp 0 -> 3200 -> 0 W in
  50 W steps of 20 ticks, discharging with SoC 60/60, 80/40 and 40/80, charging with 60/60 and 40/80; plus one battery hovering
  20 W around its minimum (2400 W discharging, 800 W discharging, 2400 W charging). Counted: switches between running and standing.
- **Simulation**: the 12 scenarios of `tests/simulation/test_simulation.py` (full day left out): a six-battery fleet with
  simulated firmware. Counted per scenario: grid import + export (Wh), device switches, ticks a battery ran under 10 % of its
  rated power (`FLOOR_PCT`, not its own minimum).
- **Replays**: the 9 recorded series of `tests/replay/test_replay.py` with their pinned benchmarks (total Wh, median, p90,
  within 100 W). A replay fails when it is worse than its pin, and also when its total is more than 5 % better (a stale pin).

A candidate passes when every replay stays inside its pin and no sweep case switches more than 6 times. The 800 W hover case
is left out of that check: it switches 119 times in 600 ticks in every version, also before this change, because the fleet's
50 W dead band (`abs(setpoint) <= RANGE_MIN`) stops it at once. Passing candidates are ranked on the simulation's total grid
import + export, then on its total switches.

## Result

The chosen settings against the version before this change (commit `bcc9bd5`):

| | before | now |
|---|---|---|
| simulation, import + export | 1886.4 Wh | 1858.4 Wh |
| simulation, switches | 327 | 127 |
| simulation, ticks under 10 % | 6286 | 6227 |
| sweep, worst case (800 W hover left out) | 24 | 4 |
| replays inside their pin | 9 of 9 | 9 of 9, after re-pinning `local-0814-night` (20.8 Wh, more than 5 % better than its pin of 23) |

Per simulation scenario (import + export Wh / switches):

| scenario | before | now |
|---|---|---|
| morning_rush | 19.6 / 11 | 19.8 / 7 |
| cooking_dinner | 156.5 / 27 | 151.3 / 7 |
| solar_midday | 40.6 / 15 | 40.7 / 16 |
| evening_peak | 560.5 / 6 | 556.8 / 6 |
| rapid_cycling | 30.7 / 13 | 21.3 / 7 |
| winter_evening | 74.7 / 8 | 74.3 / 8 |
| laundry_day | 328.3 / 195 | 312.3 / 9 |
| solar_to_cooking | 204.8 / 31 | 210.6 / 19 |
| overnight_baseload | 68.4 / 2 | 68.4 / 2 |
| everything_at_once | 358.0 / 6 | 357.2 / 6 |
| kettle_during_discharge | 11.2 / 7 | 11.6 / 7 |
| solar_clouds | 33.1 / 6 | 34.1 / 33 |

Per replay (total Wh):

| replay | before | now |
|---|---|---|
| em-0824-clean | 1140.7 | 1148.8 |
| local-0813-cook | 71.7 | 71.1 |
| local-0813 | 731.1 | 730.8 |
| local-0814-night | 22.9 | 20.8 |
| local-0815-night | 14.5 | 13.9 |
| prod-0807 | 413.8 | 411.3 |
| prod-0808 | 148.9 | 145.1 |
| prod-0809 | 8867.2 | 8862.1 |
| prod-0810 | 2247.3 | 2257.8 |

## How we got there

Each step was measured with the three sets above. In order:

1. **Minimum as stop threshold for every battery, the largest stopping first.** With 1x the minimum the small batteries kept
   the low demand in the sweep. With 2x the minimum for several batteries, the dryer's short dips in `laundry_day` (~10 s at
   ~300 W between ~45 s at ~2800 W) stopped the large batteries, and the small ones could not carry the next peak: 62 Wh more
   grid import than before. Stopping the largest first was dropped; the stop rule keeps the existing SoC order.
2. **1x alone, 2x with several, existing order.** Discharging no longer flapped (24 -> 4 switches in the worst sweep case).
   Charging did: a battery started at its minimum while the surplus was under it and stopped again.
3. **Start rule: start only when the excess reaches the battery's own minimum.** The charging flap disappeared. Starting at
   1.5x while charging changed nothing in the simulation.
4. **`solar_clouds` switched 39 times (before: 6).** Per tick: in every 120 s cloud dip the charge stop removed batteries one
   after another and they restarted when the sun came back. The grid energy stayed the same (33.6 against 33.1 Wh).
5. **Options tested on top of step 3**: no charge stop (back to 6 switches, but batteries keep charging at tiny shares), no share
   for a stopped battery that is still ramping down (little effect), 3x with several batteries (fewer ticks under 10 %, but more
   import in `rapid_cycling` and `cooking_dinner`), minimum run time 150 s since start (`laundry_day` 159 -> 59 switches),
   150 s continuously under the threshold instead of the watt-tick counter (fewest switches, many more ticks under 10 %),
   minimums of 10 % / 12 % (fewest ticks under 10 %, more import, flapping in the sweep).
6. **Run time 150 s plus no charge stop** won on switches and energy, but `local-0815-night` failed: with a 10 % threshold two
   batteries (1600 W at ~264 W and 800 W at ~135 W) ran together all night where the old 15 % threshold left one. Each battery
   only corrects a deviation of 10 W or more (`tests/replay/replay.py`, like the driver), so split over two the fleet sat 6 to 16 W
   too high for minutes: export 7.7 -> 10.5 Wh.
7. **Grid search, 288 combinations** of `STOP_MULTI` (1.5, 2, 2.5, 3), `MIN_DISCHARGE` (5, 7.5, 10), `MIN_CHARGE` (8, 10, 12),
   `RUN_MIN_S` (0, 60, 150, 300) and charge stop on/off, with the old count limit. None passed; 30 failed one check. The checks
   that failed most: `local-0813-cook` (217 times), `prod-0807` (192), `em-0824-clean` (141), `prod-0810` (132).
8. **Charge stop back on, with its own count limit** `STOP_CHARGE` = 2, 4 or 10 x the rated power. 4 failed only
   `local-0815-night`. Even 10 does not bridge a 120 s cloud dip at ~200 W: a 2400 W battery 317 W under its threshold stops after
   ~76 s (calculated: 24000 / 317).
9. **`MIN_DISCHARGE` 7.5 %** fixed `local-0815-night` (13.9 Wh) but failed `local-0813-cook` (74.3 Wh, p90 165 W).
10. **Discharge count limit `STOP_DISCHARGE`** (0.25, 1, 2, 3, 4 x the rated power):

    | | 0.25 | 1 | 2 | 3 | 4 |
    |---|---|---|---|---|---|
    | simulation, import + export (Wh) | 1840.9 | 1848.1 | 1851.7 | 1858.4 | 1858.6 |
    | simulation, switches | 189 | 174 | 131 | 127 | 125 |
    | ticks under 10 % | 4981 | 4873 | 5783 | 6227 | 6407 |
    | `local-0813-cook` (Wh) | 74.3 | 74.1 | 73.5 | 71.1 | 68.8 |
    | replays failed | cook | cook | cook, 0814 too good | 0814 too good | none |

    3 was chosen: equal to or better than before on simulation energy, switches and ticks under 10 %, with every replay inside its
    pin once `local-0814-night` is re-pinned.

## Known limits

- `solar_clouds` switches 33 times against 6 before: batteries leave in each cloud dip and come back. It costs no grid energy in
  the simulation; wear and inverter start losses are not modelled.
- `solar_to_cooking` (210.6 against 204.8 Wh), `em-0824-clean` (1148.8 against 1140.7 Wh) and `prod-0810` (2257.8 against
  2247.3 Wh) are worse than before, inside their pins.
- The 800 W hover case flaps on the fleet's 50 W dead band, independent of these settings.
- "Ticks under 10 %" counts against `FLOOR_PCT` (10 %), not against a battery's own minimum.
- The efficiency figures come from one SF3000; the simulation and the replays do not model efficiency at all, only grid energy.
- The replays are recordings of one household (August 2026) and the simulation's fleet is one fleet; another fleet may land
  elsewhere.

## Running the search

From the repository root, with the test environment:

```
python tests/optimum/optimum.py                     # measure the current settings (CURRENT), about half a minute
python tests/optimum/optimum.py --grid              # every combination of GRID not yet in --out, then rank
python tests/optimum/optimum.py --rank              # rank what --out holds
python tests/optimum/optimum.py --grid --out my.jsonl --workers 4
```

Edit `CURRENT` and `GRID` at the top of `optimum.py` to try other values. The script sets the module constants of
`distribution.py` per combination in its own process; it does not change the code. Each combination appends one json line to `--out`, so an interrupted grid resumes where it stopped. A combination
took about 30 s per worker in the search above.

When a change is meant to improve the control, re-pin the replay benchmarks afterwards with
`python tests/replay/test_replay.py --repin`, and say in the commit why the numbers moved.
