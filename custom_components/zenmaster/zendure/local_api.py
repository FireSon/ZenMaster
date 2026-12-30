"""The cloud API of the Zendure devices, answered by ZenMaster itself: platform config, HEMS base and firmware."""

from __future__ import annotations

import json
import logging
import os
import re
import time
import zlib
from datetime import timedelta
from functools import partial
from typing import Any

from aiohttp import web
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.http import HomeAssistantView
from homeassistant.helpers.network import is_cloud_connection

from ..config import ConfigField
from ..const import DOMAIN
from ..update import HaUpdate
from .driver import ZendureDriver
from .firmware import FirmwareCatalog, manifest, versions

_LOGGER = logging.getLogger(__name__)

API_PATH = f"/api/{DOMAIN}/zendure"
REAL_TIME_RATE = 2  # seconds between the reports of a zenSDK 2 device; zenSDK 3 never fetches the platform config
NOT_HERE = (404, {"code": 404, "success": False, "msg": "not here"})
CHECK_DAYS = 30  # the firmware list is fetched at most once in this many days
OTA_TIMEOUT = 180  # seconds without a progress message before a pending update counts as failed


def hems_id(sn: str) -> int:
    # a fixed id per device, derived from its serial: unique in practice, so no two devices form an LCN cluster
    return 100000 + zlib.crc32(sn.encode()) % 900000


def device_at(driver: ZendureDriver, ip: str, body: dict) -> Any:
    # the device the request comes from: its own address, and the device key it sends must be its own
    if (d := next((d for d in driver.devices.values() if getattr(d, "ip", None) == ip), None)) is None:
        return None
    if (key := str(body.get("deviceKey") or "")) and d.device_key and key != d.device_key:
        return None
    return d


def soc_raw(device: Any, key: str) -> int | None:
    # a SoC limit in the unit of the device (permille), from the number the user sees in percent
    if (e := device.entities.get(key)) is None or getattr(e, "_attr_native_value", None) is None:
        return None
    return int(round(e._attr_native_value / e.factor))


def answer(driver: ZendureDriver, ip: str, path: str, body: dict) -> tuple[int, dict]:
    # one cloud call of a device on the LAN; anything ZenMaster does not serve gets a 404 and changes nothing
    if (d := device_at(driver, ip, body)) is None:
        return NOT_HERE
    ok = {"code": 200, "success": True, "msg": ""}
    if path.endswith("zen-iot/platform/config"):
        # zenSDK 2 takes its broker from here once it has a platform config, so the broker is always in it
        return 200, {**ok, "data": {"configs": {"realTimeRate": REAL_TIME_RATE, "mqttUrl": driver.broker_host}}}
    if path.endswith("zen-iot/platform/config/reply"):
        return 200, ok
    if path.endswith("zen-iot/hems/base") and d.esp_version >= 0x3000:
        # the hemsId switches on the 1.5 s energy report; HEMS keeps the limits of the device itself
        data = {"hemsId": hems_id(d.sn), **{k: v for k in ("minSoc", "socSet") if (v := soc_raw(d, k)) is not None}}
        return 200, {**ok, "data": data}
    if path.endswith("zen-iot/ota/preFetch") and (ota := driver.ota.get(d.sn)):
        return 200, {**ok, "data": ota}
    return NOT_HERE


def firmware_file(driver: ZendureDriver, ip: str, name: str) -> str | None:
    # a firmware file only for the device that has it in its pending update
    if (d := device_at(driver, ip, {})) is None or not (ota := driver.ota.get(d.sn)) or not re.fullmatch(r"[\w.\-]+\.bin", name):
        return None
    if name not in {m["firmwareUrl"].rsplit("/", 1)[-1] for m in ota["moduleList"]}:
        return None
    return path if os.path.isfile(path := os.path.join(driver.firmware_dir, name)) else None


class ZendureApiView(HomeAssistantView):
    """The API address the devices get at registration; only devices of the fleet get an answer."""

    url = f"{API_PATH}/{{path:.*}}"
    name = f"api:{DOMAIN}:zendure"
    requires_auth = False  # the devices cannot log in; the address and device key of the fleet stand in for it

    def __init__(self, hass: Any) -> None:
        self.hass = hass

    def _driver(self) -> ZendureDriver | None:
        # the driver of the running coordinator: a reload builds a new one, the view stays registered
        return next((c.drivers["zendure"] for c in self.hass.data.get(DOMAIN, {}).values() if hasattr(c, "drivers")), None)

    async def post(self, request: web.Request, path: str) -> web.Response:
        # a request through Home Assistant Cloud never comes from a device
        if is_cloud_connection(self.hass) or (driver := self._driver()) is None:
            return web.json_response(NOT_HERE[1], status=404)
        try:
            body = json.loads(await request.text() or "{}")
        except ValueError:
            body = {}
        status, data = answer(driver, request.remote or "", path, body if isinstance(body, dict) else {})
        _LOGGER.debug("Zendure API %s %s -> %s", request.remote, path, status)
        return web.json_response(data, status=status)

    async def get(self, request: web.Request, path: str) -> web.StreamResponse:
        # the firmware files of a pending update, with Range so a device can resume a broken download
        if is_cloud_connection(self.hass) or (driver := self._driver()) is None or not path.startswith("fw/"):
            return web.Response(status=404)
        if (file := firmware_file(driver, request.remote or "", path[3:])) is None:
            return web.Response(status=404)
        return web.FileResponse(file)


def local(driver: ZendureDriver) -> None:
    # ZenMaster's local extras on the Zendure driver: the API above, the log upload off and the firmware update
    driver.catalog = FirmwareCatalog(driver)
    driver._catalog_unsub = None
    driver.account = ""  # the Zendure app login, only for the firmware catalog
    driver.account_psw = ""
    driver.api_url = ""  # the API address a device gets at registration
    driver.firmware_dir = driver.hass.config.path(f"{DOMAIN}_firmware") if hasattr(getattr(driver.hass, "config", None), "path") else ""
    driver.ota = {}  # serial -> the pending firmware update, the list the device fetches from the API
    driver.ota_watch = {}  # serial -> the timer that ends a pending update without progress messages
    driver.ota_wait = {}  # serial -> the future the install waits on until its update ends
    driver.firmware_checked = 0.0  # when the firmware list was last fetched, kept over a restart
    driver.firmware_catalog = {}  # hidden: the fetched firmware list, shown after a restart without a login
    # the account settings at the end of the driver's own list; the class list stays as it is
    driver.CONFIG = [
        *driver.CONFIG,
        ConfigField("account", {"text": {}}, cast=str, required=False, section_key="account"),
        ConfigField("account_psw", {"text": {"type": "password"}}, cast=str, required=False, section_key="account"),
        ConfigField("firmware_checked", {"datetime": {}}, cast=float, required=False, readonly=True, section_key="account"),
        ConfigField("firmware_check", {"button": {"label": "Firmware controleren", "command": "firmware_check"}}, cast=None, required=False, readonly=True, section_key="account"),
        ConfigField("firmware_catalog", {"text": {}}, cast=dict, required=False, hidden=True),
    ]
    driver.on_connect, driver.on_unload, driver.on_message, driver.on_register = connect, unload, device_message, register_reply


async def connect(driver: ZendureDriver) -> None:
    # the API address a device gets at registration, set before the broker answers one
    ip, port = await driver._lan_address()
    driver.api_url = f"http://{ip}:{port}{API_PATH}"
    # both zenSDK versions store the API address from the reply and leave the cloud API
    driver.register_params["apiUrl"] = driver.api_url

    # the API view is registered once per HA run; it finds the driver of the running coordinator itself
    if (data := getattr(driver.hass, "data", None)) is not None and hasattr(driver.hass, "http") and not data.get(f"{DOMAIN}_zendure_api"):
        data[f"{DOMAIN}_zendure_api"] = True
        driver.hass.http.register_view(ZendureApiView(driver.hass))

    # no token yet: fetched once with the account and stored; the driver's token route runs on it right after this
    if not driver.apptoken and driver.account and driver.account_psw:
        try:
            token = await driver.catalog.ha_secret()
        except Exception as err:
            _LOGGER.warning("Zendure token from the account: %s", err)
        else:
            # the answer's data is taken as the token when it is a string
            if not isinstance(token, str) or not token:
                _LOGGER.warning("Zendure token from the account: no token in the answer")
            else:
                driver.apptoken = token
                if driver.on_save is not None:
                    await driver.on_save(driver)

    # the stored firmware list shows at once; the account is asked now and daily after, only when a check is due
    driver.catalog.entries = driver.firmware_catalog
    driver.hass.async_create_task(_firmware_check(driver))
    if driver.account and driver.account_psw:
        driver._catalog_unsub = async_track_time_interval(driver.hass, lambda _now: driver.hass.async_create_task(_firmware_check(driver)), timedelta(days=1))


def unload(driver: ZendureDriver) -> None:
    if driver._catalog_unsub is not None:
        driver._catalog_unsub()
        driver._catalog_unsub = None
    # no pending update is watched after the unload
    for timer in driver.ota_watch.values():
        timer.cancel()
    driver.ota_watch.clear()
    # no install waits on an update after the unload
    for wait in driver.ota_wait.values():
        wait.cancel()
    driver.ota_wait.clear()


def device_message(driver: ZendureDriver, d: Any, client: Any, prodkey: str, deviceid: str, topic: str, payload: dict) -> None:
    # the device the shared handling found gets the local extras
    match topic:
        case "firmware/report":
            # the device runs the version on offer: its pending update is done
            if (entry := driver.catalog.entries.get(d.sn)) is not None and (v := versions(entry, d.esp_version))[0] is not None and v[0] == v[1]:
                _firmware_end(driver, d)
            else:
                _firmware_show(driver, d)

        case "firmware/download/progress" | "firmware/upgrade/progress":
            # complete 1 ends the update well, complete 2 or a reason as failed; anything else is progress: success stays False until it is done
            failed = payload.get("complete") == 2 or bool(payload.get("errorReason"))
            if failed or payload.get("complete") == 1:
                _LOGGER.info("Zendure firmware %s on %s: %s", topic, d.name, {k: payload.get(k) for k in ("module", "success", "complete", "errorReason")})
                _firmware_end(driver, d, (payload.get("errorReason") or topic) if failed else None)
            else:
                # the download fills the bar to 90, the install the last 10; every message starts the wait again
                base, share = (0, 0.9) if topic == "firmware/download/progress" else (90, 0.1)
                _firmware_watch(driver, d)
                _firmware_show(driver, d, round(base + p * share) if (p := payload.get("progress")) is not None else None, True)

        case "time-sync":
            # a device asks the time at every connect and after each restart: the log upload to the cloud goes off again
            client.publish(f"iot/{prodkey}/{deviceid}/dev/debug", json.dumps({"enable_log": False}))


async def _firmware_check(driver: ZendureDriver) -> None:
    # due: an account, and the last check more than CHECK_DAYS ago or never; a failed check keeps the time
    if driver.account and driver.account_psw and time.time() - driver.firmware_checked > CHECK_DAYS * 86400:
        try:
            return await firmware_refresh(driver)
        except Exception as err:
            _LOGGER.warning("Zendure firmware catalog: %s", err)
    # every device the list names shows its update
    for d in driver.devices.values():
        _firmware_show(driver, d)


async def firmware_refresh(driver: ZendureDriver) -> None:
    # the list fetched now and stored with its time; every device it names shows its update
    await driver.catalog.refresh()
    driver.firmware_checked, driver.firmware_catalog = time.time(), driver.catalog.entries
    if driver.on_save is not None:
        await driver.on_save(driver)
    for d in driver.devices.values():
        _firmware_show(driver, d)


def _firmware_show(driver: ZendureDriver, d: Any, progress: int | None = None, busy: bool = False) -> None:
    # a device the account lists gets an update entity: zenSDK running versus zenSDK on offer, busy while its update is pending
    if not hasattr(d, "mqtt_publish") or (entry := driver.catalog.entries.get(d.sn)) is None:
        return
    if (entity := d.entities.get("firmware")) is None:
        entity = HaUpdate(d, "firmware", partial(_firmware_install, driver))
    entity.show(*versions(entry, d.esp_version), progress, busy or d.sn in driver.ota)


def _firmware_watch(driver: ZendureDriver, d: Any) -> None:
    # OTA_TIMEOUT without a progress message ends the pending update as failed
    if (timer := driver.ota_watch.pop(d.sn, None)) is not None:
        timer.cancel()
    if hasattr(driver.hass.loop, "call_later"):
        driver.ota_watch[d.sn] = driver.hass.loop.call_later(OTA_TIMEOUT, _firmware_end, driver, d, f"no progress message in {OTA_TIMEOUT} s")


def _firmware_end(driver: ZendureDriver, d: Any, failed: str | None = None) -> None:
    # the pending update and its watch end; a failure goes to the log as a warning
    if (timer := driver.ota_watch.pop(d.sn, None)) is not None:
        timer.cancel()
    driver.ota.pop(d.sn, None)
    if failed:
        _LOGGER.warning("Zendure firmware update of %s failed: %s", d.name, failed)
    # the waiting install ends: done, or failed with the reason
    if (wait := driver.ota_wait.pop(d.sn, None)) is not None and not wait.done():
        if failed:
            wait.set_exception(HomeAssistantError(f"{d.name}: firmware update failed: {failed}"))
        else:
            wait.set_result(None)
    _firmware_show(driver, d)


async def _firmware_install(driver: ZendureDriver, entity: HaUpdate) -> None:
    # the files to the HA storage, the list to the local API, then the device is told to fetch it
    d = entity.device
    if (entry := driver.catalog.entries.get(d.sn)) is None or d.mqtt is None:
        raise HomeAssistantError(f"{d.name}: no firmware on offer, or not on the broker")
    await driver.catalog.fetch(entry)
    driver.ota[d.sn] = manifest(entry, driver.api_url)
    d.mqtt_publish("firmware/download", {})
    _firmware_watch(driver, d)
    _firmware_show(driver, d)
    # the install returns when the update ends; a wait left over for this device ends first
    if (wait := driver.ota_wait.pop(d.sn, None)) is not None:
        wait.cancel()
    driver.ota_wait[d.sn] = wait = driver.hass.loop.create_future()
    await wait


def register_reply(driver: ZendureDriver, client: Any, msg_topic: str) -> None:
    # register re-enables the aliyun log upload (decompile FUN_420169f4(1)); switch it off again. zenSDK 3 reboots ~2 s later and time-sync covers it, zenSDK 2 does not reboot and needs this
    client.publish(f"iot{msg_topic.rsplit('/', 1)[0]}/dev/debug", json.dumps({"enable_log": False}))
