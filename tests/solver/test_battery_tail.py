import asyncio
from datetime import datetime
from types import SimpleNamespace

import numpy as np
import pytest

from custom_components.zenmaster.device import DeviceState, Tail
from custom_components.zenmaster.distribution import fit_tail
from custom_components.zenmaster.solver.battery import AC_IN, BatteryUnit
from custom_components.zenmaster.solver.solver import LpSolver, SolverData, SolverEntry


def test_fit_tail_takes_the_slow_percent_of_the_charge_with_the_most_energy() -> None:
    # two charges to 100 %: one hangs 30 minutes on 98 % at 600 W, the other 90 minutes at 500 W with half an hour of waiting in it
    soc, power = [], []
    for start, hang, watt, idle in ((0.0, 1800.0, 600.0, 0.0), (100000.0, 5400.0, 500.0, 1800.0)):
        soc += [(start, 90.0)] + [(start + 60.0 * n, 94.0 + n) for n in range(1, 5)] + [(start + 240.0 + hang, 99.0), (start + 300.0 + hang, 100.0), (start + 4000.0 + hang, 90.0)]
        power += [(start, 2000.0), (start + 240.0, watt), (start + 240.0 + hang - idle, 0.0 if idle else watt), (start + 240.0 + hang, watt), (start + 300.0 + hang, 0.0)]
    tail = fit_tail(soc, power)
    assert tail.level == 98
    assert tail.kwh == pytest.approx(0.5 * 61 / 60, abs=0.01), "the hour of charging and the last minute, the waiting left out"
    assert tail.kw == pytest.approx(0.5, abs=0.01)


def test_fit_tail_without_a_charge_to_full_learns_nothing() -> None:
    assert fit_tail([(0.0, 50.0), (600.0, 99.0)], [(0.0, 2000.0)]) is None
    assert fit_tail([], []) is None


class _Fleet(SolverEntry):
    # one battery and the grid: the first ten hours cheap, the rest expensive, a kWh left at the end worth half of that
    def __init__(self, tail: Tail | None, soc_max: float = 100.0) -> None:
        super().__init__()
        self.device = SimpleNamespace(device_id="b", name="b", power_phase=0, kwh=10.0, soc=50.0, soc_min=0.0, soc_max=soc_max, state=DeviceState.ACTIVE, allow_control=True, wear=0.0, tail=tail, calibrate=lambda: 0, entities={}, power_profile={False: SimpleNamespace(power=2400), True: SimpleNamespace(power=-2400)})

    def entry_config(self, lp: LpSolver) -> None:
        lp.globals["phase_limit_kw"] = 17 / 3
        self.buy = lp.column(tags=("supply",), dest=lp.data("grid_buy", "kW"))
        self.unit = BatteryUnit(lp, self.device, AC_IN)

    async def entry_prerun(self, lp: LpSolver, now: datetime) -> None:
        self.buy.costs[:] = np.where(np.arange(lp.horizon) < 40, 0.10, 1.00) * 0.25
        self.unit.size()
        self.unit.prerun(lp.horizon, {}, 0.0, 0.50)
        self.unit.probe.upper[:] = 0.0  # no probe in this plan: it would be sun that is not there


def _solve(fleet: _Fleet) -> tuple[np.ndarray, np.ndarray]:
    lp = LpSolver(track=lambda *a, **k: None, horizon=96)
    lp.price_buy = SolverData("price_buy", "euro", data_size=108)
    lp.price_buy.data[:] = 0.1
    lp.init([fleet])
    assert asyncio.run(lp.run(datetime(2026, 6, 28, 12, 0))) is not None and lp._last_lp_status == 0
    return fleet.unit.charge.dest.data[12:108], fleet.unit.soc.dest.data[12:108]


def test_the_tail_costs_its_energy_and_its_time() -> None:
    plain, soc = _solve(_Fleet(None))
    assert soc.max() == pytest.approx(1.0) and plain.sum() * 0.25 == pytest.approx(5.0 / AC_IN, abs=0.01)
    # from 98 % on 0.9 kWh at 0.5 kW: that much on top of the 4.8 kWh under the level, and 0.9 / 0.5 hours for it
    charge, soc = _solve(_Fleet(Tail(98, 0.9, 0.5)))
    assert soc.max() == pytest.approx(1.0)
    assert charge.sum() * 0.25 == pytest.approx(4.8 / AC_IN + 0.9, abs=0.01)
    on = np.flatnonzero(charge > 1e-6)
    assert len(on) >= len(np.flatnonzero(plain > 1e-6)) + 6
    assert (charge[on[-6:]] <= 0.5 + 1e-6).all(), "the slow part comes last, at the tail's power"


def test_a_tail_at_or_above_the_upper_limit_changes_nothing() -> None:
    plain, _ = _solve(_Fleet(None, soc_max=98.0))
    charge, _ = _solve(fleet := _Fleet(Tail(98, 0.9, 0.5), soc_max=98.0))
    assert (fleet.unit.lost, fleet.unit.kw) == (0.0, 0.0)
    assert charge.sum() == pytest.approx(plain.sum(), abs=1e-6)
