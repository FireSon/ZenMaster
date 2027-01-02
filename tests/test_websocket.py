"""The panel's add command for devices: the driver's form, its identify step and the checks the HA subentry flow used to make."""

import asyncio
import importlib
import logging
import sys
import types
from datetime import datetime, timezone

import homeassistant.components.websocket_api as websocket_api
import homeassistant.core

from custom_components.zenmaster.anker.driver import AnkerDriver
from custom_components.zenmaster.const import DOMAIN
from test_subentries import _coord

# the decorators register the command with HA; in a test the plain coroutine is what we call
websocket_api.websocket_command = lambda schema: (lambda f: f)
websocket_api.async_response = lambda f: f
websocket_api.require_admin = lambda f: f
homeassistant.core.callback = lambda f: f
sys.modules.pop("custom_components.zenmaster.websocket", None)
websocket = importlib.import_module("custom_components.zenmaster.websocket")


class Connection:
    """Collects what the command answers."""

    def __init__(self) -> None:
        self.results: list = []

    def send_result(self, _id, result=None) -> None:
        self.results.append(result)

    def send_error(self, _id, code, message) -> None:
        self.results.append({"error": code, "message": message})


async def add(coord, kind: str, data: dict) -> dict:
    # one add command from the panel, the answer it gets
    connection = Connection()
    hass = types.SimpleNamespace(data={DOMAIN: {"entry": coord}})
    await websocket.ws_subentry_add(hass, connection, {"id": 1, "subentry_type": kind, "title": "", "data": data})
    return connection.results[-1]


def _devices(entry) -> list:
    return [s for s in entry.subentries.values() if s.subentry_type != "energy_manager"]  # the coordinator files its own manager subentry


def test_solar_history_converts_panel_power_units_to_watts() -> None:
    start = datetime(2026, 1, 1, 12, tzinfo=timezone.utc)
    daily = {
        "sensor.pv_kw": [{"start": start, "mean": 0.5}],
        "sensor.pv_w": [{"start": start, "mean": 500.0}],
    }
    ids = {
        "discharge_power_aggr": None,
        "charge_power_aggr": None,
        "grid_import_aggr": None,
        "grid_export_aggr": None,
        "savings_today": None,
    }

    days = websocket._history_days(
        daily,
        {},
        ids,
        {"sensor.pv_kw": 1000.0, "sensor.pv_w": 1.0},
        {},
        {},
    )

    assert days[0]["solar"] == 24.0


def test_a_marstek_is_added_by_its_ip_once() -> None:
    async def scenario() -> None:
        coord, entry = _coord()
        coord.resync = lambda changed=False: asyncio.sleep(0)  # the solver is not under test here
        coord.hass.async_create_task = asyncio.get_running_loop().create_task

        # the ip identifies a Marstek: it becomes the serial, the generation names it
        result = await add(coord, "marstek", {"product": "v3", "ip": "10.0.0.17", "port": 502})
        (sub,) = _devices(entry)
        assert result == {"ok": True, "subentry_id": sub.subentry_id}
        assert (sub.subentry_type, sub.title, sub.data["sn"]) == ("marstek", "VenusE_17", "10.0.0.17")
        assert "10.0.0.17" in coord.drivers["marstek"].devices

        # the same ip again, and a generation the driver does not know
        assert await add(coord, "marstek", {"product": "v3", "ip": "10.0.0.17"}) == {"ok": False, "errors": ["device_exists"]}
        assert await add(coord, "marstek", {"product": "v9", "ip": "10.0.0.18"}) == {"ok": False, "errors": ["unknown_product"]}
        assert len(_devices(entry)) == 1

    asyncio.run(scenario())


def test_an_mdns_find_reaches_only_the_drivers_of_its_service_type(monkeypatch) -> None:
    async def scenario() -> None:
        import custom_components.zenmaster.coordinator as coordinator_module

        coord, _entry = _coord()
        heard: list = []
        for driver in coord.drivers.values():
            monkeypatch.setattr(driver, "zeroconf_found", lambda name, ip, props, kind=driver.id: asyncio.sleep(0, result=heard.append((kind, name, ip, props))), raising=False)

        class Info:
            # a resolved advertisement: its address and its properties
            def __init__(self, service_type, name) -> None:
                self.name = name

            async def async_request(self, _zc, _timeout) -> bool:
                return True

            def parsed_addresses(self) -> list:
                return ["10.0.0.9"]

            decoded_properties = {"sn": "AZVDMWH1234567890"}

        monkeypatch.setattr(coordinator_module, "AsyncServiceInfo", Info)
        await coord._resolve_find(None, "_anker_power._udp.local.", "solarbank._anker_power._udp.local.")
        await coord._resolve_find(None, "_zendure._tcp.local.", "zendure-hyper-ABC._zendure._tcp.local.")
        assert heard == [("anker", "solarbank._anker_power._udp.local.", "10.0.0.9", {"sn": "AZVDMWH1234567890"}), ("zendure", "zendure-hyper-ABC._zendure._tcp.local.", "10.0.0.9", {"sn": "AZVDMWH1234567890"})]

    asyncio.run(scenario())


def test_an_anker_is_identified_by_the_serial_it_reports(monkeypatch) -> None:
    async def scenario() -> None:
        coord, entry = _coord()
        coord.resync = lambda changed=False: asyncio.sleep(0)
        coord.hass.async_create_task = asyncio.get_running_loop().create_task

        # nothing answers: the error comes back and nothing is filed
        monkeypatch.setattr(AnkerDriver, "probe", classmethod(lambda cls, ip, port=502: asyncio.sleep(0, result=None)))
        assert await add(coord, "anker", {"ip": "10.0.0.20"}) == {"ok": False, "errors": ["cannot_connect"]}

        # the serial it reports (17 characters, the product code at 4-7) is its identity and picks its model
        monkeypatch.setattr(AnkerDriver, "probe", classmethod(lambda cls, ip, port=502: asyncio.sleep(0, result="AZVDMWH1234567890")))
        result = await add(coord, "anker", {"ip": "10.0.0.20"})
        (sub,) = _devices(entry)
        assert result["ok"] and (sub.data["sn"], sub.data["product"], sub.data["ip"]) == ("AZVDMWH1234567890", "DMWH", "10.0.0.20")

    asyncio.run(scenario())


def test_play_hands_the_values_and_series_to_the_coordinator_and_sends_its_plan() -> None:
    # the stand-in coordinator records what play gets and gives a plan back; that plan is the answer
    calls: list = []

    async def play(values, series):
        calls.append((values, series))
        return {"slot": 0}

    coord = types.SimpleNamespace(distribution=None, play=play)
    connection = Connection()
    hass = types.SimpleNamespace(data={DOMAIN: {"entry": coord}})
    asyncio.run(websocket.ws_play(hass, connection, {"id": 1, "values": {"ev": {"current_soc": 0.2}}, "series": {"solar": [1.0]}}))
    assert calls == [({"ev": {"current_soc": 0.2}}, {"solar": [1.0]})]
    assert connection.results == [{"slot": 0}]


def test_play_without_a_plan_answers_not_ready() -> None:
    # play gives None while the planning is off: the panel gets the not_ready error
    async def play(values, series):
        return None

    coord = types.SimpleNamespace(distribution=None, play=play)
    connection = Connection()
    hass = types.SimpleNamespace(data={DOMAIN: {"entry": coord}})
    asyncio.run(websocket.ws_play(hass, connection, {"id": 1, "values": {}, "series": {}}))
    assert connection.results == [{"error": "not_ready", "message": "ZenMaster plan not ready yet"}]


def test_a_code_saved_with_the_prices_is_exchanged_after_the_rebuild() -> None:
    # the rebuild tick runs before authorise, so the code reaches the provider this save selected
    calls: list = []

    async def tick(rebuild=False):
        calls.append(("tick", rebuild))

    async def authorise(hass, otp):
        calls.append(("authorise", otp))

    async def scenario() -> None:
        prices = types.SimpleNamespace(authorise=authorise)
        config = types.SimpleNamespace(payload={}, deserialize_poly=lambda devices, section, payload: prices, serialize=lambda device, section, payload: None, save=lambda: asyncio.sleep(0))
        coord = types.SimpleNamespace(config=config, devices=[], drivers={}, prices=prices, distribution=None, _tick=tick)
        hass = types.SimpleNamespace(data={DOMAIN: {"entry": coord}}, async_create_task=asyncio.get_running_loop().create_task)
        await websocket.ws_save_schema(hass, Connection(), {"id": 1, "action": "edit", "section": "prices", "payload": {"provider": "zonneplan", "otp": "123456"}})
        await asyncio.sleep(0)

    asyncio.run(scenario())
    assert calls == [("tick", True), ("authorise", "123456"), ("tick", True)]


def test_the_panel_gets_only_the_log_lines_it_does_not_have() -> None:
    coord, _entry = _coord()
    for i in range(3):
        coord.log.emit(logging.LogRecord("custom_components.zenmaster.solver", logging.WARNING, "", 0, "line %d", (i,), None))
    connection = Connection()
    hass = types.SimpleNamespace(data={DOMAIN: {"entry": coord}})
    websocket.ws_get_log(hass, connection, {"id": 1, "after": 0})
    websocket.ws_get_log(hass, connection, {"id": 2, "after": 2})
    assert [[line["msg"] for line in r["lines"]] for r in connection.results] == [["line 0", "line 1", "line 2"], ["line 2"]]
    logging.getLogger("custom_components.zenmaster").removeHandler(coord.log)


def test_an_electric_boiler_needs_its_switch() -> None:
    async def scenario() -> None:
        coord, entry = _coord()
        coord.resync = lambda changed=False: asyncio.sleep(0)
        connection, hass = Connection(), types.SimpleNamespace(data={DOMAIN: {"entry": coord}}, config_entries=coord.hass.config_entries)
        for data, ok in (({"power_entity": "sensor.boiler"}, False), ({"boiler_switch": "switch.boiler"}, True)):
            await websocket.ws_subentry_add(hass, connection, {"id": 1, "subentry_type": "boiler_electric", "title": "Boiler", "data": data})
            assert connection.results[-1]["ok"] is ok and len(_devices(entry)) == ok
        assert connection.results[0]["errors"] == ["switch_missing"]

    asyncio.run(scenario())


class ProvisionError(Exception):
    """Stands in for HomeAssistantError, which the test stubs do not make an exception."""


def provision(monkeypatch, device, scanners: int = 1, sn: str = "AB3CD9") -> list:
    # one provision command from the pairing screen for a fleet with this one device, the answers it gets
    monkeypatch.setattr(websocket, "HomeAssistantError", ProvisionError)
    monkeypatch.setattr(websocket.bluetooth, "async_scanner_count", lambda hass, connectable: scanners)
    coord = types.SimpleNamespace(distribution=None, drivers={"zendure": types.SimpleNamespace(devices={"AB3CD9": device})})
    monkeypatch.setattr(websocket.websocket_api, "event_message", lambda _id, event: event)
    connection = Connection()
    connection.send_message = connection.results.append
    hass = types.SimpleNamespace(data={DOMAIN: {"entry": coord}})
    asyncio.run(websocket.ws_zendure_provision(hass, connection, {"id": 1, "sn": sn, "ssid": "home", "password": "s3cret-wifi"}))
    return connection.results


def test_the_pairing_screen_provisions_a_device_over_the_bluetooth_of_home_assistant(monkeypatch) -> None:
    # the device gets the network and the password as typed; its steps come before the answer, its own error is the answer
    calls: list = []

    async def ok(ssid, password, step):
        calls.append((ssid, password))
        step("switch", 25)

    async def unreachable(ssid, password, step):
        raise ProvisionError("SF800: not reachable over Bluetooth")

    assert provision(monkeypatch, types.SimpleNamespace(provision=ok)) == [{"step": "switch", "value": 25}, {"ok": True}]
    assert calls == [("home", "s3cret-wifi")]
    assert provision(monkeypatch, types.SimpleNamespace(provision=unreachable)) == [{"error": "failed", "message": "SF800: not reachable over Bluetooth"}]


def test_the_pairing_screen_hears_whether_the_device_arrived(monkeypatch) -> None:
    # after the browser's Bluetooth: what was on the broker before does not count, the device's own error is the answer
    monkeypatch.setattr(websocket, "HomeAssistantError", ProvisionError)

    async def scenario() -> None:
        async def arrived():
            assert not device._on_broker.is_set()

        async def gone():
            raise ProvisionError("SF800: not on the broker or the network")

        device = types.SimpleNamespace(arrived=arrived, _on_broker=asyncio.Event())
        device._on_broker.set()
        hass = types.SimpleNamespace(data={DOMAIN: {"entry": types.SimpleNamespace(distribution=None, drivers={"zendure": types.SimpleNamespace(devices={"AB3CD9": device})})}})
        connection = Connection()
        await websocket.ws_zendure_arrived(hass, connection, {"id": 1, "sn": "AB3CD9"})
        device.arrived = gone
        for sn in ("AB3CD9", "unknown"):
            await websocket.ws_zendure_arrived(hass, connection, {"id": 1, "sn": sn})
        assert connection.results == [{"ok": True}, {"error": "failed", "message": "SF800: not on the broker or the network"}, {"error": "not_found", "message": "zendure"}]

    asyncio.run(scenario())


def test_the_pairing_screen_hears_whether_a_configured_broker_lets_the_device_in(monkeypatch) -> None:
    # before the browser's Bluetooth sends the network: tested or not, or the step the broker stopped at as the error's code
    monkeypatch.setattr(websocket, "HomeAssistantError", ProvisionError)

    async def scenario() -> None:
        async def let_in(device_id):
            asked.append(device_id)
            return True

        async def stopped(device_id):
            err = ProvisionError("SF800: broker 10.0.0.5 refuses the login of the device")
            err.key = "login"
            raise err

        asked: list = []
        device = types.SimpleNamespace(broker_login=let_in)
        hass = types.SimpleNamespace(data={DOMAIN: {"entry": types.SimpleNamespace(distribution=None, drivers={"zendure": types.SimpleNamespace(devices={"AB3CD9": device})})}})
        connection = Connection()
        await websocket.ws_zendure_login(hass, connection, {"id": 1, "sn": "AB3CD9", "device_id": "simdev"})
        device.broker_login = stopped
        for sn in ("AB3CD9", "unknown"):
            await websocket.ws_zendure_login(hass, connection, {"id": 1, "sn": sn, "device_id": "simdev"})
        assert asked == ["simdev"]
        assert connection.results == [{"ok": True, "tested": True}, {"error": "login", "message": "SF800: broker 10.0.0.5 refuses the login of the device"}, {"error": "not_found", "message": "zendure"}]

    asyncio.run(scenario())


def test_the_firmware_check_button_fetches_the_list_now(monkeypatch) -> None:
    # without an account nothing is asked; a check answers with its time, a refused login with its reason
    asked: list = []

    async def refresh(driver):
        asked.append(driver)
        if driver.account_psw == "wrong":
            raise ValueError("login refused")
        driver.firmware_checked = 1234.0

    async def scenario():
        driver = types.SimpleNamespace(account="", account_psw="", firmware_checked=0.0)
        hass = types.SimpleNamespace(data={DOMAIN: {"entry": types.SimpleNamespace(distribution=None, drivers={"zendure": driver})}})
        connection = Connection()
        for account, psw in (("", ""), ("me@example.com", "pw"), ("me@example.com", "wrong")):
            driver.account, driver.account_psw = account, psw
            await websocket.ws_firmware_check(hass, connection, {"id": 1})
        assert connection.results == [{"error": "no_account", "message": "no_account"}, {"ok": True, "patch": {"firmware_checked": 1234.0}}, {"error": "failed", "message": "login refused"}] and len(asked) == 2

    monkeypatch.setattr(websocket, "firmware_refresh", refresh)
    asyncio.run(scenario())


def test_provisioning_is_refused_without_a_device_or_a_connectable_adapter(monkeypatch) -> None:
    # an unknown serial and a Home Assistant without a connectable adapter or proxy are answered at once, the device is not asked
    calls: list = []

    async def ok(ssid, password, step):
        calls.append((ssid, password))

    assert provision(monkeypatch, types.SimpleNamespace(provision=ok), sn="unknown") == [{"error": "not_found", "message": "zendure"}]
    assert provision(monkeypatch, types.SimpleNamespace(provision=ok), scanners=0) == [{"error": "no_bluetooth", "message": "Home Assistant has no Bluetooth adapter or proxy that can connect"}]
    assert calls == []


def _save_device(*saves: dict) -> types.SimpleNamespace:
    # these saves of one battery that delivers 400 W next to another one: the devices, the fleet, and what the saves started
    from custom_components.zenmaster.coordinator import Coordinator
    from zendure.test_zendure import calibration_device, written

    started: list = []

    async def tick(rebuild: bool = False) -> None:
        started.append(("tick", rebuild))

    async def reload(_entry_id: str) -> None:
        started.append("reload")

    async def scenario() -> types.SimpleNamespace:
        d, dist = calibration_device(50.0, days_ago=1)
        other = types.SimpleNamespace(state=0, kwh=0.0, soc_max=90, soc_min=10, power_off=lambda: started.append("other off"))
        dist.devices.append(other)
        d.subentry_id, d.state = "sub1", 4
        d.setpoint.update_value(400)
        entry = types.SimpleNamespace(subentries={"sub1": types.SimpleNamespace(data=dict(d.subentry_data()))})

        def update(entry, _sub, data: dict) -> None:
            entry.subentries["sub1"] = types.SimpleNamespace(data=data)

        def deserialize(_devices, _section, payload: dict):
            for key, value in payload.items():
                setattr(d, key, value)
            return d

        hass = types.SimpleNamespace(async_create_task=asyncio.get_running_loop().create_task, config_entries=types.SimpleNamespace(async_reload=reload, async_update_subentry=update))
        coord = types.SimpleNamespace(config=types.SimpleNamespace(deserialize_poly=deserialize), devices=[d], drivers={}, prices=None, distribution=dist, entry=entry, entry_id="entry", hass=hass, _tick=tick)
        coord.persist_device = lambda device: Coordinator.persist_device(coord, device)
        hass.data = {DOMAIN: {"entry": coord}}
        connection = Connection()
        for payload in saves:
            await websocket.ws_save_schema(hass, connection, {"id": 1, "action": "edit", "section": d.sn, "payload": payload})
            await asyncio.sleep(0)
        d.unload()
        return types.SimpleNamespace(d=d, other=other, fleet=dist.devices, started=started, results=connection.results, stored=entry.subentries["sub1"].data, sent=written(d, "outputLimit"))

    return asyncio.run(scenario())


def test_control_off_takes_only_that_battery_out_without_a_reload() -> None:
    r = _save_device({"allow_control": False})
    assert r.fleet == [r.other] and r.sent == [0] and r.d.power_setpoint == 0
    assert r.started == [("tick", True)] and r.results == [{"ok": True}] and r.stored["allow_control"] is False


def test_control_on_again_puts_the_battery_back_once_at_rest() -> None:
    r = _save_device({"allow_control": False}, {"allow_control": True})
    assert r.fleet == [r.other, r.d] and r.sent == [0, 0] and r.d.power_setpoint == 0
    assert r.started == [("tick", True)] * 2 and r.stored["allow_control"] is True


def test_another_setting_still_reloads() -> None:
    for patch in ({"ip": "192.0.2.7"}, {"ip": "192.0.2.7", "allow_control": False}):
        r = _save_device(patch)
        assert r.started == ["reload"] and r.d in r.fleet
