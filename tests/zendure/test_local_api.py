"""Local control: the register reply with the API address, and the API ZenMaster answers for its own devices."""

import asyncio
import json
from types import SimpleNamespace

from conftest import fake_hass
from custom_components.zenmaster.binary_sensor import HaBinarySensor
from custom_components.zenmaster.distribution import Distribution
from custom_components.zenmaster.number import HaNumber
from custom_components.zenmaster.select import HaSelect
from custom_components.zenmaster.sensor import HaSensor
from custom_components.zenmaster.zendure.broker import packet, text
from custom_components.zenmaster.zendure.device import ConnectionType
from custom_components.zenmaster.zendure.driver import ZendureDriver
from custom_components.zenmaster.zendure.firmware import esp_version
from custom_components.zenmaster.zendure.local_api import answer, firmware_file, hems_id, local
from custom_components.zenmaster.zendure.local_api import connect as local_connect
from test_broker import connect, published, read, start
from test_broker import make_driver as broker_driver

for cls in (HaSensor, HaNumber, HaBinarySensor, HaSelect):
    cls.add = staticmethod(lambda *a, **k: None)  # no HA platform in tests


def make_driver() -> ZendureDriver:
    hass = fake_hass()
    driver = ZendureDriver(hass, "entry", [], Distribution(hass, "entry"))
    local(driver)
    driver.api_url = "http://192.168.1.250:8123/api/zenmaster/zendure"
    driver.register_params["apiUrl"] = driver.api_url  # what the connect routine sets
    driver.broker_host = "192.168.1.250"
    return driver


def make_device(**kw) -> SimpleNamespace:
    # what the API reads of a device: address, keys, firmware and the two SoC knobs in percent
    knobs = {"minSoc": SimpleNamespace(_attr_native_value=10, factor=0.1), "socSet": SimpleNamespace(_attr_native_value=94, factor=0.1)}
    return SimpleNamespace(**{"ip": "192.168.1.24", "device_key": "Cd3wbW9V", "sn": "HED4NENBN470562", "esp_version": 12309, "entities": knobs, **kw})


class Client:
    def __init__(self) -> None:
        self.sent: list[tuple[str, dict]] = []

    def publish(self, topic: str, payload: str) -> None:
        self.sent.append((topic, json.loads(payload)))


def test_register_reply_carries_the_api_address_and_discovers() -> None:
    driver = make_driver()
    found: list = []
    driver.on_discovered = found.append
    client = Client()
    driver._on_device_message(client, ConnectionType.LOCAL, "/65174u/Cd3wbW9V/register", "65174u", "Cd3wbW9V", "register", {"params": {"deviceSn": "HED4NENBN470562", "token": "tok"}})
    topic, reply = client.sent[0]
    assert topic == "iot/65174u/Cd3wbW9V/register/replay"
    assert reply["result"] == 0 and reply["token"] == "tok"
    assert reply["params"] == {"result": 0, "token": "tok", "apiUrl": driver.api_url, "userId": 38555}
    assert found[0]["sn"] == "HED4NENBN470562" and found[0]["product"] == "solarflow1600ac+"
    # register re-enables the aliyun log upload in the firmware, so the reply is followed by enable_log:false
    assert client.sent[1] == ("iot/65174u/Cd3wbW9V/dev/debug", {"enable_log": False})


def test_plain_driver_register_reply_has_no_api_address() -> None:
    hass = fake_hass()
    driver = ZendureDriver(hass, "entry", [], Distribution(hass, "entry"))
    client = Client()
    driver._on_device_message(client, ConnectionType.LOCAL, "/65174u/Cd3wbW9V/register", "65174u", "Cd3wbW9V", "register", {"params": {"deviceSn": "HED4NENBN470562", "token": "tok"}})
    # only the reply with its params: no API address and no log upload switch-off
    assert client.sent == [("iot/65174u/Cd3wbW9V/register/replay", {"token": "tok", "result": 0, "params": {"result": 0, "token": "tok", "userId": 38555}})]


def test_driver_with_the_extras_is_the_zendure_driver_for_the_panel() -> None:
    from custom_components.zenmaster.config import Config

    driver = make_driver()
    driver.id = "zendure"
    config, schema = {}, {}
    Config().serialize_poly(driver, config, schema)
    assert config["zendure"]["kind"] == "ZendureDriver"
    assert [f["id"] for f in schema["zendure"]][-5:] == ["account", "account_psw", "firmware_checked", "firmware_check", "firmware_catalog"]

    # a plain driver does not show the account, and the class list is left alone
    hass = fake_hass()
    plain = ZendureDriver(hass, "entry", [], Distribution(hass, "entry"))
    config, schema = {}, {}
    Config().serialize_poly(plain, config, schema)
    assert not {"account", "account_psw"} & {f["id"] for f in schema["zendure"]}
    assert ZendureDriver.CONFIG is plain.CONFIG and len(driver.CONFIG) == len(ZendureDriver.CONFIG) + 5


def test_account_is_saved_from_the_panel_and_loaded_at_setup() -> None:
    from custom_components.zenmaster.config import Config

    # the panel save: the section onto the driver, then the driver into the Store payload
    config = Config()
    driver = make_driver()
    assert config.deserialize_poly([driver], "zendure", {"account": "me@example.com", "account_psw": "pw"}) is driver
    assert (driver.account, driver.account_psw) == ("me@example.com", "pw")
    config.serialize(driver, "zendure", config.payload)
    assert {k: config.payload["zendure"][k] for k in ("account", "account_psw")} == {"account": "me@example.com", "account_psw": "pw"}

    # the setup load of the coordinator: a new driver with the extras gets the stored account
    back = make_driver()
    config.deserialize(back, back.CONFIG)
    assert (back.account, back.account_psw) == ("me@example.com", "pw")



def account_driver(secret) -> tuple[ZendureDriver, list, list]:
    # a driver with an account whose token call answers secret (an exception is raised); the asks and the saves recorded, the firmware check left out
    driver, asked, saved = make_driver(), [], []
    driver.account, driver.account_psw = "me@example.com", "pw"
    driver.hass.async_create_task = lambda coro: coro.close()

    async def ha_secret():
        asked.append(1)
        if isinstance(secret, Exception):
            raise secret
        return secret

    async def on_save(d):
        saved.append(d.apptoken)

    driver.catalog.ha_secret, driver.on_save = ha_secret, on_save
    return driver, asked, saved


async def test_the_token_is_fetched_once_with_the_account_and_stored() -> None:
    driver, asked, saved = account_driver("dG9rZW4=")
    await local_connect(driver)
    assert driver.apptoken == "dG9rZW4=" and saved == ["dG9rZW4="]
    # a stored token: no login on the next connect
    await local_connect(driver)
    assert asked == [1] and saved == ["dG9rZW4="]


async def test_no_token_from_the_account_warns_and_carries_on(caplog) -> None:
    for secret in (ValueError("login refused"), {"no": "string"}):
        driver, asked, saved = account_driver(secret)
        await local_connect(driver)
        assert asked == [1] and saved == [] and driver.apptoken == "" and "Zendure token from the account" in caplog.text


def test_api_answers_only_known_devices() -> None:
    driver = make_driver()
    driver.devices["HED4NENBN470562"] = make_device()
    assert answer(driver, "192.168.1.99", "zen-iot/platform/config", {"deviceKey": "Cd3wbW9V"})[0] == 404
    assert answer(driver, "192.168.1.24", "zen-iot/platform/config", {"deviceKey": "other"})[0] == 404
    status, data = answer(driver, "192.168.1.24", "zen-iot/platform/config", {"deviceKey": "Cd3wbW9V"})
    assert status == 200 and data["data"]["configs"] == {"realTimeRate": 2, "mqttUrl": "192.168.1.250"}
    assert answer(driver, "192.168.1.24", "tdengine/zen-iot/report/energy", {"deviceKey": "Cd3wbW9V"})[0] == 404


def test_hems_base_for_zensdk3_with_the_device_limits() -> None:
    driver = make_driver()
    driver.devices["a"] = make_device()
    status, data = answer(driver, "192.168.1.24", "zen-iot/hems/base", {"deviceKey": "Cd3wbW9V"})
    assert status == 200 and data["data"] == {"hemsId": hems_id("HED4NENBN470562"), "minSoc": 100, "socSet": 940}
    # zenSDK 2 gets no hemsId: it needs mode and chargeMode, not tested there
    driver.devices["a"] = make_device(esp_version=0)
    assert answer(driver, "192.168.1.24", "zen-iot/hems/base", {"deviceKey": "Cd3wbW9V"})[0] == 404


def test_hems_id_and_version() -> None:
    assert hems_id("HED4NENBN470562") == hems_id("HED4NENBN470562")
    assert 100000 <= hems_id("WOB1NHMCN032288") < 1000000 and hems_id("WOB1NHMCN032288") != hems_id("WOB1NHMCN032390")
    assert esp_version(12309) == "3.0.21" and esp_version(12306) == "3.0.18"


def test_ota_list_and_files_only_for_the_pending_device(tmp_path) -> None:
    driver = make_driver()
    driver.firmware_dir = str(tmp_path)
    (tmp_path / "fw.bin").write_bytes(b"x")
    (tmp_path / "other.bin").write_bytes(b"y")
    ota = {"id": 424, "protocol": "V_1", "moduleList": [{"module": "ESP32", "firmwareUrl": "http://h/api/zenmaster/zendure/fw/fw.bin"}]}
    driver.devices["a"] = make_device()
    driver.ota["HED4NENBN470562"] = ota
    assert answer(driver, "192.168.1.24", "zen-iot/ota/preFetch", {"deviceKey": "Cd3wbW9V"})[1]["data"] == ota
    assert firmware_file(driver, "192.168.1.24", "fw.bin") == str(tmp_path / "fw.bin")
    assert firmware_file(driver, "192.168.1.24", "other.bin") is None
    assert firmware_file(driver, "192.168.1.24", "../secrets.bin") is None
    assert firmware_file(driver, "192.168.1.99", "fw.bin") is None


def make_solarflow(driver: ZendureDriver):
    # a real SolarFlow on the driver, fed over the broker path
    from custom_components.zenmaster.zendure.solarflow import ZendureSolarFlow

    device = ZendureSolarFlow(driver.hass, None, None, "SF1600_62", {"prodkey": "65174u", "device_id": "Cd3wbW9V", "sn": "HED4NENBN470562"}, "solarFlow1600AC+", 1600, -1600)
    device.driver = driver
    for e in device.entities.values():
        e.hass = None
    driver.devices[device.sn] = device
    return device


async def test_energy_report_time_sync_and_firmware_report() -> None:
    import asyncio

    driver = make_driver()
    driver.hass.loop = asyncio.get_running_loop()
    device = make_solarflow(driver)
    client = Client()
    try:
        # the 1.5 s energy report sets the two powers
        driver._on_device_message(client, ConnectionType.LOCAL, "/65174u/Cd3wbW9V/properties/energy", "65174u", "Cd3wbW9V", "properties/energy", {"properties": {"chargePower": 0, "outputPower": 300, "minSoc": 100}})
        assert device.home_output == 300 and device.power_actual == 300 and device.mqtt is client

        # the answer to a read by name sets them the same way; the echo of getAll makes no entity
        driver._on_device_message(client, ConnectionType.LOCAL, "/65174u/Cd3wbW9V/properties/read/reply", "65174u", "Cd3wbW9V", "properties/read/reply", {"properties": {"outputHomePower": 450, "gridInputPower": 0, "getAll": 1}})
        assert device.power_actual == 450 and device.entities["getAll"] is None

        # the time request is answered, and the log upload is switched off with it
        driver._on_device_message(client, ConnectionType.LOCAL, "/65174u/Cd3wbW9V/time-sync", "65174u", "Cd3wbW9V", "time-sync", {"messageId": 1})
        assert [t for t, _ in client.sent] == ["iot/65174u/Cd3wbW9V/time-sync/reply", "iot/65174u/Cd3wbW9V/dev/debug"]
        assert client.sent[1][1] == {"enable_log": False}

        # the firmware report tells zenSDK 2 from 3
        driver._on_device_message(client, ConnectionType.LOCAL, "/65174u/Cd3wbW9V/firmware/report", "65174u", "Cd3wbW9V", "firmware/report", {"modules": [{"module": "MASTER", "version": 4107}, {"module": "ESP32", "version": 12309}]})
        assert device.esp_version == 12309 and device.modules["MASTER"] == 4107
    finally:
        device.unload()


async def test_broker_time_sync_switches_the_log_upload_off() -> None:
    device = SimpleNamespace(ip="127.0.0.1", device_key="Cd3wbW9V", prodkey="65174u", connection=0, mqtt=None, _on_broker=asyncio.Event())
    driver = broker_driver({"HED4NENBN470562": device})
    local(driver)
    broker, port = await start(driver)
    try:
        reader, writer = await connect(port)

        # connect and subscribe: the reporting is kicked off right after
        writer.write(packet(0x10, text("MQTT") + b"\x04\x02\x00\x1e" + text("Cd3wbW9V")))
        assert await read(reader) == (0x20, b"\0\0")
        writer.write(packet(0x82, b"\0\x01" + text("iot/65174u/Cd3wbW9V/#") + b"\x01"))
        assert await read(reader) == (0x90, b"\0\x01\0")
        assert published((await read(reader))[1]) == ("iot/65174u/Cd3wbW9V/properties/read", {"properties": ["getAll"]})

        # its time request is answered over this connection, and the log upload is switched off with it
        writer.write(packet(0x30, text("/65174u/Cd3wbW9V/time-sync") + b'{"messageId": 2}'))
        topic, reply = published((await read(reader))[1])
        assert topic == "iot/65174u/Cd3wbW9V/time-sync/reply" and reply["messageId"] == 2
        assert published((await read(reader))[1]) == ("iot/65174u/Cd3wbW9V/dev/debug", {"enable_log": False})
        writer.close()
    finally:
        broker.close()
