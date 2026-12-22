"""Holding the inverter back on the plan: the limit, the switch, optimize, and the calibration without the held quarters."""
import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import numpy as np
import pytest

from custom_components.zenmaster.solver import forecast as module
from custom_components.zenmaster.solver.forecast import Forecast, SolarPanel

NOW = datetime(2026, 12, 7, 12, 0, tzinfo=timezone.utc)


def _number(state: float = 11000) -> SimpleNamespace:
    return SimpleNamespace(entity_id="number.derate", state=str(state), attributes={"max": 11000, "step": 1, "unit_of_measurement": "W"})


def _switch(state: str = "on") -> SimpleNamespace:
    return SimpleNamespace(entity_id="switch.pv", state=state, attributes={})


def _apply(entities: list, plan: float, forecast: float = 4.0, fixed: float = 0.0, used: float = 0.5, optimize: bool = True, planned: bool = True, held: bool = False) -> list:
    # a forecast with one group per derate entity, a plan for this quarter, and a house that was planned at 0.5 kW and used `used` kW in the last two quarters
    f, calls = Forecast(), []
    f.solar_panels = [SolarPanel("Dak", "sensor.pv", e.entity_id) for e in entities]
    states = {e.entity_id: e for e in entities}

    async def call(domain, service, data, blocking=False):
        calls.append((service, data["entity_id"], data.get("value")))

    f.hass = SimpleNamespace(states=SimpleNamespace(get=states.get), services=SimpleNamespace(async_call=call))
    f.solar_lp = SimpleNamespace(dest=SimpleNamespace(data=np.full(24, plan)), upper=np.full(4, forecast), lower=np.full(4, fixed))
    f._planned, f._held, f._kwh = planned, held, {98: 10.0}
    d = SimpleNamespace(optimize=optimize, entities={"house_load_aggr": SimpleNamespace(state=10.0 + used / 2)})
    lp = SimpleNamespace(globals={"price_device": d}, _last_slot=100, _data=[SimpleNamespace(id="load", data=np.full(24, 0.5))], tagged=lambda tag: [])
    asyncio.run(f.entry_apply(lp))
    return calls


def test_a_plan_under_the_forecast_limits_the_number_to_the_plan_plus_the_margin() -> None:
    assert _apply([_number()], plan=2.0) == [("set_value", "number.derate", pytest.approx(2100, abs=1))]


def test_what_the_house_used_above_its_plan_comes_on_top_and_less_does_not_come_off() -> None:
    assert _apply([_number()], plan=2.0, used=1.0)[0][2] == pytest.approx(2600, abs=1)
    assert _apply([_number()], plan=2.0, used=0.1)[0][2] == pytest.approx(2100, abs=1)


def test_the_groups_that_cannot_be_held_back_are_not_in_the_limit() -> None:
    assert _apply([_number()], plan=2.0, fixed=1.5)[0][2] == pytest.approx(600, abs=1)


def test_a_plan_that_leaves_the_panels_nothing_turns_them_off() -> None:
    assert sorted(_apply([_number(), _switch()], plan=0.0)) == [("set_value", "number.derate", 0.0), ("turn_off", "switch.pv", None)]


def test_a_switch_stays_on_while_the_plan_leaves_the_panels_something() -> None:
    assert _apply([_switch()], plan=2.0) == []


def test_a_plan_at_the_forecast_or_no_plan_gives_the_panels_back() -> None:
    assert sorted(_apply([_number(500), _switch("off")], plan=4.0)) == [("set_value", "number.derate", 11000), ("turn_on", "switch.pv", None)]
    assert _apply([_number(500)], plan=2.0, planned=False) == [("set_value", "number.derate", 11000)]


def test_nothing_is_written_when_the_entity_is_there_already() -> None:
    assert _apply([_number(), _switch()], plan=4.0) == []


def test_without_optimize_only_what_was_held_back_is_released() -> None:
    assert _apply([_number(500)], plan=0.0, optimize=False) == []
    assert _apply([_number(500)], plan=0.0, optimize=False, held=True) == [("set_value", "number.derate", 11000)]


def test_the_quarters_the_inverter_was_held_back_are_found_in_its_raw_states(monkeypatch) -> None:
    # at its maximum, then an hour at 0 W, then back; the first state lies before the window
    at = lambda hours, state: SimpleNamespace(state=state, last_changed=NOW - timedelta(hours=hours))
    states = [at(300, "11000"), at(3, "0"), at(2, "11000"), at(1, "unavailable")]

    async def job(fn, *args):
        return fn(*args)

    monkeypatch.setattr(module, "get_instance", lambda hass: SimpleNamespace(async_add_executor_job=job))
    monkeypatch.setattr(module, "state_changes_during_period", lambda hass, start, end, entity, no_attributes: {entity: states})
    f = Forecast()
    f.hass = SimpleNamespace(states=SimpleNamespace(get=lambda eid: _number()))
    assert asyncio.run(f._hist_held("number.derate", NOW)) == {(NOW.date(), q) for q in range(36, 41)}
    assert asyncio.run(f._hist_held("", NOW)) == set()


def test_a_quarter_without_a_measurement_keeps_the_factor_of_the_previous_fit() -> None:
    # thirty days of direct light on three quarters: the first fit has 48 and 49 at 2 kW, the second 49 and 50 at 3 kW
    days = [NOW.date() - timedelta(days=n) for n in range(30)]
    irr = {(d, q): (1.0, 0.0) for d in days for q in (48, 49, 50)}
    first = Forecast()._fit_poa({k: 2.0 for k in irr if k[1] != 50}, irr)
    second = Forecast()._fit_poa({k: 3.0 for k in irr if k[1] != 48}, irr, first)
    assert first[0][48] == pytest.approx(2.0) and first[0][50] == 0.0
    assert second[0][48] == pytest.approx(2.0) and second[0][49] == pytest.approx(3.0)


def test_a_failed_calibration_retries_the_next_quarter(monkeypatch) -> None:
    # the irradiance history fails at the restart: a solve later in that quarter does not try again, the next quarter does and learns the panels
    calls = []

    async def irr(now):
        calls.append(now)
        return {} if len(calls) == 1 else {(NOW.date(), 48): (500.0, 100.0)}

    async def power(meter, now):
        return {}

    async def held(entity, now):
        return set()

    async def save(hass, params):
        pass

    def offline(*a, **k):
        raise module.aiohttp.ClientError("offline")

    monkeypatch.setattr(module, "async_get_clientsession", lambda hass: SimpleNamespace(get=offline))
    monkeypatch.setattr(module, "_METEO_PAUSE_S", 0)
    f = Forecast()
    f.hass, f.solar_panels, f.meters, f._meteo_quarter, f.save_params = SimpleNamespace(), [SolarPanel("Dak", "sensor.pv")], {}, 0, save
    f._hist_irr, f._hist_power, f._hist_held = irr, power, held
    lp = SimpleNamespace(horizon=8, globals={})
    for minutes in (0, 5, 15):
        asyncio.run(f.entry_prerun(lp, NOW + timedelta(minutes=minutes)))
    assert len(calls) == 2 and f._last_cal == NOW.date()


def test_a_failed_meteo_fetch_plans_on_the_last_forecast(monkeypatch, caplog) -> None:
    # Open-Meteo answers once, then gives a 503: the next quarter plans on the payload that came in, not on a week without sun
    payload = {"minutely_15": {"time": [(NOW + timedelta(minutes=15 * i)).strftime("%Y-%m-%dT%H:%M") for i in range(672)], "direct_normal_irradiance": [500.0] * 672,
                               "diffuse_radiation": [100.0] * 672, "shortwave_radiation": [400.0] * 672, "temperature_2m": [10.0] * 672, "wind_speed_10m": [3.0] * 672}}
    answers = [payload, None, None, None]

    class _Resp:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        def raise_for_status(self):
            if answers[0] is None:
                answers.pop(0)
                raise module.aiohttp.ClientError("503, message='Service Unavailable'")

        async def json(self):
            return answers.pop(0)

    monkeypatch.setattr(module, "async_get_clientsession", lambda hass: SimpleNamespace(get=lambda *a, **k: _Resp()))
    monkeypatch.setattr(module, "_METEO_PAUSE_S", 0)
    h = 8
    stored = {}

    async def save(hass, params):
        stored.update(params)

    async def load(hass):
        return dict(stored)

    def forecast() -> Forecast:
        f = Forecast()
        f.hass, f._last_cal, f._poa = SimpleNamespace(), NOW.date(), {"sensor.pv": (np.full(96, 0.002), 0.001)}
        f.solar, f.temp, f.wind, f.sun = (SimpleNamespace(data=np.zeros(7 * 96)) for _ in range(4))
        f.solar_lp, f.meters, f.save_params, f.load_params = SimpleNamespace(upper=np.zeros(h), lower=np.zeros(h)), {}, save, load
        return f

    f = forecast()
    lp = SimpleNamespace(horizon=h, globals={})
    asyncio.run(f.entry_prerun(lp, NOW))
    assert np.allclose(f.solar_lp.upper, 1.1)  # 0.002 * 500 + 0.001 * 100 kW

    # the call before the next quarter fails three times: one warning, and that quarter plans on the first answer without a call of its own
    f.solar_lp.upper[:] = 0.0
    asyncio.run(f.fetch(NOW + timedelta(minutes=14, seconds=30)))
    assert not answers and len(caplog.records) == 1
    asyncio.run(f.entry_prerun(lp, NOW + timedelta(minutes=15)))
    assert np.allclose(f.solar_lp.upper, 1.1)

    # two failures and then an answer: no warning
    answers += [None, None, payload]
    asyncio.run(f.fetch(NOW + timedelta(minutes=14, seconds=30)))
    assert not answers and len(caplog.records) == 1

    # a solve later in that quarter and a restart within it make no call: no answer is left, a call would fail on the empty list
    asyncio.run(f.entry_prerun(lp, NOW + timedelta(minutes=20)))
    f = forecast()
    asyncio.run(f.entry_prerun(lp, NOW + timedelta(minutes=25)))
    assert np.allclose(f.solar_lp.upper, 1.1)
