"""Coordinator._track_p1 unit tests: entity_id pattern -> slot/sign/factor mapping."""

import asyncio
from types import SimpleNamespace

import pytest

from conftest import fake_hass
import custom_components.zenmaster.coordinator as coordinator_module
from custom_components.zenmaster.binary_sensor import HaBinarySensor
from custom_components.zenmaster.const import DistributionMode, Phase
from custom_components.zenmaster.coordinator import Coordinator
from custom_components.zenmaster.number import HaNumber
from custom_components.zenmaster.select import HaSelect
from custom_components.zenmaster.sensor import HaSensor
from custom_components.zenmaster.solver.consumers.short_load import ShortLoad
from tests.playground.live import live_set

for cls in (HaSensor, HaNumber, HaBinarySensor, HaSelect):
    cls.add = staticmethod(lambda *a, **k: None)  # no HA platform in tests


def power_entity(eid: str, uom: str = "W", platform: str = "", uid: str = "") -> SimpleNamespace:
    # the unique_id is the entity name unless a test gives the one its integration makes
    return SimpleNamespace(entity_id=eid, original_device_class="power", device_class=None, unit_of_measurement=uom, platform=platform, unique_id=uid or eid.split(".")[1])


def make_coordinator(monkeypatch, entities: list) -> tuple[Coordinator, list]:
    hass = fake_hass()
    coord = Coordinator(hass)
    calls: list[tuple] = []
    coord.track = lambda eid, cb, factor=1, **kw: calls.append((eid, factor, cb))  # capture instead of HA event tracking
    monkeypatch.setattr(coordinator_module, "async_track_entity_registry_updated_event", lambda hass, ids, action: lambda: None)
    monkeypatch.setattr(coordinator_module.er, "async_entries_for_device", lambda reg, did: entities)
    return coord, calls


def test_track_p1_net_total_wins_and_phases_map(monkeypatch) -> None:
    entities = [
        power_entity("sensor.p1_power"),  # net total
        power_entity("sensor.p1_power_produced"),  # skipped: the net total wins over the pair
        power_entity("sensor.p1_power_consumed"),
        power_entity("sensor.p1_power_phase_1"),
        power_entity("sensor.p1_power_produced_phase_2"),
        power_entity("sensor.p1_power_phase_3"),
        SimpleNamespace(entity_id="sensor.p1_energy", original_device_class="energy", device_class=None, unit_of_measurement="kWh", platform="", unique_id="p1_energy"),  # not power: filtered out
    ]
    coord, calls = make_coordinator(monkeypatch, entities)
    coord._track_p1("device")
    assert coord.p1_slots["total"] == [("sensor.p1_power", 1)]
    assert coord.p1_slots["l1"] == [("sensor.p1_power_phase_1", 1)]
    assert coord.p1_slots["l2"] == [("sensor.p1_power_produced_phase_2", -1)]
    assert coord.p1_slots["l3"] == [("sensor.p1_power_phase_3", 1)]

    # only the total is tracked; the phases are read along with it, a produced phase through its negative factor
    assert [e for e, _, _ in calls] == ["sensor.p1_power"]
    assert coord.p1_entities[Phase.l2] == [("sensor.p1_power_produced_phase_2", -1)]
    values = {"sensor.p1_power": "1200", "sensor.p1_power_phase_1": "500", "sensor.p1_power_produced_phase_2": "400", "sensor.p1_power_phase_3": "300"}
    coord.hass.states = SimpleNamespace(get=lambda eid: SimpleNamespace(state=values[eid]))
    got = {}

    async def process(p1, power, now):
        got["p1"], got["power"] = p1, power

    coord.distribution._process_p1 = process
    coord.hass.async_create_task = asyncio.run
    coord._p1_changed(0)
    assert (got["p1"], got["power"]) == (1200, [0.0, 500, -400, 300])


def test_a_short_load_comes_off_the_demand_only(monkeypatch) -> None:
    # a Quooker of 2 kW on a smart plug, a short-load consumer: the battery does not follow it, the meter, its phases and the phase guard keep the real reading
    coord, _ = make_coordinator(monkeypatch, [power_entity("sensor.p1_power"), *(power_entity(f"sensor.p1_power_phase_{n}") for n in (1, 2, 3))])
    coord._track_p1("device")
    quooker = ShortLoad()
    quooker.power_entity = "sensor.quooker_power"
    coord.consumers.append(quooker)
    values = {"sensor.p1_power": ("2300", "W"), "sensor.p1_power_phase_1": ("2300", "W"), "sensor.p1_power_phase_2": ("0", "W"), "sensor.p1_power_phase_3": ("0", "W"), "sensor.quooker_power": ("2.0", "kW")}
    coord.hass.states = SimpleNamespace(get=lambda eid: SimpleNamespace(state=values[eid][0], attributes={"unit_of_measurement": values[eid][1]}))
    got = {}

    async def process(p1, power, now):
        got["p1"], got["power"] = p1, power

    coord.distribution._process_p1 = process
    coord.hass.async_create_task = asyncio.run
    coord._p1_changed(0)
    assert coord.distribution.ignored == 2000.0
    assert (got["p1"], got["power"][1]) == (2300, 2300), "the meter keeps the real reading"

    # the demand the battery follows is the meter without the Quooker
    d = coord.distribution
    seen = []
    d.update_telemetry, d.update_order, d.wear_date, d.order_date = lambda p1: 0, lambda: None, float("inf"), float("inf")
    d.update_setpoint = lambda mode, setpoint, solar, now, elapsed: seen.append(setpoint) or 0
    d.update_power = lambda charging, setpoint, elapsed: None
    d.mode = DistributionMode.SMART_DISCHARGING
    asyncio.run(type(d)._process_p1(d, 2300, [0.0, 2300, 0.0, 0.0], 1000.0))
    assert seen == [300]


def test_an_unreadable_p1_total_part_skips_the_reading(monkeypatch, caplog) -> None:
    # a pair with one part unavailable is no grid total: the reading is skipped with one warning per outage; an unreadable phase counts as 0 W
    coord, _ = make_coordinator(monkeypatch, [])
    coord.p1_entities = [[("sensor.p1_consumed", 1), ("sensor.p1_produced", -1)], [("sensor.p1_power_phase_1", 1)], [], []]
    values = {"sensor.p1_consumed": "unavailable", "sensor.p1_produced": "0", "sensor.p1_power_phase_1": "unknown"}
    coord.hass.states = SimpleNamespace(get=lambda eid: SimpleNamespace(state=values[eid]))
    got = []

    async def process(p1, power, now):
        got.append((p1, power[1]))

    coord.distribution._process_p1 = process
    coord.hass.async_create_task = asyncio.run
    coord._p1_changed(0)
    coord._p1_changed(0)
    assert got == [] and caplog.text.count("sensor.p1_consumed cannot be read") == 1
    values["sensor.p1_consumed"] = "1000"
    coord._p1_changed(0)
    assert got == [(1000, 0.0)] and coord._p1_missing == ""


def test_a_new_manual_power_or_mode_runs_the_distribution_at_once(monkeypatch) -> None:
    # a slow meter reports once a minute: a change of manual power or mode reads the meter as it stands and runs the distribution right away
    coord, _ = make_coordinator(monkeypatch, [power_entity("sensor.p1_power")])
    coord.distribution.entities["manual_power"].entity_id = "number.zenmaster_manual_power"
    coord.distribution.entities["mode"].entity_id = "select.zenmaster_mode"
    tracked = {}
    coord.track = lambda eid, cb, factor=None, **kw: tracked.__setitem__(eid, (cb, kw))
    coord._track_p1("device")
    assert set(tracked) == {"sensor.p1_power", "number.zenmaster_manual_power", "select.zenmaster_mode"}
    assert tracked["select.zenmaster_mode"][1] == {"keep": True, "raw": True}, "the mode state is text: raw, or it is dropped as no number"

    coord.hass.states = SimpleNamespace(get=lambda eid: SimpleNamespace(state="-300"))
    runs = []

    async def process(p1, power, now):
        runs.append(p1)

    coord.distribution._process_p1 = process
    coord.hass.async_create_task = asyncio.run
    for eid, state in (("number.zenmaster_manual_power", "140.0"), ("select.zenmaster_mode", "manual")):
        tracked[eid][0](state)  # what the handler hands on for a state change of that entity
    assert runs == [-300, -300], "each change runs the distribution once on the meter as it stands"


def test_track_p1_pair_without_net(monkeypatch) -> None:
    entities = [power_entity("sensor.grid_power_consumed"), power_entity("sensor.grid_power_produced", uom="kW")]
    coord, calls = make_coordinator(monkeypatch, entities)
    coord._track_p1("device")
    assert coord.p1_slots["total"] == [("sensor.grid_power_consumed", 1), ("sensor.grid_power_produced", -1000)]  # the solver gets the factor too, for the base load
    assert coord.p1_entities[Phase.all] == [("sensor.grid_power_consumed", 1), ("sensor.grid_power_produced", -1000)]  # sign and kW -> W factor in one
    assert [e for e, _, _ in calls] == ["sensor.grid_power_consumed", "sensor.grid_power_produced"]


def test_track_p1_phase_letters_map(monkeypatch) -> None:
    # Shelly and Huawei name their phases "Phase A/B/C", so the entity id carries phase_a/b/c, not a digit
    entities = [
        power_entity("sensor.grid_total_power"),  # a net total so no notification is raised
        power_entity("sensor.shelly_phase_a_power"),
        power_entity("sensor.huawei_phase_b_active_power"),
        power_entity("sensor.meter_phase_c_power"),
    ]
    coord, _ = make_coordinator(monkeypatch, entities)
    coord._track_p1("device")
    assert coord.p1_slots["l1"] == [("sensor.shelly_phase_a_power", 1)]
    assert coord.p1_slots["l2"] == [("sensor.huawei_phase_b_active_power", 1)]
    assert coord.p1_slots["l3"] == [("sensor.meter_phase_c_power", 1)]


def test_track_p1_dutch_phases_map(monkeypatch) -> None:
    # a HomeWizard in a Dutch HA names its phases "Vermogen fase 1/2/3": they are phases, not totals that count the grid twice
    entities = [power_entity("sensor.p1_meter_vermogen"), power_entity("sensor.p1_meter_vermogen_fase_1"), power_entity("sensor.p1_meter_vermogen_fase_2"), power_entity("sensor.p1_meter_vermogen_fase_3")]
    coord, _ = make_coordinator(monkeypatch, entities)
    coord._track_p1("device")
    assert coord.p1_slots["total"] == [("sensor.p1_meter_vermogen", 1)]
    assert coord.p1_slots["l1"] == [("sensor.p1_meter_vermogen_fase_1", 1)]
    assert coord.p1_slots["l2"] == [("sensor.p1_meter_vermogen_fase_2", 1)]
    assert coord.p1_slots["l3"] == [("sensor.p1_meter_vermogen_fase_3", 1)]


def test_track_p1_reads_the_phases_on_child_devices(monkeypatch) -> None:
    # HA 2026.12: a Shelly Pro 3EM puts each phase on a child device, kept in child_devices and not in devices
    on_device = {"meter": [power_entity("sensor.shellypro3em_total_active_power")], **{f"ph_{p}": [power_entity(f"sensor.shellypro3em_phase_{p}_active_power")] for p in "abc"}}
    coord, _ = make_coordinator(monkeypatch, [])
    registry = SimpleNamespace(devices=[], child_devices=[SimpleNamespace(id=f"ph_{p}", parent_device_id="meter") for p in "abc"])
    monkeypatch.setattr(coordinator_module.dr, "async_get", lambda hass: registry)
    monkeypatch.setattr(coordinator_module.er, "async_entries_for_device", lambda reg, did: on_device[did])
    coord._track_p1("meter")
    assert coord.p1_slots["total"] == [("sensor.shellypro3em_total_active_power", 1)]
    assert [coord.p1_slots[p] for p in ("l1", "l2", "l3")] == [[(f"sensor.shellypro3em_phase_{p}_active_power", 1)] for p in "abc"]


def test_track_p1_skips_the_capacity_tariff_entities(monkeypatch) -> None:
    # a HomeWizard P1 in Belgium also gives the monthly peak and the quarter average in W; added to the total they fake an import
    entities = [
        power_entity("sensor.p1_digital_meter_power", platform="homewizard"),
        power_entity("sensor.p1_digital_meter_peak_demand_current_month", platform="homewizard"),
        power_entity("sensor.p1_digital_meter_active_average_demand", platform="homewizard"),
    ]
    coord, calls = make_coordinator(monkeypatch, entities)
    coord._track_p1("device")
    assert coord.p1_slots["total"] == [("sensor.p1_digital_meter_power", 1)]
    assert [e for e, _, _ in calls] == ["sensor.p1_digital_meter_power"]


def test_track_p1_skips_the_secondary_clamp(monkeypatch: pytest.MonkeyPatch) -> None:
    # Anker's Smart Meter Gen 2 has a second clamp that measures something else than the grid; on a phase next to the main clamp it counts that phase twice
    keys = ("total_active_power", *(f"phase_{n}_active_power" for n in "123"))
    entities = [power_entity(f"sensor.meter_{ct}_{key}", platform="anker_solix_official", uid=f"01abc_{ct}_{key}") for ct in ("primary", "secondary") for key in keys]
    coord, _ = make_coordinator(monkeypatch, entities)
    coord._track_p1("device")
    assert coord.p1_slots == {"total": [("sensor.meter_primary_total_active_power", 1)], **{f"l{n}": [(f"sensor.meter_primary_phase_{n}_active_power", 1)] for n in "123"}}


def test_track_p1_skips_the_statistics_entities(monkeypatch: pytest.MonkeyPatch) -> None:
    # Tibber's average, minimum and maximum, DSMR's threshold and HomeWizard's battery group are no grid readings
    keys = ("power", "average_power", "min_power", "max_power", "actual_threshold_electricity", "battery_group_power")
    coord, _ = make_coordinator(monkeypatch, [power_entity(f"sensor.meter_{key}") for key in keys])
    coord._track_p1("device")
    assert coord.p1_slots["total"] == [("sensor.meter_power", 1)]


def test_track_p1_huawei_phase_sign_flips(monkeypatch) -> None:
    # Huawei signs the grid export-positive, so its phases are negated against the import-positive convention
    entities = [
        power_entity("sensor.power_meter_active_power", platform="huawei_solar", uid="HV1_power_meter_active_power"),  # a total so no notification is raised
        *(power_entity(f"sensor.inverter_phase_{p}_active_power", platform="huawei_solar", uid=f"HV1_active_grid_{p.upper()}_power") for p in "abc"),  # the name says inverter, the unique_id says grid
    ]
    coord, _ = make_coordinator(monkeypatch, entities)
    coord._track_p1("device")
    assert coord.p1_slots["l1"] == [("sensor.inverter_phase_a_active_power", -1)]
    assert coord.p1_slots["total"] == [("sensor.power_meter_active_power", -1)]


def test_track_p1_on_our_own_meters_needs_no_profile(monkeypatch: pytest.MonkeyPatch) -> None:
    # the Deye's meter device carries only its grid: the total and the phases go by name
    keys = ("grid_power", "phase1_power", "phase2_power", "phase3_power")
    coord, _ = make_coordinator(monkeypatch, [power_entity(f"sensor.deye_78_meter_{key}", platform="zenmaster") for key in keys])
    coord._track_p1("device")
    assert coord.p1_slots["total"] == [("sensor.deye_78_meter_grid_power", 1)]
    assert [coord.p1_slots[phase] for phase in ("l1", "l2", "l3")] == [[(f"sensor.deye_78_meter_phase{number}_power", 1)] for number in (1, 2, 3)]

    # the Zendure smart meter on the same platform keeps its total
    coord, _ = make_coordinator(monkeypatch, [power_entity(f"sensor.smartmeter_{k}", platform="zenmaster") for k in ("total_power", "phase1_power", "phase2_power", "phase3_power")])
    coord._track_p1("device")
    assert coord.p1_slots["total"] == [("sensor.smartmeter_total_power", 1)]


@pytest.mark.parametrize(("platform", "sensors", "total", "phases"), [
    # per brand its Dutch entity names with the unique_id key the integration gives them, and what the grid total and the phases are
    ("dsmr", {"verbruikt_vermogen": "current_electricity_usage", "geproduceerd_vermogen": "current_electricity_delivery", "actuele_drempelwaarde_elektriciteit": "actual_threshold_electricity", **{f"verbruikt_vermogen_fase_l{n}": f"instantaneous_active_power_l{n}_positive" for n in (1, 2, 3)}, **{f"geproduceerd_vermogen_fase_l{n}": f"instantaneous_active_power_l{n}_negative" for n in (1, 2, 3)}}, {"verbruikt_vermogen": 1, "geproduceerd_vermogen": -1}, 2),
    ("tibber", {"vermogen": "rt_power", "opgewekt_vermogen": "rt_powerProduction", "gemiddeld_vermogen": "rt_averagePower", "minimaal_vermogen": "rt_minPower", "maximaal_vermogen": "rt_maxPower"}, {"vermogen": 1, "opgewekt_vermogen": -1}, 0),
    ("youless", {"huidig_stroomverbruik": "usage", "extra_stroomverbruik": "extra_usage", "gemiddelde_piek": "average_peak", "maandpiek": "month_peak", **{f"vermogen_fase_{n}": f"phase_{n}_power" for n in (1, 2, 3)}}, {"huidig_stroomverbruik": 1}, 1),
    ("anker_solix", {"grid_power": "grid_power_signed", "grid_usage": "grid_to_home_power", "grid_export": "photovoltaic_to_grid_power", **{f"grid_power_l{n}": f"grid_power_signed_l{n}" for n in (1, 2, 3)}, **{f"system_output_l{n}": f"system_output_power_signed_l{n}" for n in (1, 2, 3)}}, {"grid_power": 1}, 1),
    ("plugwise", {"netto_elektriciteit": "net_electricity_point", **{f"elektriciteitsverbruik_fase_{w}": f"electricity_phase_{w}_consumed" for w in ("one", "two", "three")}}, {"netto_elektriciteit": 1}, 1),
    ("discovergy", {"totaal_vermogen": "power", **{f"vermogen_fase_{n}": f"power{n}" for n in (1, 2, 3)}}, {"totaal_vermogen": 1}, 1),
])
def test_track_p1_reads_the_unique_id_in_any_language(monkeypatch, platform: str, sensors: dict, total: dict, phases: int) -> None:
    coord, _ = make_coordinator(monkeypatch, [power_entity(f"sensor.meter_{name}", platform=platform, uid=f"E0012345_{key}") for name, key in sensors.items()])
    coord._track_p1("device")
    assert coord.p1_slots["total"] == [(f"sensor.meter_{name}", sign) for name, sign in total.items()]
    assert [len(coord.p1_slots[phase]) for phase in ("l1", "l2", "l3")] == [phases] * 3


def test_track_p1_stops_without_one_net_or_one_pair(monkeypatch, caplog) -> None:
    # a lone phase_1 is no phase: with the total next to it the grid would count twice, so the regulator gets no total and the user is told what was found
    said = []
    monkeypatch.setattr(coordinator_module.persistent_notification, "async_create", lambda hass, text, *a: said.append(text))
    coord, calls = make_coordinator(monkeypatch, [power_entity("sensor.p1_power"), power_entity("sensor.p1_power_phase_1")])
    with caplog.at_level("INFO"):
        coord._track_p1("device")
    assert coord.p1_slots == {"total": [], "l1": [], "l2": [], "l3": []} and not calls
    assert "found: sensor.p1_power, sensor.p1_power_phase_1" in said[0]
    assert "P1 meter  (auto)" in caplog.text, "what was chosen is an event for the Diagnostics tab"

    # one phase configured: the lone phase sensor only stays out of the total
    coord.distribution.phases = 1
    coord._track_p1("device")
    assert coord.p1_slots == {"total": [("sensor.p1_power", 1)], "l1": [], "l2": [], "l3": []}


def test_track_p1_takes_the_users_own_entities(monkeypatch) -> None:
    # the meter gives two totals; the user's own choice replaces them and the phases stay those of the device
    coord, calls = make_coordinator(monkeypatch, [power_entity("sensor.p1_power"), power_entity("sensor.p1_other_power"), *(power_entity(f"sensor.p1_power_phase_{n}") for n in (1, 2, 3))])
    coord.hass.states = SimpleNamespace(get=lambda eid: SimpleNamespace(state="1", attributes={"unit_of_measurement": "kW" if eid == "sensor.my_export" else "W"}))
    d = coord.distribution
    d.p1_source, d.p1_total = "total", "sensor.my_net"
    coord._track_p1("device")
    assert coord.p1_slots["total"] == [("sensor.my_net", 1)] and coord.p1_slots["l1"] == [("sensor.p1_power_phase_1", 1)]
    assert [e for e, _, _ in calls] == ["sensor.my_net"]

    d.p1_source, d.p1_consumed, d.p1_produced = "pair", "sensor.my_import", "sensor.my_export"
    coord._track_p1("device")
    assert coord.p1_slots["total"] == [("sensor.my_import", 1), ("sensor.my_export", -1000)]


def test_track_p1_follows_a_renamed_entity(monkeypatch) -> None:
    # a renamed entity of the P1 device is collected again; a renamed own entity keeps its place under its new id, in the settings too
    coord, _ = make_coordinator(monkeypatch, [power_entity("sensor.p1_power_new")])
    coord.hass.states = SimpleNamespace(get=lambda eid: SimpleNamespace(state="1", attributes={"unit_of_measurement": "W"}))
    saved: list = []
    coord._driver_save = lambda obj: asyncio.sleep(0, saved.append(obj.p1_total))
    renamed = lambda old, new: asyncio.run(coord._p1_renamed(SimpleNamespace(data={"action": "update", "entity_id": new, "old_entity_id": old, "changes": {}})))
    renamed("sensor.p1_power", "sensor.p1_power_new")
    assert coord.p1_entities[Phase.all] == [("sensor.p1_power_new", 1)] and saved == []
    d = coord.distribution
    d.p1_source, d.p1_total = "total", "sensor.my_net"
    renamed("sensor.my_net", "sensor.my_net_new")
    assert d.p1_total == "sensor.my_net_new" and saved == ["sensor.my_net_new"] and coord.p1_entities[Phase.all] == [("sensor.my_net_new", 1)]


def test_track_p1_takes_the_users_own_entity_without_a_device(monkeypatch) -> None:
    # a template sensor has no device: no meter entities, the own entity is the total
    coord, calls = make_coordinator(monkeypatch, [])
    coord.hass.states = SimpleNamespace(get=lambda eid: SimpleNamespace(state="1", attributes={"unit_of_measurement": "W"}))
    d = coord.distribution
    d.p1_source, d.p1_total = "total", "sensor.my_net"
    coord._track_p1("")
    assert coord.p1_slots == {"total": [("sensor.my_net", 1)], "l1": [], "l2": [], "l3": []}
    assert [e for e, _, _ in calls] == ["sensor.my_net"]


def test_play_gives_a_plan_and_writes_nothing(monkeypatch) -> None:
    # the coordinator on the live solver of the playground tests, planning on: play gives a plan and the hass records no call
    live, entries, now, hass = live_set()
    coord, _ = make_coordinator(monkeypatch, [])
    coord.solver, coord.distribution.planning = live, True
    hass.out.clear()
    plan = asyncio.run(coord.play({"ev": {"connected": False}}, {}))
    assert plan is not None and plan["slot"] == live.plan()["slot"]
    assert hass.out == []


def test_track_takes_the_unit_from_a_state_that_comes_later(monkeypatch) -> None:
    # a kW sensor without a state when it is tracked (its integration loads later): its first value still reads in watts
    coord = Coordinator(fake_hass())
    coord.hass.states = SimpleNamespace(get=lambda eid: None)
    handlers = []
    monkeypatch.setattr(coordinator_module, "ha_callback", lambda f: f)  # the HA stub's decorator is a dummy
    monkeypatch.setattr(coordinator_module, "async_track_state_change_event", lambda hass, ids, handler: handlers.append(handler) or (lambda: None))
    got = []
    coord.track("sensor.solax_ac_power", got.append)
    handlers[0](SimpleNamespace(data={"new_state": SimpleNamespace(state="2.5", attributes={"unit_of_measurement": "kW"})}))
    assert got == [2500.0]


@pytest.mark.parametrize("planning", [True, False])
def test_open_meteo_is_called_15_to_60_s_before_the_quarter_while_the_solver_is_on(monkeypatch, planning: bool) -> None:
    # the timer runs a minute before the quarter and picks a delay of at most 45 s
    coord, _ = make_coordinator(monkeypatch, [])
    coord.distribution, delays = SimpleNamespace(planning=planning), []
    monkeypatch.setattr(coordinator_module, "async_call_later", lambda hass, delay, action: delays.append((delay, action)))
    asyncio.run(coord._plan_meteo(None))
    assert [action for _, action in delays] == [coord.forecast.fetch] * planning
    assert all(0 <= delay <= 45 for delay, _ in delays)
