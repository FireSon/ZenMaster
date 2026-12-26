"""The stock floor: at the lowest price in the plan the fleet is held at full minus the sun that follows, times the certainty that it is the low."""

import asyncio
from types import SimpleNamespace

import numpy as np
import pytest

from custom_components.zenmaster.solver.battery import DAY, MARGIN_EUR, DistributionEntry
from tests.playground.live import live_set

SLOT = 20  # the quarter of the low, counted from now


def _floor(lows: list[float], cap: float = 36.0, known: int = 600, later: dict[int, float] | None = None, sun: float = 0.0) -> tuple[int, float]:
    # a flat 30 cent with the low of 14 at SLOT, a house of 0.5 kW, real prices up to the quarter known, and the prices and the sun the test adds
    buy, solar = np.full(12 + 7 * DAY, 0.30), np.zeros(12 + 7 * DAY)
    buy[12 + SLOT] = 0.14
    for slot, price in (later or {}).items():
        buy[12 + slot] = price
    solar[12 + SLOT:12 + SLOT + 16] = sun
    load = SimpleNamespace(id="load", data=np.full(12 + 2 * DAY, 0.5))
    lp = SimpleNamespace(price_buy=SimpleNamespace(data=buy, known=(1000 + known) * 900), solar=SimpleNamespace(data=solar), _data=[load], _last_slot=1000)
    return DistributionEntry._floor(SimpleNamespace(_lows=lows, _units=[SimpleNamespace(cap=cap)]), lp, 192)


def test_a_low_under_every_past_low_with_nothing_cheaper_ahead_fills_the_fleet() -> None:
    assert _floor([0.20, 0.25, 0.18, 0.30]) == (SLOT + 1, 1.0)


def test_without_history_there_is_no_floor() -> None:
    assert _floor([])[1] == 0.0


def test_the_past_counts_as_the_share_of_lows_it_is_under() -> None:
    assert _floor([0.20, 0.25, 0.10, 0.30])[1] == pytest.approx(0.75)


def test_a_real_price_that_is_lower_within_reach_takes_the_floor_away() -> None:
    # two days on, past the plan and still a real price
    assert _floor([0.20], later={SLOT + 2 * DAY: 0.139})[1] == 0.0


def test_a_forecast_that_is_a_cent_lower_counts_by_its_margin() -> None:
    # two days on is a forecast and one cent lower: what is left of that day's margin counts
    assert _floor([0.20], known=100, later={SLOT + 2 * DAY: 0.13})[1] == pytest.approx(1 - 0.01 / MARGIN_EUR[1])


def test_a_cheaper_day_past_what_the_stock_lasts_does_not_count() -> None:
    # 12 kWh carries this house one day, so the cheaper third day is out of reach
    assert _floor([0.20], cap=12.0, later={SLOT + 3 * DAY: 0.05})[1] == 1.0
    assert _floor([0.20], cap=36.0, later={SLOT + 3 * DAY: 0.05})[1] == 0.0


def test_the_sun_after_the_low_keeps_its_room() -> None:
    # four hours of 1 kW over a house of 0.5 kW leaves 2 kWh over
    assert _floor([0.20], sun=1.0)[1] == pytest.approx(1 - 2.0 / 36.0)


def test_the_plan_holds_the_floor_and_stays_solvable() -> None:
    # the live set with lows above every price in it: the second run knows the fleet's size and holds every pack at its floor
    live, entries, now, hass = live_set()
    fleet = next(e for e in entries if isinstance(e, DistributionEntry))
    fleet._lows, fleet._lows_day = [1.0], str(now.date())
    live.solar.data[:] *= 0.05  # little sun, so the floor is not all given away to it
    at, share = fleet._floor(live, live.horizon)
    assert share > 0.0
    assert asyncio.run(live.run(now)) is not None
    for unit in fleet._units:
        assert unit.soc.dest.data[12 + at] >= unit.soc.lower[at] - 1e-6
        assert unit.soc.lower[at] > 0.0
