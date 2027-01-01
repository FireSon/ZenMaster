"""An electric boiler on a switch: one block a day in the cheapest hours, and its own thermostat whenever nobody steers it."""

import asyncio
from datetime import datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from custom_components.zenmaster.solver import boiler as mod
from custom_components.zenmaster.solver.boiler import BoilerElectric
from custom_components.zenmaster.solver.solver import EntryStatus, LpSolver

from test_heating_scenarios import _Grid, _Prices

AMS = ZoneInfo("Europe/Amsterdam")


class _Hass:
    # a plug that follows its commands, unless it is lost
    def __init__(self, state: str = "on") -> None:
        self.state, self.calls, self.lost = state, [], False
        self.states = self.services = self

    def get(self, entity_id: str):
        return SimpleNamespace(state=self.state, attributes={"unit_of_measurement": "W"}) if entity_id else None

    async def async_call(self, domain: str, service: str, data: dict, blocking: bool = False) -> None:
        self.calls.append(service)
        if not self.lost:
            self.state = service.removeprefix("turn_")

    def async_create_task(self, coro) -> None:
        with_loop = asyncio.new_event_loop()
        with_loop.run_until_complete(coro)
        with_loop.close()


def _boiler(hours: float = 3.0) -> BoilerElectric:
    b = BoilerElectric()
    b.id = b.name = "boiler"
    b.boiler_switch, b.daily_duration, b.hass = "switch.boiler", hours, _Hass()
    return b


def _round(b: BoilerElectric, now: datetime, dear=lambda t: 0.30, optimize: bool = True) -> LpSolver:
    # one planning run at a moment, the price per quarter given by the clock; then what it decided goes to the plug
    lp = LpSolver(track=lambda *a, **k: None, horizon=96)
    lp.hass = None  # offline: skips calibration in entry_prerun
    lp.init([_Grid([0.1] * 96), _Prices([dear(datetime.fromtimestamp(now.timestamp() + 900 * i, now.tzinfo)) for i in range(672)]), b])
    lp.globals["optimize"] = lambda: optimize
    asyncio.run(lp.run(now))
    # outside the running loop, as the plug answers at once here
    if b._on is not None or b._steered:
        entry_apply = b.entry_apply(lp)
        with pytest.raises(StopIteration):
            entry_apply.send(None)
    return lp


def _day(b: BoilerElectric, first: datetime, quarters: int, dear=lambda t: 0.30) -> list[str]:
    # a run every quarter; the moments the plug was switched, with what
    out = []
    for i in range(quarters):
        now = datetime.fromtimestamp(first.timestamp() + 900 * i, first.tzinfo)
        b.hass.calls.clear()
        _round(b, now, dear)
        out += [f"{now:%d %H:%M} {c}" for c in b.hass.calls]
    return out


NIGHT = lambda t: 0.10 if 2 <= t.hour < 5 else 0.30


def test_it_heats_once_a_day_in_the_cheapest_hours() -> None:
    b = _boiler()
    assert _day(b, datetime(2026, 8, 30, tzinfo=AMS), 192, NIGHT) == ["30 00:00 turn_off", "30 02:00 turn_on", "30 05:00 turn_off", "31 02:00 turn_on", "31 05:00 turn_off"]


def test_a_day_with_a_clock_change_keeps_the_hours() -> None:
    for day in (datetime(2026, 3, 29, tzinfo=AMS), datetime(2026, 10, 25, tzinfo=AMS)):
        b = _boiler()
        assert _day(b, day, 100, lambda t: 0.10 if 14 <= t.hour < 17 else 0.30)[:3] == [f"{day:%d} 00:00 turn_off", f"{day:%d} 14:00 turn_on", f"{day:%d} 17:00 turn_off"]


def test_a_boiler_added_during_the_day_uses_the_rest_of_it() -> None:
    b = _boiler()
    assert _day(b, datetime(2026, 8, 30, 15, tzinfo=AMS), 36, lambda t: 0.10 if t.hour >= 20 else 0.30) == ["30 15:00 turn_off", "30 20:00 turn_on", "30 23:00 turn_off"]
    # less left than its hours: what is left, and the block of tomorrow is planned at midnight
    b = _boiler()
    assert _day(b, datetime(2026, 8, 30, 22, 30, tzinfo=AMS), 16, lambda t: 0.10 if 1 <= t.hour < 4 else 0.30) == ["31 00:00 turn_off", "31 01:00 turn_on"]


def test_a_restart_keeps_the_block() -> None:
    b = _boiler()
    _day(b, datetime(2026, 8, 30, tzinfo=AMS), 10, NIGHT)
    back = _boiler()
    back.block_at = b.block_at
    assert {f.id: f for f in BoilerElectric.CONFIG}["block_at"].hidden
    # the prices of the rest of the day are lower, the block of today stays; the plug was put on at the stop
    assert _day(back, datetime(2026, 8, 30, 3, tzinfo=AMS), 40, lambda t: 0.30 if t.hour < 8 else 0.01) == ["30 05:00 turn_off"]


def test_a_lost_command_is_sent_again() -> None:
    b = _boiler()
    b.hass.lost = True
    assert _day(b, datetime(2026, 8, 30, tzinfo=AMS), 3, NIGHT) == ["30 00:00 turn_off", "30 00:15 turn_off", "30 00:30 turn_off"]


def test_nobody_steers_the_plug_goes_on_once_and_stays_on() -> None:
    now = datetime(2026, 8, 30, 12, tzinfo=AMS)
    for change in ({"optimize": False}, {"dear": lambda t: 0.0}, {"hours": 0.0}):
        b = _boiler()
        _round(b, now, NIGHT)
        assert b.hass.state == "on" or b.hass.calls[-1] == "turn_off"
        b.hass.state = "off"
        b.hass.calls.clear()
        b.daily_duration = change.get("hours", 3.0)
        for _ in range(3):
            _round(b, now, change.get("dear", NIGHT), change.get("optimize", True))
        assert b.hass.calls == ["turn_on"], change
        # switched off by hand after that, it stays off
        b.hass.state = "off"
        _round(b, now, change.get("dear", NIGHT), change.get("optimize", True))
        assert b.hass.calls == ["turn_on"]


def test_hands_off_switches_the_plug_on() -> None:
    b = _boiler()
    b.hass.state = "off"
    b.manage = False
    assert b.hass.calls == ["turn_on"] and b.status is EntryStatus.unmanaged


def test_the_measured_day_goes_into_the_plan() -> None:
    # 2 kW and 3 kWh a day: an hour and a half of the three hours; the block itself is still three hours
    b = _boiler()
    b.kw, b.kwh = 2.0, 3.0
    lp = _round(b, datetime(2026, 8, 30, tzinfo=AMS), NIGHT)
    plan = b.data.data[12:12 + 96]
    assert plan[8:14] == pytest.approx([2.0] * 6) and plan[14:20] == pytest.approx([0.001] * 6) and not plan[20:].any() and not plan[:8].any()
    assert lp.loads[1][0][:20] == pytest.approx(plan[:20] / len(lp.loads[b.phase])), "the phase carries what it is expected to draw, once"
    assert b.status is EntryStatus.planned
    # not measured: the block shows, and weighs nothing
    b = _boiler()
    _round(b, datetime(2026, 8, 30, tzinfo=AMS), NIGHT)
    assert sum(b.data.data[12:]) == pytest.approx(0.012)


def test_the_power_and_the_day_are_learned_from_the_recorder(monkeypatch) -> None:
    # ten days of 5-minute means: 90 minutes of 2 kW a day
    def rows(days: int) -> dict:
        return {"sensor.power": [{"mean": 2000.0 if i % 288 < 18 else 0.0} for i in range(288 * days)]}

    class _Rec:
        async def async_add_executor_job(self, fn, *args):
            return fn(*args)

    monkeypatch.setattr(mod, "get_instance", lambda hass: _Rec())
    for days, expected in ((10, (2.0, 3.0)), (0, (0.0, 0.0))):
        monkeypatch.setattr(mod, "statistics_during_period", lambda *a, d=days: rows(d))
        b, saved = _boiler(), {}
        b.power_entity = "sensor.power"

        async def save(hass, params):
            saved.update(params)

        b.save_params, b.load_params = save, lambda hass: asyncio.sleep(0, saved)
        asyncio.run(b.calibrate(SimpleNamespace(hass=b.hass), datetime.now(AMS)))
        assert (b.kw, b.kwh) == expected
        b.kw = b.kwh = 0.0
        asyncio.run(b.restore(None))
        assert (b.kw, b.kwh) == expected


def test_a_full_phase_moves_the_block() -> None:
    b = _boiler(1.0)
    b.kw, b.kwh = 2.0, 2.0
    lp = LpSolver(track=lambda *a, **k: None, horizon=96)
    lp.hass = None

    class _Full(_Prices):
        async def entry_prerun(self, lp, now) -> None:
            await super().entry_prerun(lp, now)
            for load in lp.loads[0]:
                load[8:20] = 5.6

    now = datetime(2026, 8, 30, tzinfo=AMS)
    lp.init([_Grid([0.1] * 96), _Full([NIGHT(now + timedelta(minutes=15 * i)) for i in range(672)]), b])
    asyncio.run(lp.run(now))
    assert b.block_at == now.timestamp(), "the cheap hours are full, so the first of the rest"


def test_a_day_without_room_for_the_block_leaves_it_to_its_own_thermostat() -> None:
    # every quarter of the day is full: no block is placed, and the plug is not held off while waiting for one
    b = _boiler(1.0)
    b.kw, b.kwh, b.hass.state = 2.0, 2.0, "off"
    lp = LpSolver(track=lambda *a, **k: None, horizon=96)
    lp.hass = None

    class _Full(_Prices):
        async def entry_prerun(self, lp, now) -> None:
            await super().entry_prerun(lp, now)
            for load in lp.loads[0]:
                load[:] = 5.6

    now = datetime(2026, 8, 30, tzinfo=AMS)
    lp.init([_Grid([0.1] * 96), _Full([NIGHT(now + timedelta(minutes=15 * i)) for i in range(672)]), b])
    asyncio.run(lp.run(now))
    entry_apply = b.entry_apply(lp)
    with pytest.raises(StopIteration):
        entry_apply.send(None)
    assert b._on is None and b.block_at < now.timestamp() and b.hass.calls == ["turn_on"]


def test_without_a_switch_it_is_only_planned() -> None:
    b = _boiler()
    b.boiler_switch, b._temp0 = "", 50.0
    _round(b, datetime(2026, 8, 30, tzinfo=AMS), NIGHT)
    assert b.power is not None and b.hass.calls == []
