import asyncio

from custom_components.zenmaster.playground.solve import solve
from live import frozen, live_set


def by_id(plan: dict) -> dict[str, list[float]]:
    # the series of a plan per id
    return {series["id"]: series["values"] for series in plan["series"]}


def test_nothing_changes_in_the_live_set() -> None:
    # every live entry and every live series is the same before and after a solve with knobs on
    live, entries, now, hass = live_set()
    before, history = frozen(entries), live.history()
    asyncio.run(solve(live, entries, now, {"price": {"import_markup": 0.05}}, {"price_sell": [-0.05] * 100, "solar": [1.0] * 100, "temp": [-5.0] * 100}))
    assert frozen(entries) == before
    assert live.history() == history


def test_nothing_goes_out() -> None:
    # the hass of the live set records no call during a solve
    live, entries, now, hass = live_set()
    # the charger write of the live tick goes first, so only what solve sends is left
    hass.out.clear()
    asyncio.run(solve(live, entries, now, {"price": {"import_markup": 0.05}}, {"solar": [1.0] * 100}))
    assert hass.out == []


def test_the_same_plan_without_changed_values() -> None:
    # no knob: exactly the series of the last live run, with the base load in it
    live, entries, now, hass = live_set()
    plan = asyncio.run(solve(live, entries, now))
    assert plan is not None
    assert plan["slot"] == live.plan()["slot"]
    assert plan["series"] == live.plan()["series"]
    assert min(by_id(plan)["load"][12:12 + live.horizon]) > 0.0


def test_a_sell_price_changes_the_plan_and_not_the_live_series() -> None:
    # a negative sell price stops the export in the playground; the live solver keeps its prices and its export
    live, entries, now, hass = live_set()
    history = live.history()
    plan = by_id(asyncio.run(solve(live, entries, now, series={"price_sell": [-0.05] * (len(history["data"]["price_sell"]) - 12)})))
    assert plan["price_sell"][12:] == [-0.05] * (len(plan["price_sell"]) - 12)
    assert max(plan["grid_sell"][12:]) == 0.0 and max(by_id(live.plan())["grid_sell"][12:]) > 0.0
    assert live.history() == history


def test_the_sun_changes_the_plan_and_not_the_live_series() -> None:
    # twice the sun exports more in the playground; the live sun stays
    live, entries, now, hass = live_set()
    history = live.history()
    solar = [2 * value for value in history["data"]["solar"][12:]]
    plan = by_id(asyncio.run(solve(live, entries, now, series={"solar": solar})))
    assert plan["solar"][12:] == solar
    assert sum(plan["grid_sell"][12:]) > sum(by_id(live.plan())["grid_sell"][12:])
    assert live.history() == history


def test_the_temperature_changes_the_plan_and_not_the_live_series() -> None:
    # another outdoor temperature is in the plan of the playground; the live one stays
    live, entries, now, hass = live_set()
    history = live.history()
    plan = by_id(asyncio.run(solve(live, entries, now, series={"temp": [-5.0] * 96})))
    assert plan["temp"][12:108] == [-5.0] * 96 and plan["temp"] != history["data"]["temp"]
    assert live.history() == history
