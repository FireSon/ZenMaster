"""DistributionEntry: the fleet in the LP. Grid columns, one unit per battery, the savings bookkeeping and the plan-driven mode."""

from __future__ import annotations

import logging
from datetime import datetime, time, timedelta
from typing import Any

import numpy as np
from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.statistics import statistics_during_period

from ..const import DistributionMode
from ..device import DeviceState, DistributionDevice
from ..distribution import SOC_BALANCE, WEAR_BIAS, Distribution
from ..log import EVENT
from ..sensor import HaSensor
from ..switch import HaSwitch
from .costlog import CostLog
from .solver import ALT_EVEN_EUR, LIMIT_EUR, LpSolver, SolverEntry

_LOGGER = logging.getLogger(__name__)

EPS_KW = 0.01  # below this an LP charge/discharge counts as zero
AC_IN = 0.84  # of what a pack takes in over AC, this much comes back out
DC_IN = 0.95  # of what a pack takes in from its own panels, this much comes back out
WEAR_EUR = 0.03  # wear per kWh discharged, for a pack with the fleet's average wear
CALIBRATE_EUR = 0.02  # discount per kWh in the pack at the end of the plan, for every day calibrate() counts
STAY_EUR = 0.005  # per kWh the ones that run are ahead in that order, as much as 5 % of charge: without it nearly equal batteries take turns every quarter
SOC_EUR = 0.01  # per kWh for every 10 % of charge in the order of the batteries: 20 % more charge outweighs the largest difference in wear (Jan, 2026-12-31)
TOP_EUR = 0.0001  # per quarter on the SoC above the tail level: next to nothing, it only puts the slow part of a charge last
DAY = 96  # quarters in a day
LOOKBACK = 5  # days of lows a new low is held against
MARGIN_EUR = (0.0203, 0.0232, 0.0244)  # what the forecast is off on a day's low, 1 to 3 days ahead: EpexPredictor's mean error for NL, with VAT
PROBE_KW = 0.04  # 0.01 kWh of make-believe sun in every quarter with daylight: whether the plan stores it or sells it says what real surplus should do


class BatteryUnit:
    """One battery in the LP: AC in and out, its own panels into the pack or out through its inverter, and its SoC."""

    def __init__(self, lp: LpSolver, device: DistributionDevice, ac_in: float) -> None:
        self.device = device
        self.ac_in = ac_in
        self.level, self.lost, self.kw, self.coef = 1.0, 0.0, 0.0, None  # the tail: where it starts in the window, the share of what goes in there that the SoC does not show, its power
        self.gain = 0.0  # SoC per kW in one quarter: 0.25 / the kWh of its window
        self.cap = 0.0  # kWh of its SoC window, 0 while it is offline or has no pack
        self.out_max = 0.0  # kW its inverter delivers, battery and own panels together
        self.solar = np.zeros(lp.horizon)  # kW per quarter of its own panels
        self.in_max = 0.0  # kW it takes in over AC, its off-grid socket included
        self.load = np.zeros(12 + lp.horizon)  # kW the consumer on its off-grid socket is planned at, the series of that consumer once it is linked
        key, name = device.device_id, device.name
        # charging counts on its own phase; discharging stays out of the phase rows, they only add load
        self.charge = lp.column(hi=0.0, tags=("draw",), dest=lp.data(f"{key}_charge", "kW", name=name), phase=int(device.power_phase or 0))
        self.discharge = lp.column(hi=0.0, tags=("supply",), dest=lp.data(f"{key}_discharge", "kW", name=name))
        self.dc_in = lp.column(hi=0.0, dest=lp.data(f"{key}_solar_in", "kW", name=name))
        self.dc_out = lp.column(hi=0.0, tags=("supply",), dest=lp.data(f"{key}_solar_out", "kW", name=name))
        self.soc = lp.column(lo=0.0, hi=1.0, dest=lp.data(f"{key}_soc", "0-1", name=name))
        self.probe = lp.column(hi=0.0)  # the probe's share this pack stores, over AC like a charge
        self.slow = lp.column()  # the part of the charge that goes in above the tail level
        self.top = lp.column(cost=TOP_EUR)  # the SoC above the tail level
        self.held = lp.column(hi=0.0)  # what it started with and has held ever since
        soc = lp.row_delta(lambda t1, t2: self.soc[t1] - self.soc[t2] - self.gain * (ac_in * (self.charge[t2] + self.probe[t2] - self.lost * self.slow[t2]) + DC_IN * self.dc_in[t2]) + self.gain * self.discharge[t2], const=0.0, label=("soc", key, lambda: 1 / self.cap if self.cap else 0.0, "EUR/kWh"))
        # the SoC above the level rises on the slow part only
        top = lp.row_delta(lambda t1, t2: self.top[t1] - self.top[t2] - self.gain * ac_in * (1 - self.lost) * self.slow[t2], const=0.0)
        # a quarter is shared between full power under the level and the tail's power above it
        share = lp.row_delta(lambda t1, t2: self.kw * self.charge[t2] + (self.in_max - self.kw) * self.slow[t2], hi=lambda t: self.in_max * self.kw)
        self.rebuild = lambda: (soc(), top(), share(), held())
        lp.row_quarter({self.slow: 1.0, self.charge: -1.0}, hi=0.0)
        lp.row_quarter({self.soc: 1.0, self.top: -1.0}, hi=lambda t: self.level)
        # what it started with is never more than what is in it, leaves by a discharge alone and does not come back: a later charge is new stock at its own price
        lp.row_quarter({self.held: 1.0, self.soc: -1.0}, hi=0.0)
        lp.row_delta(lambda t1, t2: self.held[t1] - self.held[t2], hi=0.0)
        held = lp.row_delta(lambda t1, t2: self.held[t1] - self.held[t2] + self.gain * self.discharge[t2], lo=0.0)
        # its own panels either fill the pack or leave through its inverter, which also carries the discharge
        lp.row_quarter({self.dc_in: 1.0, self.dc_out: 1.0}, hi=lambda t: self.solar[t], label=("own_solar", key, 4.0, "EUR/kWh"))
        lp.row_quarter({self.discharge: 1.0, self.dc_out: 1.0}, hi=lambda t: self.out_max, label=("inverter", key, 4.0, "EUR/kWh"))

    def size(self) -> None:
        # its SoC window and what it takes in over AC, before the plan values the end SoC with them
        x = self.device
        self.cap = x.kwh * (x.soc_max - x.soc_min) / 100 if x.state > DeviceState.OFFLINE and x.allow_control else 0.0
        if self.cap:
            self.in_max = abs(x.power_profile[True].power) / 1000.0

    def prerun(self, h: int, meters: dict[str, np.ndarray], wear_mean: float, terminal: float, basis: float | None = None) -> None:
        x = self.device
        if self.gain != (gain := 0.25 / self.cap if self.cap else 0.0):
            self.gain = gain
            self.rebuild()
        own = meters.get(getattr(x.entities.get("solar"), "entity_id", None) or "")
        self.solar[:] = own[:h] if own is not None and self.cap else 0.0

        # out of the plan: nothing flows and the SoC stays put
        if not self.cap:
            self.out_max = 0.0
            for col in (self.charge, self.discharge, self.dc_in, self.dc_out, self.probe, self.slow, self.top):
                col.upper[0:h] = 0.0
            self.soc.lower[0:h] = self.soc.upper[0:h] = 0.0
            return

        # its own limits, the last flow slot pinned to 0 because it is not SoC-coupled
        self.out_max = abs(x.power_profile[False].power) / 1000.0
        self.charge.upper[0:h] = self.probe.upper[0:h] = self.in_max
        self.discharge.upper[0:h] = self.out_max
        self.dc_in.upper[0:h] = self.dc_out.upper[0:h] = self.solar
        self.charge.upper[h - 1] = self.discharge.upper[h - 1] = self.dc_in.upper[h - 1] = self.probe.upper[h - 1] = 0.0

        # SoC slot 0 = its live level; a pack above its window only has to stop charging, it need not dump the excess
        start = max(0.0, x.kwh * (x.soc - x.soc_min) / 100 / self.cap)  # a reading under soc_min never forces a charge
        self.soc.lower[0] = self.soc.upper[0] = start
        self.soc.upper[1:h] = max(1.0, start)
        # the tail when the upper limit lies above its level: there the SoC rises on the slow part, which takes the learned kWh at the learned kW
        tail = x.tail if x.tail and x.tail.level < x.soc_max else None
        self.level = (tail.level - x.soc_min) / (x.soc_max - x.soc_min) if tail else max(1.0, start)
        shown = (1 - self.level) * self.cap / self.ac_in  # kWh over AC the SoC shows for the window above the level
        if self.coef != (coef := (max(0.0, 1 - shown / tail.kwh), min(tail.kw, self.in_max), self.in_max) if tail else (0.0, 0.0, self.in_max)):
            self.coef = coef
            self.lost, self.kw = coef[:2]
            self.rebuild()
        self.top.upper[0:h] = max(1.0, start) - self.level
        self.top.lower[0] = self.top.upper[0] = max(0.0, start - self.level)
        # terminal value = what a refill after the horizon costs on the buy side; due for a calibration, a kWh still in the pack at the end is worth a discount more, one that is discharged again earns none
        self.soc.costs[h - 1] = -self.cap * (terminal + CALIBRATE_EUR * x.calibrate())
        # the start price (Jan, 2026-12-27): what the pack starts with is worth what it cost while it stays in, never the sell price, so it leaves where the price avoided beats that plus the wear; never less than fresh stock, or the plan swaps it for a refill and only pays the wear
        self.held.upper[0:h] = start
        self.held.lower[0] = start
        self.held.costs[h - 1] = -self.cap * max(0.0, basis - terminal) if basis is not None else 0.0

        # a pack that has worked more than the fleet's average costs more per kWh, one that worked less costs less, so the plan turns to it later; the average stays WEAR_EUR
        self.discharge.costs[0:h] = WEAR_EUR * (1 + WEAR_BIAS * (x.wear / wear_mean - 1) if wear_mean else 1) * 0.25


class DistributionEntry(SolverEntry):
    def __init__(self, distribution: Distribution) -> None:
        super().__init__()
        self.distribution = distribution
        self.id = "solver"
        self._units: list[BatteryUnit] = []  # one per battery, built in entry_config
        self.stock = 0.0  # kWh in the fleet whose cost basis we know
        self.basis = 0.0  # weighted average price paid for that stock
        self.savings = 0.0  # realised saving, cumulative, never reset
        self._counters: dict[str, float] = {}  # last read of the kWh aggregators, for the per-quarter delta
        self.savings_midnight = 0.0  # savings level at the last midnight, splits today off the total
        self._day = ""  # the calendar day savings_midnight belongs to
        self._now = None  # clock of the running solve, set in entry_prerun
        self._due = False  # entry_postrun has a plan to hand over; entry_apply does
        self.ac_in = AC_IN  # of what a pack takes in over AC, this much comes back out
        self.weight = 0.0  # EUR per kWh from the grid on top of its price in the plan: the grid weight while minimizing consumption
        self.costlog = CostLog()  # per quarter what the grid cost, without the battery and without the panels
        self._lows: list[float] = []  # the lowest price of each of the last days, from the recorder
        self._lows_day = ""  # the day they were read

        # the solver's entities on the fleet device: the master switch, the live price and the realised saving in money
        HaSwitch(distribution, "optimize", on_changed=self._set_optimize, restore=True, default=False)
        HaSensor(distribution, "price_buy", uom="EUR/kWh", state_class="measurement", precision=4)
        HaSensor(distribution, "price_sell", uom="EUR/kWh", state_class="measurement", precision=4)
        HaSensor(distribution, "savings", uom="EUR", state_class="total", precision=3)
        HaSensor(distribution, "savings_today", uom="EUR", state_class="measurement", precision=3)
        HaSensor(distribution, "cost_today", uom="EUR", state_class="measurement", precision=2)  # what the cost log booked since midnight
        HaSensor(distribution, "cost_expected", uom="EUR", state_class="measurement", precision=2)  # today's cost: booked plus the plan over the rest of today

    def load(self, store: dict[str, Any]) -> None:
        for key in ("stock", "basis", "savings", "savings_midnight"):
            if (value := store.get(key)) is not None:
                setattr(self, key, float(value))
        self._day = str(store.get("day", ""))
        self.distribution.entity_update("savings", self.savings)

    def save(self, store: dict[str, Any]) -> None:
        for key in ("stock", "basis", "savings", "savings_midnight"):
            store[key] = getattr(self, key)
        store["day"] = self._day

    def entry_config(self, lp: LpSolver) -> None:
        # publish house-wide values to the shared globals so other entries (e.g. BaseLoad) can read them
        d = self.distribution
        d.phase_limit_w = d.max_kw * 1000 / d.phases
        lp.globals["phase_limit_kw"] = d.max_kw / d.phases
        lp.globals["phases"] = d.phases
        lp.globals["price_device"] = d  # owns the price sensors whose history feeds the price model
        lp.globals.setdefault("savings_pending", [])  # consumers append their realised shift saving here

        self.grid_buy = lp.column(tags=("supply",), dest=lp.data("grid_buy", "kW"))
        self.grid_sell = lp.column(tags=("draw",), dest=lp.data("grid_sell", "kW"))

        # every battery on its own; the fleet columns are their sums, so the mode, the chart and the savings read the fleet as before
        self._units = [BatteryUnit(lp, x, self.ac_in) for x in self.distribution.devices]
        self._bat_charge = lp.column(dest=lp.data("bat_charge", "kW"))
        self._bat_discharge = lp.column(dest=lp.data("bat_discharge", "kW"))
        self._bat_soc = lp.data("bat_soc", "0-1")
        lp.row_quarter({self._bat_charge: 1.0, **{u.charge: -1.0 for u in self._units}, **{u.dc_in: -1.0 for u in self._units}}, lo=0.0, hi=0.0)
        lp.row_quarter({self._bat_discharge: 1.0, **{u.discharge: -1.0 for u in self._units}}, lo=0.0, hi=0.0)

        # the probe: in every quarter with daylight 0.01 kWh that has to go into a pack or to the grid, outside the house balance and the export cap (Jan, 2026-12-12)
        self._probe = np.zeros(lp.horizon)
        self._probe_store = lp.column(dest=lp.data("probe_store", "kW"))
        self._probe_sell = lp.column()
        lp.row_quarter({self._probe_store: 1.0, **{u.probe: -1.0 for u in self._units}}, lo=0.0, hi=0.0)
        lp.row_quarter({self._probe_store: 1.0, self._probe_sell: 1.0}, lo=lambda t: self._probe[t], hi=lambda t: self._probe[t])

        # the regulatory cap on what the fleet delivers to the house (Germany: 800 W), in the plan as in the live setpoint
        # a consumer on a battery's off-grid socket is not fed into the house, so what it draws comes on top of the cap; the other batteries keep to the cap
        linked = [u for u in self._units if u.device.off_grid_consumer]
        if d.max_output > 0:
            lp.row_quarter({**{u.discharge: 1.0 for u in self._units}, **{u.dc_out: 1.0 for u in self._units}}, hi=lambda t: d.max_output / 1000 + sum(u.load[12 + t] for u in linked), label=("max_output", "", 4.0, "EUR/kWh"))
            for own in linked:
                others = [u for u in self._units if u is not own]
                lp.row_quarter({**{u.discharge: 1.0 for u in others}, **{u.dc_out: 1.0 for u in others}}, hi=lambda t, others=others: d.max_output / 1000 + sum(u.load[12 + t] for u in others), label=("max_output", "", 4.0, "EUR/kWh"))
        # export off: only solar goes to the grid, the roof forecast and the packs' own panels; the batteries cover the house alone
        lp.row_quarter({self.grid_sell: 1.0, **{u.dc_out: -1.0 for u in self._units}}, hi=lambda t: None if d.allow_export else lp.solar.data[12 + t])
        # the off-grid socket goes before charging, both over the same AC input
        for u in linked:
            lp.row_quarter({u.charge: 1.0}, hi=lambda t, u=u: max(0.0, u.in_max - u.load[12 + t]))

    @staticmethod
    def _walk(stock: float, basis: float, charge: float, discharge: float, charge_grid: float, discharge_grid: float, buy: float, sell: float, stored: float | None = None) -> tuple[float, float, float]:
        # one step of the stock: a charge sets its average price (grid at buy, own solar at sell), a discharge saves against that price
        saving = 0.0
        if charge > 0:
            basis = (stock * basis + charge_grid * buy + (charge - charge_grid) * sell) / (stock + charge)
            stock += charge
        if discharge > 0:
            saving = (discharge - discharge_grid) * (buy - basis) + discharge_grid * (sell - basis)
            stock = max(0.0, stock - discharge)
        # the stock is what the packs hold, the price what went in (Jan, 2026-12-27): what a charge lost goes into the price, any other loss leaves it; a charge loses no more than itself and gains nothing, so a battery that leaves the count or comes back into it does not move the price
        if stored is not None:
            if charge > 0 and stored > 0 and stock > 0:
                basis *= stock / (stock - min(max(stock - stored, 0.0), charge))
            stock = max(stored, 0.0)
        return stock, basis, saving

    async def entry_prerun(self, lp: LpSolver, now: Any) -> None:
        # Once per quarter: publish the live price and settle the realised saving. The fleet is stock
        # with a weighted average cost: charging adds kWh at the price of that quarter (solar enters at
        # the export price we gave up), discharging books the difference against the price avoided.
        # Prices are flat within a quarter, so the money is exact; only the grid/solar split of the
        # charge is taken at quarter level instead of per tick.
        d = self.distribution
        buy = float(lp.price_buy.data[12]) if lp.price_buy is not None else 0.0
        sell = float(lp.price_sell.data[12]) if lp.price_sell is not None else 0.0
        if lp.globals.get("price_valid"):
            d.entity_update("price_buy", buy)
            d.entity_update("price_sell", sell)

            # the fleet's kWh counters, and the counter of every pack's own panels under its device id
            delta, fresh = {}, {}
            counters = {key: d.entities.get(f"{key}_aggr") for key in ("charge_power", "discharge_power", "grid_import", "grid_export", "house_solar")} | {u.device.device_id: u.device.entities.get("solar_aggr") for u in self._units}
            for key, entity in counters.items():
                value = getattr(entity, "state", None)
                if value is None:
                    continue
                fresh[key] = float(value)
                delta[key] = max(0.0, fresh[key] - self._counters.get(key, fresh[key]))
            stored = getattr(d.entities.get("available_kwh"), "state", None)
            # a stock above what the fleet can hold is no stock (Jan, 2026-12-27): it starts again at the content measured, at the price the cost log has for it; in every run, the first after a restart too
            if stored is not None and (capacity := getattr(d.entities.get("capacity_kwh"), "state", None)) and self.stock > capacity:
                await self.costlog.load(lp.hass)
                if (held := self.costlog.pools[0] + self.costlog.pools[1]) > 0:
                    self.stock, self.basis = max(stored, 0.0), (self.costlog.pools[2] + self.costlog.pools[3]) / held
            if {"charge_power", "discharge_power", "grid_import", "grid_export"} <= delta.keys() and self._counters:
                charge, discharge = delta["charge_power"], delta["discharge_power"]
                # the packs' own panels feed their inverter first, the rest goes into the pack as a charge of solar, at the sell price (Jan, 2026-12-27)
                dc = sum(delta.get(u.device.device_id, 0.0) for u in self._units)
                self.stock, self.basis, saving = self._walk(self.stock, self.basis, charge + max(0.0, dc - discharge), discharge, min(charge, delta["grid_import"]), min(discharge, delta["grid_export"]), float(lp.price_buy.data[lp.settle]), float(lp.price_sell.data[lp.settle]), stored)
                self.savings += saving
                # the cost log books only a measurement of one quarter; after a gap the quarters stay missing (Jan, 2026-12-06)
                if lp.settle >= 11 and "house_solar" in delta:
                    panels = {power for power, _ in d.solar_panels}
                    # a pack's own panels picked as a solar panel are in house_solar as well; they count once, as DC
                    ac = max(0.0, delta["house_solar"] - sum(delta.get(u.device.device_id, 0.0) for u in self._units if getattr(u.device.entities.get("solar"), "entity_id", None) in panels))
                    moment = datetime.fromtimestamp((lp._last_slot - 12 + lp.settle) * 900, now.tzinfo)
                    await self.costlog.add(lp.hass, moment, delta["grid_import"], delta["grid_export"], charge, discharge, ac, dc, float(lp.price_buy.data[lp.settle]), float(lp.price_sell.data[lp.settle]), stored)
            self._counters.update(fresh)

        self._now = now  # the solve clock, so entry_postrun uses the same moment
        day = str(now.date())
        if day != self._day:  # a new day starts today's realised part at zero
            self._day, self.savings_midnight = day, self.savings
        d.entity_update("cost_today", self.costlog.days.get(day, {}).get("cost", 0.0))
        # the lows of the last days from the recorder's statistics of our own price sensor, once a day
        if day != self._lows_day and (hass := getattr(lp, "hass", None)) is not None and (entity := getattr(d.entities.get("price_buy"), "entity_id", None)):
            start = datetime.combine(now.date() - timedelta(days=LOOKBACK - 1), time(0), now.tzinfo)
            stats = await get_instance(hass).async_add_executor_job(statistics_during_period, hass, start, now, {entity}, "day", None, {"min"})
            self._lows_day, self._lows = day, [row["min"] for row in stats.get(entity, []) if row.get("min") is not None]

        # consumers book their own shift saving into the same total
        if pending := lp.globals.get("savings_pending"):
            self.savings += sum(pending)
            pending.clear()
        d.entity_update("savings", self.savings)

        # the grid per quarter: the price of a kWh in and out, and the connection as its limit both ways
        h = lp.horizon
        # minimizing consumption, a kWh from the grid costs its price plus the weight, which only the plan sees
        self.weight = lp.globals["grid_weight"] = d.grid_weight if d.strategy == "consumption" else 0.0
        self.grid_buy.costs[:] = (lp.price_buy.data[12:12 + h] + self.weight) * 0.25
        self.grid_sell.costs[:] = -lp.price_sell.data[12:12 + h] * 0.25
        self.grid_buy.upper[:] = self.grid_sell.upper[:] = d.max_kw
        self._probe_sell.costs[:] = self.grid_sell.costs
        sun = getattr(lp, "sun", None)  # the global irradiance of the forecast, above zero by day also under clouds
        self._probe[:] = np.where(sun.data[12:12 + h] > 0, PROBE_KW, 0.0) if sun is not None else 0.0

        # every battery on its own: the loss of the round trip sits in its SoC (AC_IN, DC_IN), its wear in what discharging costs
        meters = lp.globals.get("solar_meters", {})
        active = [x.wear for x in d.devices if x.kwh and x.state > DeviceState.OFFLINE]  # only the packs in the plan: an offline one or one without a pack would pull the mean down
        wear_mean = sum(active) / len(active) if active else 0.0
        # terminal value of the end SoC: it avoids buying, with export on as well since a refill costs the buy price, so it is worth the cheapest block we could refill it at on the buy side within the day after the horizon, further out the price is too uncertain, per kWh of SoC so divided by the charge loss
        for u in self._units:
            u.size()
        cap, power = sum(u.cap for u in self._units), sum(u.in_max for u in self._units if u.cap)
        steps = max(16, int(np.ceil(cap / self.ac_in / power / 0.25))) if power else 16  # the recharge block is at least the time to refill the fleet over AC, floor 4h
        buy = lp.price_buy.data[12 + h : 12 + h + DAY]
        terminal = min(float(buy[s : s + steps].mean()) for s in range(max(1, DAY - steps + 1))) / self.ac_in
        # the planned power of the consumer on each battery's off-grid socket, read when the LP is solved, after every consumer placed itself
        series = {sd.id: sd.data for sd in lp._data}
        for u in self._units:
            u.load = series.get(f"{u.device.off_grid_consumer}_power", u.load)
            u.prerun(h, meters, wear_mean, terminal, self.basis if self.stock > 0 else None)  # a kassa that holds nothing has no price yet

    def _floor(self, lp: LpSolver, h: int) -> tuple[int, float]:
        # the quarter after the lowest price in the plan and the share of each pack to hold there
        if not self._lows or not (cap := sum(u.cap for u in self._units)):
            return 1, 0.0
        buy, house = lp.price_buy.data[12:], next(sd.data for sd in lp._data if sd.id == "load")[12:12 + DAY]  # the house as the last plan had it, every consumer in it
        slot = int(np.argmin(buy[:h - 2]))
        low = float(buy[slot])
        # the past: the share of the last days' lows this one is under
        certainty = sum(low < p for p in self._lows) / len(self._lows)
        # the future: each day the full fleet carries the house; a real price must not be lower, a forecast not by more than its margin
        need = float(np.clip(house - lp.solar.data[12:12 + DAY], 0, None).sum()) * 0.25
        known = int((lp.price_buy.known or 0) // 900) - lp._last_slot  # the quarter where the real prices end
        for day in range(1, 1 + int(min(len(MARGIN_EUR), cap / need if need else len(MARGIN_EUR)))):
            start = slot + day * DAY - DAY // 2
            later = float(buy[start:start + DAY].min())
            certainty = min(certainty, float(later >= low) if start + DAY <= known else float(np.clip(1 + (later - low) / MARGIN_EUR[day - 1], 0, 1)))
        # full minus the sun the house leaves over in the day after the low, times the certainty
        sun = float(np.clip(lp.solar.data[12 + slot:12 + slot + DAY] - np.roll(house, -slot), 0, None).sum()) * 0.25
        return slot + 1, certainty * max(0.0, 1 - sun / cap)

    async def _set_optimize(self, _entity: HaSwitch, on: bool) -> None:
        # master switch: ON -> the mode select follows the solver plan each solve; OFF -> back to off (manual/HA)
        d = self.distribution
        d.optimize = bool(on)
        if d.optimize:
            self._apply_plan_mode()
        else:
            d.power_off()
        if d.on_save is not None:
            await d.on_save()

    def _plan_direction(self) -> DistributionMode:
        # the mode implied by the solver plan for the current slot; trading with the grid gives every battery its planned setpoint
        if getattr(self, "_bat_charge", None) is None or self._bat_charge.dest is None:
            return DistributionMode.OFF
        # the AC side, as the setpoints count it: a pack filling from its own panels leaves the house surplus to the plan
        net = sum(u.charge.dest.data[12] - u.discharge.dest.data[12] for u in self._units)  # >0 charge, <0 discharge
        # the plan stores the probe: real surplus now belongs in the packs as well
        stores = self._probe_store.dest.data[12] > PROBE_KW / 2
        if net > EPS_KW:
            return DistributionMode.INDIVIDUAL if self.grid_buy.dest.data[12] > EPS_KW else DistributionMode.SMART_CHARGING
        if net < -EPS_KW:
            # export off: the batteries follow the meter, so a lower house load than planned never goes to the grid
            if self.grid_sell.dest.data[12] > EPS_KW and self.distribution.allow_export:
                return DistributionMode.INDIVIDUAL
            return DistributionMode.SMART if stores else DistributionMode.SMART_DISCHARGING
        return DistributionMode.SMART_CHARGING if stores else DistributionMode.OFF

    def _apply_plan_mode(self) -> None:
        # plan OFF only sets the mode: the P1 tick holds every battery at 0 W while optimize is on
        if self.distribution.entities["mode"].update_value(mode := self._plan_direction()):
            EVENT.info("Mode set by the solver: %s", mode.name)

    def _rank(self, way: int) -> dict[DistributionDevice, tuple[int, float]]:
        # the order the bars start this quarter with
        return {u.device: (0, self._price(u, way, u.device.soc) - (STAY_EUR if u.device.power_actual * way > 0 else 0.0)) for u in self._units if u.cap}

    @staticmethod
    def _price(u: BatteryUnit, way: int, percent: float) -> float:
        # what decides who goes first, the cheapest: the wear of the pack per kWh, and its charge: a full one is cheap to discharge and dear to charge.
        # It is no part of what the solver pays, or it would trade on it
        return float(u.discharge.costs[0]) * 4 - way * SOC_EUR * percent / 10

    def entry_postfail(self, lp: LpSolver) -> None:
        # no plan this quarter: with optimize on the fleet stops instead of repeating the last plan
        if self.distribution.optimize:
            self.distribution.entities["mode"].update_value(DistributionMode.OFF)

    def _windows(self, lp: LpSolver, flow: np.ndarray, way: str) -> list[dict]:
        # the two largest stretches of quarters with a flow this way, by energy, with their start and end as epoch seconds
        on = np.concatenate(([False], flow > EPS_KW, [False]))
        edges = np.flatnonzero(np.diff(on.astype(int)))
        spans = sorted(zip(edges[::2], edges[1::2]), key=lambda s: -flow[s[0]:s[1]].sum())[:2]
        t0 = lp._last_slot * 900
        alt = self._alternative(lp, flow, way)
        return [{"code": "battery_window", "v": {"way": way, "start": t0 + 900 * int(a), "end": t0 + 900 * int(b), "kwh": round(float(flow[a:b].sum() * 0.25), 1), **self._why(lp, way, int(a), int(b)), **alt}} for a, b in spans]

    def _why(self, lp: LpSolver, way: str, a: int, b: int) -> dict:
        # why this window: the buy price weighted by what every pack moves over AC, its bound after loss (charge) or wear (discharge),
        # against the value of a stored kWh in that same pack at the end of each quarter, weighted the same way (Jan, 2026-11-26)
        buy = lp.price_buy.data[12:12 + lp.horizon] + self.weight  # the buy price as the plan counts it
        price = wear = value = moved = 0.0
        for u in (u for u in self._units if u.cap):
            f = (u.charge if way == "charge" else u.discharge).dest.data[12 + a:12 + b]
            worth = np.append(lp.label_duals("soc", u.device.device_id), 0.0)[a + 1:b + 1]  # the row of quarter t+1 carries the value at the end of t
            # the wear of this pack per kWh discharged, as the plan charges it: its own share of WEAR_EUR by how much it has worked
            price, wear = price + float((f * buy[a:b]).sum()), wear + float((f * u.discharge.costs[a:b] * 4).sum())
            value, moved = value + float((f * worth).sum()), moved + float(f.sum())
        if not moved:
            return {}
        price, wear, value = price / moved, wear / moved, value / moved
        return {"price": round(price, 4), "bound": round(price / self.ac_in if way == "charge" else price - wear, 4), "value": round(value, 4), "wear": round(wear, 4)}

    def _alternative(self, lp: LpSolver, flow: np.ndarray, way: str) -> dict:
        # the next best quarter this way: outside every window of it, the reduced cost of the pack it costs least there, in EUR/kWh
        if lp.duals is None:
            return {}
        h, alt = lp.horizon, np.full(lp.horizon, np.inf)
        for u in (u for u in self._units if u.cap):
            col = u.charge if way == "charge" else u.discharge
            rc = lp.duals[1][col.index:col.index + h] * 4
            # a pack that cannot move this way there is no alternative: full for charging, empty for discharging, or the flow pinned to 0
            soc = u.soc.dest.data[12:12 + h]
            rc[(soc >= u.soc.upper - 1e-6) if way == "charge" else (soc <= 1e-6)] = np.inf
            rc[col.upper <= 0] = np.inf
            alt = np.minimum(alt, rc)
        alt[(flow > EPS_KW) | (alt < 0)] = np.inf
        alt[0] = np.inf  # quarter 0 is the one running now
        if not np.isfinite(k := int(np.argmin(alt))) or not np.isfinite(alt[k]):
            return {}
        return {"alt_at": lp._last_slot * 900 + 900 * k, "alt_eur": round(float(alt[k]), 4), "even": bool(alt[k] < ALT_EVEN_EUR)}

    def _summarize(self, lp: LpSolver) -> None:
        # the plan as a whole: its cost, what the fleet buys and sells at which price against its loss and wear, its two largest windows per way, and where a pack is full or empty
        h = lp.horizon
        buy, sell = lp.price_buy.data[12:12 + h], lp.price_sell.data[12:12 + h]
        cost = float((self.grid_buy.dest.data[12:12 + h] * buy - self.grid_sell.dest.data[12:12 + h] * sell).sum() * 0.25)
        lp.summary.append({"code": "cost", "v": {"eur": round(cost, 2), "hours": h // 4}})
        charge, discharge = self._bat_charge.dest.data[12:12 + h], self._bat_discharge.dest.data[12:12 + h]
        if not (charge.sum() or discharge.sum()):
            return
        # both ways weighted by the buy price of their quarters (Jan, 2026-11-26)
        price = lambda f: round(float((f * buy).sum() / f.sum()), 4) if f.sum() else 0.0
        lp.summary.append({"code": "battery", "v": {"charge_kwh": round(float(charge.sum() * 0.25), 1), "charge_price": price(charge), "discharge_kwh": round(float(discharge.sum() * 0.25), 1), "discharge_price": price(discharge), "loss": round(1 - self.ac_in, 2), "wear": WEAR_EUR}})
        lp.summary += self._windows(lp, charge, "charge") + self._windows(lp, discharge, "discharge")
        if lp.duals is None:
            return
        # a pack at its top or bottom: the shadow price of that bound per kWh of its window, from LIMIT_EUR on; quarter 0 is the live level, pinned
        for u in self._units:
            if not u.cap:
                continue
            soc, worth = u.soc.dest.data[12:12 + h], np.abs(lp.duals[1][u.soc.index:u.soc.index + h]) / u.cap
            for code, at in (("battery_full", soc[1:] >= 1.0 - 1e-6), ("battery_empty", soc[1:] <= 1e-6)):
                if (hits := worth[1:][at & (worth[1:] >= LIMIT_EUR)]).size:
                    lp.summary.append({"code": code, "v": {"id": u.device.device_id, "name": u.device.name, "quarters": int(hits.size), "max": round(float(hits.max()), 4)}})

    def _share(self, lp: LpSolver) -> None:
        # the plan decides what the fleet does, the distribution who does it: every quarter it regulates goes over the batteries the way distribute_power shares it, so the bars show who runs together
        # a battery with a consumer on its socket keeps its own plan
        units = [u for u in self._units if u.cap and not u.device.off_grid_consumer]
        soc = {u: float(u.soc.dest.data[12]) for u in units}
        run = [u for u in units if u.device.power_actual]
        for t in range(lp.horizon):
            k = 12 + t
            for u in units:
                u.soc.dest.data[k] = soc[u]
            planned = {way: {u: float((u.charge if way < 0 else u.discharge).dest.data[k]) for u in units} for way in (-1, 1)}
            way = max(planned, key=lambda w: sum(planned[w].values()))
            need = sum(planned[way].values())
            if need > EPS_KW and sum(planned[-way].values()) <= EPS_KW:
                # what each can move this quarter: its rating beside its own panels, and what is in the pack or the room in it
                cap = {u: max(0.0, min(u.in_max, (1 - soc[u]) / u.gain / self.ac_in) if way < 0 else min(u.out_max - float(u.dc_out.dest.data[k]), soc[u] / u.gain)) for u in units}
                traded = (self.grid_buy if way < 0 else self.grid_sell).dest.data[k] > EPS_KW
                # trading with the grid gives every battery its own setpoint, the plan's; else those that distribute_power lets run at this demand
                weight, least = {u: self._weight(u, way, soc[u]) for u in units}, {u: Distribution.floor(u.device, way < 0) / 1000 for u in units}
                order = sorted((u for u in units if cap[u] > EPS_KW), key=lambda u: self._price(u, way, self._percent(u, soc[u])) - (STAY_EUR if u in run else 0.0))
                run = [u for u in units if planned[way][u] > EPS_KW] if traded else Distribution.together(need, order, cap, weight, least)
                share = {u: min(planned[way][u], cap[u]) for u in run} if traded else {}
                # over the running ones, and over all where those cannot carry it
                for group in (run, units):
                    share = self._fill(need, share, self._phase_cap(lp, t, share, cap, group) if way < 0 else cap, {u: weight[u] for u in group})
                for u in units:
                    (u.charge if way < 0 else u.discharge).dest.data[k] = share.get(u, 0.0)
            # the plan counts on the probe it stored as well: every pack gets the same part of its window
            probe = 0.25 * self.ac_in * float(self._probe_store.dest.data[k]) / sum(u.cap for u in units) if units else 0.0
            for u in units:
                soc[u] = min(max(1.0, soc[u]), max(0.0, soc[u] + probe + u.gain * float(self.ac_in * u.charge.dest.data[k] + DC_IN * u.dc_in.dest.data[k] - u.discharge.dest.data[k])))

    def _phase_cap(self, lp: LpSolver, t: int, share: dict[BatteryUnit, float], cap: dict[BatteryUnit, float], group: list[BatteryUnit]) -> dict[BatteryUnit, float]:
        # what a group can take on top of the shares inside the room of every phase, as the rows of the plan count it
        own, phases, scale = {u.charge: share.get(u, 0.0) for u in cap}, len(lp.loads[0]), dict.fromkeys(group, 1.0)
        for n, load in enumerate(lp.loads[0], 1):
            on = lambda phase: 1.0 if phase == n else 0.0 if phase else 1.0 / phases
            room = lp.limit - load[t] - sum(on(p) * float(own[c] if c in own else c.dest.data[12 + t]) for c, p in lp._phase_columns if c.dest is not None)
            more = {u: on(int(u.device.power_phase or 0)) * (cap[u] - share.get(u, 0.0)) for u in group}
            if (total := sum(more.values())) > max(0.0, room):
                scale.update({u: min(scale[u], max(0.0, room) / total) for u in group if more[u]})
        return {u: share.get(u, 0.0) + (cap[u] - share.get(u, 0.0)) * scale[u] for u in group}

    @staticmethod
    def _percent(u: BatteryUnit, soc: float) -> float:
        # the SoC of a battery from the share of its window that is filled
        return u.device.soc_min + soc * (u.device.soc_max - u.device.soc_min)

    def _weight(self, u: BatteryUnit, way: int, soc: float) -> float:
        # the weight of a battery in distribute_power: its rating times the room in the pack, or times what is in it to the power SOC_BALANCE
        percent = self._percent(u, soc)
        return u.in_max * (100 - percent) if way < 0 else u.out_max * percent**SOC_BALANCE

    @staticmethod
    def _fill(need: float, share: dict[BatteryUnit, float], cap: dict[BatteryUnit, float], weight: dict[BatteryUnit, float]) -> dict[BatteryUnit, float]:
        # what is still needed on top of the shares, by weight; one that reaches its limit leaves the rest to the others
        share = dict(share)
        while (left := need - sum(share.values())) > 1e-6 and (open_ := [u for u in weight if cap[u] - share.get(u, 0.0) > 1e-6 and weight[u] > 0]):
            total = sum(weight[u] for u in open_)
            for u in open_:
                share[u] = min(cap[u], share.get(u, 0.0) + left * weight[u] / total)
        return share

    def entry_postrun(self, lp: LpSolver) -> None:
        d = self.distribution
        # the fleet's SoC for the chart: the units weighted by the kWh of their window
        if total := sum(u.cap for u in self._units):
            h = lp.horizon
            self._bat_soc.data[12 : 12 + h] = sum(u.cap * u.soc.dest.data[12 : 12 + h] for u in self._units) / total
        self._summarize(lp)
        self._share(lp)
        self._due = True

        # "savings_today" runs from forecast to fact: realised since midnight plus the plan's expected
        # saving over the quarters left today. At 00:00 it is a pure estimate, at 24:00 pure realisation,
        # so the accuracy of a day is its own last value against its first. The forecast walks stock and
        # basis forward the way the settlement books them, so both halves value a kWh on the same footing.
        now = self._now
        left = 0 if now is None else max(0, ((23 - now.hour) * 60 + (60 - now.minute)) // 15)
        # the expected cost of today the same way: what the cost log booked since midnight plus the plan's grid over the quarters left
        expected = cost = 0.0
        if left and lp.price_buy is not None:
            buy, sell = lp.price_buy.data, lp.price_sell.data
            gb, gs = self.grid_buy.dest.data, self.grid_sell.dest.data
            bc, bd = self._bat_charge.dest.data, self._bat_discharge.dest.data
            stock, basis = self.stock, self.basis
            for i in range(12, 12 + left):
                charge, discharge = bc[i] * 0.25, bd[i] * 0.25
                stock, basis, saving = self._walk(stock, basis, charge, discharge, min(charge, gb[i] * 0.25), min(discharge, gs[i] * 0.25), buy[i], sell[i])
                expected += saving
                cost += (gb[i] * buy[i] - gs[i] * sell[i]) * 0.25
            # the run at midnight covers the whole day: its totals are the plan this day is held against later
            if left == 96 and lp.horizon >= 96:
                kwh = lambda data: float(np.sum(data[12:108])) * 0.25
                plan = {"solar": kwh(lp.solar.data), "import": kwh(gb), "export": kwh(gs), "cost": cost}
                self.costlog.plan(str(now.date()), plan | {"load": plan["solar"] + plan["import"] + kwh(bd) - plan["export"] - kwh(bc)})
        d.entity_update("savings_today", self.savings - self.savings_midnight + expected)
        d.entity_update("cost_expected", self.costlog.days.get(str(now.date()) if now else "", {}).get("cost", 0.0) + cost)

    async def entry_apply(self, lp: LpSolver) -> None:
        if not self._due:
            return
        self._due, d = False, self.distribution
        # the plan's order per direction over AC; the distribution takes it over while optimize is on, from the next P1 tick
        if self._units:
            d.plan_rank = {True: self._rank(-1), False: self._rank(1)}
            # every battery with storage its AC setpoint for this quarter, for the individual mode; what it delivers to its off-grid socket is in it, the device takes that off on every tick
            for u in self._units:
                u.device.individual = int(1000 * (u.discharge.dest.data[12] + u.dc_out.dest.data[12] - u.charge.dest.data[12])) if u.cap else None
                if u.device.individual is not None:
                    u.device.entity_update("individual", u.device.individual)  # shown in HA, where it can also be set by hand
        if d.optimize:
            self._apply_plan_mode()
            d.order_date = 0
