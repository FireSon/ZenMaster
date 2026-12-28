"""Zendure-HA is disabled when the cloud connection keeps dropping, and enabled again when ZenMaster stops."""

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

import custom_components.zenmaster as integration
from custom_components.zenmaster import ZENDURE_HA


class NotAllowed(Exception):
    pass


class ConfigEntries:
    # the part of Home Assistant's config entries this uses: disabling unloads an entry, enabling loads it, and every change is signalled
    def __init__(self) -> None:
        self.entries: dict[str, SimpleNamespace] = {}
        self.listeners: list = []
        self.stuck = False  # the other integration does not unload
        self.calls: list = []

    def add(self, entry_id: str, domain: str, source: str = "user", disabled_by: str | None = None) -> SimpleNamespace:
        entry = SimpleNamespace(entry_id=entry_id, domain=domain, source=source, disabled_by=disabled_by, data={}, state="not_loaded" if disabled_by else "loaded", unload=[])
        entry.async_on_unload = entry.unload.append
        self.entries[entry_id] = entry
        return entry

    def async_entries(self, domain: str, include_ignore: bool = True, include_disabled: bool = True) -> list:
        return [e for e in self.entries.values() if e.domain == domain and (include_ignore or e.source != "ignore") and (include_disabled or not e.disabled_by)]

    def async_get_entry(self, entry_id: str):
        return self.entries.get(entry_id)

    def async_update_entry(self, entry, data: dict) -> None:
        self.entries[entry.entry_id].data = data  # a KeyError for an unknown entry, as Home Assistant raises

    async def async_set_disabled_by(self, entry_id: str, disabled_by: str | None) -> bool:
        entry = self.entries[entry_id]
        self.calls.append((entry_id, disabled_by))
        entry.disabled_by = disabled_by
        if disabled_by and self.stuck:
            raise NotAllowed
        entry.state = "not_loaded" if disabled_by else "loaded"
        for listener in list(self.listeners):
            listener("updated", entry)
        return True

    async def async_forward_entry_setups(self, _entry, _platforms) -> None:
        return None

    async def async_unload_platforms(self, _entry, _platforms) -> bool:
        return True


class World:
    def __init__(self, monkeypatch) -> None:
        self.fail = False
        self.order: list[str] = []
        self.issues: dict[str, str] = {}  # issue id -> translation key
        self.ignored = False  # the user ignored the issue; Home Assistant forgets that when the issue is deleted
        self.tasks: list = []
        self.entries = ConfigEntries()
        self.zenmaster = self.entries.add("zen", "zenmaster")
        world = self

        class Coordinator:
            def __init__(self, hass, entry) -> None:
                self.drivers, self.log = {"zendure": SimpleNamespace(on_clash=None, unload=self.unload)}, integration.logging.NullHandler()
                world.driver = self.drivers["zendure"]

            async def async_setup(self) -> None:
                world.order.append("connect, other disabled: " + str([bool(e.disabled_by) for e in world.entries.async_entries(ZENDURE_HA)]))
                if world.fail:
                    raise RuntimeError("the setup fails")

            async def unload(self) -> None:
                world.order.append("unload")

        async def import_module(_func, *_args):
            return SimpleNamespace(Coordinator=Coordinator)

        async def no_frontend(_hass) -> None:
            return None

        def connect(_hass, _signal, listener):
            self.entries.listeners.append(listener)
            return lambda: self.entries.listeners.remove(listener)

        monkeypatch.setattr(integration, "_async_register_frontend", no_frontend)
        monkeypatch.setattr(integration, "callback", lambda func: func)
        monkeypatch.setattr(integration, "async_dispatcher_connect", connect)
        monkeypatch.setattr(integration, "OperationNotAllowed", NotAllowed)
        monkeypatch.setattr(integration, "ConfigEntryDisabler", SimpleNamespace(USER="user"))
        monkeypatch.setattr(integration, "ConfigEntryState", SimpleNamespace(NOT_LOADED="not_loaded"))
        monkeypatch.setattr(integration, "ir", SimpleNamespace(async_create_issue=self.create_issue, async_delete_issue=self.delete_issue, IssueSeverity=SimpleNamespace(WARNING="warning")))
        self.hass = SimpleNamespace(data={}, async_add_import_executor_job=import_module, config_entries=self.entries, async_create_task=lambda coro: self.tasks.append(asyncio.ensure_future(coro)))

    def create_issue(self, _hass, _domain, issue_id, *, is_fixable, severity, translation_key) -> None:
        self.issues[issue_id] = translation_key

    def delete_issue(self, _hass, _domain, issue_id) -> None:
        if self.issues.pop(issue_id, None):
            self.ignored = False

    async def settle(self) -> None:
        while self.tasks:
            await self.tasks.pop(0)

    async def start(self) -> None:
        await integration.async_setup_entry(self.hass, self.zenmaster)
        await self.settle()

    async def clash(self) -> None:
        # the driver saw the cloud connection drop too often
        self.driver.on_clash()
        await self.settle()

    async def stop(self, disabled: bool = False, removed: bool = False) -> None:
        # Home Assistant sets disabled_by before the unload, runs the callbacks last in first out, and forgets a removed entry before async_remove_entry
        self.zenmaster.disabled_by = "user" if disabled else None
        await integration.async_unload_entry(self.hass, self.zenmaster)
        while self.zenmaster.unload:
            self.zenmaster.unload.pop()()
        if removed:
            del self.entries.entries["zen"]
            await integration.async_remove_entry(self.hass, self.zenmaster)
        await self.settle()


@pytest.fixture
def world(monkeypatch) -> World:
    return World(monkeypatch)


async def test_zendure_ha_stays_enabled_until_the_cloud_connection_keeps_dropping(world) -> None:
    other = world.entries.add("other", ZENDURE_HA)
    await world.start()
    assert other.disabled_by is None and world.issues == {} and world.zenmaster.data == {}
    await world.clash()
    assert other.disabled_by == "user" and other.state == "not_loaded"
    assert world.issues == {ZENDURE_HA: "zendure_ha_disabled"}


async def test_without_zendure_ha_nothing_happens(world) -> None:
    world.entries.add("ignored", ZENDURE_HA, source="ignore")
    await world.start()
    await world.clash()
    await world.stop(disabled=True)
    assert world.entries.calls == [] and world.issues == {} and world.zenmaster.data == {}


async def test_a_reload_leaves_zendure_ha_disabled(world) -> None:
    other = world.entries.add("other", ZENDURE_HA)
    await world.start()
    await world.clash()
    await world.stop()
    assert other.disabled_by == "user"
    await world.start()
    assert world.order[-1] == "connect, other disabled: [True]"
    await world.stop(disabled=True)
    assert other.disabled_by is None, "still known after the reload as disabled by ZenMaster"


@pytest.mark.parametrize("how", ["disabled", "removed"])
async def test_zendure_ha_is_enabled_again_when_zenmaster_stops(world, how) -> None:
    other = world.entries.add("other", ZENDURE_HA)
    await world.start()
    await world.clash()
    await world.stop(**{how: True})
    assert other.disabled_by is None and other.state == "loaded"
    assert world.issues == {}
    assert world.entries.listeners == []


@pytest.mark.parametrize("how", ["disabled", "removed"])
async def test_zendure_ha_the_user_disabled_stays_disabled(world, how) -> None:
    other = world.entries.add("other", ZENDURE_HA, disabled_by="user")
    await world.start()
    await world.clash()
    await world.stop(**{how: True})
    assert other.disabled_by == "user" and world.entries.calls == [] and world.issues == {}


async def test_what_the_user_disables_after_zenmaster_stopped_stays_disabled(world) -> None:
    other = world.entries.add("other", ZENDURE_HA)
    await world.start()
    await world.clash()
    await world.stop(disabled=True)
    await world.entries.async_set_disabled_by("other", "user")
    await world.start()
    await world.stop(disabled=True)
    assert other.disabled_by == "user"


async def test_zendure_ha_the_user_enables_again_stays_enabled_until_the_next_clash(world) -> None:
    other = world.entries.add("other", ZENDURE_HA)
    await world.start()
    await world.clash()
    await world.entries.async_set_disabled_by("other", None)
    await world.settle()
    assert other.disabled_by is None and world.issues == {} and world.zenmaster.data == {}
    await world.clash()
    assert other.disabled_by == "user" and world.issues == {ZENDURE_HA: "zendure_ha_disabled"}


async def test_zendure_ha_enabled_while_zenmaster_was_off_is_forgotten_at_the_start(world) -> None:
    other = world.entries.add("other", ZENDURE_HA)
    world.zenmaster.data = {ZENDURE_HA: "other"}
    await world.start()
    assert other.disabled_by is None and world.issues == {} and world.zenmaster.data == {}


async def test_the_issue_is_there_again_after_a_restart_and_stays_ignored(world) -> None:
    world.entries.add("other", ZENDURE_HA)
    await world.start()
    await world.clash()
    # a restart of Home Assistant: nothing is unloaded, an issue that is not made again does not show, what the user ignored is remembered
    world.issues.clear()
    world.entries.listeners.clear()
    world.zenmaster.unload.clear()
    world.ignored = True
    await world.start()
    assert world.issues == {ZENDURE_HA: "zendure_ha_disabled"} and world.ignored


async def test_an_ignored_issue_shows_again_when_zendure_ha_is_disabled_anew(world) -> None:
    world.entries.add("other", ZENDURE_HA)
    await world.start()
    await world.clash()
    world.ignored = True
    await world.entries.async_set_disabled_by("other", None)
    await world.clash()
    assert world.issues == {ZENDURE_HA: "zendure_ha_disabled"} and not world.ignored


async def test_the_issue_goes_when_zendure_ha_is_removed(world) -> None:
    other = world.entries.add("other", ZENDURE_HA)
    await world.start()
    await world.clash()
    del world.entries.entries["other"]
    world.entries.listeners[0]("removed", other)
    await world.settle()
    assert world.issues == {}


def test_every_language_has_the_issue_texts() -> None:
    folder = Path(integration.__file__).parent
    for file in (folder / "strings.json", *(folder / "translations").glob("*.json")):
        issues = json.loads(file.read_text(encoding="utf-8"))["issues"]
        assert {key: set(texts) for key, texts in issues.items()} == {"zendure_ha_disabled": {"title", "description"}, "zendure_ha_restart": {"title", "description"}}, file.name


async def test_zendure_ha_that_does_not_stop_asks_for_a_restart(world) -> None:
    other = world.entries.add("other", ZENDURE_HA)
    world.entries.stuck = True
    await world.start()
    await world.clash()
    assert other.disabled_by == "user" and world.issues == {ZENDURE_HA: "zendure_ha_restart"}


async def test_a_failed_setup_enables_zendure_ha_again(world) -> None:
    other = world.entries.add("other", ZENDURE_HA)
    await world.start()
    await world.clash()
    await world.stop()
    world.fail = True
    with pytest.raises(RuntimeError):
        await world.start()
    assert other.disabled_by is None
