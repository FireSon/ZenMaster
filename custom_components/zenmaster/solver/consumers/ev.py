from __future__ import annotations

import time
from datetime import datetime
from enum import IntEnum

import numpy as np

from ..battery import AC_IN, WEAR_EUR
from ..solver import Action, EntryStatus, LpSolver, SolverEntry
from ...config import ConfigField
from ...consumer import HEAD, MANAGE, TAIL, ConsumerDevice
from ...const import Phase, time_to_slot, watt_factor

_STEP_S = 30  # Solar follows the surplus at most once per this many seconds
EV_EFF = 0.9  # of what the charger's meter counts, this much reaches the car's battery (Jan, 2026-12-19)
_COUNTER_S = 2 * 86400  # how long the meter readings are kept, to find the reading at the time of a late SoC report


class ChargeMode(IntEnum):
    maximum = 1  # straight to max, ignores price and solar
    ready_by = 2  # reach soc_target before departure, whatever the price
    price = 3  # opportunistic up to ev_max while it pays, no deadline
    solar = 4  # the solar surplus into the car, at least min_power_kw
    v2h = 5  # the car as house battery; not built yet, plans like price


_CHOSEN = (ChargeMode.price, ChargeMode.v2h)  # the modes the LP plans


class ElectricVehicle(SolverEntry, ConsumerDevice):
    # charge-only EV, planned while the cable is connected: Price is chosen by the LP, the other modes are placed outside it.
    # Fields without a cast are settings: entities on the device, kept by HA (see ConsumerDevice).
    CONFIG = [
        *HEAD,
        ConfigField("charge_power_entity", {"entity": {}}, cast=str, section_key="link"),
        ConfigField("soc_entity", {"entity": {}}, cast=str, required=False, section_key="link"),
        ConfigField("connected_entity", {"entity": {}}, cast=str, section_key="link"),
        ConfigField("car_connected_entity", {"entity": {}}, cast=str, required=False, section_key="link"),
        ConfigField("power_entity", {"entity": {}}, cast=str, required=False, section_key="link"),
        ConfigField("pause_switch", {"entity": {"domain": "switch"}}, cast=str, required=False, section_key="link"),
        ConfigField("energy_entity", {"entity": {"filter": [{"domain": "sensor", "device_class": "energy"}]}}, cast=str, required=False, section_key="link"),
        MANAGE,
        ConfigField("departure_time", {"time": {}}, section_key="behaviour"),
        ConfigField("ev_charge_mode", {"select": {"options": [{"value": "1", "label": "Maximum"}, {"value": "2", "label": "Ready by"}, {"value": "3", "label": "Price"}, {"value": "4", "label": "Solar"}, {"value": "5", "label": "V2H"}]}}, section_key="behaviour"),
        ConfigField("ev_max_soc", {"number": {"mode": "box", "step": 0.1}}, section_key="behaviour"),
        ConfigField("soc_target", {"number": {"mode": "box", "step": 0.1}}, section_key="behaviour"),
        ConfigField("charge_compensation_eur_kwh", {"number": {"mode": "box", "step": 0.01}}, section_key="behaviour"),
        ConfigField("capacity_kwh", {"number": {"mode": "box", "step": 0.1, "unit_of_measurement": "kWh"}}, section_key="expert"),
        ConfigField("max_power_kw", {"number": {"mode": "box", "step": 0.1, "unit_of_measurement": "kW"}}, section_key="expert"),
        ConfigField("min_power_kw", {"number": {"mode": "box", "step": 0.1, "unit_of_measurement": "kW"}}, section_key="expert"),
        *TAIL,
    ]
    # the row: the car's SoC, its departure target and its charge mode, and a button per charge mode (V2H is not built)
    TILES = ["soc_entity", "soc_target", "ev_charge_mode"]
    ACTIONS = [Action("maximum", "Maximum", "bolt"), Action("ready_by", "Ready by", "clock"), Action("price", "Price", "euro"), Action("solar", "Solar", "sun")]

    def __init__(self):
        super().__init__()
        self.id = ""
        self.charge_power_entity = ""
        self.soc_entity = ""
        self.connected_entity = ""
        self.car_connected_entity = ""
        self.pause_switch = ""
        self.energy_entity = ""  # the charger's energy meter: the SoC moves on with what it counts between two reports of the car
        self.current_soc = 0.0
        self._base: tuple[float, float] | None = None  # the last SoC the car reported (0-1) and when it measured it
        self._counter: list[tuple[float, float, bool]] = []  # the meter readings: time, kWh, and whether this car was on the cable
        self.connected = False  # the cable: read from HA each run, set from outside for a solver without HA
        self._cars: list = [self]  # the cars on this charger, this one included
        self.capacity_kwh = 0.0
        self.max_power_kw = 0.0
        self.min_power_kw = 4.2  # the wallbox cannot charge below this power (kW)
        self.ev_max_soc = 0.0
        self.soc_target = 0.0
        self.charge_compensation_eur_kwh = 0.0
        self.departure_time = ""
        self.phase = Phase.all
        self.ev_charge_mode = ChargeMode.price
        self._stepped = 0.0  # when on_surplus last wrote the charger
        self._written_kw = 0.0  # the last power written: the car's draw, since the cloud power lags
        self._surplus_sum, self._surplus_count = 0.0, 0  # the surplus readings since the last step
        self.max_kwh = 0.0  # what the car still takes up to its target

    @property
    def charge_target(self) -> float:
        # Ready by charges to its own departure target, every mode stays under the upper bound
        return min(self.soc_target, self.ev_max_soc) if self.ev_charge_mode is ChargeMode.ready_by else self.ev_max_soc

    def _write(self, kw: float):
        # the charge power in the charger's own unit (W, kW or A per phase), from the entity's unit and the car's phase
        self._written_kw = kw
        # a charger with a pause switch stops on that switch, since it refuses a power of 0; resuming only touches a paused charger
        if self.pause_switch and (kw <= 0 or ((s := self.hass.states.get(self.pause_switch)) is not None and s.state == "on")):
            switch = self.hass.services.async_call("homeassistant", "turn_on" if kw <= 0 else "turn_off", {"entity_id": self.pause_switch}, blocking=False)
            if kw <= 0:
                return switch
            self.hass.async_create_task(switch)
        factor = watt_factor(self.hass.states.get(self.charge_power_entity), self.phase)
        return self.hass.services.async_call(self.charge_power_entity.split(".")[0], "set_value", {"entity_id": self.charge_power_entity, "value": round(1000 * kw / factor, 2)}, blocking=False)

    async def command(self, hass, action: str) -> None:
        # a mode button: the charge mode select gets that mode, as if it was picked in HA
        select = self.entities["ev_charge_mode"]
        await select.async_select_option(select._options[ChargeMode[action]])

    def release(self) -> None:
        # hand the charger back: without a plan there is no limit on it, so it may charge at full power
        if self.charge_power_entity and self.hass is not None:
            self.hass.async_create_task(self._write(self.max_power_kw))

    def entry_config(self, lp: LpSolver):
        self.ev_charge_mode = ChargeMode(self.ev_charge_mode)  # accept the plain int value coming from the config
        self.ev_power = lp.data(self.id + "_power", "kW")
        # Price: what the LP charges per quarter, together no more than the car still takes; closed until plan() opens it
        self.choice = lp.column(tags=("draw",), phase=self.phase)
        lp.row_total(self.choice, hi=lambda: self.max_kwh)
        # the meter first, so the reading of now is there when the SoC is read; without a sensor the car counts as empty
        lp.track(self.energy_entity, self.on_energy, raw=True)
        lp.track(self.soc_entity, self.on_soc)
        # Solar follows the live surplus of the distribution within the quarter
        if (distribution := lp.globals.get("price_device")) is not None:
            lp.track(distribution.entities["surplus"].entity_id, self.on_surplus)
        # the charger back after its restart gets the plan of this quarter at once
        lp.track(self.charge_power_entity, lambda _state: self.hass.async_create_task(self.apply_power()), back=True)

    def on_soc(self, percent: float) -> None:
        # a report of the car: the new base, at the time the car measured it when its sensor tells (data_captured_at), else the moment HA got it
        stamp = getattr(self.hass.states.get(self.soc_entity), "attributes", {}).get("data_captured_at")
        try:
            when = datetime.fromisoformat(stamp).timestamp() if stamp else time.time()
        except (ValueError, TypeError):
            when = time.time()
        self._base = (percent / 100.0, when)  # HA reports %, we hold a 0-1 fraction
        self._estimate()

    def on_energy(self, state: str) -> None:
        # a meter reading in kWh, kept with whether this car is on the cable now
        unit = getattr(self.hass.states.get(self.energy_entity), "attributes", {}).get("unit_of_measurement")
        try:
            kwh = float(state) / (1000.0 if unit == "Wh" else 1.0)
        except ValueError:
            return
        now = time.time()
        self._counter = [r for r in self._counter if r[0] > now - _COUNTER_S] + [(now, kwh, self.connected)]
        self._estimate()

    def _estimate(self) -> None:
        # the SoC = the last report plus what the meter counted into this car since the car measured it, after the loss of charging
        if self._base is None:
            return
        soc, when = self._base
        added = sum(max(0.0, b[1] - a[1]) for a, b in zip(self._counter, self._counter[1:]) if b[0] > when and b[2])
        self.current_soc = min(1.0, soc + added * EV_EFF / self.capacity_kwh) if self.capacity_kwh else soc

    def on_surplus(self, watts: float) -> None:
        # Solar in a planned quarter: every 30 s the car takes its draw plus the mean surplus of those 30 s, at least min_power_kw
        if self.ev_charge_mode is not ChargeMode.solar or self.ev_power.data[12] <= 0 or not self.charge_power_entity:
            return
        self._surplus_sum, self._surplus_count = self._surplus_sum + watts, self._surplus_count + 1
        if time.time() - self._stepped < _STEP_S:
            return
        mean = self._surplus_sum / self._surplus_count
        self._stepped, self._surplus_sum, self._surplus_count = time.time(), 0.0, 0
        self.hass.async_create_task(self._write(max(self.min_power_kw, min(self.max_power_kw, self._written_kw + mean / 1000))))

    async def apply_power(self) -> None:
        # the planned charge power for this quarter; a car that shares its charger leaves it alone while another car is on the cable
        if not self.charge_power_entity or self.hass is None or (not self.connected and any(c.connected for c in self._cars)):
            return
        await self._write(self.ev_power.data[12])

    async def entry_prerun(self, lp: LpSolver, now: datetime) -> None:
        # the plan of this quarter starts empty, and Price gets it from the LP
        self.ev_power.data[12:] = self.choice.upper[:] = 0.0
        self.choice.dest = self.ev_power if self.ev_charge_mode in _CHOSEN else None
        # the cable as the entities show it now: no copy that can miss a change; without HA the value it was given
        if lp.hass is not None:
            self.connected = self.on_cable(lp)
        if self.connected:
            self.plan(lp, now)

    def entry_refine(self, lp: LpSolver) -> bool:
        # the wallbox cannot charge below min_power_kw: a quarter the LP gives less goes on at that minimum while it costs less than it brings, else off
        if self.choice.dest is None:
            return False
        kw, window, kwh = self.ev_power.data[12:12 + lp.horizon], slice(12, 12 + lp.horizon), self.min_power_kw * 0.25
        room = np.array([lp.phase_room(self.phase, t, kwh) for t in range(lp.horizon)]) >= kwh - 1e-6
        on = room & (kw >= self.min_power_kw - 1e-6)
        rest = (kw > 1e-6) & ~on
        # the plan's own power at the price of its source, the solar first and then the batteries; the rest up to the minimum from the grid
        buy, stored = lp.price_buy.data[window] + lp.globals.get("grid_weight", 0.0), np.append(lp.label_duals("soc")[1:], 0.0)
        solar = np.minimum(kw, np.maximum(0.0, lp.solar.data[window] - sum(lp.loads[Phase.all])))
        cost = solar * np.maximum(lp.price_sell.data[window], stored * AC_IN) + (kw - solar) * np.where(stored > 0, np.minimum(buy, stored + WEAR_EUR), buy) + (self.min_power_kw - kw) * buy
        gain = np.where(rest & room, -self.choice.costs * 4 * self.min_power_kw - cost, 0.0)
        # the best quarter first, as long as the car takes it
        fit = int((self.max_kwh - kw[on].sum() * 0.25) / kwh + 1e-6)
        on[np.argsort(-gain)[:min(fit, np.count_nonzero(gain > 0))]] = True
        self.choice.lower[:], self.choice.upper[:] = on * self.min_power_kw, on * self.max_power_kw
        lp.phase_add(self.phase, self.choice.lower)  # the next car keeps off the room this one needs
        return bool(rest.any())

    def entry_postrun(self, lp: LpSolver) -> None:
        # why each quarter the LP chose charges
        if self.choice.dest is not None:
            lp.reasons[self.ev_power.id] = [{"at": int(c), "code": f"ev_{self.ev_charge_mode.name}", "v": {"kw": round(float(self.ev_power.data[c]), 2), "price": self.charge_compensation_eur_kwh}} for c in 12 + np.flatnonzero(self.ev_power.data[12:] > 1e-6)]
        # the status from the plan: charging this quarter, later, at its target, or nothing to do
        self.status = (EntryStatus.running if self.ev_power.data[12] > 0 else EntryStatus.planned if self.ev_power.data[12:].any()
            else EntryStatus.ready if self.connected and self.current_soc >= self.charge_target / 100 else EntryStatus.none)

    def on_cable(self, lp: LpSolver) -> bool:
        # the cars on this charger: every EV with the same charge power entity, this one included
        self._cars = [c for c in lp.globals.get("consumers") or [self] if isinstance(c, ElectricVehicle) and c.charge_power_entity == self.charge_power_entity]
        state = lambda entity: s.state if (s := lp.hass.states.get(entity)) is not None else None
        # the cars that report themselves; a charger that says the cable is out decides alone, one that says nothing leaves it to the cars
        told = [c for c in self._cars if state(c.car_connected_entity) == "on"]
        if (charger := state(self.connected_entity)) == "off" or not (told or charger == "on"):
            return False
        # of the cars that report, or of all when none does, the emptiest is on the cable
        return min(told or self._cars, key=lambda c: c.current_soc) is self

    async def entry_apply(self, lp: LpSolver) -> None:
        # a mode holds for one session: back to the default once the cable is out
        if not self.connected:
            self.entity_update("ev_charge_mode", ChargeMode.price)
        # every quarter the charger gets the plan of this quarter, also 0 (or its pause) when there is nothing to charge
        await self.apply_power()

    def plan(self, lp: LpSolver, now: datetime) -> None:
        # the charge power per quarter until departure, as far as the car still takes it
        max_kwh = self.max_kwh = max(0.0, (self.charge_target / 100 - self.current_soc) * self.capacity_kwh)  # the target in %, current_soc a 0-1 fraction
        if max_kwh <= 0.0:
            return

        now_slot = (now.hour * 60 + now.minute) // 15
        # the quarters until departure; 08:00 when the time is not readable (Jan, 2026-12-26)
        slots_until_departure = ((32 if (slot := time_to_slot(self.departure_time)) is None else slot) - now_slot) % 96 or 96

        # Price: the LP weighs a kWh in the car, worth the compensation, against the sun, the grid and the batteries; the grid weight is not the car's
        if self.ev_charge_mode in _CHOSEN:
            self.choice.upper[:slots_until_departure] = self.max_power_kw
            self.choice.costs[:] = -(self.charge_compensation_eur_kwh + lp.globals.get("grid_weight", 0.0)) * 0.25
            return

        # the solar left after the planned house load per quarter (kW), index 0 = slot 12
        surplus = [max(0.0, lp.solar.data[c] - sum(load[c - 12] for load in lp.loads[Phase.all])) for c in range(12, 12 + slots_until_departure)]

        # why each planned quarter charges what it does, for the explanation
        reasons = lp.reasons.setdefault(self.ev_power.id, [])
        if self.ev_charge_mode in (ChargeMode.maximum, ChargeMode.solar):
            for c in range(12, 12 + slots_until_departure):
                # Maximum takes the full charger power, Solar only the solar surplus of the quarter
                cap = self.max_power_kw if self.ev_charge_mode is ChargeMode.maximum else min(self.max_power_kw, surplus[c - 12])
                # wallbox cannot modulate below min_power_kw: a quarter or remainder under it is left out
                if max_kwh > 0 and (kwh := lp.phase_room(self.phase, c - 12, (want := min(max_kwh, cap * 0.25)))) >= self.min_power_kw * 0.25:
                    max_kwh -= kwh
                    self.ev_power.data[c] = kwh * 4
                    reasons.append({"at": c, "code": f"ev_{self.ev_charge_mode.name}", "v": {"kw": round(kwh * 4, 2), "cut": "phase" if kwh < want - 1e-6 else ""}})
        else:
            max_kw = self.max_power_kw * 0.25

            def priced(i, sell, buy):
                # the solar surplus, kW -> kWh for this quarter
                solar = surplus[i - 12] * 0.25
                kwh = lp.phase_room(self.phase, i - 12, max_kw)

                # wallbox cannot modulate below min_power_kw
                if kwh < self.min_power_kw * 0.25:
                    return 0.0, buy, ""
                grid = max(0.0, kwh - solar)
                price = ((kwh - grid) * sell + grid * buy) / kwh if kwh > 0 else buy
                # what held it under the charger power: a full phase
                return kwh, price, "phase" if kwh < max_kw - 1e-6 else ""

            costs = [(i, priced(i, lp.price_sell.data[i], lp.price_buy.data[i])) for i in range(12, 12 + slots_until_departure)]
            for rank, (i, (kwh, price, cut)) in enumerate(sorted(costs, key=lambda t: t[1][1]), 1):
                # wallbox cannot modulate below min_power_kw: a remainder under it is left out
                if max_kwh > 0 and (kwh := min(max_kwh, kwh)) >= self.min_power_kw * 0.25:
                    self.ev_power.data[i] = kwh * 4
                    max_kwh -= kwh
                    reasons.append({"at": i, "code": f"ev_{self.ev_charge_mode.name}", "v": {"kw": round(kwh * 4, 2), "price": round(float(price), 4), "rank": rank, "of": len(costs), "cut": cut}})

        lp.phase_add(self.phase, self.ev_power.data[12:108], 0, slots_until_departure)
