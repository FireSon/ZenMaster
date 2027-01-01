import asyncio
import time
from datetime import datetime
from math import sqrt
from types import SimpleNamespace

import numpy as np
import pytest

from custom_components.zenmaster.device import DeviceState
from custom_components.zenmaster.solver.battery import AC_IN, BatteryUnit
from custom_components.zenmaster.solver.consumers.ev import ChargeMode, ElectricVehicle
from custom_components.zenmaster.solver.solver import EntryStatus, LpSolver, SolverEntry

_NOW = datetime(2026, 11, 11, 0, 0)  # midnight: departure 08:00 is 32 quarters away, slots 12..43
_AMPERE_W = 400 * sqrt(3)  # W per A on all phases, as watt_factor converts


class _Done:
    # the service call is recorded synchronously; awaiting it is a no-op
    def __await__(self):
        return iter(())


class _Hass:
    # the cable state, the charger number's unit and a pause switch that is on; every set_value written to the charger, and every switching
    def __init__(self, plugged: bool, unit: str = "A") -> None:
        self.written: list[float] = []
        entities = {"binary_sensor.plug": SimpleNamespace(state="on" if plugged else "off", attributes={}),
                    "number.charge_current": SimpleNamespace(state="0", attributes={"unit_of_measurement": unit}),
                    "switch.pause": SimpleNamespace(state="on", attributes={})}
        self.entities, self.states = entities, SimpleNamespace(get=entities.get)
        self.services = self

    def async_call(self, domain: str, service: str, data: dict, blocking: bool = False) -> _Done:
        self.written.append(data.get("value", service))
        return _Done()

    def async_create_task(self, _awaitable) -> None:
        return None


def _lp(solar: float = 0.0, buy: float = 0.30, sell: float = 0.05) -> LpSolver:
    # a solver with only what the EV plan reads: forecast, prices and empty phase loads with ample room
    lp = LpSolver(track=lambda *a, **k: None, horizon=96)
    lp.solar, lp.price_buy, lp.price_sell = (lp.data(name, unit, 2) for name, unit in (("solar", "kW"), ("price_buy", "euro"), ("price_sell", "euro")))
    lp.solar.data[:], lp.price_buy.data[:], lp.price_sell.data[:] = solar, buy, sell
    lp.l1, lp.l2, lp.l3 = (np.zeros(96) for _ in range(3))
    lp.loads = [[lp.l1, lp.l2, lp.l3], [lp.l1], [lp.l2], [lp.l3]]
    lp.limit = 10.0  # kW per phase
    lp._phase_columns = []
    return lp


def _ev(lp: LpSolver, mode: ChargeMode, soc: float = 0.5, target: float = 80.0, plugged: bool = True, unit: str = "A", name: str = "ev") -> ElectricVehicle:
    # a 60 kWh car on an 11 kW three-phase charger, configured the way the coordinator does it
    ev = ElectricVehicle()
    ev.id, ev.capacity_kwh, ev.max_power_kw, ev.ev_max_soc, ev.charge_compensation_eur_kwh = name, 60.0, 11.0, target, 0.20
    ev.departure_time, ev.connected_entity, ev.charge_power_entity = "08:00", "binary_sensor.plug", "number.charge_current"
    ev.ev_charge_mode, ev.hass, ev.entities = mode, _Hass(plugged, unit), {}
    lp.hass = ev.hass
    ev.entry_config(lp)
    lp.cost, lp.lower, lp.upper = (np.zeros(len(lp._columns) * 96) for _ in range(3))
    for column in lp._columns:
        column.init(lp)
    ev.current_soc = soc
    return ev


def _plan(ev: ElectricVehicle, lp: LpSolver) -> np.ndarray:
    # one quarter run: the plan in kW for slots 12..43
    asyncio.run(ev.entry_prerun(lp, _NOW))
    ev.entry_postrun(lp)
    asyncio.run(ev.entry_apply(lp))
    return ev.ev_power.data[12:44]


class _House(SolverEntry):
    # the grid, the sun and full batteries of 8 kWh and 2.4 kW around the car, for a whole run of the solver
    def __init__(self, solar: float = 0.0, buy: float = 0.40, sell: float = 0.10, batteries: int = 0, weight: float = 0.0, limit: float = 10.0) -> None:
        super().__init__()
        self.solar, self.buy, self.sell, self.weight, self.limit = np.full(96, solar), np.full(96, buy), np.full(96, sell), weight, limit
        self.devices = [SimpleNamespace(device_id=f"b{i}", name=f"b{i}", power_phase=0, kwh=8.0, soc=100.0, soc_min=0.0, soc_max=100.0, state=DeviceState.ACTIVE, allow_control=True, wear=0.0, tail=None,
            calibrate=lambda: 0, entities={}, power_profile={False: SimpleNamespace(power=2400), True: SimpleNamespace(power=-2400)}) for i in range(batteries)]

    def entry_config(self, lp: LpSolver) -> None:
        lp.globals["phase_limit_kw"], lp.globals["grid_weight"] = self.limit, self.weight
        lp.solar, lp.price_buy, lp.price_sell = (lp.data(name, unit) for name, unit in (("solar", "kW"), ("price_buy", "euro"), ("price_sell", "euro")))
        self.grid_buy, self.grid_sell, self.sun = lp.column(tags=("supply",)), lp.column(tags=("draw",), dest=lp.data("grid_sell", "kW")), lp.column(tags=("supply",))
        self.units = [BatteryUnit(lp, device, AC_IN) for device in self.devices]

    async def entry_prerun(self, lp: LpSolver, now: datetime) -> None:
        lp.solar.data[12:], lp.price_buy.data[12:], lp.price_sell.data[12:] = self.solar, self.buy, self.sell
        self.sun.upper[:], self.grid_buy.costs[:], self.grid_sell.costs[:] = self.solar, (self.buy + self.weight) * 0.25, -self.sell * 0.25
        for unit in self.units:
            unit.size()
            unit.prerun(96, {}, 0.0, float(self.sell.mean()))
            unit.probe.upper[:] = 0.0


def _run(house: _House, *cars: ElectricVehicle) -> list[np.ndarray]:
    # a whole run of the solver on the house and its cars, worth 0.35 per kWh: per car the plan in kW until departure
    lp = LpSolver(track=lambda *a, **k: None, horizon=96)
    lp.hass = cars[0].hass
    for car in cars:
        car.charge_compensation_eur_kwh = 0.35
    lp.init([house, *cars])
    assert asyncio.run(lp.run(_NOW)) is not None
    house.lp = lp
    return [car.ev_power.data[12:44] for car in cars]


def _price(**values) -> ElectricVehicle:
    # the 60 kWh car on Price, 18 kWh under its target
    return _ev(_lp(), ChargeMode.price, **values)


def test_maximum_charges_the_first_quarters_at_full_power_to_the_target() -> None:
    lp = _lp()
    ev = _ev(lp, ChargeMode.maximum)  # 18 kWh to go: six quarters of 2.75 kWh and a remainder of 1.5 kWh
    plan = _plan(ev, lp)
    assert plan[:6] == pytest.approx([11.0] * 6)
    assert plan[6] == pytest.approx(6.0)
    assert not plan[7:].any()


def test_a_remainder_under_the_charger_minimum_is_left_out() -> None:
    lp = _lp()
    ev = _ev(lp, ChargeMode.maximum, target=60.0)  # 6 kWh to go: two full quarters and 0.5 kWh, under the 1.05 kWh of 4.2 kW
    plan = _plan(ev, lp)
    assert plan[:2] == pytest.approx([11.0, 11.0])
    assert not plan[2:].any()


def test_a_lower_charger_minimum_takes_the_remainder() -> None:
    lp = _lp()
    ev = _ev(lp, ChargeMode.maximum, target=60.0)  # 6 kWh to go: two full quarters and 0.5 kWh
    ev.min_power_kw = 1.4
    assert _plan(ev, lp)[:3] == pytest.approx([11.0, 11.0, 2.0])


@pytest.mark.parametrize(("soc", "written"), [(0.8, ["turn_on"]), (0.5, ["turn_off", round(11000 / _AMPERE_W, 2)])])
def test_a_pause_switch_stops_the_charger_instead_of_a_power_of_zero(soc: float, written: list) -> None:
    lp = _lp()
    ev = _ev(lp, ChargeMode.maximum, soc=soc)  # at its target there is nothing to charge
    ev.pause_switch = "switch.pause"
    _plan(ev, lp)
    assert ev.hass.written == written


def _cars(lp: LpSolver, charger: str, told: tuple[bool, bool], socs: tuple[float, float] = (0.5, 0.3)) -> list[ElectricVehicle]:
    # two cars on one charger and one HA: what the charger says, which car reports itself, and one quarter run for both
    cars = [_ev(lp, ChargeMode.maximum, soc=soc, name=f"car{i}") for i, soc in enumerate(socs)]
    lp.globals["consumers"], hass = cars, lp.hass
    hass.entities["binary_sensor.plug"].state = charger
    for i, car in enumerate(cars):
        car.hass, car.car_connected_entity = hass, f"binary_sensor.car{i}"
        hass.entities[car.car_connected_entity] = SimpleNamespace(state="on" if told[i] else "off", attributes={})
    for step in ("entry_prerun", "entry_apply"):
        for car in cars:
            asyncio.run(getattr(car, step)(lp, *([_NOW] if step == "entry_prerun" else [])))
    return cars


@pytest.mark.parametrize(("charger", "told", "on_cable"), [
    ("on", (False, False), (False, True)),  # nobody reports: the emptiest car
    ("on", (True, False), (True, False)),  # the car that reports
    ("on", (True, True), (False, True)),  # both report: the emptiest of them
    ("unknown", (True, False), (True, False)),  # a charger that says nothing leaves it to the car
    ("unknown", (False, False), (False, False)),
    ("off", (True, False), (False, False)),  # the charger says the cable is out
])
def test_of_two_cars_on_one_charger_one_is_on_the_cable(charger: str, told: tuple[bool, bool], on_cable: tuple[bool, bool]) -> None:
    assert tuple(car.connected for car in _cars(_lp(), charger, told)) == on_cable


def test_a_car_without_a_state_of_charge_counts_as_empty() -> None:
    assert tuple(car.connected for car in _cars(_lp(), "on", (False, False), socs=(0.0, 0.3))) == (True, False)


def test_the_car_off_the_cable_leaves_the_shared_charger_alone() -> None:
    lp = _lp()
    _cars(lp, "on", (True, False))
    assert lp.hass.written == [round(11000 / _AMPERE_W, 2)]


def test_ready_by_reaches_its_own_target_whatever_the_price() -> None:
    lp = _lp(buy=0.50, sell=0.40)  # every quarter above the price limit of 0.20
    ev = _ev(lp, ChargeMode.ready_by)
    ev.soc_target = 50.0 + 5.5 / 60 * 100  # 5.5 kWh: two full quarters, under the upper bound of 80 %
    plan = _plan(ev, lp)
    assert plan.sum() * 0.25 == pytest.approx(5.5)


def test_an_unreadable_departure_time_plans_to_eight_in_the_morning() -> None:
    lp = _lp()
    ev = _ev(lp, ChargeMode.price)
    ev.departure_time = "unknown"
    asyncio.run(ev.entry_prerun(lp, _NOW))
    assert np.flatnonzero(ev.choice.upper[:]).tolist() == list(range(32))  # midnight to 08:00


def test_price_charges_only_under_the_price_limit() -> None:
    house = _House()
    house.buy[8:12] = 0.15  # the only quarters under the limit of 0.35
    plan = _run(house, _price())[0]
    assert plan[8:12] == pytest.approx([11.0] * 4) and np.count_nonzero(plan) == 4


@pytest.mark.parametrize(("solar", "kw"), [(2.0, 4.2), (0.5, 0.0), (6.0, 6.0)])
def test_price_tops_a_little_sun_up_to_the_minimum_only_when_the_mix_pays(solar: float, kw: float) -> None:
    # 2 kW of sun at 0.10 and 2.2 kW from the grid at 0.40 is 0.26 per kWh, with 0.5 kW it is 0.36; from 4.2 kW on the sun is enough
    house = _House()
    house.solar[8:10] = solar
    plan = _run(house, _price())[0]
    assert plan[8:10] == pytest.approx([kw] * 2) and np.count_nonzero(plan) == (2 if kw else 0)


@pytest.mark.parametrize(("later", "charges"), [(0.10, True), (0.60, False)])
def test_price_charges_from_the_batteries_unless_the_house_needs_them_more(later: float, charges: bool) -> None:
    # the grid at 0.40 is over the 0.35 of the car: only what the batteries hold can go in, unless exporting it later brings more
    house = _House(batteries=2)
    house.sell[60:80], house.buy[60:80] = later, later + 0.05
    plan = _run(house, _price())[0]
    assert plan.any() == charges
    assert not ((plan > 1e-6) & (plan < 4.2 - 1e-6)).any()


def test_price_holds_the_grid_weight_out_of_the_choice() -> None:
    # minimizing consumption the grid costs 10 more in the plan, and the car still charges under its price limit
    assert _run(_House(buy=0.25, weight=10.0), _price())[0].sum() * 0.25 == pytest.approx(18.0)


def test_two_cars_on_price_share_a_full_phase_and_leave_a_plan() -> None:
    # 6 kW for both: only one of them fits at the 4.2 kW minimum
    first, second = _run(_House(buy=0.20, limit=2.0), _price(name="a"), _price(name="b"))
    assert (first + second <= 6.0 + 1e-6).all() and (first + second).any()
    assert not any(((plan > 1e-6) & (plan < 4.2 - 1e-6)).any() for plan in (first, second))


def test_price_tells_why_it_charges() -> None:
    house, ev = _House(buy=0.25), _price()
    _run(house, ev)
    assert house.lp.reasons["ev_power"][0]["code"] == "ev_price" and house.lp.reasons["ev_power"][0]["v"]["price"] == 0.35


def test_solar_plans_only_quarters_with_enough_surplus_after_the_house_load() -> None:
    lp = _lp()
    lp.solar.data[20:24], lp.solar.data[24:28] = 6.0, 3.0  # 3 kW stays under the 4.2 kW minimum
    lp.l1[20 - 12] = 0.5  # the planned house load takes its share of the sun first
    ev = _ev(lp, ChargeMode.solar)
    plan = _plan(ev, lp)
    assert plan[20 - 12] == pytest.approx(5.5)
    assert plan[21 - 12:24 - 12] == pytest.approx([6.0] * 3)
    assert not plan[24 - 12:].any() and not plan[:20 - 12].any()


def test_unplugging_puts_the_mode_back_to_price_and_the_charger_to_zero() -> None:
    lp = _lp()
    ev = _ev(lp, ChargeMode.maximum, plugged=False)
    ev.entities["ev_charge_mode"] = SimpleNamespace(update_value=lambda value: setattr(ev, "ev_charge_mode", value))
    plan = _plan(ev, lp)
    assert ev.ev_charge_mode is ChargeMode.price
    assert not plan.any() and ev.hass.written == [0.0]


@pytest.mark.parametrize(("mode", "soc", "plugged", "status"), [
    (ChargeMode.maximum, 0.5, True, EntryStatus.running),
    (ChargeMode.price, 0.8, True, EntryStatus.ready),
    (ChargeMode.maximum, 0.5, False, EntryStatus.none),
])
def test_the_status_follows_the_plan(mode: ChargeMode, soc: float, plugged: bool, status: EntryStatus) -> None:
    lp = _lp()
    ev = _ev(lp, mode, soc=soc, plugged=plugged)
    _plan(ev, lp)
    assert ev.status is status


def test_price_is_planned_while_its_quarters_are_still_to_come() -> None:
    house, ev = _House(), _price()
    house.buy[8:12] = 0.15
    _run(house, ev)
    assert ev.status is EntryStatus.planned


def test_solar_follows_the_surplus_at_most_once_per_step_and_never_under_the_minimum() -> None:
    lp = _lp()
    ev = _ev(lp, ChargeMode.solar)
    ev.ev_power.data[12], ev._written_kw = 6.0, 6.0  # a planned quarter, the charger at 6 kW

    # 2 kW surplus on top of the 6 kW the car draws
    ev.on_surplus(2000.0)
    assert ev.hass.written == [round(8000 / _AMPERE_W, 2)]

    # within 30 s nothing is written
    ev.on_surplus(-5000.0)
    assert len(ev.hass.written) == 1

    # after the step a shortfall lowers the car, but not under 4.2 kW
    ev._stepped -= 31
    ev.on_surplus(-5000.0)
    assert ev.hass.written[-1] == round(4200 / _AMPERE_W, 2)


def test_solar_steps_on_the_mean_surplus_of_the_step() -> None:
    lp = _lp()
    ev = _ev(lp, ChargeMode.solar)
    ev.ev_power.data[12], ev._written_kw = 6.0, 6.0
    ev._stepped = time.time()  # a step just happened: the readings collect

    # 1000 W and 3000 W within the step, then the step is due: the car gets the mean of 2 kW on top
    ev.on_surplus(1000.0)
    ev._stepped -= 31
    ev.on_surplus(3000.0)
    assert ev.hass.written == [round(8000 / _AMPERE_W, 2)]


def test_only_solar_follows_the_surplus() -> None:
    lp = _lp()
    ev = _ev(lp, ChargeMode.price)
    ev.ev_power.data[12] = 6.0
    ev.on_surplus(2000.0)
    assert ev.hass.written == []


@pytest.mark.parametrize(("unit", "value"), [("A", round(4200 / _AMPERE_W, 2)), ("kW", 4.2), ("W", 4200.0)])
def test_write_converts_kw_to_the_unit_of_the_charger(unit: str, value: float) -> None:
    lp = _lp()
    ev = _ev(lp, ChargeMode.price, unit=unit)
    ev._write(4.2)  # the fake records the call at once
    assert ev.hass.written == [value]


T0 = 1_797_600_000.0  # an epoch Windows can turn into a local time

def _metered(monkeypatch, readings: list[tuple[float, float]], unit: str = "kWh", plugged: bool = True) -> ElectricVehicle:
    # a car on a charger with an energy meter; every reading is handed in at its own time
    lp = _lp()
    ev = _ev(lp, ChargeMode.price, plugged=plugged)
    ev.energy_entity, ev.connected = "sensor.meter", plugged
    for at, value in readings:
        ev.hass.entities["sensor.meter"] = SimpleNamespace(state=str(value), attributes={"unit_of_measurement": unit})
        monkeypatch.setattr(time, "time", lambda at=at: at)
        ev.on_energy(str(value))
    return ev


@pytest.mark.parametrize(("unit", "scale"), [("kWh", 1.0), ("Wh", 1000.0)])
def test_the_soc_moves_on_with_the_meter_after_a_report(monkeypatch, unit: str, scale: float) -> None:
    ev = _metered(monkeypatch, [(T0 + 1000.0, 10.0 * scale)], unit)
    ev.on_soc(50.0)
    ev.hass.entities["sensor.meter"].state = str(16.0 * scale)
    monkeypatch.setattr(time, "time", lambda: T0 + 2000.0)
    ev.on_energy(str(16.0 * scale))
    assert ev.current_soc == pytest.approx(0.5 + 6.0 * 0.9 / 60.0)


def test_a_late_report_counts_the_meter_from_when_the_car_measured(monkeypatch) -> None:
    ev = _metered(monkeypatch, [(T0 + 1000.0, 10.0), (T0 + 2000.0, 16.0), (T0 + 3000.0, 22.0)])
    ev.soc_entity = "sensor.soc"
    ev.hass.entities["sensor.soc"] = SimpleNamespace(state="0", attributes={"data_captured_at": datetime.fromtimestamp(T0 + 2000.0).astimezone().isoformat()})
    ev.on_soc(55.0)
    assert ev.current_soc == pytest.approx(0.55 + 6.0 * 0.9 / 60.0)


def test_the_meter_counts_only_while_this_car_is_on_the_cable(monkeypatch) -> None:
    ev = _metered(monkeypatch, [(T0 + 1000.0, 10.0), (T0 + 2000.0, 16.0)], plugged=False)
    ev.soc_entity = "sensor.soc"
    ev.hass.entities["sensor.soc"] = SimpleNamespace(state="0", attributes={"data_captured_at": datetime.fromtimestamp(T0 + 500.0).astimezone().isoformat()})
    ev.on_soc(40.0)
    assert ev.current_soc == pytest.approx(0.40)
