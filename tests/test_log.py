"""The log lines the integration keeps for the diagnostics tab of the panel."""

import logging

import pytest

from custom_components.zenmaster.log import EVENT, LINES, LOGGER, Counts, LogBuffer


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


async def test_the_download_holds_no_secret_and_no_serial(monkeypatch, log) -> None:
    from types import SimpleNamespace

    from custom_components.zenmaster import diagnostics
    from custom_components.zenmaster.const import DOMAIN

    # Home Assistant's own helper is not in the test shell: the same rule, the value of a named key replaced at every depth
    redact = lambda data, keys: {k: diagnostics.REDACTED if k in keys else redact(v, keys) for k, v in data.items()} if isinstance(data, dict) else [redact(v, keys) for v in data] if isinstance(data, list) else data
    monkeypatch.setattr(diagnostics, "async_redact_data", redact)
    EVENT.info("Found Zendure device: %s (%s)", "SN123", "solarflow")
    device = SimpleNamespace(title="Accu", counts=Counts())
    device.counts.add("zensdk")
    entry = SimpleNamespace(entry_id="entry", subentries={"a": SimpleNamespace(subentry_type="zendure", title="Accu", data={"sn": "SN123", "ip": "10.0.0.5", "blemac": "AA:BB"})})
    coord = SimpleNamespace(config=SimpleNamespace(payload={"zendure": {"apptoken": "secret", "mqtt_psw": "secret"}}), devices=[device], log=log)
    data = await diagnostics.async_get_config_entry_diagnostics(SimpleNamespace(data={DOMAIN: {"entry": coord}}), entry)
    assert "SN123" not in str(data) and "secret" not in str(data) and "AA:BB" not in str(data)
    assert data["devices"] == [{"type": "zendure", "title": "Accu", "sn": diagnostics.REDACTED, "ip": "10.0.0.5", "blemac": diagnostics.REDACTED}]
    assert (data["counts"], data["log"][-1]["msg"]) == ([{"name": "Accu", "error": "", "zensdk": 1}], f"Found Zendure device: {diagnostics.REDACTED} (solarflow)")
