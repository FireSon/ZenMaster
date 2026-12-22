from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import aiohttp
import numpy as np
from aiohttp import ClientTimeout
from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.history import state_changes_during_period
from homeassistant.components.recorder.statistics import statistics_during_period
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .solver import LpSolver, SolverEntry
from ..config import ConfigField
from ..const import OPEN_METEO_MODEL, OPEN_METEO_URL, stat_to_time, watt_factor

_LOGGER = logging.getLogger(__name__)
_HTTP_TIMEOUT = ClientTimeout(total=15)
_METEO_TRIES = 3  # attempts per Open-Meteo call before it counts as failed (Jan, 2026-12-22)
_METEO_PAUSE_S = 5  # between two attempts (Jan, 2026-12-22)
_CAL_DAYS = 10  # calibration window: days of history used to learn the POA factor
_MARGIN_KW = 0.1  # room above the plan for an inverter that is held back (Jan, 2026-12-07)
_EPS_KW = 0.01  # below this the plan and the forecast count as equal


@dataclass
class SolarPanel:
    name: str
    power_entity: str = ""  # live power + the meter the POA factor is learned on
    derate_entity: str = ""  # number or switch that holds the inverter back; empty = cannot curtail

    CONFIG = [
        ConfigField("name", {"text": {}}, cast=str, is_key=True),
        ConfigField("power_entity", {"entity": {}}, cast=str, required=False),
        ConfigField("derate_entity", {"entity": {}}, cast=str, required=False),
    ]


class Forecast(SolverEntry):
    # Solar forecast per production meter via a learned POA factor: power ~ a[quarter]*dni + C*dhi,
    # calibrated on the last 10 days. a is per quarter-of-day (direct term), C is global (diffuse term).
    # A meter without history yields nothing.
    def __init__(self, config=None, hass=None):
        super().__init__()
        config = config or {}
        self.hass = hass  # needed for recorder history; None offline -> no calibration
        self.lat = hass.config.latitude if hass else config.get("latitude", 0.0)
        self.lon = hass.config.longitude if hass else config.get("longitude", 0.0)
        self.solar_panels = [SolarPanel(name=p.get("name", ""), power_entity=p.get("power_entity", ""), derate_entity=p.get("derate_entity", "")) for p in config.get("solar_panels", [])]
        self._poa = {}  # power_entity -> (a: np.ndarray[96] direct coeff per quarter, C: float diffuse coeff)
        self._last_cal = None  # date of the last calibration
        self._cal_quarter = None  # the quarter of the last calibration attempt
        self._planned = False  # the last run gave a plan; entry_apply holds the panels back on it
        self._held = False  # the panels are held back right now
        self._kwh: dict[int, float] = {}  # the house load counter at the first run of the last quarters, by slot
        self._m15 = None  # the last Open-Meteo payload that came in; a failed fetch plans on it
        self._meteo_quarter = None  # the quarter the last Open-Meteo call was for, None until the stored one is read

    def entry_config(self, lp: LpSolver):
        # publish location on the shared blackboard so other entries (e.g. Heating.calibrate) can fetch weather
        lp.globals["latitude"] = self.lat
        lp.globals["longitude"] = self.lon

        # Solver columns; hi=0 so a failed meteo fetch means "no solar", not an unbounded free supply; the tiny gain keeps the panels on at a price of exactly zero
        self.solar_lp = lp.column(cost=-1e-6, hi=0.0, tags=("supply",), dest=lp.data("solar_plan", "kW"))
        # the panels of a battery feed that battery in the LP, not the house: their forecast per meter, kW per quarter
        self.meters: dict[str, np.ndarray] = {}
        lp.globals["solar_meters"] = self.meters
        lp.globals["solar_entities"] = [p.power_entity for p in self.solar_panels if p.power_entity]  # the house's sun gain calibrates on these

        # Forecast buffers the solver reads (7-day horizon, 15-min slots).
        self.solar = lp.solar = lp.data("solar", "kW", 7, source="meteo")
        self.temp = lp.temp = lp.data("temp", "C", 7, source="meteo")
        self.wind = lp.wind = lp.data("wind", "m/s", 7, source="meteo")
        self.sun = lp.sun = lp.data("sun", "W/m2", 7, source="meteo")  # global irradiance, the solar gain of the house

    async def entry_prerun(self, lp: LpSolver, now: datetime):
        # without HA nothing is fetched: the sun bound follows from the series and the meters it was given
        if self.hass is None:
            self.solar_lp.upper[:] = self.solar.data[12:12 + lp.horizon] - sum(self.meters.values())
            return
        # Recalibrate the POA once a day; blocking on cold start (first solve needs it), background after.
        # at most one attempt per quarter: a failed fetch, at a restart for example, retries the next quarter instead of tomorrow
        today = now.astimezone(timezone.utc).date()
        if today != self._last_cal and (quarter := int(now.timestamp()) // 900) != self._cal_quarter:
            self._cal_quarter = quarter
            if self._poa and self.hass is not None:
                self.hass.async_create_task(self.calibrate(now))
            else:
                await self.calibrate(now)

        # the meters of a battery's own panels, every meter not on the house's AC side, start at zero so a failed fetch means no solar there either;
        # without the AC list every meter counts as house solar, as before
        ac = lp.globals.get("solar_ac")
        self.meters.clear()
        for meter in self._poa:
            if ac is not None and meter not in ac:
                self.meters[meter] = np.zeros(lp.horizon)
        # the house panels that cannot be held back: the plan never goes under their forecast
        fixed = {p.power_entity for p in self.solar_panels if not p.derate_entity and p.power_entity in self._poa} - self.meters.keys()

        # the quarter of the last call and its payload survive a restart, so a restart within the quarter plans on that payload
        if self._meteo_quarter is None:
            stored = await self.load_params(self.hass)
            self._meteo_quarter, self._m15 = stored.get("quarter", 0), self._m15 or stored.get("m15")
        # the coordinator fetches before the quarter; only a quarter without that call, at a start for example, fetches here
        if int(now.timestamp()) // 900 > self._meteo_quarter:
            await self.fetch(now)
        # fill the buffers from 'now' forward
        if self._m15 is None:
            return
        m15 = self._m15

        # offset = index of 'now' in the payload, so buffer slot s maps to payload index offset+s.
        start = datetime.fromisoformat(m15["time"][0]).replace(tzinfo=timezone.utc)
        offset = int((now.astimezone(timezone.utc) - start).total_seconds() // 900)  # 900s = 15 min
        for t in range(self.solar.data.size - 12):
            s = 12 + t
            i = offset + t
            if i >= len(m15["time"]) or m15["direct_normal_irradiance"][i] is None or m15["temperature_2m"][i] is None:
                break
            self.temp.data[s] = m15["temperature_2m"][i]
            self.wind.data[s] = m15["wind_speed_10m"][i]
            self.sun.data[s] = m15["shortwave_radiation"][i]
            # Solar = sum over meters of the learned POA factor applied to this slot's irradiance.
            dni = m15["direct_normal_irradiance"][i]
            dhi = m15["diffuse_radiation"][i]
            tu = (now + timedelta(minutes=15 * t)).astimezone(timezone.utc)
            q = tu.hour * 4 + tu.minute // 15  # quarter-of-day (UTC), index into the learned a[]
            per = {meter: max(0.0, a[q] * dni + C * dhi) for meter, (a, C) in self._poa.items()}
            self.solar.data[s] = sum(per.values())

            # Set the LpColumn cost; a battery's own panels go to that battery, only the rest is free supply on the house
            if t < lp.horizon:
                for meter, series in self.meters.items():
                    series[t] = per[meter]
                self.solar_lp.upper[t] = self.solar.data[s] - sum(per[meter] for meter in self.meters)
                self.solar_lp.lower[t] = sum(per[meter] for meter in fixed)

    async def fetch(self, now: datetime) -> None:
        # the Open-Meteo 15-min forecast (7 days), once per quarter also after a failure; a call in the last minute is for the next quarter
        self._meteo_quarter = quarter = int(now.timestamp() + 60) // 900
        params = {
            "latitude": self.lat,
            "longitude": self.lon,
            "models": OPEN_METEO_MODEL,
            "minutely_15": "direct_normal_irradiance,diffuse_radiation,shortwave_radiation,temperature_2m,wind_speed_10m",
            "wind_speed_unit": "ms",
            "timezone": "UTC",
            "forecast_minutely_15": 672,
        }
        session = async_get_clientsession(self.hass)  # HA's shared session, never closed here
        for attempt in range(1, _METEO_TRIES + 1):
            try:
                async with session.get(OPEN_METEO_URL, params=params, timeout=_HTTP_TIMEOUT) as resp:
                    resp.raise_for_status()
                    self._m15 = (await resp.json())["minutely_15"]
                break
            except (aiohttp.ClientError, asyncio.TimeoutError, KeyError) as err:
                # an outage at Open-Meteo keeps the last forecast, else the plan sees a week without sun
                if attempt == _METEO_TRIES:
                    _LOGGER.warning("Open-Meteo failed %d times: %s%s", attempt, err, ", planning on the last forecast" if self._m15 else "")
                else:
                    await asyncio.sleep(_METEO_PAUSE_S)
        await self.save_params(self.hass, {"quarter": quarter, "m15": self._m15})

    def entry_postrun(self, lp: LpSolver):
        self._planned = True

    def entry_postfail(self, lp: LpSolver):
        self._planned = False

    async def entry_apply(self, lp: LpSolver):
        # the house load counter at the first run of each quarter, the last two quarters kept
        d, slot = lp.globals.get("price_device"), lp._last_slot
        if d is None or (kwh := getattr(d.entities.get("house_load_aggr"), "state", None)) is None:
            return
        self._kwh = {s: v for s, v in self._kwh.items() if s >= slot - 2}
        self._kwh.setdefault(slot, float(kwh))

        # held back only under optimize, on a plan under the forecast and with two measured quarters: the plan of the panels that can be held back,
        # plus what the house used above its plan in those quarters, plus the margin; a plan that leaves them nothing turns them off
        limit, plan = None, self.solar_lp.dest.data[12]
        if d.optimize and self._planned and slot - 2 in self._kwh and self.solar_lp.upper[0] - plan > _EPS_KW:
            # the house as planned in those quarters: its fixed load plus the heat stores the LP placed
            planned = sum(sd.data[10:12].sum() for sd in lp._data if sd.id == "load") + sum(c.dest.data[10:12].sum() for c in lp.tagged("draw") if c.dest is not None and c.dest.id.endswith("_power"))
            over = max(0.0, (self._kwh[slot] - self._kwh[slot - 2]) * 2 - planned / 2)
            limit = 1000 * (room + over + _MARGIN_KW) if (room := plan - self.solar_lp.lower[0]) > _EPS_KW else 0.0
        # without optimize the entities are the user's: only what was held back is released, once
        if limit is None and not (d.optimize or self._held):
            return
        self._held = limit is not None

        # every derate entity that is not there yet: a number to its share of the limit by its maximum, in its own unit and step; a switch only off at a limit of zero
        states = [st for eid in {p.derate_entity for p in self.solar_panels if p.derate_entity} if (st := self.hass.states.get(eid)) and st.state not in ("unknown", "unavailable")]
        total = sum(st.attributes["max"] * watt_factor(st) for st in states if "max" in st.attributes)
        for st in states:
            if (top := st.attributes.get("max")) is None:
                if st.state != (want := "off" if limit == 0 else "on"):
                    await self.hass.services.async_call("homeassistant", f"turn_{want}", {"entity_id": st.entity_id}, blocking=False)
            elif float(st.state) != (value := top if limit is None else min(top, limit * top / total // (step := st.attributes.get("step", 1)) * step)):
                await self.hass.services.async_call(st.entity_id.split(".")[0], "set_value", {"entity_id": st.entity_id, "value": value}, blocking=False)

    async def calibrate(self, now):
        # Called daily: learn the POA per production meter from the last 10 days, without the quarters its inverter was held back. No history -> meter dropped.
        irr = await self._hist_irr(now)
        if not irr:
            return
        # the day counts once the irradiance came in; until then entry_prerun retries once per quarter
        self._last_cal = now.astimezone(timezone.utc).date()
        poa = {}
        for meter, derate in {p.power_entity: p.derate_entity for p in self.solar_panels if p.power_entity}.items():
            power, held = await self._hist_power(meter, now), await self._hist_held(derate, now)
            fit = self._fit_poa({k: v for k, v in power.items() if k not in held}, irr, self._poa.get(meter))
            if fit is not None:
                poa[meter] = fit
        self._poa = poa
        _LOGGER.info("solar POA calibrated for %d meter(s)", len(poa))

    async def _hist_held(self, entity, now):
        # the quarters in which the inverter was held back, from the raw states: a number under its maximum, a switch off
        if not entity or self.hass is None or (live := self.hass.states.get(entity)) is None:
            return set()
        start, top, held = now - timedelta(days=_CAL_DAYS), live.attributes.get("max"), set()
        states = (await get_instance(self.hass).async_add_executor_job(state_changes_during_period, self.hass, start, now, entity, True)).get(entity, [])
        for s, until in zip(states, [*(x.last_changed for x in states[1:]), now]):
            try:
                low = s.state == "off" if top is None else float(s.state) < top
            except ValueError:
                continue
            if low:
                quarters = (datetime.fromtimestamp(900 * k, timezone.utc) for k in range(int(max(s.last_changed, start).timestamp()) // 900, int(until.timestamp()) // 900 + 1))
                held.update((t.date(), t.hour * 4 + t.minute // 15) for t in quarters)
        return held

    async def _hist_irr(self, now):
        # dni/dhi per quarter for the last 10 days (the Open-Meteo forecast API also serves the recent past).
        params = {
            "latitude": self.lat,
            "longitude": self.lon,
            "models": OPEN_METEO_MODEL,
            "minutely_15": "direct_normal_irradiance,diffuse_radiation",
            "timezone": "UTC",
            "start_date": (now - timedelta(days=_CAL_DAYS)).date().isoformat(),
            "end_date": now.date().isoformat(),
        }
        try:
            session = async_get_clientsession(self.hass)  # HA's shared session, never closed here
            async with session.get(OPEN_METEO_URL,params=params, timeout=ClientTimeout(total=40)) as resp:
                resp.raise_for_status()
                b = (await resp.json())["minutely_15"]
        except (aiohttp.ClientError, asyncio.TimeoutError, KeyError) as err:
            _LOGGER.warning("calibrate irr fetch: %s", err)
            return {}
        out = {}
        for t, dni, dhi in zip(b["time"], b["direct_normal_irradiance"], b["diffuse_radiation"]):
            if dni is None or dhi is None:
                continue
            dt = datetime.fromisoformat(t).replace(tzinfo=timezone.utc)
            out[(dt.date(), dt.hour * 4 + dt.minute // 15)] = (dni, dhi)
        return out

    async def _hist_power(self, meter, now):
        # Measured power (kW) per quarter from the recorder (5-min mean) over the last 10 days.
        if self.hass is None:
            return {}

        stats = await get_instance(self.hass).async_add_executor_job(statistics_during_period, self.hass, now - timedelta(days=_CAL_DAYS), now, {meter}, "5minute", None, {"mean"})
        # Average the (up to 3) 5-min means per quarter, then convert to kW.
        acc = {}
        for row in stats.get(meter, []):
            mean = row.get("mean")
            if mean is None:
                continue
            dt = stat_to_time(row.get("start"))
            a = acc.setdefault((dt.date(), dt.hour * 4 + dt.minute // 15), [0.0, 0])
            a[0] += mean
            a[1] += 1
        factor = watt_factor(self.hass.states.get(meter)) / 1000.0  # the meter's own unit to kW
        return {k: v[0] / v[1] * factor for k, v in acc.items() if v[1]}

    def _fit_poa(self, power, irr, prev=None):
        # Joint least-squares fit: power ~ a[quarter]*dni + C*dhi (C shared/global). None if too little overlap.
        # A quarter of the day without a measurement keeps the factor of the previous fit.
        rows = []
        y = []
        for (d, q), (dni, dhi) in irr.items():
            p = power.get((d, q))
            if p is None or dni + dhi <= 0:
                continue
            rows.append((q, dni, dhi))
            y.append(p)
        if len(rows) < 50:
            return None
        # Design matrix: one dni column per quarter (direct, time-varying) + one shared dhi column (diffuse).
        used = sorted({q for q, _, _ in rows})
        idx = {q: i for i, q in enumerate(used)}
        A = np.zeros((len(rows), len(used) + 1))
        for r, (q, dni, dhi) in enumerate(rows):
            A[r, idx[q]] = dni
            A[r, -1] = dhi
        coef = np.linalg.lstsq(A, np.array(y), rcond=None)[0]
        a = np.zeros(96) if prev is None else prev[0].copy()
        for q in used:
            a[q] = coef[idx[q]]
        return a, float(coef[-1])
