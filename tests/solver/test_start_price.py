"""The start price: what the fleet starts with is worth what it cost while it stays in, so the plan only uses it where the price avoided beats that plus the wear."""

import asyncio

from custom_components.zenmaster.solver.battery import DistributionEntry
from tests.playground.live import live_set


def _plan(basis: float) -> tuple[float, float]:
    # the live set without the car, planned with the fleet's stock at this price: the kWh it starts with and the least it holds in the plan
    live, entries, now, hass = live_set(plugged=False)
    fleet = next(e for e in entries if isinstance(e, DistributionEntry))
    fleet.stock, fleet.basis = 1.0, basis
    for _ in range(2):  # the second run knows the fleet's size
        assert asyncio.run(live.run(now)) is not None
    stock = [sum(u.cap * u.soc.dest.data[12 + t] for u in fleet._units) for t in range(live.horizon)]
    return stock[0], min(stock)


def test_stock_that_cost_more_than_any_price_stays_in() -> None:
    start, least = _plan(1.00)
    assert start > 0.0 and least >= start - 1e-6


def test_stock_that_cost_less_than_the_prices_ahead_is_used() -> None:
    start, least = _plan(0.05)
    assert least < start
