"""The cost log: per quarter what the grid cost, and what it would have cost without the battery and without the solar panels (ZEPHYR's method, Jan, 2026-12-06)."""

from __future__ import annotations

from datetime import datetime

from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.statistics import statistics_during_period
from homeassistant.helpers.storage import Store

from ..const import DOMAIN, stat_to_time

MONTHS = 24  # months the quarters are kept; the day totals stay (Jan, 2026-12-06)
SAVE_S = 60  # the stores are written at most this often
PLAN_DAYS = 30  # days a midnight plan is kept, as many as the history shows
FLOWS = ("import", "export", "charge", "discharge", "solar_kwh", "cost", "battery", "solar")  # what a second run in the same quarter adds
MEANS = ("buy", "sell", "stored")  # recorder flows read as the hour's mean; the rest as the change of a kWh counter
NEEDED = {"import", "export", "charge", "discharge", "buy", "sell"}  # an hour without one of these stays missing
BACKFILL = 2  # version of the backfill; a newer one rebuilds the days before the first live quarter (2: a negative counter step is no energy)


def evaluate(pools: list[float], imp: float, exp: float, chg: float, dis: float, solar_ac: float, dc: float, buy: float, sell: float, stored: float | None) -> dict[str, float]:
    """One quarter, energy in kWh at its prices: the cost as measured and the savings of the battery and of the panels; updates the pools in place."""
    # the DC panels of a pack feed its inverter first, the rest goes into the pack (Jan, 2026-12-06)
    direct = min(dc, dis)
    dc_in, out = dc - direct, dis - direct

    # without the battery its AC flows are gone and its own panels feed the house directly; without the panels the whole house comes from the grid
    net = imp - exp - chg + dis - dc
    imp_nb, exp_nb = max(net, 0.0), max(-net, 0.0)
    house = imp - exp + solar_ac - chg + dis
    cost, no_battery, no_solar = imp * buy - exp * sell, imp_nb * buy - exp_nb * sell, house * buy

    # into the pack: its DC solar, and AC charging as far as it would otherwise have been exported is solar too; solar at what it gave up
    ex = min(dc_in, exp_nb)
    ac_solar = min(chg, exp_nb - ex)
    pools[0] += dc_in + ac_solar
    pools[1] += chg - ac_solar
    pools[2] += (ex + ac_solar) * max(sell, 0.0) + (dc_in - ex) * buy
    pools[3] += (chg - ac_solar) * buy

    # out of the pack both pools go in proportion; stored solar counts as solar when it comes out (Jan, 2026-12-06)
    via = 0.0
    if out > 0 and (total := pools[0] + pools[1]) > 0:
        share = min(out, total) / total
        via = (pools[0] * buy - pools[2]) * share
        pools[:] = [v * (1 - share) for v in pools]

    # conversion losses: the pools never hold more than the pack, the solar lost in them counts against the solar
    # a pack under its soc_min reports a negative content, which holds nothing
    if stored is not None and (total := pools[0] + pools[1]) > max(stored, 0.0):
        keep = max(stored, 0.0) / total
        via -= pools[2] * (1 - keep)
        pools[:] = [v * keep for v in pools]
    return {"import": imp, "export": exp, "charge": chg, "discharge": dis, "solar_kwh": solar_ac + dc, "buy": buy, "sell": sell, "cost": cost, "battery": no_battery - cost - via, "solar": no_solar - no_battery + via}


class CostLog:
    """The quarters per month in a Store of their own; the day totals and the pools in one more. Without hass it only keeps them in memory."""

    def __init__(self) -> None:
        self.pools = [0.0, 0.0, 0.0, 0.0]  # in the fleet now: solar kWh, grid kWh, and what each cost in EUR
        self.days: dict[str, dict[str, float]] = {}  # per local date: cost, battery, solar in EUR and the quarters measured
        self.quarters: list[dict[str, float]] = []  # the quarters of the month being written
        self.plans: dict[str, dict[str, float]] = {}  # per local date: what the plan at midnight expected of that day
        self._month = ""
        self._store: Store | None = None
        self._month_store: Store | None = None
        self._loaded = False
        self.backfilled = 0  # the version of the backfill the days before the log were filled with
        self.since: int | None = None  # start of the first quarter booked live

    async def load(self, hass) -> None:
        # once: the day totals and the pools
        if self._loaded or hass is None:
            return
        self._loaded = True
        self._store = Store(hass, 1, f"{DOMAIN}.costlog")
        data = await self._store.async_load() or {}
        self.days, self.pools, self.backfilled, self.since = data.get("days", {}), data.get("pools", self.pools), int(data.get("backfilled", 0)), data.get("since")
        self.plans = data.get("plans", {})

    async def backfill(self, hass, ids: dict[str, list[str]], start: datetime, end: datetime) -> None:
        """Once: the days without any measurement in the log from the recorder's hours, priced per hour (Jan, 2026-12-06)."""
        await self.load(hass)
        if self.backfilled == BACKFILL or hass is None:
            return
        # a rebuild: the days before the first live quarter were all filled from the recorder
        first = datetime.fromtimestamp(self.since, end.tzinfo).date().isoformat() if self.since else end.date().isoformat()
        self.days = {day: totals for day, totals in self.days.items() if day >= first}
        stats = await get_instance(hass).async_add_executor_job(statistics_during_period, hass, start, end, {e for es in ids.values() for e in es}, "hour", None, {"change", "mean"})
        self.book_hours(stats, ids, start.tzinfo)
        self.backfilled = BACKFILL
        self._save()

    def book_hours(self, stats: dict[str, list[dict]], ids: dict[str, list[str]], tz) -> None:
        """Book the recorder's hours on the days the log has nothing for, with pools of their own; an hour counts as four quarters."""
        # per hour every flow: the change of its kWh counters, or the mean of a price
        hours: dict[float, dict[str, float]] = {}
        for flow, entities in ids.items():
            for entity in entities:
                for row in stats.get(entity, []):
                    if (value := row.get("mean" if flow in MEANS else "change")) is not None:
                        hour = hours.setdefault(stat_to_time(row["start"]).timestamp(), {})
                        # a counter that steps back was corrected in the recorder, it is no energy; the live booking does the same
                        hour[flow] = hour.get(flow, 0.0) + (float(value) if flow in MEANS else max(float(value), 0.0))
        logged, pools = set(self.days), [0.0, 0.0, 0.0, 0.0]
        for start in sorted(hours):
            hour, day = hours[start], datetime.fromtimestamp(start, tz).date().isoformat()
            if day in logged or not NEEDED <= hour.keys():
                continue
            # a pack's own panels picked as a solar panel are in the solar counter as well; they count once, as DC
            ac = max(0.0, hour.get("solar", 0.0) - hour.get("overlap", 0.0))
            record = evaluate(pools, hour["import"], hour["export"], hour["charge"], hour["discharge"], ac, hour.get("dc", 0.0), hour["buy"], hour["sell"], hour.get("stored"))
            self._book_day(day, record, 4)

    async def add(self, hass, moment: datetime, imp: float, exp: float, chg: float, dis: float, solar_ac: float, dc: float, buy: float, sell: float, stored: float | None) -> None:
        """Book what was measured in the quarter that starts at moment (local time)."""
        await self.load(hass)
        await self._open(hass, moment)
        record = {k: round(v, 5) for k, v in evaluate(self.pools, imp, exp, chg, dis, solar_ac, dc, buy, sell, stored).items()}

        # a second run in the same quarter adds to it; a new quarter counts as measured
        start = int(moment.timestamp())
        self.since = self.since or start
        if same := bool(self.quarters) and self.quarters[-1]["start"] == start:
            for key in FLOWS:
                self.quarters[-1][key] = round(self.quarters[-1][key] + record[key], 5)
        else:
            self.quarters.append({"start": start, **record})
        self._book_day(moment.date().isoformat(), record, 0 if same else 1)
        self._save()

    def _book_day(self, day: str, record: dict[str, float], quarters: int) -> None:
        # the money of a quarter or an hour onto its day
        totals = self.days.setdefault(day, {"cost": 0.0, "battery": 0.0, "solar": 0.0, "quarters": 0})
        for key in ("cost", "battery", "solar"):
            totals[key] = round(totals[key] + record[key], 5)
        totals["quarters"] += quarters

    def plan(self, day: str, totals: dict[str, float]) -> None:
        # the plan a day is held against later; the oldest falls off
        self.plans = dict(list(self.plans.items())[1 - PLAN_DAYS:]) | {day: totals}
        self._save()

    def _save(self) -> None:
        # the stores at most once per SAVE_S; without hass the log stays in memory
        if self._store is not None:
            self._store.async_delay_save(lambda: {"days": self.days, "plans": self.plans, "pools": self.pools, "backfilled": self.backfilled, "since": self.since}, SAVE_S)
        if self._month_store is not None:
            self._month_store.async_delay_save(lambda quarters=self.quarters: quarters, SAVE_S)

    async def _open(self, hass, moment: datetime) -> None:
        # the month of this quarter; a new month drops the one MONTHS back
        if (month := moment.strftime("%Y-%m")) == self._month:
            return
        if self._month_store is not None:
            await self._month_store.async_save(self.quarters)
        self._month, self.quarters = month, []
        if hass is None:
            return
        self._month_store = Store(hass, 1, f"{DOMAIN}.costlog_{month}")
        self.quarters = await self._month_store.async_load() or []
        year, index = divmod(moment.year * 12 + moment.month - 1 - MONTHS, 12)
        await Store(hass, 1, f"{DOMAIN}.costlog_{year:04d}-{index + 1:02d}").async_remove()
