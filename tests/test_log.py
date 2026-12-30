"""The log lines the integration keeps for the diagnostics tab of the panel."""

import logging

import pytest

from custom_components.zenmaster.log import EVENT, LINES, LOGGER, Counts, LogBuffer
from custom_components.zenmaster.zendure.device import ConnectionType


@pytest.fixture
def log():
    # the buffer on the integration's logger, taken off again with the level it set
    buffer = LogBuffer()
    LOGGER.addHandler(buffer)
    yield buffer
    LOGGER.removeHandler(buffer)
    LOGGER.setLevel(logging.NOTSET)


def test_the_buffer_keeps_the_last_lines_and_numbers_on(log) -> None:
    for i in range(LINES + 5):
        logging.getLogger("custom_components.zenmaster.zendure.driver").warning("round %d", i)
    assert len(log.lines) == LINES
    assert (log.lines[0]["n"], log.lines[-1]["n"]) == (6, LINES + 5)
    assert {k: v for k, v in log.lines[-1].items() if k != "t"} == {"n": LINES + 5, "level": "WARNING", "name": "zendure.driver", "msg": f"round {LINES + 4}"}


@pytest.mark.parametrize(("level", "kept"), [("default", ["warning"]), ("info", ["info", "warning"]), ("debug", ["debug", "info", "warning"])])
def test_the_level_follows_the_setting(log, level: str, kept: list) -> None:
    logger = logging.getLogger("custom_components.zenmaster.solver")
    log.use(level)
    for name in ("debug", "info", "warning"):
        getattr(logger, name)(name)
    assert [line["msg"] for line in log.lines] == kept


def test_an_exception_keeps_its_traceback(log) -> None:
    try:
        raise ValueError("no plan")
    except ValueError:
        logging.getLogger("custom_components.zenmaster.solver").exception("solve failed")
    assert log.lines[-1]["msg"].startswith("solve failed\nTraceback") and log.lines[-1]["msg"].endswith("ValueError: no plan")


def test_an_event_is_kept_at_the_default_level(log) -> None:
    logging.getLogger("custom_components.zenmaster.solver").info("a plain info line")
    EVENT.info("Solver ran: %s", "kOptimal")
    assert [(line["name"], line["msg"]) for line in log.lines] == [("event", "Solver ran: kOptimal")]


def test_the_counts_cover_the_last_24_hours(monkeypatch) -> None:
    counts = Counts()
    # a write 25 hours ago, then two writes and a failed round now
    monkeypatch.setattr("custom_components.zenmaster.log.time.time", lambda: 1000 * 3600.0)
    counts.add("zensdk")
    monkeypatch.setattr("custom_components.zenmaster.log.time.time", lambda: 1025 * 3600.0)
    for kind, error in (("zensdk", ""), ("zensdk", ""), ("failed", "TimeoutError()")):
        counts.add(kind, error)
    assert (counts.total(), counts.error) == ({"zensdk": 2, "failed": 1}, "TimeoutError()")


async def test_the_download_holds_only_known_settings_without_secret_or_serial(monkeypatch, log) -> None:
    from types import SimpleNamespace

    from custom_components.zenmaster import diagnostics
    from custom_components.zenmaster.config import Config, ConfigField
    from custom_components.zenmaster.const import DOMAIN

    # Home Assistant's own helper is not in the test shell: the same rule, the value of a named key replaced at every depth
    redact = lambda data, keys: {k: diagnostics.REDACTED if k in keys else redact(v, keys) for k, v in data.items()} if isinstance(data, dict) else [redact(v, keys) for v in data] if isinstance(data, list) else data
    monkeypatch.setattr(diagnostics, "async_redact_data", redact)

    class Driver:
        CONFIG = [ConfigField("id", {"text": {}}, cast=str, is_key=True), ConfigField("mqtt_host", {"text": {}}, cast=str), ConfigField("mqtt_user", {"text": {}}, cast=str), ConfigField("mqtt_psw", {"text": {"type": "password"}}, cast=str), ConfigField("account", {"text": {}}, cast=str)]
        id, mqtt_host, mqtt_user, mqtt_psw, account = "zendure", "10.0.0.5", "broker-user", "broker-secret", "me@example.com"

    class Device:
        CONFIG = [ConfigField("device_id", {"text": {}}, cast=str, is_key=True), ConfigField("ip", {"text": {}}, cast=str)]
        device_id, ip, title, subentry_id = "SN123", "10.0.0.7", "Accu", "a"

    class Consumer:
        CONFIG = [ConfigField("id", {"text": {}}, cast=str, is_key=True), ConfigField("max_power_kw", {"number": {}}, cast=float)]
        id, max_power_kw = "c", 2.0

    EVENT.info("Found Zendure device: %s (%s)", "SN123", "solarflow")
    (device := Device()).counts = Counts()
    device.connection = ConnectionType.ZENSDK
    device.counts.add("zensdk")
    entry = SimpleNamespace(entry_id="entry", subentries={"a": SimpleNamespace(title="Accu", data={"sn": "SN123", "ip": "10.0.0.7", "blemac": "AA:BB"}), "c": SimpleNamespace(title="Boiler", data={})})
    # the Store still holds what an older version saved: it never reaches the download
    (config := Config()).payload = {"zendure": {"wifi_ssid": "home-net", "wifi_psw": "wifi-secret", "account_psw": "account-secret"}}
    coord = SimpleNamespace(config=config, devices=[device], distribution=SimpleNamespace(), drivers={"zendure": Driver()}, prices=SimpleNamespace(), consumers=[Consumer()], log=log)
    data = await diagnostics.async_get_config_entry_diagnostics(SimpleNamespace(data={DOMAIN: {"entry": coord}}), entry)
    assert not [word for word in ("SN123", "AA:BB", "home-net", "secret", "broker-user", "me@example.com") if word in str(data)]
    assert data["settings"]["zendure"] | {"kind": 0, "fleet": 0, "family": 0, "subentry_id": 0} == {"id": "zendure", "mqtt_host": "10.0.0.5", "mqtt_user": diagnostics.REDACTED, "mqtt_psw": True, "account": diagnostics.REDACTED, "kind": 0, "fleet": 0, "family": 0, "subentry_id": 0}
    assert (data["settings"][diagnostics.REDACTED]["ip"], data["settings"]["consumers"]) == ("10.0.0.7", [{"name": "Boiler", "id": "c", "max_power_kw": 2.0}])
    assert (data["counts"], data["log"][-1]["msg"]) == ([{"name": "Accu", "connection": "zensdk", "error": "", "zensdk": 1}], f"Found Zendure device: {diagnostics.REDACTED} (solarflow)")
