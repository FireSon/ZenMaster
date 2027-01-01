import asyncio
import math

import pytest

from custom_components.zenmaster.playground.solve import solve
from live import frozen, live_set
from test_solve import by_id

# a knob on a battery, on the distribution and on the bookkeeping of the entry
KNOBS = {"b": {"soc": 90.0}, "distribution": {"max_kw": 3.0}, "solver": {"stock": 5.0}}


def test_nothing_changes_in_the_live_fleet() -> None:
    # the entries, the distribution, every battery and every live series are the same before and after a solve with knobs on
    live, entries, now, hass = live_set()
    distribution = entries[3].distribution
    batteries = distribution.devices
    before, history, entities = frozen([*entries, distribution, *batteries]), live.history(), dict(distribution.entities)
    rank, individual = {way: dict(ranked) for way, ranked in distribution.plan_rank.items()}, [battery.individual for battery in batteries]
    settings = (distribution.phase_limit_w, distribution.optimize, distribution.mode, distribution.order_date)
    asyncio.run(solve(live, entries, now, KNOBS))
    assert frozen([*entries, distribution, *batteries]) == before
    assert live.history() == history
    assert distribution.plan_rank == rank and [battery.individual for battery in batteries] == individual
    assert (distribution.phase_limit_w, distribution.optimize, distribution.mode, distribution.order_date) == settings
    # the same keys with the same objects: no entity of the playground lands on the real distribution
    assert distribution.entities.keys() == entities.keys() and all(distribution.entities[key] is entity for key, entity in entities.items())


def test_nothing_goes_out() -> None:
    # the hass of the live set records no call during a solve with knobs on the fleet
    live, entries, now, hass = live_set()
    # the charger write of the live tick goes first, so only what solve sends is left
    hass.out.clear()
    asyncio.run(solve(live, entries, now, KNOBS))
    assert hass.out == []


def test_the_same_plan_without_changed_values() -> None:
    # no knob: exactly the series of the last live run, with every battery in it
    live, entries, now, hass = live_set()
    plan = asyncio.run(solve(live, entries, now))
    assert plan is not None
    assert plan["slot"] == live.plan()["slot"]
    assert plan["series"] == live.plan()["series"]
    assert all(f"{battery.device_id}_soc" in by_id(plan) for battery in entries[3].distribution.devices)


@pytest.mark.parametrize(("name", "value"), [("soc", 90.0), ("soc_min", 40.0), ("soc_max", 70.0)])
def test_a_battery_value_changes_the_plan_and_not_the_battery(name: str, value: float) -> None:
    # another level or window of one battery is in the plan of the playground; the real battery keeps its own
    live, entries, now, hass = live_set()
    battery = entries[3].distribution.devices[1]
    kept = getattr(battery, name)
    plan = by_id(asyncio.run(solve(live, entries, now, {battery.device_id: {name: value}})))
    assert plan[f"{battery.device_id}_soc"] != by_id(live.plan())[f"{battery.device_id}_soc"]
    assert getattr(battery, name) == kept


def test_max_kw_limits_the_playground_and_not_the_distribution() -> None:
    # a 3 kW connection leaves 1 kW per phase: no battery charges faster in the playground, while the live run does; the real distribution keeps its limits
    live, entries, now, hass = live_set()
    distribution = entries[3].distribution
    plan, live_plan = by_id(asyncio.run(solve(live, entries, now, {"distribution": {"max_kw": 3.0}}))), by_id(live.plan())
    charged, live_charged = (max(max(series[f"{battery.device_id}_charge"][12:12 + live.horizon]) for battery in distribution.devices) for series in (plan, live_plan))
    assert charged <= 1.0 < live_charged, f"playground {charged}, live {live_charged}"
    assert distribution.max_kw == 17.0 and distribution.phase_limit_w == 17000 / 3


def test_ac_in_changes_the_playground_and_not_the_entry() -> None:
    # another round trip gives another plan and shows its loss in the summary; the live entry keeps 0.84
    live, entries, now, hass = live_set()
    devices, h = entries[3].distribution.devices, live.horizon
    plans = [asyncio.run(solve(live, entries, now, {"solver": {"ac_in": ac_in}})) for ac_in in (0.95, 0.80)]
    high, low = (sum(sum(by_id(plan)[f"{battery.device_id}_charge"][12:12 + h]) for battery in devices) for plan in plans)
    assert high != low, f"0.95 {high}, 0.80 {low}"
    assert [next(item for item in plan["explain"]["summary"] if item["code"] == "battery")["v"]["loss"] for plan in plans] == [0.05, 0.2]
    assert entries[3].ac_in == 0.84


def test_no_battery_moves_without_packs() -> None:
    # kwh 0 on every battery: a plan in which no battery charges or discharges over the horizon; the live batteries keep their kwh
    live, entries, now, hass = live_set()
    batteries, h = entries[3].distribution.devices, live.horizon
    kept = [battery.kwh for battery in batteries]
    plan = by_id(asyncio.run(solve(live, entries, now, {battery.device_id: {"kwh": 0} for battery in batteries})))
    assert all(plan[f"{battery.device_id}_{way}"][12:12 + h] == [0] * h for battery in batteries for way in ("charge", "discharge"))
    assert [battery.kwh for battery in batteries] == kept


def test_the_cost_has_the_stock() -> None:
    # the stock beside the cost is what the packs hold more at the end, per kWh of their window, at the cheapest block of buy prices in the day after the horizon that refills the fleet, over the charge loss; the live plan has none
    live, entries, now, hass = live_set()
    plan, h = asyncio.run(solve(live, entries, now)), live.horizon
    series = by_id(plan)
    batteries = entries[3].distribution.devices
    steps = max(16, math.ceil(sum(battery.kwh * (battery.soc_max - battery.soc_min) / 100 for battery in batteries) / entries[3].ac_in / sum(abs(battery.power_profile[True].power) / 1000 for battery in batteries) / 0.25))
    buy = series["price_buy"][12 + h:12 + h + 96]
    terminal = min(sum(buy[s:s + steps]) / steps for s in range(96 - steps + 1)) / entries[3].ac_in
    stock = sum((series[f"{battery.device_id}_soc"][11 + h] - series[f"{battery.device_id}_soc"][12]) * battery.kwh * (battery.soc_max - battery.soc_min) / 100 * terminal for battery in batteries)
    assert next(item for item in plan["explain"]["summary"] if item["code"] == "cost")["v"]["stock"] == round(stock, 2)
    assert "stock" not in next(item for item in live.plan()["explain"]["summary"] if item["code"] == "cost")["v"]


def test_minimize_consumption_in_the_playground_takes_less_from_the_grid() -> None:
    # the strategy as a value of the distribution: the playground plan takes less from the grid than the one without, and the live distribution keeps minimize cost
    live, entries, now, hass = live_set()
    h = live.horizon
    plans = [asyncio.run(solve(live, entries, now, values)) for values in ({}, {"distribution": {"strategy": "consumption", "grid_weight": 1.0}})]
    cost, consumption = (sum(by_id(plan)["grid_buy"][12:12 + h]) for plan in plans)
    assert consumption < cost, f"cost {cost}, consumption {consumption}"
    assert entries[3].distribution.strategy == "cost"
