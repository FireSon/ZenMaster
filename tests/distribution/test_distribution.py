"""Distribution unit tests: fleet dispatch over contract fakes with simulated time."""

import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace

import numpy as np
import pytest

from conftest import fake_hass
import custom_components.zenmaster.distribution as distribution_module
from custom_components.zenmaster.binary_sensor import HaBinarySensor
from custom_components.zenmaster.const import DistributionMode, Phase
from custom_components.zenmaster.device import DeviceState, DistributionDevice, ProfileCharge, ProfileDischarge
from custom_components.zenmaster.distribution import Distribution
from custom_components.zenmaster.number import HaNumber
from custom_components.zenmaster.select import HaSelect
from custom_components.zenmaster.solver.battery import AC_IN, DistributionEntry
from custom_components.zenmaster.solver.solver import LpSolver, SolverEntry
from custom_components.zenmaster.switch import HaSwitch
from custom_components.zenmaster.sensor import HaSensor

for cls in (HaSensor, HaNumber, HaBinarySensor, HaSelect, HaSwitch):
    cls.add = staticmethod(lambda *a, **k: None)  # no HA platform in tests


class FakeDevice(DistributionDevice):
    # contract fake: stores the clamped command, returns the current power_actual
    def __init__(self, device_id: str, soc: float, power: int = 2400, kwh: float = 10.0) -> None:
        super().__init__(fake_hass(), device_id, [ProfileDischarge(power), ProfileCharge(-power)])
        self.soc = soc
        self.kwh = self.kwh = kwh
        self.state = DeviceState.ACTIVE  # under our control; EXTERNAL is excluded from the order
        self.heard: DistributionMode | None = None  # the fleet mode of the last power call

    def power(self, watts: int, mode: DistributionMode) -> int:
        self.power_setpoint = max(self.power_profile[1].power, min(self.power_profile[0].power, int(watts)))
        self.heard = mode
        return self.power_actual

    def power_off(self) -> None:
        self.power_setpoint = 0
        self.state = DeviceState.EXTERNAL


def make_distribution(devices: list[FakeDevice], mode: DistributionMode = DistributionMode.SMART) -> Distribution:
    hass = fake_hass()
    dist = Distribution(hass, "entry")
    dist.solver_entry = DistributionEntry(dist)  # the plan side of the fleet, wired the way the coordinator does it
    dist.devices = list(devices)
    dist.wear_date = float("inf")
    dist.mode = mode
    for e in dist.entities.values():
        e.hass = None
    return dist


def tick(dist: Distribution, demand: int, now: float) -> None:
    # one live tick: P1 shows what the fleet does not yet cover, then every device follows its setpoint perfectly
    p1 = demand - sum(d.power_actual for d in dist.devices)
    asyncio.run(dist._process_p1(int(p1), dist.power, now))
    for d in dist.devices:
        d.power_actual = d.power_setpoint


def run(dist: Distribution, demand: int, start: float, ticks: int) -> float:
    now = start
    for _ in range(ticks):
        now += 1.0
        tick(dist, demand, now)
    return now


def test_the_restored_optimize_switch_reaches_the_flag() -> None:
    dist = make_distribution([FakeDevice("a", 50.0)])
    switch = dist.entities["optimize"]
    dist.device_load({switch.internal_integration_suggested_object_id: "on"})
    assert dist.optimize is True, "the switch hangs on this device, so its restored state must land on the flag entry_postrun reads"


def test_single_device_takes_the_demand() -> None:
    d1, d2 = FakeDevice("d1", 60.0), FakeDevice("d2", 30.0)
    dist = make_distribution([d1, d2])
    run(dist, 500, 1000.0, 10)
    assert 480 <= d1.power_setpoint <= 500  # highest SoC leads the discharge order
    assert d2.power_setpoint == 0


def test_a_self_regulating_device_is_not_counted_as_fleet_output() -> None:
    steered, external = FakeDevice("steered", 60.0), FakeDevice("external", 60.0)
    external.state = DeviceState.EXTERNAL  # regulates itself, so its power is already in the meter reading
    dist = make_distribution([steered, external])
    now = 1000.0
    for _ in range(15):
        now += 1.0
        external.power_actual = 500  # keeps delivering on its own decision
        asyncio.run(dist._process_p1(int(800 - steered.power_actual - external.power_actual), dist.power, now))
        steered.power_actual = steered.power_setpoint
    assert 280 <= steered.power_setpoint <= 300, "the steered device covers only what the meter still shows, not the external 500 W as well"
    assert external.power_setpoint == 0, "an external device gets no command"


@pytest.mark.parametrize(("smart_mode", "grid_in", "home_out", "grid_off_power", "share"), [
    (0, 1021, 0, 1008, 0),  # idle: the socket runs through the grid side
    (1, 0, 0, 1072, 0),  # idle: the battery feeds the socket, P1 does not see it
    (0, 1258, 0, 1059, -199),  # charging 200
    (1, 200, 0, 1065, -200),
    (0, 860, 0, 1061, 201),  # discharging 200: the house gets nothing, the grid side carries the socket less the battery
    (1, 0, 199, 1075, 199),
    (0, 0, 300, -300, 0),  # a micro inverter feeds 300 W in through the socket, out through the grid side
    (1, 0, 0, -300, 0),  # the same feed-in with smartMode 1 goes into the battery, the grid side stays at the setpoint
])
def test_the_off_grid_socket_counts_by_smart_mode(smart_mode: int, grid_in: int, home_out: int, grid_off_power: int, share: int) -> None:
    # measured on a SolarFlow 2400 AC with about 1060 W on its socket: the fleet counts the battery's share in the house, the device's own rounding aside
    d = FakeDevice("d", 50.0)
    d.power_actual, d.grid_off_power, d.smart_mode = home_out - grid_in, grid_off_power, smart_mode
    dist = make_distribution([d])
    assert abs(dist.update_telemetry(0) - share) <= 15


def test_deadband_does_not_dispatch() -> None:
    d1 = FakeDevice("d1", 60.0)
    dist = make_distribution([d1])
    run(dist, 10, 1000.0, 5)
    assert d1.power_setpoint == 0


def test_dead_zone_drives_the_fleet_to_zero() -> None:
    d1 = FakeDevice("d1", 60.0)
    dist = make_distribution([d1])
    run(dist, 500, 1000.0, 10)
    assert d1.power_setpoint > 400
    run(dist, 30, 1010.0, 20)  # inside +/-RANGE_MIN: setpoint 0 in the current direction
    assert d1.power_setpoint == 0
    assert dist.charging is False


def test_off_mode_does_not_dispatch() -> None:
    d1 = FakeDevice("d1", 60.0)
    dist = make_distribution([d1], DistributionMode.OFF)
    run(dist, 2000, 1000.0, 5)
    assert d1.power_setpoint == 0


def test_mode_off_releases_all_devices() -> None:
    d1 = FakeDevice("d1", 60.0)
    dist = make_distribution([d1])
    run(dist, 500, 1000.0, 5)
    assert d1.power_setpoint > 0
    asyncio.run(dist.update_mode(SimpleNamespace(value=0), None))
    assert d1.power_setpoint == 0 and d1.state == DeviceState.EXTERNAL


def test_manual_mode_uses_fixed_setpoint() -> None:
    d1 = FakeDevice("d1", 60.0)
    dist = make_distribution([d1], DistributionMode.MANUAL)
    dist.manual_power = 700
    run(dist, 100, 1000.0, 10)
    assert 650 <= d1.power_setpoint <= 700


def test_mode_clamp_discharge_only() -> None:
    d1 = FakeDevice("d1", 60.0)
    dist = make_distribution([d1], DistributionMode.SMART_DISCHARGING)
    run(dist, -1500, 1000.0, 10)  # export: a discharge-only fleet must not charge
    assert d1.power_setpoint == 0


def test_mode_clamp_charge_only() -> None:
    d1 = FakeDevice("d1", 60.0)
    dist = make_distribution([d1], DistributionMode.SMART_CHARGING)
    run(dist, 1500, 1000.0, 10)  # import: a charge-only fleet must not discharge
    assert d1.power_setpoint == 0


def test_discharge_prefers_fuller() -> None:
    full, empty = FakeDevice("full", 90.0), FakeDevice("empty", 20.0)
    dist = make_distribution([empty, full])
    run(dist, 600, 1000.0, 10)  # inside the zone of one device, so the order decides alone
    assert full.power_setpoint > 0
    assert empty.power_setpoint == 0


class PhaseDevice(FakeDevice):
    # a device with the entities the detection reads: its phase select and its home in/output
    def entity_create(self) -> None:
        from custom_components.zenmaster.const import PhaseModi

        HaSelect(self, "power_phase", PhaseModi)
        HaSensor(self, "home_output", uom="W")
        HaSensor(self, "home_input", uom="W")
        for key in ("home_output", "home_input"):
            self.entities[key].entity_id = f"sensor.{self.device_id}_{key}"


def phase_fleet(monkeypatch, jumps: dict[str, list[tuple[float, float]]]) -> tuple[Distribution, PhaseDevice, PhaseDevice]:  # noqa: ANN001
    # two devices on a three-phase meter; the recorder is replaced by the given jumps
    d1, d2 = PhaseDevice("d1", 60.0), PhaseDevice("d2", 60.0)
    dist = make_distribution([d1, d2], DistributionMode.MANUAL)
    dist.p1_entities = [[], [("sensor.l1", 1.0)], [("sensor.l2", 1.0)], [("sensor.l3", 1.0)]]
    dist.solar_panels = []

    class Recorder:
        async def async_add_executor_job(self, fn, *args):
            return fn(*args)  # the matching runs inline instead of on the recorder's thread

    monkeypatch.setattr(distribution_module, "get_instance", lambda hass: Recorder())
    monkeypatch.setattr(dist, "read_jumps", lambda ids: {eid: sorted(jumps.get(eid, [])) for eid in ids})
    return dist, d1, d2


def test_phase_detection_matches_jumps_and_clears_the_second_device_in_the_next_round(monkeypatch) -> None:  # noqa: ANN001
    # d1 steps alone twelve times and L2 follows one to one; d2 only ever steps together with d1, so it is
    # blocked in the first round and read in the second, with d1's jump given back to L2
    jumps: dict[str, list[tuple[float, float]]] = {"sensor.d1_home_output": [], "sensor.d2_home_output": [], "sensor.l2": [], "sensor.l3": []}
    for k in range(1, 13):
        t = 1000.0 * k
        jumps["sensor.d1_home_output"].append((t, 500.0))
        jumps["sensor.l2"].append((t + 1, -500.0))
        t = 1000.0 * k + 500
        jumps["sensor.d1_home_output"].append((t, 400.0))
        jumps["sensor.d2_home_output"].append((t, 600.0))
        jumps["sensor.l2"].append((t + 1, -400.0))
        jumps["sensor.l3"].append((t + 1, -600.0))
    dist, d1, d2 = phase_fleet(monkeypatch, jumps)
    asyncio.run(dist.detect_phases())
    assert d1.power_phase is Phase.l2
    assert d2.power_phase is Phase.l3


def test_phase_detection_leaves_a_device_whose_step_spreads_over_the_phases(monkeypatch) -> None:  # noqa: ANN001
    # a three-phase device lowers every phase by a third: no phase stands out, so nothing is set
    jumps: dict[str, list[tuple[float, float]]] = {"sensor.d1_home_output": [], "sensor.l1": [], "sensor.l2": [], "sensor.l3": []}
    for k in range(1, 13):
        t = 1000.0 * k
        jumps["sensor.d1_home_output"].append((t, 900.0))
        for phase in ("sensor.l1", "sensor.l2", "sensor.l3"):
            jumps[phase].append((t + 1, -300.0))
    dist, d1, _ = phase_fleet(monkeypatch, jumps)
    asyncio.run(dist.detect_phases())
    assert d1.power_phase is None


def test_charge_prefers_emptier() -> None:
    full, empty = FakeDevice("full", 80.0), FakeDevice("empty", 20.0)
    dist = make_distribution([full, empty], DistributionMode.SMART_CHARGING)
    run(dist, -600, 1000.0, 15)  # inside one zone; the reversal countdown runs first
    assert empty.power_setpoint < 0
    assert full.power_setpoint == 0


def test_full_battery_not_charged() -> None:
    full = FakeDevice("full", 90.0)  # at soc_max: no charge headroom
    dist = make_distribution([full], DistributionMode.SMART_CHARGING)
    run(dist, -2000, 1000.0, 15)
    assert full.power_setpoint == 0


def test_empty_battery_not_discharged() -> None:
    empty = FakeDevice("empty", 5.0)  # below soc_min: no discharge headroom
    dist = make_distribution([empty])
    run(dist, 500, 1000.0, 10)
    assert empty.power_setpoint == 0
    run(dist, -1500, 1010.0, 15)  # solar surplus: charging is still allowed
    assert empty.power_setpoint < 0


def test_order_ranks_by_soc() -> None:
    a, b, c = FakeDevice("a", 30.0), FakeDevice("b", 60.0), FakeDevice("c", 85.0)
    dist = make_distribution([a, b, c])
    run(dist, 500, 1000.0, 1)
    assert dist.profile[False].order == [c, b, a]  # fuller first for discharge
    assert dist.profile[True].order == [a, b, c]  # emptier first for charge


def test_order_quantizes_the_soc() -> None:
    a, b = FakeDevice("a", 62.0), FakeDevice("b", 68.0)
    dist = make_distribution([a, b])
    run(dist, 500, 1000.0, 1)
    assert dist.profile[False].order == [a, b]  # same 10% bucket: fleet order wins, the 6% difference does not
    dist2 = make_distribution([FakeDevice("a", 62.0), FakeDevice("b", 78.0)])
    run(dist2, 500, 1000.0, 1)
    assert [d.device_id for d in dist2.profile[False].order] == ["b", "a"]  # a real bucket difference does rank


def test_wear_balance_prefers_less_cycled() -> None:
    fresh, worn = FakeDevice("fresh", 70.0), FakeDevice("worn", 70.0)
    fresh.wear = 2.0
    worn.wear = 20.0
    dist = make_distribution([worn, fresh])
    run(dist, 600, 1000.0, 10)  # inside the zone of one device
    assert dist.profile[False].order[0] is fresh
    assert fresh.power_setpoint > 0 and worn.power_setpoint == 0


def test_direction_change_waits_for_the_integral() -> None:
    d1 = FakeDevice("d1", 60.0)
    dist = make_distribution([d1])
    now = run(dist, 500, 1000.0, 10)
    tick(dist, -800, now + 1.0)  # opposite demand: first sample only arms the confirmation
    tick(dist, -800, now + 2.0)  # second sample: fleet to zero, countdown starts
    assert d1.power_setpoint == 0 and dist.charging is False
    run(dist, -800, now + 2.0, 6)
    assert dist.charging is True and d1.power_setpoint < 0


def test_reverse_factor_raises_on_quick_flips() -> None:
    d1 = FakeDevice("d1", 60.0)
    dist = make_distribution([d1])
    now = run(dist, 500, 1000.0, 10)
    dist.profile[True].last_change = now  # the fleet reversed to charging moments ago
    tick(dist, -800, now + 30.0)  # the first opposite sample arms the countdown
    assert dist.reverse_delta == 5 * dist.profile[True].reverse_ws  # within a minute: 5x
    dist2 = make_distribution([FakeDevice("d1", 60.0)])
    now = run(dist2, 500, 1000.0, 10)
    tick(dist2, -800, now + 30.0)
    assert dist2.reverse_delta == dist2.profile[True].reverse_ws  # no recent flip: 1x


def test_stray_device_is_stopped_again() -> None:
    d1, d2 = FakeDevice("d1", 60.0), FakeDevice("d2", 50.0)
    d1.power_setpoint = d1.power_actual = 200
    d2.power_setpoint = d2.power_actual = 300  # left over from an earlier mode: it delivers, so it runs along at first
    dist = make_distribution([d1, d2])
    now = run(dist, 500, 1000.0, 5)
    assert d1.power_setpoint > 0 and d2.power_setpoint > 0
    run(dist, 500, now, 60)  # two devices are too wide a set for 500 W: the emptiest one sits under 15 % of its maximum and is stopped once its time is up
    assert d1.power_setpoint == 500 and d2.power_setpoint == 0


def test_no_dispatch_while_capacity_is_unknown() -> None:
    d1 = FakeDevice("d1", 60.0, kwh=0.0)  # discovered, but no packData yet
    d1.state = DeviceState.CREATED
    dist = make_distribution([d1], DistributionMode.MANUAL)
    dist.manual_power = 500
    run(dist, 0, 1000.0, 5)
    assert d1.power_setpoint == 0  # a device without capacity cannot be ranked, so the order stays empty


def test_dispatch_starts_as_soon_as_capacity_arrives() -> None:
    d1 = FakeDevice("d1", 60.0, kwh=0.0)
    d1.state = DeviceState.CREATED
    dist = make_distribution([d1], DistributionMode.MANUAL)
    d1.on_invalidate = dist.on_invalidate  # the driver wires this on every distribution device
    dist.manual_power = 500
    now = run(dist, 0, 1000.0, 3)
    assert d1.power_setpoint == 0

    d1.kwh = 10.0  # packData arrives and the device reports for the first time
    d1.set_state(DeviceState.ACTIVE)
    run(dist, 0, now, 3)
    assert d1.power_setpoint > 0  # without the invalidation the empty order would stay frozen for 10 minutes


def test_capacity_counts_the_usable_band_of_reporting_devices() -> None:
    d1, d2 = FakeDevice("d1", 50.0, kwh=10.0), FakeDevice("d2", 50.0, kwh=10.0)
    d2.state = DeviceState.OFFLINE
    dist = make_distribution([d1, d2])
    dist.on_invalidate()
    assert dist.capacity == 8.0  # 10 kWh over the 10-90% band; the offline device does not count


def test_fleet_soc_is_a_percentage_of_the_usable_band() -> None:
    d1 = FakeDevice("d1", 50.0, kwh=10.0)
    dist = make_distribution([d1], DistributionMode.MANUAL)
    dist.on_invalidate()
    run(dist, 0, 1000.0, 1)
    assert dist.entities["soc"].state == 50.0  # 4 kWh available of the 8 kWh band


def test_fleet_soc_is_unknown_while_every_battery_is_offline() -> None:
    d1 = FakeDevice("d1", 50.0, kwh=10.0)
    dist = make_distribution([d1], DistributionMode.MANUAL)
    d1.on_invalidate = dist.on_invalidate
    dist.on_invalidate()
    now = run(dist, 0, 1000.0, 1)
    d1.set_state(DeviceState.OFFLINE)
    now = run(dist, 0, now, 1)
    assert dist.entities["soc"].state is None and dist.entities["available_kwh"].state is None
    # back at its lower limit: empty, which is a known value
    d1.soc = d1.soc_min
    d1.set_state(DeviceState.ACTIVE)
    run(dist, 0, now, 1)
    assert dist.entities["soc"].state == 0 and dist.entities["available_kwh"].state == 0


def test_fleet_soc_counts_a_battery_outside_our_control() -> None:
    d1, d2 = FakeDevice("d1", 50.0, kwh=10.0), FakeDevice("d2", 50.0, kwh=10.0)
    dist = make_distribution([d1, d2], DistributionMode.OFF)
    d2.state = DeviceState.EXTERNAL
    dist.on_invalidate()
    now = run(dist, 0, 1000.0, 1)
    assert dist.entities["soc"].state == 50.0 and dist.entities["available_kwh"].state == 8.0
    # the fleet off: every battery is on its own, what is in them stays
    dist.power_off()
    run(dist, 0, now, 1)
    assert dist.entities["soc"].state == 50.0 and dist.entities["available_kwh"].state == 8.0


def test_state_change_invalidates_the_order_on_both_sides() -> None:
    d1 = FakeDevice("d1", 60.0)
    d1.state = DeviceState.EXTERNAL  # outside our control, so the step below is a real crossing
    dist = make_distribution([d1])
    d1.on_invalidate = dist.on_invalidate

    dist.order_date = 5000.0
    d1.set_state(DeviceState.ACTIVE)  # joins the fleet
    assert dist.order_date == 0

    dist.order_date = 5000.0
    d1.set_state(DeviceState.CONFIRM)  # stays in control, no re-ranking
    assert dist.order_date == 5000.0

    d1.set_state(DeviceState.OFFLINE)  # drops out
    assert dist.order_date == 0


def test_state_change_without_a_hook_is_safe() -> None:
    d1 = FakeDevice("d1", 60.0)  # not attached to a distribution yet
    d1.set_state(DeviceState.OFFLINE)
    assert d1.state == DeviceState.OFFLINE


def test_update_mode_guards(monkeypatch) -> None:
    notes: list[str] = []
    monkeypatch.setattr(distribution_module.persistent_notification, "async_create", lambda hass, message, *a: notes.append(message))
    d1 = FakeDevice("d1", 60.0)
    d1.state = DeviceState.OFFLINE
    dist = make_distribution([d1])
    asyncio.run(dist.update_mode(SimpleNamespace(value=2), None))
    assert notes == ["No devices online, not possible to start the operation"]

    d1.state = DeviceState.EXTERNAL  # online again, but no P1 meter configured
    asyncio.run(dist.update_mode(SimpleNamespace(value=2), None))
    assert notes[1] == "No P1 meter configured, the distribution never runs without it"

    dist.p1_source = "total"  # the user's own entity needs no device
    asyncio.run(dist.update_mode(SimpleNamespace(value=2), None))
    assert len(notes) == 2

    dist.p1_source, dist.p1_device = "auto", "meter"
    asyncio.run(dist.update_mode(SimpleNamespace(value=2), None))
    assert len(notes) == 2  # both guards pass: no new notification


def test_update_wear_computes_cycles_and_rte(monkeypatch, caplog) -> None:
    d1 = FakeDevice("d1", 60.0)  # 10 kWh
    dist = make_distribution([d1])
    for key, eid in (("battery_input_aggr", "sensor.d1_in"), ("battery_output_aggr", "sensor.d1_out"), ("soc", "sensor.d1_soc"), ("home_input", "sensor.d1_home_in")):
        d1.entities[key] = SimpleNamespace(entity_id=eid)
    rte: list[float] = []
    d1.entities["rte"] = SimpleNamespace(update_value=lambda v: rte.append(v))

    # daily counter growth (kWh): 24 kWh in, 21.6 kWh out over the window, both counters once back to 0; SoC dropped from 50% to 40%
    stats = {"sensor.d1_in": [{"change": 10.0}, {"change": -67.0}, {"change": 14.0}], "sensor.d1_out": [{"change": -54.0}, {"change": 21.6}], "sensor.d1_soc": [{"mean": 50}, {"mean": 40}]}

    # the raw states: one charge that hangs half an hour on 98 % at 600 W
    raw = {"sensor.d1_soc": [(0.0, 90), (60.0, 95), (120.0, 96), (180.0, 97), (240.0, 98), (2040.0, 99), (2100.0, 100)], "sensor.d1_home_in": [(0.0, 2000), (240.0, 600), (2100.0, 0)]}

    reads: list[str] = []

    async def executor_job(fn, *args):
        if fn is distribution_module.statistics_during_period:
            return stats
        reads.append(args[3])
        return {args[3]: [SimpleNamespace(last_updated=datetime.fromtimestamp(t, timezone.utc), state=str(v)) for t, v in raw[args[3]]]}

    monkeypatch.setattr(distribution_module, "get_instance", lambda hass: SimpleNamespace(async_add_executor_job=executor_job))
    monkeypatch.setattr(distribution_module.dt_util, "now", lambda: datetime.now())
    # three times: the raw states are read after a start and after a day in which it got full, and the tail is reported once
    with caplog.at_level("INFO", logger="custom_components.zenmaster.event"):
        asyncio.run(dist.update_wear())
        asyncio.run(dist.update_wear())
        assert len(reads) == 2
        d1.full_at = datetime.now().timestamp()
        asyncio.run(dist.update_wear())
        assert len(reads) == 4
    assert [r.getMessage() for r in caplog.records] == [f"Tail of {d1.name} learned: from 98 % it takes 0.31 kWh at 0.60 kW"]

    assert d1.wear == pytest.approx((24.0 + 21.6) / (2 * 10.0))  # throughput over twice the capacity
    assert d1.tail.level == 98 and d1.tail.kwh == pytest.approx(0.6 * 31 / 60, abs=0.01) and d1.tail.kw == pytest.approx(0.6, abs=0.01)
    assert rte == [pytest.approx((21.6 - 1.0) / 24.0 * 100)] * 3  # the 10% SoC drop corrects 1 kWh off the output; once per run


def _plan(dist: Distribution, charge: float, discharge: float, buy: float, sell: float, probe: float = 0.0) -> None:
    # the plan columns the mode derives from, all reading slot 12 = now: one battery's AC flows, the fleet sums, the grid and the stored probe
    col = lambda v: SimpleNamespace(dest=SimpleNamespace(data=[0.0] * 12 + [v]))
    dist.solver_entry._units = [SimpleNamespace(charge=col(charge), discharge=col(discharge))]
    dist.solver_entry._bat_charge, dist.solver_entry._bat_discharge = col(charge), col(discharge)
    dist.solver_entry.grid_buy, dist.solver_entry.grid_sell = col(buy), col(sell)
    dist.solver_entry._probe_store = col(probe)


def test_selling_to_the_grid_forces_the_plan_setpoint() -> None:
    # the evening peak: the plan exports 8.55 kW, so matching (which would cover the house only) is wrong
    dist = make_distribution([FakeDevice("d1", 60.0)])
    _plan(dist, 0.0, 8.55, 0.0, 8.55)
    assert dist.solver_entry._plan_direction() is DistributionMode.INDIVIDUAL


def test_the_solver_reports_its_mode_only_when_it_changes(caplog) -> None:
    dist = make_distribution([FakeDevice("d1", 60.0)])
    _plan(dist, 0.0, 8.55, 0.0, 8.55)
    with caplog.at_level("INFO", logger="custom_components.zenmaster.event"):
        dist.solver_entry._apply_plan_mode()
        dist.solver_entry._apply_plan_mode()
    assert [r.getMessage() for r in caplog.records] == ["Mode set by the solver: INDIVIDUAL"]


def test_charging_out_of_the_grid_forces_the_plan_setpoint() -> None:
    dist = make_distribution([FakeDevice("d1", 60.0)])
    _plan(dist, 9.75, 0.0, 9.70, 0.0)
    assert dist.solver_entry._plan_direction() is DistributionMode.INDIVIDUAL


def test_without_grid_trade_the_matching_modes_stay() -> None:
    dist = make_distribution([FakeDevice("d1", 60.0)])
    _plan(dist, 2.0, 0.0, 0.0, 0.0)          # charging on solar surplus only
    assert dist.solver_entry._plan_direction() is DistributionMode.SMART_CHARGING
    _plan(dist, 0.0, 0.07, 0.0, 0.0)         # discharging to cover the house only
    assert dist.solver_entry._plan_direction() is DistributionMode.SMART_DISCHARGING
    _plan(dist, 0.0, 0.0, 0.0, 0.0)
    assert dist.solver_entry._plan_direction() is DistributionMode.OFF


def test_stock_cheaper_than_buying_may_leave_while_the_plan_charges() -> None:
    # the stock price plus the wear against the buy price of the quarter: below it charging on surplus becomes smart both ways, above it it stays charging
    dist = make_distribution([FakeDevice("d1", 60.0)])
    dist.solver_entry.basis, dist.solver_entry.buy = 0.20, 0.28
    _plan(dist, 2.0, 0.0, 0.0, 0.0)
    assert dist.solver_entry._plan_direction() is DistributionMode.SMART
    _plan(dist, 0.0, 0.0, 0.0, 0.0, probe=0.04)
    assert dist.solver_entry._plan_direction() is DistributionMode.SMART
    dist.solver_entry.buy = 0.22
    _plan(dist, 2.0, 0.0, 0.0, 0.0)
    assert dist.solver_entry._plan_direction() is DistributionMode.SMART_CHARGING
    _plan(dist, 2.0, 0.0, 1.0, 0.0)  # buying from the grid stays the plan's own setpoints
    assert dist.solver_entry._plan_direction() is DistributionMode.INDIVIDUAL


def test_a_stored_probe_lets_real_surplus_into_the_packs() -> None:
    # the plan keeps the probe in the packs: discharging becomes smart both ways, standing still becomes charging on surplus
    dist = make_distribution([FakeDevice("d1", 60.0)])
    _plan(dist, 0.0, 0.07, 0.0, 0.0, probe=0.04)
    assert dist.solver_entry._plan_direction() is DistributionMode.SMART
    _plan(dist, 0.0, 0.0, 0.0, 0.0, probe=0.04)
    assert dist.solver_entry._plan_direction() is DistributionMode.SMART_CHARGING


def test_manual_follows_the_plan_only_while_optimize_is_on() -> None:
    # the plan buys 2 kW from the grid: with optimize on the plan takes over in the individual mode and leaves the knob alone,
    # with optimize off the knob keeps your value
    d1 = FakeDevice("d1", 60.0)
    dist = make_distribution([d1], DistributionMode.MANUAL)
    dist.manual_power = 700
    _plan(dist, 2.0, 0.0, 2.0, 0.0)
    dist.solver_entry._apply_plan_mode()
    assert dist.mode == DistributionMode.INDIVIDUAL and dist.manual_power == 700, "met optimize aan neemt het plan per accu het over"
    d2 = FakeDevice("d2", 60.0)
    dist = make_distribution([d2], DistributionMode.MANUAL)
    dist.manual_power = 700
    _plan(dist, 2.0, 0.0, 2.0, 0.0)
    run(dist, 100, 1000.0, 10)
    assert 650 <= d2.power_setpoint <= 700, "met optimize uit blijft jouw eigen waarde staan"


def _postrun(dist: Distribution, charge: list[float], discharge: list[float], price: list[float]) -> float:
    # every list is per quarter from slot 12 (now); the grid carries the whole battery flow, buy equals sell
    pad = lambda v: np.array([0.0] * 12 + v + [0.0] * (96 - len(v)))
    bc, bd, p = pad(charge), pad(discharge), pad(price)
    b = dist.solver_entry
    b._bat_charge, b._bat_discharge = SimpleNamespace(dest=SimpleNamespace(data=bc)), SimpleNamespace(dest=SimpleNamespace(data=bd))
    b.grid_buy, b.grid_sell = SimpleNamespace(dest=SimpleNamespace(data=bc)), SimpleNamespace(dest=SimpleNamespace(data=bd))
    b.entry_postrun(SimpleNamespace(price_buy=SimpleNamespace(data=p), price_sell=SimpleNamespace(data=p), solar=SimpleNamespace(data=np.full(108, 2.0)), horizon=96, summary=[], duals=None, _last_slot=0))
    return dist.entities["savings_today"].state


def test_expected_saving_books_the_margin_over_the_basis() -> None:
    # 4 kWh already in the fleet at 10 cent: selling it at 40 cent earns the 30 cent margin, not the full price
    dist = make_distribution([])
    dist.solver_entry._now = datetime(2026, 1, 1, 20, 0)
    dist.solver_entry.stock, dist.solver_entry.basis = 4.0, 0.10
    dist.solver_entry.savings = dist.solver_entry.savings_midnight = 0.0
    assert _postrun(dist, [0.0] * 4, [4.0] * 4, [0.40] * 4) == pytest.approx(1.20)


def test_expected_saving_of_a_cycle_is_the_price_difference() -> None:
    # empty fleet: 4 kWh bought at 5 cent and sold at 45 cent is 40 cent per kWh, the same the settlement books
    dist = make_distribution([])
    dist.solver_entry._now = datetime(2026, 1, 1, 20, 0)
    dist.solver_entry.stock, dist.solver_entry.basis = 0.0, 0.0
    dist.solver_entry.savings = dist.solver_entry.savings_midnight = 0.0
    assert _postrun(dist, [4.0] * 4 + [0.0] * 4, [0.0] * 4 + [4.0] * 4, [0.05] * 4 + [0.45] * 4) == pytest.approx(1.60)


def test_the_stock_is_what_the_packs_hold_and_the_price_what_went_in() -> None:
    # the night of 27-12: 30.56 kWh paid 4.2445 euro, the packs hold 28.2 kWh, so a kWh in them cost 15.05 cent
    walk = make_distribution([]).solver_entry._walk
    stock, basis, _ = walk(0.0, 0.0, 30.56, 0.0, 30.56, 0.0, 4.2445 / 30.56, 0.03, 28.2)
    assert (stock, basis) == pytest.approx((28.2, 4.2445 / 28.2))
    # a discharge and a quarter at rest leave the price, the stock follows the packs
    stock, basis, _ = walk(stock, basis, 0.0, 1.9, 0.0, 0.0, 0.30, 0.19, 26.2)
    assert (stock, basis) == pytest.approx((26.2, 4.2445 / 28.2))
    stock, basis, _ = walk(stock, basis, 0.0, 0.0, 0.0, 0.0, 0.30, 0.19, 26.1)
    assert (stock, basis) == pytest.approx((26.1, 4.2445 / 28.2))
    # a charge mixes its price in: 26.1 kWh at 15.05 cent and 2 kWh of sun at 11 cent, of which 1.8 kWh arrives
    stock, basis, _ = walk(stock, basis, 2.0, 0.0, 0.0, 0.0, 0.25, 0.11, 27.9)
    assert (stock, basis) == pytest.approx((27.9, (26.1 * 4.2445 / 28.2 + 2.0 * 0.11) / 27.9))
    # the plan's own projection has no measurement: the stock counts on
    assert walk(4.0, 0.10, 2.0, 0.0, 2.0, 0.0, 0.25, 0.11)[0] == pytest.approx(6.0)


def test_a_battery_that_leaves_the_count_is_no_charge_loss() -> None:
    # 30 kWh at 20 cent, 1 kWh charged at 25 cent while a battery drops out and the packs count 15 kWh: at most the charge itself is lost, so the money of 31 kWh lies on 30
    walk = make_distribution([]).solver_entry._walk
    stock, basis, _ = walk(30.0, 0.20, 1.0, 0.0, 1.0, 0.0, 0.25, 0.10, 15.0)
    assert (stock, basis) == pytest.approx((15.0, (30.0 * 0.20 + 0.25) / 30.0))
    # it comes back while 1 kWh is charged: what the packs hold more than the stock is no gain
    stock, basis, _ = walk(15.0, 0.20, 1.0, 0.0, 1.0, 0.0, 0.25, 0.10, 30.0)
    assert (stock, basis) == pytest.approx((30.0, (15.0 * 0.20 + 0.25) / 16.0))


def test_a_phase_over_its_limit_is_held_under_it_by_its_own_devices() -> None:
    # 18-09: four empty packs on L1 charge along with the rest of the fleet while the house already draws 2000 W on L1.
    # The guard has to cut the L1 charging to what the phase leaves under 17 kW / 3 and keep it there; the packs are
    # empty, so charging less is the only remedy. L2 and L3 have room for everything their devices can take.
    def dev(name: str, phase: int, power: int, kwh: float) -> FakeDevice:
        d = FakeDevice(name, 10.0, power, kwh)
        d.power_phase = Phase(phase)
        d.soc_limit = 2  # the pack's own verdict: empty
        return d

    devices = [dev("sf2400pro", 1, 2400, 3.84), dev("sf1600", 1, 1600, 3.84), dev("sf2400acplus", 1, 2400, 3.84), dev("sf800pro", 1, 800, 1.92),
               dev("sf2400ac", 2, 2400, 5.76), dev("sf800", 3, 800, 1.92), dev("sf800b", 3, 800, 1.92), dev("hyper", 3, 1200, 1.92)]
    dist = make_distribution(devices, DistributionMode.MANUAL)
    dist.manual_power = -9750  # the plan charges out of the grid
    dist.charging = True
    limit = dist.phase_limit_w
    house = {1: 2000, 2: 2800, 3: 2500}
    meter = lambda phase: house[phase] - sum(d.power_actual for d in devices if d.power_phase == phase)

    now, seen = 1000.0, []
    for _ in range(12):
        now += 1.0
        for phase in (1, 2, 3):
            dist.power[phase] = meter(phase)
        asyncio.run(dist._process_p1(int(sum(dist.power)), dist.power, now))
        for d in devices:
            d.power_actual = d.power_setpoint
        seen.append(meter(1))

    settled = [round(m) for m in seen[4:]]
    assert all(m <= limit for m in settled), f"L1 stays over its {limit:.0f} W limit: {settled}"
    assert all(m >= limit - 460 for m in settled), f"L1 is cut further than the 2 A under the limit that is needed: {settled}"
    assert all(meter(phase) <= limit for phase in (2, 3)), "the other phases must not be pushed over their limit by what L1 gives up"


def _house_over_the_limit(devices: list[FakeDevice], ticks: int = 10) -> tuple[Distribution, dict]:
    # the house itself draws 7000 W on L1 over the 5667 W limit while the plan wants nothing: charging less cannot help here
    dist = make_distribution(devices, DistributionMode.MANUAL)
    dist.manual_power = 0
    house = {1: 7000, 2: 1000, 3: 1000}
    now = 1000.0
    for _ in range(ticks):
        now += 1.0
        for phase in (1, 2, 3):
            dist.power[phase] = house[phase] - sum(d.power_actual for d in devices if d.power_phase == phase)
        asyncio.run(dist._process_p1(int(sum(dist.power)), dist.power, now))
        for d in devices:
            d.power_actual = d.power_setpoint
    return dist, {phase: house[phase] - sum(d.power_actual for d in devices if d.power_phase == phase) for phase in (1, 2, 3)}


def test_a_phase_over_its_limit_is_discharged_by_its_own_devices() -> None:
    def dev(name: str, phase: int) -> FakeDevice:
        d = FakeDevice(name, 60.0)  # a pack with charge left: delivering is possible
        d.power_phase = Phase(phase)
        return d

    devices = [dev("l1", 1), dev("l2", 2), dev("l3", 3)]
    dist, meters = _house_over_the_limit(devices)
    limit = dist.phase_limit_w
    assert meters[1] <= limit, f"L1 is still over its {limit:.0f} W limit at {meters[1]:.0f} W"
    assert devices[0].power_setpoint > 0, "the device on L1 has to deliver, charging less is no remedy here"
    assert all(meters[phase] <= limit for phase in (2, 3)), "what L1 gives up must not push another phase over its own limit"


def test_an_empty_pack_does_not_let_the_other_phases_charge_for_it() -> None:
    # the correction may only count on power that is really there: an empty pack delivers nothing, so the fleet setpoint stays put
    def dev(name: str, phase: int, empty: bool) -> FakeDevice:
        d = FakeDevice(name, 10.0 if empty else 60.0)
        d.power_phase = Phase(phase)
        if empty:
            d.soc_limit = 2  # the pack's own verdict: empty
        return d

    devices = [dev("l1", 1, True), dev("l2", 2, False), dev("l3", 3, False)]
    _, meters = _house_over_the_limit(devices)
    assert devices[0].power_setpoint == 0, "an empty pack cannot deliver"
    assert meters[2] == 1000 and meters[3] == 1000, f"the free phases charged for a delivery that never came: {meters}"


def _solve(dist: Distribution, buy: list[float], sell: list[float], meters: dict | None = None, load: list[float] | None = None, consumers: dict[str, list[float]] | None = None, solar: list[float] | None = None) -> None:
    # one real solve over 96 quarters: buy per quarter from now, sell per quarter from now including what lies past the horizon,
    # the forecast of the batteries' own panels per meter, house load on L1, and per consumer id the power it placed itself at, a load on L1 as well;
    # solar is the house panels' forecast in kW, and where it is given it is also the daylight the probe follows
    lp = LpSolver(track=lambda *a, **k: None, horizon=96)

    class _Inputs(SolverEntry):
        def entry_config(self, lp: LpSolver) -> None:
            lp.price_buy, lp.price_sell = lp.data("price_buy", "euro", 2), lp.data("price_sell", "euro", 2)
            lp.globals["solar_meters"] = meters or {}
            self.placed = {key: lp.data(f"{key}_power", "kW") for key in consumers or {}}
            if solar is not None:
                lp.sun = lp.data("sun", "W/m2", 2)
                self.pv = lp.column(tags=("supply",))

        async def entry_prerun(self, lp: LpSolver, now: datetime) -> None:
            lp.price_buy.data[12 : 12 + len(buy)] = buy
            lp.price_sell.data[12 : 12 + len(sell)] = sell
            if solar is not None:
                lp.sun.data[12 : 12 + len(solar)] = solar
                self.pv.lower[:] = self.pv.upper[:] = solar
            if load is not None:
                lp.l1[:] += load
            for key, sd in self.placed.items():
                sd.data[12:12 + len(consumers[key])] = consumers[key]
                lp.l1[:] += consumers[key]

    lp.init([_Inputs(), dist.solver_entry])
    assert asyncio.run(lp.run(datetime(2026, 1, 1, 12, 0))) is not None and lp._last_lp_status == 0
    asyncio.run(lp.apply())


def test_a_solve_without_prices_holds_the_fleet_at_zero_while_optimize_is_on() -> None:
    # no buy prices: run gives no plan, the solver entry switches the mode off and the next tick holds every battery at 0 W without handing it back
    d1 = FakeDevice("d1", 50.0)
    d1.power_setpoint = 500
    dist = make_distribution([d1], DistributionMode.INDIVIDUAL)
    dist.optimize = True
    lp = LpSolver(track=lambda *a, **k: None, horizon=96)

    class _NoPrices(SolverEntry):
        def entry_config(self, lp: LpSolver) -> None:
            lp.price_buy, lp.price_sell = lp.data("price_buy", "euro", 2), lp.data("price_sell", "euro", 2)

    lp.init([_NoPrices(), dist.solver_entry])
    assert asyncio.run(lp.run(datetime(2026, 1, 1, 12, 0))) is None
    assert dist.mode == DistributionMode.OFF and d1.state is DeviceState.ACTIVE
    tick(dist, 0, 1000.0)
    assert d1.power_setpoint == 0 and d1.state is DeviceState.ACTIVE and d1.heard == DistributionMode.OFF


def test_a_battery_without_a_setpoint_hears_the_mode() -> None:
    # a battery that regulates itself (EXTERNAL or CONTROLLER, charging 1500 W) and one at rest hear SMART_CHARGING; one that is starting up is left alone
    regulating, controller, resting, starting = FakeDevice("r", 50.0), FakeDevice("c", 50.0), FakeDevice("s", 50.0), FakeDevice("u", 50.0)
    regulating.state, regulating.power_actual = DeviceState.EXTERNAL, -1500
    controller.state, controller.power_actual = DeviceState.CONTROLLER, -1500
    starting.power_setpoint = -100
    dist = make_distribution([regulating, controller, resting, starting], DistributionMode.SMART_CHARGING)
    asyncio.run(dist._process_p1(0, [0.0, 0.0, 0.0, 0.0], 1000.0))
    assert (regulating.heard, controller.heard, resting.heard, starting.heard) == (DistributionMode.SMART_CHARGING, DistributionMode.SMART_CHARGING, DistributionMode.SMART_CHARGING, None)
    assert starting.power_setpoint == -100, "the start-up command stands"


def _unit(dist: Distribution, device: FakeDevice):
    return next(u for u in dist.solver_entry._units if u.device is device)


def _series(col) -> list[float]:
    return list(col.dest.data[12 : 12 + 96])


def test_a_slow_battery_starts_charging_earlier() -> None:
    # same pack, a third of the inverter: the cheap window falls in price towards its end, the evening pays 60 cent.
    # The fast one fits in the last cheap quarters, the slow one needs the whole window and so starts at its first quarter.
    fast, slow = FakeDevice("fast", 10.0, power=2400, kwh=4.0), FakeDevice("slow", 10.0, power=800, kwh=4.0)
    dist = make_distribution([fast, slow])
    _solve(dist, [0.20 - 0.005 * t for t in range(16)] + [1.0] * 80, [0.0] * 16 + [0.60] * 16 + [0.0] * 160)
    first = lambda u: next(t for t, v in enumerate(_series(u.charge)) if v > 0.01)
    assert first(_unit(dist, slow)) < first(_unit(dist, fast)), "the slow battery must start before the fast one"


def test_the_probe_is_stored_when_the_pack_does_not_fill_up() -> None:
    # a little sun now, the house needs 1 kW all day, buying costs 40 cent now and 30 later, selling 15: the pack covers the house now
    # and never fills up again, so a kWh of surplus now saves 30 cent later; the plan stores the probe and real surplus may charge
    dist = make_distribution([FakeDevice("d1", 50.0)])
    _solve(dist, [0.40] * 4 + [0.30] * 92, [0.15] * 192, load=[1.0] * 96, solar=[0.1] * 4 + [0.0] * 92)
    assert dist.solver_entry._probe_store.dest.data[12] == pytest.approx(0.04, abs=1e-6)
    assert dist.solver_entry._plan_direction() is DistributionMode.SMART


def test_the_probe_is_sold_when_the_pack_fills_up_anyway() -> None:
    # the same morning, but from the next hour 5 kW of sun fills the pack for free and the rest goes out at 10 cent:
    # a kWh stored now only pushes a later one out, so the probe goes out now at 15 cent; the plan even sells from the pack now, real surplus is not stored
    dist = make_distribution([FakeDevice("d1", 50.0)])
    _solve(dist, [0.40] * 4 + [0.30] * 92, [0.15] * 4 + [0.10] * 188, load=[1.0] * 96, solar=[0.1] * 4 + [5.0] * 36 + [0.0] * 56)
    assert dist.solver_entry._probe_store.dest.data[12] == pytest.approx(0.0, abs=1e-6)
    assert dist.solver_entry._plan_direction() is DistributionMode.INDIVIDUAL


def test_a_full_pack_without_a_use_sells_the_probe() -> None:
    # full, no house load, a kWh in the pack is only worth the 15 cent a refill after the horizon costs: the probe goes out and the packs stay off
    dist = make_distribution([FakeDevice("d1", 100.0)])
    _solve(dist, [0.30] * 96 + [0.15 * AC_IN] * 96, [0.15] * 192, solar=[0.1] * 4 + [0.0] * 92)
    assert dist.solver_entry._probe_store.dest.data[12] == pytest.approx(0.0, abs=1e-6)
    assert dist.solver_entry._plan_direction() is DistributionMode.OFF


def test_the_fleet_columns_are_the_sum_of_the_batteries() -> None:
    fast, slow = FakeDevice("fast", 10.0, power=2400, kwh=4.0), FakeDevice("slow", 10.0, power=800, kwh=4.0)
    dist = make_distribution([fast, slow])
    _solve(dist, [0.20 - 0.005 * t for t in range(16)] + [1.0] * 80, [0.0] * 16 + [0.60] * 16 + [0.0] * 160)
    units, b = dist.solver_entry._units, dist.solver_entry
    for t in range(95):
        assert _series(b._bat_charge)[t] == pytest.approx(sum(_series(u.charge)[t] + _series(u.dc_in)[t] for u in units), abs=1e-6)
        assert _series(b._bat_discharge)[t] == pytest.approx(sum(_series(u.discharge)[t] for u in units), abs=1e-6)


def test_the_less_worn_battery_covers_the_house_first() -> None:
    # both full, the house needs 600 W for two quarters at 50 cent, too little for two: the one that has worked less delivers it
    worn, fresh = FakeDevice("worn", 90.0, kwh=4.0), FakeDevice("fresh", 90.0, kwh=4.0)
    worn.wear, fresh.wear = 2.0, 0.5
    dist = make_distribution([worn, fresh])
    _solve(dist, [0.50] * 96, [0.0] * 192, load=[0.0] * 4 + [0.6, 0.6] + [0.0] * 90)
    assert sum(_series(_unit(dist, fresh).discharge)) == pytest.approx(1.2, abs=1e-6)
    assert sum(_series(_unit(dist, worn).discharge)) == pytest.approx(0.0, abs=1e-6)


def test_own_panels_charge_their_own_battery() -> None:
    # 1 kW of its own solar for two hours: into its own pack it keeps 95 percent, through the house into the other one 80
    own, other = FakeDevice("own", 10.0, kwh=4.0), FakeDevice("other", 10.0, kwh=4.0)
    own.entities["solar"] = SimpleNamespace(entity_id="sensor.own_solar")
    dist = make_distribution([own, other])
    _solve(dist, [1.0] * 96 + [0.30 * AC_IN] * 96, [0.0] * 192, meters={"sensor.own_solar": np.array([1.0] * 8 + [0.0] * 88)})
    assert sum(_series(_unit(dist, own).dc_in)) == pytest.approx(8.0, abs=1e-6)
    assert sum(_series(_unit(dist, other).charge)) == pytest.approx(0.0, abs=1e-6)


def test_charging_stays_under_the_limit_of_its_phase() -> None:
    # 3 kW for the house is 1 kW per phase: a battery on L1 that could take 1.8 kW charges at 1 kW
    pack = FakeDevice("pack", 10.0, power=2400, kwh=10.0)
    pack.power_phase = Phase.l1
    dist = make_distribution([pack])
    dist.max_kw = 3.0
    _solve(dist, [0.05] * 96 + [0.50 * AC_IN] * 96, [0.0] * 192)
    assert 0.99 <= max(_series(_unit(dist, pack).charge)) <= 1.0 + 1e-6


def test_the_order_weighs_wear_and_charge() -> None:
    # 1 cent per 10 % of charge beside the wear: the fullest delivers first and the emptiest charges first, and at the same charge the one that worked least goes first both ways
    full, low, worn = FakeDevice("full", 80.0), FakeDevice("low", 30.0), FakeDevice("worn", 80.0)
    full.wear, low.wear, worn.wear = 2.0, 2.0, 3.0
    dist = make_distribution([worn, low, full])
    _solve(dist, [0.30] * 96, [0.0] * 192, load=[0.5] * 96)
    out, into = (sorted(dist.plan_rank[way], key=dist.plan_rank[way].get) for way in (False, True))
    assert out == [full, worn, low] and into == [low, full, worn]


def _bars(dist: Distribution, devices: list[FakeDevice], t: int) -> list[float]:
    # what the plan shows per battery in quarter t, in kW: delivering up, charging down
    return [float(u.discharge.dest.data[12 + t] - u.charge.dest.data[12 + t]) for u in (_unit(dist, d) for d in devices)]


def test_the_bars_show_every_battery_that_delivers() -> None:
    # 2 kW for the house and 0.60 for a kWh: more than half of one rating, so two of 2.4 kW run together, the fullest two, and the empty one rests
    low, high, mid = FakeDevice("low", 20.0), FakeDevice("high", 85.0), FakeDevice("mid", 80.0)
    dist = make_distribution([low, high, mid])
    _solve(dist, [0.60] * 96, [0.0] * 192, load=[2.0] * 8 + [0.0] * 88)
    for t in range(8):
        a, b, c = _bars(dist, [low, high, mid], t)
        assert a == 0.0 and b >= c > 0.5, f"quarter {t}: {a}, {b}, {c}"
        assert a + b + c == pytest.approx(dist.solver_entry._bat_discharge.dest.data[12 + t], abs=1e-6)
    # the charge of each battery follows its own bars
    u = _unit(dist, high)
    assert u.soc.dest.data[13] == pytest.approx(u.soc.dest.data[12] - _bars(dist, [high], 0)[0] * u.gain, abs=1e-6)


def test_the_bars_start_with_the_first_in_the_order() -> None:
    # 1 kW is within half of one rating: the fullest carries it alone, though the other one delivers now
    runs, fuller = FakeDevice("runs", 60.0), FakeDevice("fuller", 85.0)
    runs.power_actual = 900
    dist = make_distribution([runs, fuller])
    _solve(dist, [0.60] * 96, [0.0] * 192, load=[1.0] * 4 + [0.0] * 92)
    a, b = _bars(dist, [runs, fuller], 0)
    assert a == 0.0 and b > 0.9


def test_a_battery_that_runs_the_other_way_is_not_ahead_in_the_bars() -> None:
    # nearly equal, and the emptier one charges now: running the other way gives no lead, so the fuller one carries the 300 W alone
    charges, fuller = FakeDevice("charges", 60.0), FakeDevice("fuller", 60.3)
    charges.power_actual = -900
    dist = make_distribution([charges, fuller])
    _solve(dist, [0.60] * 96, [0.0] * 192, load=[0.3] * 4 + [0.0] * 92)
    a, b = _bars(dist, [charges, fuller], 0)
    assert a == 0.0 and b > 0.25


@pytest.mark.parametrize("peak", [0, 2600])
@pytest.mark.parametrize("load", [600, 1000, 2200])
@pytest.mark.parametrize("socs", [(71, 63, 48, 14), (88, 25, 20, 15), (61, 60.5, 60, 59.5)])
def test_the_regulation_runs_the_batteries_the_bars_show(socs: tuple, load: int, peak: int) -> None:
    # the same demand in the plan and on the meter: the batteries with a bar are the ones that deliver; one that a peak started before may run on beside them as long as it has 15 % of its maximum
    fleet = [FakeDevice(f"d{i}", float(soc), power=800 if i == 2 else 2400) for i, soc in enumerate(socs)]
    dist = make_distribution(fleet)
    dist.planning = dist.optimize = True
    _solve(dist, [0.60] * 96, [0.0] * 192, load=[load / 1000] * 4 + [0.0] * 92)
    shown = [d.device_id for d, kw in zip(fleet, _bars(dist, fleet, 0)) if kw > 0.02]

    async def ticks() -> None:
        # in one event loop: a new one per tick runs Windows out of sockets
        for t in range(390):
            await dist._process_p1((peak if t < 60 and peak else load) - sum(d.power_actual for d in fleet), dist.power, 1000.0 + t)
            for d in fleet:
                d.power_actual = d.power_setpoint

    asyncio.run(ticks())
    runs = [d.device_id for d in fleet if d.power_actual > 0]
    assert set(shown) <= set(runs) if peak else runs == shown
    assert all(d.power_actual >= distribution_module.GOOD_LOAD * d.power_profile[0].power for d in fleet if d.device_id in set(runs) - set(shown))
    assert sum(d.power_actual for d in fleet) == pytest.approx(load, abs=40)


def test_one_that_does_not_fit_leaves_its_place_to_the_next() -> None:
    # at 998 W the first two stay under 40 % of what they can do, so nobody joins; at 1150 W the big third would leave the small second under 15 %, and the small fourth takes its place; one that is empty is passed over
    share = lambda need, room: Distribution.together(need, ["big", "small", "third", "fourth"], room, {"big": 68, "small": 13, "third": 59, "fourth": 15}, {"big": 2400, "small": 800, "third": 2400, "fourth": 800})
    room = {"big": 2000, "small": 800, "third": 2400, "fourth": 800}
    assert share(998, room) == ["big", "small"]
    assert share(1150, room) == share(1150, room | {"third": 0}) == ["big", "small", "fourth"]
    assert share(1150, room | {"small": 0}) == ["big", "third"]


def test_the_bars_of_a_charge_stay_under_the_limit_of_a_phase() -> None:
    # 3 kW for the house is 1 kW per phase: what two batteries on L1 charge stays under it, also after the batteries have run in another order than the solver had
    a, b, c = FakeDevice("a", 60.0), FakeDevice("b", 50.0), FakeDevice("c", 55.0)
    a.power_phase = b.power_phase = Phase.l1
    c.power_phase = Phase.l2
    dist = make_distribution([a, b, c])
    dist.max_kw = 3.0
    _solve(dist, [0.60] * 24 + [0.05] * 32 + [0.60] * 40, [0.0] * 192, load=[1.5] * 24 + [0.0] * 32 + [1.5] * 40)
    bars = [_bars(dist, [a, b, c], t) for t in range(96)]
    assert min(x + y for x, y, _ in bars) >= -1.0 - 1e-6 and min(z for *_, z in bars) >= -1.0 - 1e-6
    assert min(x + y for x, y, _ in bars) < -0.5, "they do charge"


def _ranked(optimize: bool) -> tuple[list[FakeDevice], list[FakeDevice]]:
    # c planned now, a planned later, b not planned: discharging, with the score putting the fullest (b) first
    a, b, c = FakeDevice("a", 50.0), FakeDevice("b", 80.0), FakeDevice("c", 40.0)
    dist = make_distribution([a, b, c])
    dist.planning, dist.optimize = True, optimize
    dist.plan_rank = {False: {c: (0, -2.0), a: (1, 5.0)}, True: {}}
    dist.update_order()
    return [a, b, c], dist.profile[False].order


def test_with_optimize_the_order_follows_the_plan() -> None:
    (a, b, c), order = _ranked(True)
    assert order == [c, a, b], "planned now, then planned later, then the rest"


def test_without_optimize_the_order_keeps_its_own_score() -> None:
    (a, b, c), order = _ranked(False)
    assert order[0] is b, "the score puts the fullest first when discharging"


def test_a_standing_battery_starts_in_the_plan_order() -> None:
    # nothing runs yet and 600 W is asked: one battery starts, the planned one, not the fullest
    x, y = FakeDevice("x", 40.0), FakeDevice("y", 80.0)
    dist = make_distribution([x, y])
    dist.planning = dist.optimize = True
    dist.plan_rank = {False: {x: (0, -1.0)}, True: {}}
    dist.distribute_power(600, [x, y])
    assert x.power_setpoint == int(2400 * distribution_module.MIN_DISCHARGE // 100) and y.power_setpoint == 0  # it starts at its own minimum


def test_the_first_in_the_order_starts_though_another_runs() -> None:
    # an almost empty battery carries 1 kW alone and the plan puts a full one first: that one starts, and the empty one stops by itself
    full, empty = FakeDevice("full", 88.0), FakeDevice("empty", 25.0)
    dist = make_distribution([empty, full])
    dist.planning = dist.optimize = True
    dist.plan_rank = {False: {full: (0, 0.0), empty: (0, 1.0)}, True: {}}
    empty.power_actual = empty.power_setpoint = 1000
    now = run(dist, 1000, 1000.0, 3)
    assert full.power_actual > 0
    run(dist, 1000, now, 200)
    assert full.power_actual > 900 and empty.power_actual == 0


def _individual(d1: FakeDevice, d2: FakeDevice) -> Distribution:
    # d1 on L1 charges 2000 W, d2 on L2 delivers 500 W
    d1.power_phase, d2.power_phase = Phase.l1, Phase.l2
    d1.individual, d2.individual = -2000, 500
    return make_distribution([d1, d2], DistributionMode.INDIVIDUAL)


def test_individual_gives_every_battery_its_own_setpoint() -> None:
    d1, d2 = FakeDevice("d1", 50.0), FakeDevice("d2", 50.0)
    dist = _individual(d1, d2)
    run(dist, 0, 1000.0, 3)
    assert (d1.power_setpoint, d2.power_setpoint) == (-2000, 500)


@pytest.mark.parametrize(("power", "planned", "asked"), [(2400, 79, 0), (2400, 80, 80), (800, 79, 0), (800, 80, 80), (2400, -59, -59)])
def test_individual_drops_a_delivery_under_the_minimum_of_the_device(power: int, planned: int, asked: int) -> None:
    # the only one that delivers: under 80 W, whatever its rating, the panels fill the pack instead; charging stays as planned
    d = FakeDevice("d1", 50.0, power)
    d.individual = planned
    run(make_distribution([d], DistributionMode.INDIVIDUAL), 0, 1000.0, 2)
    assert d.power_setpoint == asked


@pytest.mark.parametrize(("kwh", "soc", "soc_limit", "counted"), [(10.0, 50.0, 0, 300), (10.0, 50.0, 1, 0), (10.0, 90.0, 0, 0), (0.0, 50.0, 0, 0)])
def test_only_solar_that_passes_a_full_or_missing_pack_is_house_baseline(kwh: float, soc: float, soc_limit: int, counted: int) -> None:
    # with room in the pack the bypass follows our own setpoint, so what it delivers is ours; full is the device's own verdict or soc_max, 90 % here
    d = FakeDevice("d1", soc, kwh=kwh)
    d.bypass, d.solar, d.power_actual, d.soc_limit = True, 300, 300, soc_limit
    assert make_distribution([d]).update_telemetry(0) == counted


def test_a_solve_sets_the_individual_setpoint_of_every_battery_with_storage() -> None:
    # the AC setpoint of this quarter: discharge plus own solar out, minus charging, in W; the slow one charges from the first quarter
    fast, slow, bare = FakeDevice("fast", 10.0, power=2400, kwh=4.0), FakeDevice("slow", 10.0, power=800, kwh=4.0), FakeDevice("bare", 0.0, kwh=0.0)
    dist = make_distribution([fast, slow, bare])
    _solve(dist, [0.20 - 0.005 * t for t in range(16)] + [1.0] * 80, [0.0] * 16 + [0.60] * 16 + [0.0] * 160)
    u = _unit(dist, slow)
    assert slow.individual == int(1000 * (u.discharge.dest.data[12] + u.dc_out.dest.data[12] - u.charge.dest.data[12])) < 0
    assert bare.individual is None, "no storage, no setpoint"


def test_the_individual_setpoint_is_the_planned_delivery_whatever_the_socket_does() -> None:
    # a full pack sells now: its setpoint is what the plan lets it deliver, with smartMode 1 and 1000 W on its socket as without; the device takes the socket off on every tick
    for smart_mode in (1, 0):
        full = FakeDevice("full", 80.0, power=2400, kwh=4.0)
        full.smart_mode, full.grid_off_power = smart_mode, 1000
        dist = make_distribution([full])
        _solve(dist, [0.30] * 96, [0.60] * 4 + [0.0] * 188)
        u = _unit(dist, full)
        assert full.individual == int(1000 * (u.discharge.dest.data[12] + u.dc_out.dest.data[12] - u.charge.dest.data[12])) > 0


def test_the_battery_with_the_car_on_its_socket_gets_a_setpoint_above_the_cap() -> None:
    # 800 W cap, the house 1 kW and the car 2 kW at 60 cent: the battery with the car on its socket carries the whole car and gets a setpoint above the cap, the other one stays within it,
    # into the house go 800 W, so the grid only brings the 200 W the house is short
    own, other = FakeDevice("own", 80.0, power=2400), FakeDevice("other", 80.0, power=2400)
    own.off_grid_consumer = "car"
    dist = make_distribution([own, other])
    dist.max_output = 800
    _solve(dist, [0.60] * 96, [0.0] * 192, load=[1.0] * 96, consumers={"car": [2.0] * 4 + [0.0] * 92})
    assert 1998 <= own.individual <= 2400 and 0 <= other.individual <= 800
    assert abs(own.individual + other.individual - 2800) <= 2
    assert abs(dist.solver_entry.grid_buy.dest.data[12] - 0.2) < 0.002
    # the car gone, both stay within the cap together
    assert int(1000 * sum(u.discharge.dest.data[16] + u.dc_out.dest.data[16] for u in dist.solver_entry._units)) <= 800


def test_individual_leaves_a_device_without_storage_to_update_order() -> None:
    # without a pack it works as a plain inverter: update_order gives it its rated power, the individual mode does not touch it
    bare = FakeDevice("bare", 0.0, kwh=0.0)
    dist = make_distribution([bare], DistributionMode.INDIVIDUAL)
    run(dist, 0, 1000.0, 3)
    assert bare.power_setpoint == 2400


def test_an_offline_device_without_storage_is_no_plain_inverter() -> None:
    # an offline battery reports no packs, so no kWh: it is not given rated power as if it were an inverter
    bare = FakeDevice("bare", 0.0, kwh=0.0)
    bare.state = DeviceState.OFFLINE
    dist = make_distribution([bare], DistributionMode.INDIVIDUAL)
    dist.update_order()
    assert bare.power_setpoint == 0


def test_individual_hands_a_phase_over_its_limit_to_the_phase_guard() -> None:
    # L1 reads 6000 W, over its 5667: its battery stops charging and helps, L2 keeps its plan; at 5000 W, 2 A under, the plan of 2000 W does not fit the 437 W room and is held at the room; at 3000 W it fits and returns
    d1, d2 = FakeDevice("d1", 50.0), FakeDevice("d2", 50.0)
    dist = _individual(d1, d2)
    dist.power[:] = [0, 6000, 1000, 1000]
    run(dist, 0, 1000.0, 1)
    assert d1.power_setpoint >= 0 and d2.power_setpoint == 500, f"L1 taken over, L2 on plan: {d1.power_setpoint}, {d2.power_setpoint}"
    dist.power[:] = [0, 5000, 1000, 1000]
    run(dist, 0, 1010.0, 1)
    assert -437 <= d1.power_setpoint < 0, f"released 2 A under the limit, held at the room: {d1.power_setpoint}"
    dist.power[:] = [0, 3000, 1000, 1000]
    run(dist, 0, 1020.0, 1)
    assert d1.power_setpoint == -2000, "the plan fits the room, the plan is back"


def test_individual_is_not_stopped_by_update_order() -> None:
    # the fleet still points to discharging, d1 is empty and charges by its own setpoint: the new order must not stop it
    d1, d2 = FakeDevice("d1", 50.0), FakeDevice("d2", 50.0)
    d1.soc_limit = 2  # the pack's own verdict: empty, so outside the discharge order
    dist = _individual(d1, d2)
    run(dist, 0, 1000.0, 1)
    dist.update_order()
    assert d1.power_setpoint == -2000


def test_a_device_without_a_pack_runs_as_a_plain_inverter() -> None:
    # issue #35: a Hyper without a pack reports socLimit 2 all the time; it still gets its rated output, while one with a pack that says empty gets nothing
    bare, pack = FakeDevice("bare", 0.0, power=1200, kwh=0.0), FakeDevice("pack", 50.0, power=1200)
    bare.soc_limit = pack.soc_limit = 2
    assert (bare.clamp(1200), pack.clamp(1200)) == (1200, 0)


def test_individual_stops_a_battery_that_cannot_help_its_limited_phase() -> None:
    # d1 charges on L1 by plan; the house alone draws 7000 W on L1, over its limit, so delivering is needed and d1, empty, cannot: it stops, d2 on L2 keeps its plan
    d1, d2 = FakeDevice("d1", 50.0), FakeDevice("d2", 50.0)
    d1.soc_limit = 2  # the pack's own verdict: empty
    dist = _individual(d1, d2)
    run(dist, 0, 1000.0, 1)
    dist.power[:] = [0, 9000, 1000, 1000]
    run(dist, 0, 1010.0, 1)
    assert (d1.power_setpoint, d2.power_setpoint) == (0, 500)



def test_phase_detection_finds_a_device_that_reports_late(monkeypatch) -> None:  # noqa: ANN001
    # d1's meter reports every 15 s, so its step shows up to 15 s after L2 already moved: the window reaches back that far
    jumps: dict[str, list[tuple[float, float]]] = {"sensor.d1_home_output": [], "sensor.l2": []}
    for k in range(1, 13):
        t = 1000.0 * k
        jumps["sensor.l2"] += [(t, -500.0), (t + 16, -60.0)]
        jumps["sensor.d1_home_output"] += [(t + 14, 500.0), (t + 29, 60.0)]
    dist, d1, _ = phase_fleet(monkeypatch, jumps)
    asyncio.run(dist.detect_phases())
    assert d1.power_phase is Phase.l2


def _due(days: int) -> FakeDevice:
    # a 4 kWh pack at 50 % that counts this many days towards its calibration: its own limit already at 100 %, as its device loop sets it
    d = FakeDevice("due", 50.0, power=2400, kwh=4.0)
    d.soc_max, d.calibrate = 100.0, lambda: days
    return d


FLAT = ([0.40] * 40 + [0.38] * 8 + [0.40] * 48 + [0.40 * AC_IN] * 96, [0.0] * 192)  # buy with two hours 2 cent cheaper, a kWh in store worth 40 cent: a charge loses 5 cent per kWh


def test_the_first_day_does_not_charge_at_a_flat_price() -> None:
    # day 24: 2 cent per kWh does not cover the 5 cent a charge loses
    due = _due(1)
    dist = make_distribution([due])
    _solve(dist, *FLAT)
    assert sum(_series(_unit(dist, due).charge)) == pytest.approx(0.0, abs=1e-6)


def test_the_last_day_charges_full_in_the_cheapest_quarters() -> None:
    # day 30: 14 cent per kWh does, and the charge lands in the cheap hours; a battery that does not count gets no discount
    due, rest = _due(7), FakeDevice("rest", 50.0, power=2400, kwh=4.0)
    rest.soc_max = 100.0
    dist = make_distribution([due, rest])
    _solve(dist, *FLAT)
    charge = _series(_unit(dist, due).charge)
    assert max(_series(_unit(dist, due).soc)) == pytest.approx(1.0, abs=1e-6), "the due battery must reach 100 %"
    assert sum(charge[:40]) + sum(charge[48:]) == pytest.approx(0.0, abs=1e-6), "it charges in the cheap quarters only"
    assert sum(_series(_unit(dist, rest).charge)) == pytest.approx(0.0, abs=1e-6)


def test_a_due_battery_fills_up_and_no_further() -> None:
    # buying at 30 for a kWh worth 33 cent at the end only pays with the discount; the pack takes in the 2 kWh up to 100 % and no more
    due = _due(7)
    dist = make_distribution([due])
    _solve(dist, [0.30] * 96 + [0.33 * AC_IN] * 96, [0.33] * 192)
    assert sum(_series(_unit(dist, due).charge)) * 0.25 * dist.solver_entry.ac_in == pytest.approx(2.0, abs=1e-6)


def test_a_kwh_that_is_discharged_again_earns_no_discount() -> None:
    # buying at 40 to sell at 44 cent loses on the round trip, and a kWh at the end is worth the 14 cent discount only: nothing is charged, what is in the pack is sold
    due = _due(7)
    dist = make_distribution([due])
    _solve(dist, [0.40] * 96, [0.44] * 96 + [0.0] * 96)
    assert sum(_series(_unit(dist, due).charge)) == pytest.approx(0.0, abs=1e-6)
    assert sum(_series(_unit(dist, due).discharge)) > 0


def test_a_battery_out_of_the_fleet_is_out_of_the_plan() -> None:
    # charging at 5 cent for a kWh worth 50 at the end pays, but a device that left the fleet (calibrating, or an ACE) has no capacity in the plan
    out = FakeDevice("out", 50.0, power=2400, kwh=4.0)
    out.allow_control = False
    dist = make_distribution([out])
    _solve(dist, [0.05] * 96 + [0.50 * AC_IN] * 96, [0.0] * 192)
    u = _unit(dist, out)
    assert sum(_series(u.charge)) + sum(_series(u.discharge)) == pytest.approx(0.0, abs=1e-6)


async def test_the_cost_log_books_one_quarter_and_leaves_a_gap_missing() -> None:
    # 1 kWh imported in the quarter 10:00-10:15 is booked on 10:00; a measurement over a gap of two quarters is not booked (Jan, 2026-12-06)
    dist = make_distribution([])
    lp = LpSolver(lambda *args, **kwargs: None)
    lp.init([dist.solver_entry])
    # the column arrays a run makes before the entries' prerun
    lp.cost, lp.lower, lp.upper = (np.zeros(len(lp._columns) * lp.horizon) for _ in range(3))
    for column in lp._columns:
        column.init(lp)
    lp.price_buy, lp.price_sell = SimpleNamespace(data=np.full(220, 0.30)), SimpleNamespace(data=np.full(220, 0.10))
    lp.globals["price_valid"], lp.hass = True, None
    now = datetime(2026, 12, 6, 10, 15, tzinfo=timezone.utc)
    for key in ("charge_power", "discharge_power", "grid_import", "grid_export", "house_solar"):
        dist.entities[f"{key}_aggr"]._attr_native_value = 0.0

    async def settle(imported: float, quarter: int) -> None:
        dist.entities["grid_import_aggr"]._attr_native_value = imported
        lp.settle, lp._last_slot = quarter, int(now.timestamp()) // 900
        await dist.solver_entry.entry_prerun(lp, now)

    await settle(0.0, 11)
    await settle(1.0, 11)
    await settle(3.0, 10)
    log = dist.solver_entry.costlog
    assert [(q["start"], q["import"], q["cost"]) for q in log.quarters] == [(int(datetime(2026, 12, 6, 10, 0, tzinfo=timezone.utc).timestamp()), 1.0, 0.3)]
    assert dist.entities["cost_today"].state == pytest.approx(0.3)


async def test_a_kassa_that_holds_more_than_the_fleet_can_starts_again() -> None:
    # production on 27-12: 460.8 kWh at 30.2 cent in a fleet of 36.7 kWh that holds 32; the first run after a restart starts again at the cost log's price
    dist = make_distribution([])
    lp = LpSolver(lambda *args, **kwargs: None)
    lp.init([dist.solver_entry])
    lp.cost, lp.lower, lp.upper = (np.zeros(len(lp._columns) * lp.horizon) for _ in range(3))
    for column in lp._columns:
        column.init(lp)
    lp.price_buy, lp.price_sell = SimpleNamespace(data=np.full(220, 0.30)), SimpleNamespace(data=np.full(220, 0.10))
    lp.globals["price_valid"], lp.hass, lp.settle = True, None, 11
    now = datetime(2026, 12, 27, 14, 15, tzinfo=timezone.utc)
    lp._last_slot = int(now.timestamp()) // 900
    for key in ("charge_power", "discharge_power", "grid_import", "grid_export", "house_solar"):
        dist.entities[f"{key}_aggr"]._attr_native_value = 0.0
    dist.entities["capacity_kwh"]._attr_native_value, dist.entities["available_kwh"]._attr_native_value = 36.7, 32.0
    entry = dist.solver_entry
    entry.stock, entry.basis, entry.costlog.pools = 460.8, 0.302, [8.0, 24.0, 0.88, 3.408]
    await entry.entry_prerun(lp, now)
    assert (entry.stock, entry.basis) == pytest.approx((32.0, 0.134))
    # the next quarter 1 kWh from the grid at 30 cent, of which 0.9 kWh arrives: the loss is in the price
    dist.entities["charge_power_aggr"]._attr_native_value = dist.entities["grid_import_aggr"]._attr_native_value = 1.0
    dist.entities["available_kwh"]._attr_native_value = 32.9
    await entry.entry_prerun(lp, now)
    assert (entry.stock, entry.basis) == pytest.approx((32.9, (32.0 * 0.134 + 0.30) / 32.9))
    # every battery offline: the content is unknown, the kassa and the cost log keep what they hold
    held, pools = (entry.stock, entry.basis), list(entry.costlog.pools)
    dist.entities["available_kwh"].update_value(None)
    await entry.entry_prerun(lp, now)
    assert (entry.stock, entry.basis) == pytest.approx(held) and entry.costlog.pools == pytest.approx(pools) and sum(pools[:2]) > 0


async def test_a_packs_own_panels_enter_the_kassa_at_the_sell_price() -> None:
    # 10 kWh at 20 cent; the pack's own panels bring 0.5 kWh in a quarter without a discharge: a charge of solar at the sell price of 10 cent
    pack = FakeDevice("pack", 50.0, power=2400, kwh=20.0)
    pack.entities["solar_aggr"] = SimpleNamespace(state=0.0)
    dist = make_distribution([pack])
    lp = LpSolver(lambda *args, **kwargs: None)
    lp.init([dist.solver_entry])
    lp.cost, lp.lower, lp.upper = (np.zeros(len(lp._columns) * lp.horizon) for _ in range(3))
    for column in lp._columns:
        column.init(lp)
    lp.price_buy, lp.price_sell = SimpleNamespace(data=np.full(220, 0.30)), SimpleNamespace(data=np.full(220, 0.10))
    lp.globals["price_valid"], lp.hass, lp.settle = True, None, 11
    now = datetime(2026, 12, 27, 14, 15, tzinfo=timezone.utc)
    lp._last_slot = int(now.timestamp()) // 900
    for key in ("charge_power", "discharge_power", "grid_import", "grid_export", "house_solar"):
        dist.entities[f"{key}_aggr"]._attr_native_value = 0.0
    dist.entities["available_kwh"]._attr_native_value = 10.0
    entry = dist.solver_entry
    entry.stock, entry.basis = 10.0, 0.20
    await entry.entry_prerun(lp, now)
    pack.entities["solar_aggr"].state, dist.entities["available_kwh"]._attr_native_value = 0.5, 10.45
    await entry.entry_prerun(lp, now)
    assert (entry.stock, entry.basis) == pytest.approx((10.45, (10.0 * 0.20 + 0.5 * 0.10) / 10.45))
    # the next quarter the panels bring 0.5 kWh while the pack delivers 0.8 kWh: they feed its inverter, nothing goes in and the price stays
    price = entry.basis
    pack.entities["solar_aggr"].state, dist.entities["discharge_power_aggr"]._attr_native_value, dist.entities["available_kwh"]._attr_native_value = 1.0, 0.8, 10.15
    await entry.entry_prerun(lp, now)
    assert (entry.stock, entry.basis) == pytest.approx((10.15, price))


def test_the_plan_at_midnight_is_kept_for_that_day() -> None:
    # 2 kW of sun all day; the plan buys and charges 1 kW for an hour at 30 cent
    dist = make_distribution([])
    dist.solver_entry._now = datetime(2026, 1, 1, 20, 0)
    _postrun(dist, [1.0] * 4, [0.0] * 4, [0.30] * 4)
    assert dist.solver_entry.costlog.plans == {}  # a run later on the day is no plan for that day
    dist.solver_entry._now = datetime(2026, 1, 2, 0, 0)
    _postrun(dist, [1.0] * 4, [0.0] * 4, [0.30] * 4)
    assert dist.solver_entry.costlog.plans == {"2026-01-02": {"solar": pytest.approx(48.0), "import": pytest.approx(1.0), "export": 0.0, "cost": pytest.approx(0.30), "load": pytest.approx(48.0)}}


def test_the_expected_cost_is_the_booked_cost_plus_the_plan_over_the_rest_of_today() -> None:
    # 1.00 booked today; the plan still sells 4 kWh at 40 cent before midnight
    dist = make_distribution([])
    dist.solver_entry._now = datetime(2026, 1, 1, 20, 0)
    dist.solver_entry.costlog.days["2026-01-01"] = {"cost": 1.0, "battery": 0.0, "solar": 0.0, "quarters": 80}
    _postrun(dist, [0.0] * 4, [4.0] * 4, [0.40] * 4)
    assert dist.entities["cost_expected"].state == pytest.approx(1.0 - 4.0 * 0.40)


def test_the_own_p1_entities_list_only_power_sensors() -> None:
    # the pickers of the own P1 entities offer only power sensors
    fields = {f.id: f.selector for f in distribution_module.Distribution.CONFIG}
    assert all(fields[k] == {"entity": {"domain": "sensor", "device_class": "power"}} for k in ("p1_total", "p1_consumed", "p1_produced"))


def test_minimize_consumption_takes_less_from_the_grid_than_minimize_cost() -> None:
    # the house needs 1 kW, buying costs 10 cent for four hours and 30 after: for the least cost the pack charges from the grid in the cheap hours,
    # with the weight on every kWh from the grid that charge no longer pays after the loss, so the plan buys less and its real cost is higher
    buy, sell = [0.10] * 16 + [0.30] * 80, [0.0] * 192
    plans = {}
    for strategy in ("cost", "consumption"):
        dist = make_distribution([FakeDevice("d1", 10.0)])
        dist.strategy = strategy
        _solve(dist, buy, sell, load=[1.0] * 96)
        grid = dist.solver_entry.grid_buy.dest.data[12:12 + 96]
        plans[strategy] = (grid.sum() * 0.25, float((grid * buy).sum() * 0.25))
    assert plans["consumption"][0] < plans["cost"][0] - 0.5, plans
    assert plans["consumption"][1] > plans["cost"][1], plans


def test_the_demand_counts_a_battery_as_the_meter_sees_it() -> None:
    # it reports 1200 W already, the meter still shows the 800 W from before: the demand stays 300 + 800, no jump of 400 W
    class AheadDevice(FakeDevice):
        power_metered = lambda self, age=0.0: 800

    d = AheadDevice("a", 50.0)
    d.power_actual = 1200
    dist = make_distribution([d])
    asyncio.run(dist._process_p1(300, [0, 0, 0, 0], 1000.0))
    assert dist.setpoint == 1100


def test_consumed_and_produced_of_one_message_give_one_calculation() -> None:
    # the grid turns from 300 W import to 200 W export: consumed reports first, produced right after it, and only both together count
    async def scenario() -> None:
        dist = make_distribution([FakeDevice("a", 50.0)])
        dist.p1_entities = [[("sensor.consumed", 1.0), ("sensor.produced", -1.0)], [], [], []]
        seen = []
        telemetry = dist.update_telemetry
        dist.update_telemetry = lambda p1: seen.append((p1, dist.power[1])) or telemetry(p1)
        await asyncio.gather(*(dist._process_p1(p1, [0, p1, 0, 0], 1000.0) for p1 in (0, -200)))
        await dist._process_p1(50, [0, 50, 0, 0], 1001.0)
        assert seen == [(-200, -200), (50, 50)]

    asyncio.run(scenario())


def test_the_fuller_device_delivers_more_than_its_part() -> None:
    # two equal devices at 80 % and 40 % share 3000 W by the square of their SoC: 4 to 1, where the SoC alone gave 2 to 1
    full, low = FakeDevice("full", 80.0), FakeDevice("low", 40.0)
    dist = make_distribution([full, low])
    for d in (full, low):
        d.power_setpoint = d.power_actual = 300
    dist.distribute_power(3000, [full, low])
    assert (full.power_setpoint, low.power_setpoint) == (2400, 600)
    # charging keeps the plain weights: the room in the pack, 60 to 20
    for d in (full, low):
        d.power_setpoint = d.power_actual = -300
    dist.distribute_power(-2000, [full, low])
    assert (full.power_setpoint, low.power_setpoint) == (-500, -1500)


class DeltaDevice(FakeDevice):
    # sends no change under 20 W, and nothing while it is busy: the setpoint stays as it was
    DEADBAND_W = 20
    busy = False

    def power(self, watts: int, mode: DistributionMode) -> int:
        return self.power_actual if self.busy or abs(watts - self.power_setpoint) < self.DEADBAND_W else super().power(watts, mode)


def test_a_change_too_small_to_send_goes_to_the_next_device() -> None:
    # four devices at 300 W and 60 W more demand: 15 W each is under every delta, together it is not: the one that is served first, the last in the order, keeps 300 W, its 15 W go to the others
    devices = [DeltaDevice(f"d{i}", 50.0) for i in range(4)]
    dist = make_distribution(devices)
    for d in devices:
        d.power_setpoint = d.power_actual = 300
    dist.distribute_power(1260, devices)
    assert [d.power_setpoint for d in devices] == [320, 320, 320, 300]
    # one that is busy with its last command leaves nothing: the others keep to their own share
    devices[3].busy = True
    dist.distribute_power(2400, devices)
    assert [d.power_setpoint for d in devices] == [600, 600, 600, 300]
    devices[3].busy = False
    # charging counts the same way
    for d in devices:
        d.power_setpoint = d.power_actual = -300
    dist.distribute_power(-1260, devices)
    assert sorted(d.power_setpoint for d in devices) == [-320, -320, -320, -300]


def test_the_bypassed_solar_in_a_setpoint_leaves_the_demand_alone() -> None:
    # the first one passes 400 W of solar and is asked for that on top: only its own share comes off, the second one gets the rest
    class Passing(FakeDevice):
        def power(self, watts: int, mode: DistributionMode) -> int:
            return super().power(watts + self.solar if watts > 0 else watts, mode)

    passing, other = Passing("a", 90.0), FakeDevice("b", 90.0)
    passing.bypass, passing.soc_limit, passing.solar = True, 1, 400
    passing.power_actual, other.power_actual = 900, 500
    make_distribution([passing, other]).distribute_power(1000, [passing, other])
    assert passing.power_setpoint == 900 and other.power_setpoint == 500


@pytest.mark.parametrize(("soc", "demand", "starts"), [((57.0, 20.0), 480, 0), ((62.0, 13.0), 480, 0), ((57.0, 40.0), 480, 1), ((57.0, 20.0), 900, 1), ((57.0, 20.0), 1000, 1)])
def test_a_battery_starts_only_with_a_share_that_keeps_it_running(soc: tuple[float, float], demand: int, starts: int) -> None:
    # two of 800 W at a steady house, the fullest runs: the other one starts once when its share stays above the stop threshold or the first cannot carry it alone, and never to be stopped again
    full, low = FakeDevice("full", soc[0], power=800), FakeDevice("low", soc[1], power=800)
    dist = make_distribution([full, low])
    now, seen = run(dist, 300, 1000.0, 10), [0]
    assert (full.power_setpoint > 0, low.power_setpoint) == (True, 0)
    for _ in range(600):
        now = run(dist, demand, now, 1)
        seen.append(low.power_setpoint)
    assert sum(a == 0 < b for a, b in zip(seen, seen[1:])) == starts
    assert (seen[-1] > 0) == bool(starts)


def test_with_two_delivering_each_keeps_its_own_minimum() -> None:
    d1, d2 = FakeDevice("d1", 50.0), FakeDevice("d2", 50.0)
    d1.individual, d2.individual = 179, 180
    run(make_distribution([d1, d2], DistributionMode.INDIVIDUAL), 0, 1000.0, 2)
    assert (d1.power_setpoint, d2.power_setpoint) == (0, 180)


@pytest.mark.parametrize("plan", [False, True])
def test_the_only_battery_runs_from_80_watts(plan: bool) -> None:
    # one of 2400 W: it stands at 79 W, starts at 80 W without delivering more than asked, and keeps running at 100 W, far under 7.5 % of its rating
    d = FakeDevice("d", 60.0)
    dist = make_distribution([d])
    if plan:
        dist.planning = dist.optimize = True
        dist.plan_rank = {False: {d: (0, 0.0)}, True: {}}
    now = run(dist, 79, 1000.0, 20)
    assert d.power_setpoint == 0
    now = run(dist, 80, now, 20)
    assert d.power_setpoint == 80
    run(dist, 100, now, 600)
    assert d.power_setpoint == 100


def test_the_only_battery_that_ramps_down_does_not_start_again_under_80_watts() -> None:
    # stopped by the rule and still delivering 60 W: 60 W of demand leaves it standing, 80 W starts it
    d = FakeDevice("d", 60.0)
    d.power_setpoint = d.power_actual = 60
    dist = make_distribution([d])
    for _ in range(60):
        dist.distribute_power(60, [d])
    assert d.power_setpoint == 0
    dist.distribute_power(80, [d])
    assert d.power_setpoint == 80


def test_a_battery_that_delivers_without_a_setpoint_of_ours_runs_on() -> None:
    # after a restart the setpoint is not known yet: who delivers keeps its share and is not stopped first
    d1, d2 = FakeDevice("d1", 60.0), FakeDevice("d2", 60.0)
    d1.power_actual = d2.power_actual = 600
    make_distribution([d1, d2]).distribute_power(1200, [d1, d2])
    assert d1.power_setpoint == d2.power_setpoint == 600


def test_a_battery_that_runs_alone_still_stops_under_its_own_minimum() -> None:
    # one battery of 800 W at 30 W of demand, half its minimum: nobody else carries it, and it stops all the same
    alone = FakeDevice("alone", 57.0, power=800)
    alone.power_setpoint = alone.power_actual = 30
    dist = make_distribution([alone])
    for second in range(200):
        dist.p1_time = 1000.0 + second
        dist.distribute_power(30, [alone])
        alone.power_actual = alone.power_setpoint
    assert alone.power_setpoint == 0
