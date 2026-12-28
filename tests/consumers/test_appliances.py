import asyncio
from types import SimpleNamespace

from custom_components.zenmaster.solver.consumers.appliance import Appliance, _QUIET_S


class _Done:
    # the service call is recorded synchronously; awaiting it is a no-op
    def __await__(self):
        return iter(())


class _Hass:
    # records the switch service calls on_power triggers; async_call is duck-typed (sync here)
    def __init__(self, switch: str = "off") -> None:
        self.turned_off: list[tuple[str, str]] = []
        self.states = SimpleNamespace(get=lambda eid: SimpleNamespace(state=switch))

    def async_create_task(self, _result) -> None:
        return None

    @property
    def services(self) -> "_Hass":
        return self

    def async_call(self, domain: str, service: str, data: dict, blocking: bool = False) -> "_Done":
        self.turned_off.append((service, data.get("entity_id")))
        return _Done()  # awaitable for entry_prerun, ignorable for the create_task path in on_power


def _dw() -> tuple[Appliance, _Hass]:
    h = _Hass()
    d = Appliance()
    d.hass = h
    # a cycle of known size, so it can be armed
    d.kind = "dishwasher"
    d.switch_entity = "switch.dw"
    return d, h


def test_witnessed_start_arms_and_cuts() -> None:
    d, h = _dw()
    d.on_power(0.0, now=1000.0)                    # idle
    d.on_power(200.0, now=1000.0 + _QUIET_S)       # rise after a real rest -> arm + cut
    assert d.armed is True
    assert h.turned_off == [("turn_off", "switch.dw")]


def test_cold_start_already_running_is_not_interrupted() -> None:
    d, h = _dw()
    d.on_power(200.0, now=1000.0)      # first observation already above -> start not witnessed
    assert d.armed is False
    assert h.turned_off == []


def test_not_interrupted_after_two_minutes() -> None:
    d, h = _dw()
    d.on_power(0.0, now=1000.0)
    d.on_power(200.0, now=1001.0)      # witnessed start -> arms
    d.armed = False
    h.turned_off.clear()
    d.on_power(200.0, now=1001.0 + 130)   # 130s after start -> past the 2-min window
    assert d.armed is False
    assert h.turned_off == []


def test_busy_is_not_interrupted() -> None:
    d, h = _dw()
    d.busy = True
    d.on_power(0.0, now=1000.0)
    d.on_power(200.0, now=1001.0)
    assert d.armed is False
    assert h.turned_off == []


def test_power_off_resets_and_restart_rearms() -> None:
    d, h = _dw()
    d.on_power(0.0, now=1000.0)
    d.on_power(200.0, now=1000.0 + _QUIET_S)       # start -> arm
    d.armed = False
    h.turned_off.clear()
    d.on_power(0.0, now=9000.0)                    # power off
    d.on_power(200.0, now=9000.0 + _QUIET_S)       # rested again -> arm again
    assert d.armed is True
    assert h.turned_off == [("turn_off", "switch.dw")]


def test_a_pause_inside_a_cycle_never_cuts() -> None:
    # measured on the washing machine 24-08: 20 minutes at 3 W halfway, then the heating element again
    d, h = _dw()
    t = 1000.0
    d.on_power(0.0, now=t)
    d.on_power(1900.0, now=t + _QUIET_S)           # the real start, arms and cuts
    d.armed, d.busy = False, True
    h.turned_off.clear()
    t += _QUIET_S
    d.on_power(3.0, now=t + 60)                    # the machine goes quiet mid-programme
    d.busy = False                                 # the done-rule already ended the cycle for the books
    d.on_power(11.0, now=t + 60 + 20 * 60)         # 20 minutes later it draws again
    assert d.armed is False, "een pauze in het programma mag nooit als start tellen"
    assert h.turned_off == []


def test_hands_off_never_touches_the_switch() -> None:
    d, h = _dw()
    d.manage = False
    d.on_power(0.0, now=1000.0)
    d.on_power(200.0, now=1000.0 + _QUIET_S)
    assert d.armed is False
    assert h.turned_off == []


def test_the_button_hands_the_appliance_back() -> None:
    d, h = _dw()
    d.armed = True
    asyncio.run(d.command(h, "arm_off"))
    # handed back: the switch the arming cut goes back on
    assert d.manage is False and d.armed is False and h.turned_off == [("turn_on", "switch.dw")]
    h.turned_off.clear()
    d.on_power(0.0, now=1000.0)
    d.on_power(200.0, now=1000.0 + _QUIET_S)
    assert h.turned_off == []  # arming is off, so the switch is left alone
    asyncio.run(d.command(h, "arm_on"))
    assert d.manage is True
    d.on_power(0.0, now=9000.0)
    d.on_power(200.0, now=9000.0 + _QUIET_S)
    assert d.armed is True and h.turned_off == [("turn_off", "switch.dw")]


def test_the_rest_is_learned_from_history(monkeypatch) -> None:
    # four cycles, one with a 30-minute silence halfway: the rest becomes twice that silence
    from custom_components.zenmaster.solver.consumers import appliance as mod

    quarters = []
    for cycle in range(4):
        quarters += [1500.0, 1500.0]
        if cycle == 1:
            quarters += [0.0, 0.0, 1500.0, 1500.0]  # the pause inside this cycle: 2 x 15 min
        quarters += [0.0] * 8                       # two hours between cycles
    rows = [{"mean": q} for q in quarters for _ in range(3)]   # 15-min values back to 5-min rows

    class _Rec:
        async def async_add_executor_job(self, fn, *args):
            return {"sensor.dw_power": rows}

    monkeypatch.setattr(mod, "get_instance", lambda hass: _Rec())
    monkeypatch.setattr(mod, "statistics_during_period", lambda *a, **k: None)

    saved = {}
    d, h = _dw()
    d.power_entity = "sensor.dw_power"

    async def save_params(hass, params):
        saved.update(params)

    d.save_params = save_params
    h.states = type("S", (), {"get": staticmethod(lambda eid: None)})()
    lp = type("Lp", (), {"hass": h})()
    asyncio.run(d.calibrate(lp, None))

    assert d._quiet_s == 2 * 30 * 60, "twee keer de langste stilte binnen een cyclus"
    assert saved["quiet_s"] == d._quiet_s, "de geleerde rust moet mee de store in"
    assert d._quiet_s <= mod._QUIET_MAX_S and d._quiet_s >= mod._QUIET_S


def test_the_learned_rest_comes_back_after_a_restart() -> None:
    d, _ = _dw()

    async def load_params(hass):
        return {"profile": [1.0, 1.0], "quiet_s": 3600.0}

    d.load_params = load_params
    asyncio.run(d.restore(None))
    assert d._quiet_s == 3600.0 and d.cycle_duration_slots == 2


def test_the_status_is_published_to_its_own_sensor() -> None:
    # every status change writes straight to the consumer's state sensor, so the panel follows live
    from custom_components.zenmaster.solver.solver import EntryStatus

    d, _ = _dw()
    seen: list[tuple[str, str]] = []
    d.entities = {}  # as EntityDevice.__init__ leaves it
    d.entity_update = lambda key, value: seen.append((key, value))
    d.status = EntryStatus.running
    d.status = EntryStatus.none
    assert seen == [("state", "running"), ("state", "none")]


def test_hands_off_shows_as_its_own_status() -> None:
    from custom_components.zenmaster.solver.solver import EntryStatus

    d, h = _dw()
    asyncio.run(d.command(h, "arm_off"))
    assert d.status is EntryStatus.unmanaged
    asyncio.run(d.command(h, "arm_on"))
    assert d.status is EntryStatus.none


def test_the_row_buttons_come_from_the_appliance() -> None:
    # the override is the manage switch on the device, so the row keeps only the moment-to-moment actions
    ids = [a.id for a in Appliance.ACTIONS]
    assert ids == ["arm", "start", "stop", "skip"]
    when = {a.id: a.when for a in Appliance.ACTIONS}
    assert "running" in when["stop"] and "running" not in when["start"]


def _latest(armed: str, slots: int = 6) -> int:
    # run one prerun at the moment of arming and report the deadline place_block was given, in quarters
    from datetime import datetime
    from types import SimpleNamespace

    import numpy as np

    seen = {}
    d, _ = _dw()
    d.data = SimpleNamespace(id="appliance_power", data=np.zeros(204))  # entry_config normally makes this
    d._profile = [0.5] * slots
    d.armed, d._last_cal = True, datetime.now()
    now = datetime.fromisoformat(f"2026-08-30T{armed}+02:00")
    d.armed_at = now.timestamp()
    lp = SimpleNamespace(
        hass=None,
        price_buy=SimpleNamespace(data=[0.2] * 250), settle=12,
        globals={},
        place_block=lambda phase, profile, latest: (seen.setdefault("latest", latest), 0.0, 0), reasons={},
    )
    asyncio.run(d.entry_prerun(lp, now))
    return seen["latest"]


def test_armed_in_the_evening_is_due_at_eight() -> None:
    assert _latest("19:00") == 52   # 13 hours to 08:00


def test_armed_at_night_is_due_the_same_morning() -> None:
    assert _latest("02:00") == 24   # 6 hours to 08:00


def test_armed_in_the_morning_gets_four_hours() -> None:
    assert _latest("10:00") == 16   # four hours, ends 14:00
    assert _latest("13:14") == 15   # four hours would end 17:14, so the 17:00 cap trims it


def test_the_afternoon_deadline_never_passes_five() -> None:
    assert _latest("15:00") == 8   # four hours would be 19:00, but 17:00 wins


def test_from_five_the_evening_rule_takes_over() -> None:
    assert _latest("17:00") == 60  # 15 hours to 08:00, so it no longer has to squeeze in before dinner


def test_a_deadline_that_cannot_be_met_starts_now() -> None:
    assert _latest("15:45", slots=6) == 6  # five quarters left to 17:00, so the cycle is placed straight away


def test_the_arming_survives_a_restart() -> None:
    # the switch is off while armed: lose the flag on a restart and the appliance waits forever
    from custom_components.zenmaster.config import Config

    d, _ = _dw()
    d.id, d.armed, d.armed_at = "vaatwasser", True, 1788100000.0
    payload = {}
    Config().serialize(d, "vaatwasser", payload)
    assert payload["vaatwasser"]["armed"] is True and payload["vaatwasser"]["armed_at"] == 1788100000.0

    back, _ = _dw()
    back.id = "vaatwasser"
    Config().deserialize_poly([back], "vaatwasser", payload["vaatwasser"])
    assert back.armed is True and back.armed_at == 1788100000.0

    fields = {f.id: f for f in Appliance.CONFIG}
    assert fields["armed"].hidden and fields["armed_at"].hidden, "bewaard, maar niet in het formulier"


def test_a_lost_switch_command_is_sent_again() -> None:
    # the switch was unavailable at the planned moment: every next round asks again until power is seen
    from datetime import datetime
    from types import SimpleNamespace

    import numpy as np

    d, h = _dw()
    d.data = SimpleNamespace(id="appliance_power", data=np.zeros(204))
    d._profile = [0.5] * 4          # place_block puts this at slot 12, so the plan wants it on now
    now = datetime.now().astimezone()
    d.armed, d._last_cal = True, now
    # the plan puts the block at 'now'
    lp = SimpleNamespace(hass=h, price_buy=SimpleNamespace(data=[0.2] * 250), settle=12, globals={}, reasons={}, place_block=lambda *a: (0, 0.0, 0))

    for _ in range(2):
        asyncio.run(d.entry_prerun(lp, now))
        asyncio.run(d.entry_apply(lp))
    assert h.turned_off == [("turn_on", "switch.dw"), ("turn_on", "switch.dw")], "een verloren commando moet opnieuw"
    assert d.busy is False, "bezig pas als er stroom loopt"

    d.on_power(400.0, now=1000.0)   # the appliance really starts
    assert d.busy is True and d.status.name == "running"
    h.turned_off.clear()
    asyncio.run(d.entry_prerun(lp, now))
    asyncio.run(d.entry_apply(lp))
    assert h.turned_off == [], "eenmaal draaiend hoeft er niets meer gestuurd te worden"


def test_the_switch_being_on_voids_the_arming() -> None:
    # armed means we cut the power; a stale flag from the store must never switch an appliance on again
    from datetime import datetime

    import numpy as np

    d, h = _dw()
    now = datetime.now().astimezone()
    h.states = SimpleNamespace(get=lambda eid: SimpleNamespace(state="on", last_changed=now))  # turned on after the arming
    d.data = SimpleNamespace(id="appliance_power", data=np.zeros(204))
    d.armed, d.armed_at, d._last_cal, d._profile = True, now.timestamp() - 3600, now, [0.5] * 4
    lp = SimpleNamespace(hass=h, price_buy=SimpleNamespace(data=[0.2] * 250), settle=12, globals={}, reasons={}, place_block=lambda *a: (0, 0.0, 0))

    asyncio.run(d.entry_prerun(lp, now))
    asyncio.run(d.entry_apply(lp))
    assert d.armed is False and d.status.name == "none"
    assert h.turned_off == [], "met de schakelaar aan hoort er niets geschakeld te worden"


def test_the_switch_still_on_from_before_the_arming_keeps_it() -> None:
    # the switch-off is on its way: the plug still reports on from before the arming, which must not void it
    from datetime import datetime, timedelta

    import numpy as np

    d, h = _dw()
    now = datetime.now().astimezone()
    h.states = SimpleNamespace(get=lambda eid: SimpleNamespace(state="on", last_changed=now - timedelta(hours=1)))
    d.data = SimpleNamespace(id="appliance_power", data=np.zeros(204))
    d.armed, d.armed_at, d._last_cal, d._profile = True, now.timestamp(), now, [0.5] * 4
    lp = SimpleNamespace(hass=h, price_buy=SimpleNamespace(data=[0.2] * 250), settle=12, globals={}, reasons={}, place_block=lambda *a: (8, 0.0, 0))

    asyncio.run(d.entry_prerun(lp, now))
    assert d.armed is True, "het uit-commando is onderweg: de arming blijft staan"
    assert d.data.data[12 + 8] == 0.5, "en de cyclus wordt gepland"


def test_the_status_waits_for_real_power() -> None:
    from datetime import datetime

    import numpy as np

    d, h = _dw()
    d.data = SimpleNamespace(id="appliance_power", data=np.zeros(204))
    now = datetime.now().astimezone()
    d.armed, d.armed_at, d._last_cal, d._profile = True, now.timestamp(), now, [0.5] * 4
    lp = SimpleNamespace(hass=h, price_buy=SimpleNamespace(data=[0.2] * 250), settle=12, globals={}, reasons={}, place_block=lambda *a: (0, 0.0, 0))

    asyncio.run(d.entry_prerun(lp, now))
    assert d.status.name == "planned", "aangezet maar nog geen stroom: gepland, niet draaiend"
    d.on_power(400.0, now=1000.0)
    assert d.status.name == "running" and d.busy is True


def test_an_unavailable_switch_is_left_alone() -> None:
    # right after a restart the Zendure switch is unavailable: that says nothing, so neither switch nor void
    from datetime import datetime

    import numpy as np

    d, h = _dw()
    h.states = SimpleNamespace(get=lambda eid: SimpleNamespace(state="unavailable"))
    d.data = SimpleNamespace(id="appliance_power", data=np.zeros(204))
    now = datetime.now().astimezone()
    d.armed, d.armed_at, d._last_cal, d._profile = True, now.timestamp(), now, [0.5] * 4
    lp = SimpleNamespace(hass=h, price_buy=SimpleNamespace(data=[0.2] * 250), settle=12, globals={}, reasons={}, place_block=lambda *a: (0, 0.0, 0))

    asyncio.run(d.entry_prerun(lp, now))
    asyncio.run(d.entry_apply(lp))
    assert d.armed is True, "onbekende stand mag de arming niet wissen"
    assert h.turned_off == [], "en er wordt niets geschakeld zolang we de stand niet zien"

    h.states = SimpleNamespace(get=lambda eid: None)  # the entity does not exist yet right after a restart
    asyncio.run(d.entry_prerun(lp, now))
    asyncio.run(d.entry_apply(lp))
    assert h.turned_off == [], "een ontbrekende entiteit is geen bewijs dat de schakelaar uit staat"


def test_an_appliance_found_idle_can_be_armed_right_away() -> None:
    # after a restart the rest counter starts at zero; an appliance seen idle has clearly been resting
    d, h = _dw()
    d.on_power(0.0, now=1000.0)      # first reading after the restart: idle
    d.on_power(200.0, now=1060.0)    # one minute later it starts
    assert d.armed is True and h.turned_off == [("turn_off", "switch.dw")]


def test_power_while_unmanaged_keeps_its_own_status() -> None:
    # hands off: the appliance is out of the plan, so power drawn or not changes nothing, it stays "not managed"
    d, h = _dw()
    d.manage = False
    d.on_power(0.0, now=1000.0)
    d.on_power(400.0, now=1060.0)
    assert d.status.name == "unmanaged" and h.turned_off == [], "niet beheerd: geen armen, geen andere status"
    d.on_power(0.0, now=1200.0)
    assert d.status.name == "unmanaged"


def _planned_now(d: Appliance, h: _Hass):
    # the plan puts the armed cycle at 'now', so entry_prerun wants it running
    from datetime import datetime

    import numpy as np

    d.data = SimpleNamespace(id="appliance_power", data=np.zeros(204))
    d._profile = [0.5] * 4
    now = datetime.now().astimezone()
    d._last_cal = now
    d.armed_at = now.timestamp()  # armed at this moment, not on the test clock of on_power: a deadline long past lets the cycle go
    return SimpleNamespace(hass=h, price_buy=SimpleNamespace(data=[0.2] * 250), settle=12, globals={}, reasons={}, place_block=lambda *a: (0, 0.0, 0)), now


def test_with_a_pause_button_the_start_is_paused_and_resumed() -> None:
    # the appliance holds its own program: arming presses pause, the planned moment presses resume, the plug is never touched
    d, h = _dw()
    d.switch_type, d.switch_entity, d.pause_entity = "pause", "button.dw_resume", "button.dw_pause"
    h.states = SimpleNamespace(get=lambda eid: SimpleNamespace(state="2026-11-10T00:00:00+00:00"))  # a button's state is when it was last pressed
    d.on_power(0.0, now=1000.0)
    d.on_power(200.0, now=1000.0 + _QUIET_S)
    assert d.armed is True and h.turned_off == [("press", "button.dw_pause")]

    # resumed, also though a button never reads "off"
    lp, now = _planned_now(d, h)
    asyncio.run(d.entry_prerun(lp, now))
    asyncio.run(d.entry_apply(lp))
    assert h.turned_off[-1] == ("press", "button.dw_resume")


def test_with_remote_start_the_start_button_is_pressed_in_its_window() -> None:
    # remote start allowed arms the waiting program, the planned moment presses Start; a rise in power arms nothing and hands off presses nothing
    d, h = _dw()
    d.switch_type, d.switch_entity, d.status_entity = "remote", "button.dw_start", "binary_sensor.dw_remote_start_allowed"
    d.on_power(0.0, now=1000.0)
    d.on_power(200.0, now=1000.0 + _QUIET_S)
    assert d.armed is False and h.turned_off == []
    d.busy = False

    # remote start allowed: armed, planned now and Start pressed
    lp, now = _planned_now(d, h)
    h.states = SimpleNamespace(get=lambda eid: SimpleNamespace(state="on"))
    asyncio.run(d.entry_prerun(lp, now))
    asyncio.run(d.entry_apply(lp))
    assert d.armed is True and d.status.name == "planned" and h.turned_off == [("press", "button.dw_start")]

    # hands off while armed: nothing is pressed
    d.release()
    assert d.armed is False and h.turned_off == [("press", "button.dw_start")]


def test_with_an_automation_nothing_is_switched() -> None:
    # the automation acts on the status: armed, then planned; ZenMaster calls nothing, also with a switch still filled in
    d, h = _dw()
    d.switch_type = "automation"
    d.on_power(0.0, now=1000.0)
    d.on_power(200.0, now=1000.0 + _QUIET_S)
    assert d.armed is True and d.status.name == "armed"
    lp, now = _planned_now(d, h)
    asyncio.run(d.entry_prerun(lp, now))
    asyncio.run(d.entry_apply(lp))
    assert d.status.name == "planned" and h.turned_off == []


def test_the_arm_action_arms_without_switching() -> None:
    # an appliance that waits without drawing (a remote start) is armed by the button an automation presses
    d, h = _dw()
    d.switch_type = "remote"
    asyncio.run(d.command(h, "arm"))
    assert d.armed is True and d.armed_at > 0 and d.status.name == "armed" and h.turned_off == []

def test_the_arm_action_cuts_a_plug_and_ends_busy() -> None:
    # a plug appliance armed by the button is cut, so it waits for its window instead of running on
    d, h = _dw()
    asyncio.run(d.command(h, "start"))
    asyncio.run(d.command(h, "arm"))
    assert d.armed is True and d.busy is False and d.status.name == "armed" and h.turned_off[-1] == ("turn_off", "switch.dw")


def test_the_arm_action_pauses_a_pause_resume_appliance() -> None:
    # a pause/resume appliance armed by the button is paused, so it waits for its window instead of running on
    d, h = _dw()
    d.switch_type, d.switch_entity, d.pause_entity = "pause", "button.dw_resume", "button.dw_pause"
    asyncio.run(d.command(h, "arm"))
    assert d.armed is True and d.busy is False and h.turned_off == [("press", "button.dw_pause")]


def test_the_program_duration_sets_the_cycle_length() -> None:
    # the appliance's own estimate stretches the learned profile to its length; minutes count too, no value keeps the learned cycle
    d, h = _dw()
    d._profile, d.duration_entity = [1.0, 0.5], "sensor.dw_program_time"
    for state, unit, length in (("1.0", "h", 4), ("45", "min", 3), ("unavailable", "h", 2)):
        h.states = SimpleNamespace(get=lambda eid, s=state, u=unit: SimpleNamespace(state=s, attributes={"unit_of_measurement": u}))
        assert len(d.cycle()) == length
    h.states = SimpleNamespace(get=lambda eid: SimpleNamespace(state="1.0", attributes={"unit_of_measurement": "h"}))
    assert d.cycle()[0] == 1.0 and d.cycle()[-1] == 0.5, "de niveaus blijven, alleen de lengte verandert"


def _remote() -> tuple[Appliance, _Hass]:
    # a remote start appliance whose remote start allowed sensor reads on
    d, h = _dw()
    d.switch_type, d.switch_entity, d.status_entity = "remote", "button.dw_start", "binary_sensor.dw_remote_start_allowed"
    h.states = SimpleNamespace(get=lambda eid: SimpleNamespace(state="on"))
    return d, h


def test_a_stopped_or_skipped_program_is_not_armed_again() -> None:
    # remote start stays allowed after Stop or Skip: the program is declined, so neither the status nor the next solve arms it again
    for action in ("stop", "skip"):
        d, h = _remote()
        lp, now = _planned_now(d, h)
        d.on_status("on")
        assert d.armed is True
        asyncio.run(d.command(h, action))
        d.on_status("on")
        asyncio.run(d.entry_prerun(lp, now))
        asyncio.run(d.entry_apply(lp))
        assert d.armed is False and d.declined is True and h.turned_off == [], action


def test_the_declined_program_is_forgotten_when_the_appliance_leaves_its_waiting_state() -> None:
    # unavailable says nothing, so the program stays declined; remote start off ends it and the next program is armed again
    d, h = _remote()
    d.on_status("on")
    asyncio.run(d.command(h, "skip"))
    d.on_status("unavailable")
    d.on_status("on")
    assert d.declined is True and d.armed is False
    d.on_status("off")
    d.on_status("on")
    assert d.declined is False and d.armed is True


def test_arming_by_hand_ends_the_declining() -> None:
    d, h = _remote()
    d.on_status("on")
    asyncio.run(d.command(h, "stop"))
    asyncio.run(d.command(h, "arm"))
    assert d.declined is False and d.armed is True


def test_the_declining_survives_a_restart() -> None:
    # remote start is still allowed after a restart: lose the flag and the declined program is armed again
    from custom_components.zenmaster.config import Config

    d, _ = _dw()
    d.id, d.declined = "vaatwasser", True
    payload = {}
    Config().serialize(d, "vaatwasser", payload)
    back, _ = _dw()
    back.id = "vaatwasser"
    Config().deserialize_poly([back], "vaatwasser", payload["vaatwasser"])
    assert back.declined is True and {f.id: f for f in Appliance.CONFIG}["declined"].hidden


def _later(armed: str, now: str, start_time: str = "", busy: bool = False) -> tuple[Appliance, int | None]:
    # armed at one moment, one prerun at a later one: the appliance and the deadline place_block was given, None when nothing was placed
    from datetime import datetime

    import numpy as np

    seen = {}
    d, _ = _dw()
    d.data = SimpleNamespace(id="appliance_power", data=np.zeros(204))
    d._profile = [0.5] * 6
    d.armed, d.busy, d._last_cal, d.latest_start_time = True, busy, datetime.now(), start_time
    d.armed_at = datetime.fromisoformat(f"2026-08-30T{armed}+02:00").timestamp()
    lp = SimpleNamespace(hass=None, price_buy=SimpleNamespace(data=[0.2] * 250), settle=12, globals={}, place_block=lambda phase, profile, latest: (seen.setdefault("latest", latest), 0.0, 0), reasons={})
    asyncio.run(d.entry_prerun(lp, datetime.fromisoformat(f"2026-08-30T{now}+02:00")))
    return d, seen.get("latest")


def test_past_its_deadline_without_power_the_cycle_is_let_go() -> None:
    # armed at 10:00, due at 14:00: placed until then, let go and declined after it
    d, latest = _later("10:00", "13:59")
    assert d.armed is True and latest == 6
    d, latest = _later("10:00", "14:01")
    assert d.armed is False and d.declined is True and d.status.name == "aborted" and latest is None and not d.data.data.any()


def test_a_cycle_armed_just_before_its_deadline_gets_its_own_length() -> None:
    # armed at 15:59, due at 17:00: it starts at once and has the six quarters of its cycle to show power
    d, latest = _later("15:59", "16:05")
    assert d.armed is True and latest == 6
    d, latest = _later("15:59", "18:30")
    assert d.armed is False and d.status.name == "aborted"


def test_a_cycle_that_runs_is_never_let_go() -> None:
    d, latest = _later("10:00", "15:00", busy=True)
    assert d.armed is True and d.declined is False


def test_a_latest_start_time_counts_from_the_arming() -> None:
    # armed at 20:00 with a start by 22:00: finished by 23:30, and let go after it instead of moving to the next day
    d, latest = _later("20:00", "20:00", start_time="22:00")
    assert latest == 14
    d, latest = _later("20:00", "23:15", start_time="22:00")
    assert d.armed is True and latest == 6
    d, latest = _later("20:00", "23:31", start_time="22:00")
    assert d.armed is False and d.declined is True and d.status.name == "aborted"


def _daily(hours: float = 3.0, power: float = 2.0):
    # a boiler on a plug with hours per day; run() does one planning round at a moment, with the block placed `start` quarters ahead
    from datetime import datetime

    import numpy as np

    d, h = _dw()
    d.kind, d.power_rating, d.daily_duration = "custom", power, hours
    d.data = SimpleNamespace(id="appliance_power", data=np.zeros(204))
    plug = SimpleNamespace(state="off", last_changed=None)
    h.states = SimpleNamespace(get=lambda eid: plug if eid == "switch.dw" else None)
    asked = []

    def run(moment: str, start: int = 0):
        now = datetime.fromisoformat(f"2026-08-{moment}+02:00")
        d._last_cal = now
        place = lambda phase, profile, latest: (asked.append((len(profile), latest)), (start, 0.0, 0))[1]
        lp = SimpleNamespace(hass=h, price_buy=SimpleNamespace(data=[0.2] * 250), settle=12, globals={}, reasons={}, place_block=place)
        h.turned_off.clear()
        asyncio.run(d.entry_prerun(lp, now))
        asyncio.run(d.entry_apply(lp))
        for service, _ in h.turned_off:
            plug.state, plug.last_changed = service.removeprefix("turn_"), now
        return [service for service, _ in h.turned_off]

    return d, plug, asked, run


def test_a_daily_run_is_armed_once_a_day_and_ends_after_its_hours() -> None:
    d, _, asked, run = _daily()
    # the first round of the day arms it, due at midnight: twelve quarters in ninety-six
    assert run("30T00:00:04", start=8) == [] and d.armed is True and asked[-1] == (12, 96)
    assert run("30T02:00:04") == ["turn_on"]
    d.on_power(2000.0, now=1000.0)
    # the plug is on: it runs, and what is left stays in the plan as load
    assert run("30T02:15:02") == [] and d.status.name == "running" and d.armed is False
    assert asked[-1] == (11, 11) and list(d.data.data[12:24]) == [2.0] * 11 + [0.0]
    # the thermostat stops it: no new cycle, the plug stays on for its hours
    d.on_power(0.0, now=5000.0)
    assert run("30T04:45:02") == [] and d.busy is True
    assert run("30T05:00:02") == ["turn_off"] and d.busy is False and d.status.name == "none" and not d.data.data.any()
    # done for today, armed again tomorrow
    assert run("30T05:15:02") == [] and d.started_at == 0.0 and d.armed is False
    assert run("30T23:45:02") == [] and d.armed is False
    run("31T00:00:02", start=8)
    assert d.armed is True


def test_a_daily_run_ends_on_time_after_a_restart() -> None:
    # the plug reports a new moment after a restart, the kept start still sets the end
    from datetime import datetime

    from custom_components.zenmaster.config import Config

    d, _, _, run = _daily()
    run("30T02:00:04")
    run("30T02:15:02")
    d.id = "boiler"
    payload = {}
    Config().serialize(d, "boiler", payload)
    back, plug, _, run = _daily()
    back.id = "boiler"
    Config().deserialize_poly([back], "boiler", payload["boiler"])
    assert back.started_at == d.started_at > 0 and {f.id: f for f in Appliance.CONFIG}["started_at"].hidden
    plug.state, plug.last_changed = "on", datetime.fromisoformat("2026-08-30T04:00:00+02:00")
    assert run("30T04:45:02") == []
    assert run("30T05:00:02") == ["turn_off"]


def test_a_lost_switch_off_is_asked_again() -> None:
    d, plug, _, run = _daily(hours=0.25)
    run("30T02:00:04")
    run("30T02:15:02")
    plug.state = "on"
    assert run("30T02:30:02") == ["turn_off"]


def test_a_daily_run_skipped_or_stopped_waits_for_tomorrow() -> None:
    for action in ("skip", "stop"):
        d, plug, _, run = _daily()
        run("30T00:00:04", start=8)
        asyncio.run(d.command(d.hass, action))
        assert run("30T00:15:02") == [] and d.armed is False
        run("31T00:00:02", start=8)
        assert d.armed is True and d.declined is False


def test_a_plug_switched_on_by_hand_is_the_daily_run() -> None:
    # it is not cut as a witnessed start, and it goes off after its hours
    from datetime import datetime

    d, plug, _, run = _daily()
    run("30T00:00:04", start=60)
    plug.state, plug.last_changed = "on", datetime.fromisoformat("2026-08-30T10:00:05+02:00")
    d.on_power(0.0, now=1000.0)
    d.on_power(2000.0, now=10000.0)
    assert plug.state == "on"
    assert run("30T10:15:02") == [] and d.armed is False and d.status.name == "running"
    assert run("30T13:00:02") == ["turn_off"]


def test_the_hours_per_day_win_over_the_learned_duration() -> None:
    d, *_ = _daily()
    d._profile = [2.0, 1.5]
    assert d.cycle() == [2.0, 1.5] + [0.0] * 10
    d._profile = [2.0] * 20
    assert d.cycle() == [2.0] * 12
    # 0 hours, another switch type or hands off: the learned cycle, as before
    for key, value in (("daily_duration", 0.0), ("switch_type", "automation"), ("manage", False)):
        d, *_ = _daily()
        d._profile = [2.0] * 20
        setattr(d, key, value)
        assert d.cycle() == [2.0] * 20 and d._daily == 0


def test_a_daily_run_keeps_the_latest_start_time() -> None:
    d, _, asked, run = _daily()
    d.latest_start_time = "06:00"
    run("30T00:00:04", start=8)
    assert asked[-1] == (12, 36), "started by six, so finished by nine"
