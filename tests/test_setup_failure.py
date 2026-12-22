"""A setup that fails after the drivers connected stops them: a broker or connection they opened must not outlive the failed setup."""

from types import SimpleNamespace

import pytest

import custom_components.zenmaster as integration
from custom_components.zenmaster import async_setup_entry
from custom_components.zenmaster.log import LogBuffer


def module_with(calls: list, fail: bool) -> SimpleNamespace:
    class Coordinator:
        def __init__(self, hass, entry) -> None:
            self.drivers = {k: SimpleNamespace(unload=lambda k=k: self.driver_unload(k)) for k in ("zendure", "victron")}
            self.log = LogBuffer()  # the coordinator's log buffer, taken off the logger again when the setup fails

        async def async_setup(self) -> None:
            calls.append("setup")
            if fail:
                raise RuntimeError("the setup fails after the broker started")

        async def driver_unload(self, name: str) -> None:
            calls.append(f"{name} unload")

    return SimpleNamespace(Coordinator=Coordinator)


def hass_with(module: SimpleNamespace) -> SimpleNamespace:
    async def import_module(_func, *_args):
        return module

    async def forward(_entry, _platforms):
        return None

    return SimpleNamespace(data={}, async_add_import_executor_job=import_module, config_entries=SimpleNamespace(async_forward_entry_setups=forward, async_entries=lambda *_args, **_kwargs: [], async_get_entry=lambda _entry_id: None))


async def test_a_failed_setup_stops_the_drivers_it_started() -> None:
    calls: list[str] = []
    hass = hass_with(module_with(calls, fail=True))
    with pytest.raises(RuntimeError):
        await async_setup_entry(hass, SimpleNamespace(entry_id="entry", data={}, async_on_unload=lambda _func: None))
    assert calls == ["setup", "zendure unload", "victron unload"]
    assert hass.data == {}


async def test_a_setup_that_works_keeps_the_drivers_running(monkeypatch) -> None:
    calls: list[str] = []
    hass = hass_with(module_with(calls, fail=False))

    async def no_frontend(_hass) -> None:
        return None

    monkeypatch.setattr(integration, "_async_register_frontend", no_frontend)
    assert await async_setup_entry(hass, SimpleNamespace(entry_id="entry", data={}, async_on_unload=lambda _func: None))
    assert calls == ["setup"]
    assert "entry" in hass.data["zenmaster"]
