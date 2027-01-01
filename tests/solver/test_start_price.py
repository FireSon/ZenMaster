"""The start price: what the fleet starts with is worth what it cost while it stays in, so the plan only uses it where the price avoided beats that plus the wear."""

import asyncio

import pytest

from custom_components.zenmaster.solver.battery import AC_IN, DistributionEntry
from tests.distribution.test_distribution import FakeDevice, _series, _solve, _unit, make_distribution
from tests.playground.live import live_set


def _plan(basis: float) -> tuple[float, float]:
    # the live set without the car, planned with the fleet's stock at this price: the kWh it starts with and the least it holds in the plan
    live, entries, now, hass = live_set(plugged=False)
    fleet = next(e for e in entries if isinstance(e, DistributionEntry))
    fleet.stock, fleet.basis = 1.0, basis
    for _ in range(2):  # the second run knows the fleet's size
        assert asyncio.run(live.run(now)) is not None
    stock = fleet._bat_soc.data[12 : 12 + live.horizon] * sum(u.cap for u in fleet._units)
    return stock[0], min(stock)


def test_stock_that_cost_more_than_any_price_stays_in() -> None:
    start, least = _plan(1.00)
    assert start > 0.0 and least >= start - 1e-6


def test_stock_that_cost_less_than_the_prices_ahead_is_used() -> None:
    start, least = _plan(0.05)
    assert least < start


def test_stock_that_cost_less_than_a_refill_is_not_swapped_for_one() -> None:
    # 25 cent all day with a refill at 24 and a kWh in store worth 30: a discharge saves 25 and its refill costs 24 over the charge loss, so a swap only pays the wear and the stock stays in
    battery = FakeDevice("a", 50.0, power=2400, kwh=10.0)
    dist = make_distribution([battery])
    dist.solver_entry.stock, dist.solver_entry.basis = 4.0, 0.05
    _solve(dist, [0.25] * 40 + [0.24] * 16 + [0.25] * 40 + [0.30 * AC_IN] * 96, [0.0] * 192, load=[0.5] * 96)
    assert sum(_series(_unit(dist, battery).discharge)) == pytest.approx(0.0, abs=1e-6)
