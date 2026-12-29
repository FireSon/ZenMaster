"""Firmware from the account: the versions shown, the list a device fetches, the install and its progress."""

import asyncio
import time

import pytest

from test_local_api import Client, make_driver, make_solarflow
from custom_components.zenmaster.update import HaUpdate
from custom_components.zenmaster.zendure import local_api
from custom_components.zenmaster.zendure.device import ConnectionType
from custom_components.zenmaster.zendure.firmware import BASES, manifest, versions
from custom_components.zenmaster.zendure.local_api import answer
from custom_components.zenmaster.zendure.local_api import connect as local_connect

HaUpdate.add = staticmethod(lambda *a, **k: None)  # no HA platform in tests


class UpdateError(Exception):
    # HomeAssistantError is a dummy class in tests; this one can be raised
    pass

# the account's answer for SF1600_62 (17 November), trimmed to what is used
ENTRY = {"id": 424, "upgradeVersion": "2.0.30", "firmwareList": [{"moduleName": "ESP32", "version": "3.0.21", "intVersion": "12309", "firmwareId": "1683", "fileLen": "1956576", "sign": "6681", "md5": "522cd16977f7d22ce1b721204b9e79b2", "firmwareUrl": "https://zendure-app-pre.s3.amazonaws.com/upload/2026-11-07/zenSDK_solarFlow1600AC_esp32c3_3.0.21_20261107_104342.bin"}]}


def test_manifest_points_at_the_local_api() -> None:
    m = manifest(ENTRY, "http://192.168.1.250:8123/api/zenmaster/zendure")
    assert m == {"id": 424, "protocol": "V_1", "moduleList": [{"module": "ESP32", "version": 12309, "firmwareId": 1683, "len": 1956576, "sign": 6681, "md5": "522cd16977f7d22ce1b721204b9e79b2", "firmwareUrl": "http://192.168.1.250:8123/api/zenmaster/zendure/fw/zenSDK_solarFlow1600AC_esp32c3_3.0.21_20261107_104342.bin"}]}


def test_versions_compare_with_what_the_device_runs() -> None:
    assert versions(ENTRY, 12306) == ("3.0.18", "3.0.21", "ESP32 3.0.21")
    assert versions(ENTRY, 12309)[:2] == ("3.0.21", "3.0.21")
    assert versions(ENTRY, 0)[:2] == (None, "3.0.21")  # zenSDK 2 does not report its version


async def test_install_and_progress() -> None:
    driver = make_driver()
    driver.hass.loop = asyncio.get_running_loop()
    device = make_solarflow(driver)
    device.ip = "192.168.1.24"
    client = Client()
    fetched = []

    async def fetch(entry):
        fetched.append(entry["id"])

    driver.catalog.fetch = fetch
    driver.catalog.entries = {device.sn: ENTRY}
    try:
        # the firmware report brings the running version and the entity
        driver._on_device_message(client, ConnectionType.LOCAL, "/65174u/Cd3wbW9V/firmware/report", "65174u", "Cd3wbW9V", "firmware/report", {"modules": [{"module": "ESP32", "version": 12306}]})
        entity = device.entities["firmware"]
        assert (entity._attr_installed_version, entity._attr_latest_version) == ("3.0.18", "3.0.21")

        # install: the files fetched, the list at the API, the device told; the install waits until the update ends
        install = asyncio.create_task(entity.async_install(None, False))
        await asyncio.sleep(0)
        assert fetched == [424] and entity._attr_in_progress and not install.done()
        assert client.sent[-1][0] == "iot/65174u/Cd3wbW9V/firmware/download"
        status, data = answer(driver, "192.168.1.24", "zen-iot/ota/preFetch", {"deviceKey": "Cd3wbW9V"})
        assert status == 200 and data["data"]["id"] == 424

        # progress, then the end clears the pending update
        driver._on_device_message(client, ConnectionType.LOCAL, "/65174u/Cd3wbW9V/firmware/download/progress", "65174u", "Cd3wbW9V", "firmware/download/progress", {"progress": 40, "success": True})
        assert entity._attr_update_percentage == 36
        driver._on_device_message(client, ConnectionType.LOCAL, "/65174u/Cd3wbW9V/firmware/upgrade/progress", "65174u", "Cd3wbW9V", "firmware/upgrade/progress", {"progress": 50})
        assert entity._attr_update_percentage == 95 and entity._attr_in_progress and not install.done()
        driver._on_device_message(client, ConnectionType.LOCAL, "/65174u/Cd3wbW9V/firmware/upgrade/progress", "65174u", "Cd3wbW9V", "firmware/upgrade/progress", {"progress": 100, "success": True, "complete": 1})
        assert not entity._attr_in_progress and device.sn not in driver.ota and not driver.ota_watch
        await asyncio.wait_for(install, 1)

        # a second install stays busy without progress messages until the device reports the version on offer
        install = asyncio.create_task(entity.async_install(None, False))
        await asyncio.sleep(0)
        for running, busy in ((12306, True), (12309, False)):
            driver._on_device_message(client, ConnectionType.LOCAL, "/65174u/Cd3wbW9V/firmware/report", "65174u", "Cd3wbW9V", "firmware/report", {"modules": [{"module": "ESP32", "version": running}]})
            assert entity._attr_in_progress is busy and entity._attr_update_percentage is None and (device.sn in driver.ota) is busy
            await asyncio.sleep(0)
            assert install.done() is not busy
        assert entity._attr_installed_version == entity._attr_latest_version == "3.0.21" and not driver.ota_watch
        await install
    finally:
        device.unload()


async def test_an_update_that_is_not_done_yet_is_no_failure(caplog) -> None:
    # what a SolarFlow 2400 AC sent during a good update: success False and complete 3 until it was done
    driver = make_driver()
    driver.hass.loop = asyncio.get_running_loop()
    device = make_solarflow(driver)
    client = Client()

    async def fetch(entry):
        pass

    def message(topic: str, payload: dict) -> None:
        driver._on_device_message(client, ConnectionType.LOCAL, f"/65174u/Cd3wbW9V/firmware/{topic}", "65174u", "Cd3wbW9V", f"firmware/{topic}", payload)

    driver.catalog.fetch = fetch
    driver.catalog.entries = {device.sn: ENTRY}
    try:
        message("report", {"modules": [{"module": "ESP32", "version": 12306}]})
        entity = device.entities["firmware"]
        install = asyncio.create_task(entity.async_install(None, False))
        await asyncio.sleep(0)
        for topic, payload in (("upgrade/progress", {"success": False, "complete": 3, "errorReason": ""}), ("download/progress", {"success": False, "errorReason": ""}), ("upgrade/progress", {"success": False, "complete": 3, "errorReason": ""}), ("download/progress", {"success": True})):
            message(topic, {"module": "ESP32", **payload})
            await asyncio.sleep(0)
            assert entity._attr_in_progress and not install.done()
        message("upgrade/progress", {"module": "ESP32", "success": True, "complete": 1})
        await asyncio.wait_for(install, 1)
        assert not entity._attr_in_progress and not driver.ota_watch and "failed" not in caplog.text
    finally:
        local_api.unload(driver)
        device.unload()


async def test_a_failed_or_silent_update_ends_with_a_warning(caplog, monkeypatch) -> None:
    driver = make_driver()
    driver.hass.loop = asyncio.get_running_loop()
    device = make_solarflow(driver)
    client = Client()

    async def fetch(entry):
        pass

    driver.catalog.fetch = fetch
    driver.catalog.entries = {device.sn: ENTRY}
    monkeypatch.setattr(local_api, "OTA_TIMEOUT", 0.01)
    monkeypatch.setattr(local_api, "HomeAssistantError", UpdateError)
    try:
        driver._on_device_message(client, ConnectionType.LOCAL, "/65174u/Cd3wbW9V/firmware/report", "65174u", "Cd3wbW9V", "firmware/report", {"modules": [{"module": "ESP32", "version": 12306}]})
        entity = device.entities["firmware"]

        # complete 2 ends the update as failed, with the reason in the log and in the error of the install
        install = asyncio.create_task(entity.async_install(None, False))
        await asyncio.sleep(0)
        driver._on_device_message(client, ConnectionType.LOCAL, "/65174u/Cd3wbW9V/firmware/upgrade/progress", "65174u", "Cd3wbW9V", "firmware/upgrade/progress", {"progress": 30, "complete": 2, "errorReason": "md5"})
        assert not entity._attr_in_progress and device.sn not in driver.ota and not driver.ota_watch and "failed: md5" in caplog.text
        with pytest.raises(UpdateError) as err:
            await install
        assert str(err.value) == f"{device.name}: firmware update failed: md5"

        # no progress message within the wait ends it as failed too
        install = asyncio.create_task(entity.async_install(None, False))
        await asyncio.sleep(0)
        assert entity._attr_in_progress
        await asyncio.sleep(0.05)
        assert not entity._attr_in_progress and device.sn not in driver.ota and "no progress message" in caplog.text
        with pytest.raises(UpdateError) as err:
            await install
        assert str(err.value) == f"{device.name}: firmware update failed: no progress message in 0.01 s"
    finally:
        local_api.unload(driver)
        device.unload()


def account(devices: dict) -> tuple:
    # the account calls answered per server: a list of devices, or a refused login (None); every call recorded as (server, path)
    calls = []

    async def post(base, path, body, token):
        calls.append((base, path))
        if devices[base] is None:
            raise ValueError(f"{base}: login refused")
        return {"/auth/app/token": {"accessToken": "tok"}, "/productModule/device/queryDeviceListByConsumerId": devices[base], "/api/haSecret": f"token of {base}"}.get(path, {**ENTRY, "server": base})

    return calls, post


async def test_the_catalog_comes_from_the_test_server_when_production_has_no_devices() -> None:
    for production in (None, []):
        driver = make_driver()
        calls, driver.catalog._post = account({BASES["app"]: production, BASES["pre"]: [{"id": 7, "snNumber": "HED4NENBN470562"}]})
        await driver.catalog.refresh()
        assert driver.catalog.entries["HED4NENBN470562"]["server"] == BASES["pre"] and calls[-1] == (BASES["pre"], "/ota/batch/firmware")


async def test_the_token_comes_from_the_server_that_lists_the_devices() -> None:
    driver = make_driver()
    calls, driver.catalog._post = account({BASES["app"]: [], BASES["pre"]: [{"id": 7, "snNumber": "HED4NENBN470562"}]})
    assert await driver.catalog.ha_secret() == f"token of {BASES['pre']}" and calls[-1] == (BASES["pre"], "/api/haSecret")


async def test_production_wins_when_it_lists_devices() -> None:
    driver = make_driver()
    calls, driver.catalog._post = account({BASES["app"]: [{"id": 7, "snNumber": "HED4NENBN470562"}], BASES["pre"]: [{"id": 8, "snNumber": "OTHER"}]})
    await driver.catalog.refresh()
    assert list(driver.catalog.entries) == ["HED4NENBN470562"] and not any(base == BASES["pre"] for base, _ in calls)


async def test_a_global_account_logs_in_on_the_third_server() -> None:
    # the EU servers refuse a Global account, which then logs in on Global; an EU account stays on EU production
    driver = make_driver()
    calls, driver.catalog._post = account({BASES["app"]: None, BASES["pre"]: None, BASES["global"]: [{"id": 7, "snNumber": "HED4NENBN470562"}]})
    await driver.catalog.refresh()
    assert driver.catalog.entries["HED4NENBN470562"]["server"] == BASES["global"] and [base for base, path in calls if path == "/auth/app/token"] == list(BASES.values())
    calls, driver.catalog._post = account({BASES["app"]: [{"id": 7, "snNumber": "HED4NENBN470562"}], BASES["pre"]: None, BASES["global"]: None})
    await driver.catalog.refresh()
    assert {base for base, _ in calls} == {BASES["app"]}


async def restart(checked: float, works: bool = True) -> tuple:
    # a restart with a stored list checked at the given time; the check runs, the asks and saves recorded
    driver, asked, saved, tasks = make_driver(), [], [], []
    driver.account, driver.account_psw, driver.apptoken = "me@example.com", "pw", "dG9rZW4="
    driver.firmware_checked, driver.firmware_catalog = checked, {"HED4NENBN470562": ENTRY}
    device = make_solarflow(driver)
    driver.hass.async_create_task = tasks.append

    async def refresh():
        asked.append(1)
        if not works:
            raise ValueError("login refused")
        driver.catalog.entries = {"HED4NENBN470562": {**ENTRY, "id": 425}}

    async def on_save(d):
        saved.append(d.firmware_checked)

    driver.catalog.refresh, driver.on_save = refresh, on_save
    await local_connect(driver)
    for task in tasks:
        await task
    device.unload()
    return driver, device, asked, saved


async def test_a_restart_within_30_days_shows_the_stored_list_without_a_login() -> None:
    driver, device, asked, saved = await restart(time.time() - 29 * 86400)
    assert asked == [] and saved == [] and device.entities["firmware"]._attr_latest_version == "3.0.21"


async def test_the_list_is_checked_when_older_than_30_days_or_never() -> None:
    for checked in (0.0, time.time() - 31 * 86400):
        driver, device, asked, saved = await restart(checked)
        assert asked == [1] and saved == [driver.firmware_checked] and driver.firmware_checked > time.time() - 60 and driver.firmware_catalog["HED4NENBN470562"]["id"] == 425


async def test_a_failed_check_keeps_the_time_and_the_stored_list() -> None:
    driver, device, asked, saved = await restart(checked := time.time() - 31 * 86400, works=False)
    assert asked == [1] and saved == [] and driver.firmware_checked == checked and device.entities["firmware"]._attr_latest_version == "3.0.21"
