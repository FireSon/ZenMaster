from __future__ import annotations

import asyncio
import logging
import os
import random
import re
import time
from collections.abc import Callable
from contextlib import suppress
from datetime import datetime, timedelta
from functools import partial
from types import MappingProxyType
from typing import Any

from homeassistant.components import bluetooth, persistent_notification, ssdp, zeroconf
from homeassistant.config_entries import ConfigEntry, ConfigSubentry
from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import Event, HomeAssistant, callback as ha_callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_call_later, async_track_entity_registry_updated_event, async_track_state_change_event, async_track_time_change, async_track_time_interval
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util
from zeroconf import ServiceStateChange
from zeroconf.asyncio import AsyncServiceBrowser, AsyncServiceInfo

from .config import Config, read_field
from .log import EVENT, LOGGER, LogBuffer
from .playground.solve import solve
from .solver.baseload import BaseLoad
from .solver.battery import DistributionEntry
from .solver.boiler import BoilerElectric, BoilerHeatPump
from .solver.consumers.appliance import Appliance
from .solver.consumers.ev import ElectricVehicle
from .solver.consumers.short_load import ShortLoad
from .solver.dynamicprice import DynamicPrice
from .solver.forecast import Forecast, SolarPanel
from .solver.heating import HeatingHeatPump, PoolHeatPump
from .solver.solver import LpSolver
from .anker.driver import AnkerDriver
from .deye.driver import DeyeDriver
from .marstek.driver import MarstekDriver
from .sessy.driver import SessyDriver
from .victron.driver import VictronDriver
from .zendure.driver import ZendureDriver
from .zendure.local_api import local
from .const import DOMAIN, PANEL_TITLE, Phase, watt_factor
from .entity import EntityDevice, device_by_identifier, snakecase, unique_name
from .device import DistributionDevice
from .distribution import Distribution

_LOGGER = logging.getLogger(__name__)

MANAGER = "energy_manager"  # the subentry that carries the distribution device and the lists the panel edits

# subentry_type -> consumer class. The type string is what HA stores on the subentry and what the panel and the flows key on.
SUBENTRY_TYPES = {
    "appliance": Appliance,
    "electric_vehicle": ElectricVehicle,
    "heating_heat_pump": HeatingHeatPump,
    "boiler_heat_pump": BoilerHeatPump,
    "boiler_electric": BoilerElectric,
    "pool_heat_pump": PoolHeatPump,
    "short_load": ShortLoad,
}

# every brand ZenMaster speaks to; the config flow asks them about a find before the entry exists
DRIVERS = (ZendureDriver, MarstekDriver, AnkerDriver, SessyDriver, DeyeDriver, VictronDriver)

# per integration how its grid total is read: ("enum", power fragment, direction fragment, the state that means export),
# or a list of (unique_id fragment, sign) for the total and the phases, the first that fits counts and 0 leaves a total out; absent means the default produced/consumed rules
P1_PROFILES: dict[str, Any] = {
    "solaredge": ("enum", "grid_power", "grid_flow_direction", "export"),
    "enphase_envoy": [("balanced_net_consumption", 0), ("net_consumption", 1)],
    "sma": [("metering_power_absorbed", 1), ("metering_power_supplied", -1), ("feed", -1), ("draw", 1)],
    "dsmr": [("current_electricity_usage", 1), ("current_electricity_delivery", -1), ("_positive", 1), ("_negative", -1)],
    "tibber": [("rt_powerproduction", -1), ("rt_power", 1)],
    "youless": [("extra_usage", 0), ("_usage", 1)],
    "anker_solix": [("grid_power_signed", 1)],
}
# each a way a meter names L1, L2 and L3 in its unique_id
PHASE_FRAGS = [[f % n for n in numbers] for f in ("phase_%s", "phase%s", "_l%s", "fase_%s", "power%s", "grid_%s_power", "_%s_act_power") for numbers in ("123", "abc", ("one", "two", "three"))]
# P1 entities in W or kW that are no reading of the grid: the capacity tariff, the meter's statistics and thresholds, a battery group, what Anker's system puts out, the second clamp of Anker's meter
NOT_METER = ("demand", "peak", "average", "min_power", "max_power", "threshold", "battery", "solar", "inverter", "system_output", "secondary")
# name fragments that give a P1 entity its direction: export (DSMR says returned) and import (DSMR says delivered)
PRODUCED = ("produc", "returned")
CONSUMED = ("consum", "delivered", "verbruik")


def phase_of(key: str, frags: list) -> Phase:
    # the phase a P1 key points at; Phase.all is a grid total
    return next((Phase(t.index(f) + 1) for t in frags for f in t if f in key), Phase.all)


def title_taken(entry, title: str, skip: str = "") -> bool:
    # names must stay unique as slugs, the shown one and the stable one the ids are built on
    slug = snakecase(title)
    return any(slug in (snakecase(sub.title), snakecase(sub.data.get("stable_name", sub.title))) for sid, sub in entry.subentries.items() if sid != skip)


def field_values(obj, fields) -> dict:
    # the object's persisted fields in the shape the forms store them: a select as its option string, no Nones
    out = {}
    for field in fields:
        if not field.persisted or (value := getattr(obj, field.id, None)) is None:
            continue
        out[field.id] = str(int(value)) if "select" in field.selector and isinstance(value, int) else value
    return out


class Coordinator:
    # The one coordinator: builds the drivers + distribution from the Store config; offline (tests/tools) hass is None.

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry | None = None) -> None:
        self.hass = hass
        self.entry = entry
        # the log lines of the integration, kept for the diagnostics tab
        self.log = LogBuffer()
        LOGGER.addHandler(self.log)
        self.entry_id = entry.entry_id if entry else ""
        self.devices: list[EntityDevice] = []
        # the manager lives in its own subentry, so its device and the solar groups sit on one card; created once for entries that predate it
        sub = next((s for s in entry.subentries.values() if s.subentry_type == MANAGER), None) if entry else None
        if entry is not None and sub is None:
            sub = ConfigSubentry(data=MappingProxyType({}), subentry_type=MANAGER, title=PANEL_TITLE, unique_id=MANAGER)
            hass.config_entries.async_add_subentry(entry, sub)
        # an entry from before carries the old title, and HA names the device after it
        elif sub is not None and sub.title == "EnergyManager":
            hass.config_entries.async_update_subentry(entry, sub, title=PANEL_TITLE)
        self.manager_id = sub.subentry_id if sub else ""

        # entities from before carry the split name zen_master: unique id and entity id move to zenmaster, HA moves their history along
        registry = er.async_get(hass)
        for e in er.async_entries_for_config_entry(registry, self.entry_id) if entry else ():
            if e.unique_id.startswith("zen_master_"):
                registry.async_update_entity(e.entity_id, new_unique_id=e.unique_id.replace("zen_master_", "zenmaster_", 1), new_entity_id=e.entity_id.replace(".zen_master_", ".zenmaster_", 1))
        self.distribution = Distribution(hass, self.entry_id, self.manager_id or None)
        self.distribution.id = "distribution"  # the key the card and the payload address it by
        self.distribution.on_save = self._store_save
        self.distribution.on_capacity = self.capacity_changed
        self.config = Config(store=Store(hass, version=1, key=f"{DOMAIN}.devices", atomic_writes=True))
        # one driver per brand, keyed on its subentry type; each hands its finds to discovered under its own type
        self.drivers = {cls.id: cls(hass, self.entry_id, self.devices, self.distribution) for cls in DRIVERS}
        for driver in self.drivers.values():
            driver.on_discovered = partial(self.discovered, kind=driver.id)
        local(self.drivers["zendure"])  # ZenMaster's local extras on the Zendure driver
        self.drivers["zendure"].on_save = self._driver_save  # the Zendure driver stores the switch to the broker that holds its port
        self._browser: AsyncServiceBrowser | None = None  # mDNS for every driver's service types
        self.battery = DistributionEntry(self.distribution)  # the fleet in the LP; owns the plan-driven mode and the savings
        self.prices = DynamicPrice()
        self.prices.on_save = self._store_save  # the price entry persists a fresh token itself
        self.baseload = BaseLoad()
        self.forecast = Forecast()
        self.consumers: list = []
        self.distribution.consumers = self.consumers  # the same list, so the phase detection sees every consumer
        self.solver = LpSolver(self.track)
        self._solve_lock = asyncio.Lock()
        self._sync_lock = asyncio.Lock()
        self._unsubs: list = []  # registrations for the life of the coordinator: the timers
        self._p1_unsubs: list = []  # the P1 meter's registrations; they go when another meter is chosen
        self._track_unsubs: list = []  # registrations the solver entries make; they go with every rebuild
        self._settle = None  # the pending rebuild after a setting entity changed
        self._resolve = None  # the pending solve after the fleet capacity changed
        self._meteo = None  # the pending Open-Meteo call before the next quarter
        self.p1_entities: list[list[tuple[str, float]]] = [[], [], [], []]  # indexed on Phase: the meter entities of the total (0) and each phase, one net or a consumed/produced pair, as (entity_id, signed watt factor)
        self.p1_direction = ("", "")  # the direction enum entity and its export state, for a meter that reports the total as a magnitude (SolarEdge)
        self._p1_missing = ""  # the total part that could not be read, so its warning comes once per outage
        self.p1_slots: dict = {}  # per slot the (entity_id, sign) pairs, derived from p1_entities; baseload reads this

    async def async_setup(self) -> None:
        # the fleet device, then the vendor devices from the entry's subentries
        self.devices.clear()
        self.devices.append(self.distribution)
        await self.config.load()
        # the stored states move along with their unique ids
        section = self.config.section("devices", self.distribution.device_id)
        for key in [k for k in section if k.startswith("zen_master_")]:
            section[key.replace("zen_master_", "zenmaster_", 1)] = section.pop(key)
        self.distribution.device_load(section)
        self.battery.load(self.config.section("devices", "solver"))
        self.config.deserialize(self.distribution, Distribution.CONFIG)
        self.log.use(self.distribution.log_level)
        for driver in self.drivers.values():
            self.config.deserialize(driver, driver.CONFIG)
        self.sync_devices()
        if self.entry is not None:
            self.entry.async_on_unload(self.entry.add_update_listener(self._entry_updated))
        self.config.deserialize(self.prices, self.prices.CONFIG)
        await self.prices.restore(self.hass)  # the Zonneplan token, kept out of the config form
        self.prices.hass = self.hass
        self.prices.country = self.hass.config.country or "NL"  # picks the tariffs and the fields the price card shows
        self.forecast = Forecast(hass=self.hass)

        # consumers and solar panels live in the config entry's subentries; HA's own dialogs change those too
        await self.sync_subentries()
        for driver in self.drivers.values():
            await driver.connect()
        await self._listen()

        # periodic dump: without it the kWh counters only reach the Store when a user happens to move a knob
        self._unsubs.append(async_track_time_interval(self.hass, self.timer_elapsed, timedelta(minutes=15)))

        # solver wiring: the blackboard, the quarter tick and one solve on the structure built in it
        self.solver.hass = self.hass
        if self.distribution.p1_device or self.distribution.p1_source != "auto":  # every power entity on the P1 device feeds total/L1/L2/L3 by unique_id; the user's own entities need no device
            self._track_p1(self.distribution.p1_device)
        self._unsubs.append(async_track_time_change(self.hass, self._tick, minute=[0, 15, 30, 45], second=0))
        self._unsubs.append(async_track_time_change(self.hass, self._plan_meteo, minute=[14, 29, 44, 59], second=0))
        self._unsubs.append(self.hass.bus.async_listen(EVENT_HOMEASSISTANT_STOP, self._stopping))
        await self._tick(rebuild=True)

    async def _stopping(self, _event) -> None:
        # Home Assistant stops without unloading its entries
        self.release_boilers(self.consumers)

    async def _plan_meteo(self, _now: datetime) -> None:
        # 60 to 15 s before the quarter, each time another moment: ahead of the peak at Open-Meteo and not with every installation at once
        if self.distribution.planning:
            self._meteo = async_call_later(self.hass, random.uniform(0, 45), self.forecast.fetch)

    async def _entry_updated(self, _hass, _entry) -> None:  # noqa: ANN001
        # HA hands the listener a coroutine to schedule; discovery and the subentry dialogs land here
        await self.resync(self.sync_devices())

    def sync_devices(self) -> bool:
        # the vendor devices mirror the entry's subentries: build what is new, drop what is gone. A subentry's data is its driver's business.
        # True when the set changed: every battery is its own unit in the LP, so the structure has to follow
        if self.entry is None:
            return False
        changed = False
        built = {d.subentry_id: d for d in self.devices if d.subentry_id}
        for sid, sub in self.entry.subentries.items():
            if sid in built or (driver := self.drivers.get(sub.subentry_type)) is None:
                continue
            # storing the name runs this method again through the update listener, and that run builds the device: the name first, then the list as it is now
            name = self.stable_name(sub)
            if any(d.subentry_id == sid for d in self.devices):
                continue
            # a device that cannot be built is skipped: one bad subentry must not keep the rest from starting
            try:
                device = driver.init_device(sid, name, dict(sub.data))
            except Exception:
                _LOGGER.exception("%s: %s not built", driver.manufacturer, sub.title)
                continue
            if device is None:
                continue
            changed = True
            if isinstance(device, DistributionDevice):
                device.on_phase = lambda: self.setting_changed(None)  # its phase is fixed in the LP structure
            device.on_config_changed = self.persist_device
            device.device_load(self.config.section("devices", device.device_id))
            self.persist_device(device)  # what the build learned on its own (an ip mDNS saw before) reaches the subentry now
        for sid, device in built.items():
            if sid not in self.entry.subentries:
                device.driver.remove_device(device)  # HA already cleared its registry device and entities along with the subentry
                changed = True
        return changed

    def discovered(self, data: dict[str, Any], kind: str) -> str | None:
        # the driver found a device, or the panel added one: it becomes a subentry with a name that never changes again; the update listener builds it from there
        sn = data["sn"]
        if self.entry is None or any(s.data.get("sn") == sn for s in self.entry.subentries.values()):
            return None
        family = data.pop("family")
        taken = {s.title for s in self.entry.subentries.values()} | {d.name for d in self.devices}
        name = unique_name(family, sn, taken)
        sub = ConfigSubentry(data=MappingProxyType(data), subentry_type=kind, title=name, unique_id=f"{kind}_{sn}")
        self.hass.config_entries.async_add_subentry(self.entry, sub)
        return sub.subentry_id

    def stable_name(self, sub) -> str:
        # the name every unique_id is built on: the title it had first, kept in the subentry, so a rename only changes what is shown
        if "stable_name" not in sub.data:
            self.hass.config_entries.async_update_subentry(self.entry, sub, data={**sub.data, "stable_name": sub.title})
        return sub.data.get("stable_name", sub.title)

    def persist_device(self, device: EntityDevice) -> bool:
        # ip, blemac and the pack names back into the device's subentry; False when nothing changed
        if self.entry is None or (sub := self.entry.subentries.get(device.subentry_id or "")) is None:
            return False
        data = {**sub.data, **device.subentry_data()}
        if dict(sub.data) == data:
            return False
        self.hass.config_entries.async_update_subentry(self.entry, sub, data=data)
        return True

    async def _listen(self) -> None:
        # after setup HA starts no discovery flows for us (single instance): one mDNS browser for every driver's service types,
        # one Bluetooth and one SSDP callback per matcher; a find goes to each driver that listens for it
        try:
            types = {m["type"] for d in self.drivers.values() for m in getattr(d, "ZEROCONF", [])}
            aiozc = await zeroconf.async_get_async_instance(self.hass)
            self._browser = AsyncServiceBrowser(aiozc.zeroconf, list(types), handlers=[self._on_zeroconf])
            self._unsubs += [bluetooth.async_register_callback(self.hass, d.bluetooth_found, m, bluetooth.BluetoothScanningMode.ACTIVE) for d in self.drivers.values() for m in getattr(d, "BLUETOOTH", [])]
            self._unsubs += [await ssdp.async_register_callback(self.hass, d.ssdp_found, m) for d in self.drivers.values() for m in getattr(d, "SSDP", [])]
        except Exception as err:
            _LOGGER.debug("Discovery listeners not available: %s", err)

    def _on_zeroconf(self, zeroconf: Any, service_type: str, name: str, state_change: Any) -> None:
        if state_change is not ServiceStateChange.Removed:
            self.hass.async_create_task(self._resolve_find(zeroconf, service_type, name))

    async def _resolve_find(self, zc: Any, service_type: str, name: str) -> None:
        # resolved once, then handed to the drivers of that service type
        info = AsyncServiceInfo(service_type, name)
        if await info.async_request(zc, 3000) and (addresses := info.parsed_addresses()):
            for d in self.drivers.values():
                if any(m["type"] == service_type for m in getattr(d, "ZEROCONF", [])):
                    await d.zeroconf_found(name, addresses[0], info.decoded_properties)

    def manager_list(self, key: str) -> list[dict]:
        # the manager subentry carries the lists the panel edits: a solar group has no device of its own to hang them on
        sub = self.entry.subentries.get(self.manager_id) if self.entry and self.manager_id else None
        return list({str(row["id"]): dict(row) for row in sub.data.get(key, [])}.values()) if sub else []

    def manager_save(self, key: str, rows: list[dict]) -> None:
        if self.entry is not None and (sub := self.entry.subentries.get(self.manager_id)) is not None:
            self.hass.config_entries.async_update_subentry(self.entry, sub, data={**sub.data, key: rows})

    async def sync_subentries(self) -> bool:
        # Consumers and solar panels mirror the entry's subentries: create what is new, apply what changed, drop what is
        # gone. Returns whether the solver structure changed. Idempotent, so the update listener and the websocket
        # handlers can both call it; the lock keeps two callers from creating the same consumer twice.
        if self.entry is None:
            return False

        async with self._sync_lock:
            seen: set[str] = set()
            for sid in sorted(self.entry.subentries):
                # HA's own rename dialog checks nothing, so a duplicate name is repaired here with a suffix
                sub = self.entry.subentries[sid]
                title, n = sub.title, 1
                while snakecase(title) in seen:
                    n += 1
                    title = f"{sub.title} {n}"
                if title != sub.title:
                    self.hass.config_entries.async_update_subentry(self.entry, sub, title=title)
                seen.add(snakecase(title))
            # the consumers follow their subentries, then the solar panels follow the manager list
            changed = await self.sync_consumers()
            panels = [
                SolarPanel(name=str(row.get("name") or ""), power_entity=str(row.get("power_entity") or ""), derate_entity=str(row.get("derate_entity") or ""))
                for row in self.manager_list("solar_panels")
            ]
            if panels != self.forecast.solar_panels:
                self.forecast.solar_panels = panels
                changed = True
            self.distribution.solar_panels = [(p.power_entity, p.derate_entity) for p in panels]

            # a rename changes only what is shown: the device name in HA follows the title, the ids keep the stable name
            for device in (*self.devices, *self.consumers):
                if device.subentry_id and (sub := self.entry.subentries.get(device.subentry_id)) is not None and device.title != sub.title:
                    device.title = sub.title
                    dr.async_get(self.hass).async_get_or_create(config_entry_id=self.entry_id, config_subentry_id=device.subentry_id, identifiers={(DOMAIN, device.device_id)}, name=sub.title)
            return changed

    async def sync_consumers(self) -> bool:
        # create the consumer of a new subentry, apply what changed in an existing one, drop the ones whose subentry is gone
        changed = False
        existing = {c.id: c for c in self.consumers}
        for sid, sub in self.entry.subentries.items():
            if (cls := SUBENTRY_TYPES.get(sub.subentry_type)) is None:
                continue
            if (consumer := existing.pop(sid, None)) is None:
                consumer, name = cls(), self.stable_name(sub)
                consumer.id, consumer.name, consumer.hass, consumer.entry = sid, name, self.hass, self.entry
                consumer.on_setting, consumer.on_action = self.setting_changed, self.consumer_command
                for field in cls.CONFIG:
                    if field.persisted and field.id in sub.data:
                        setattr(consumer, field.id, read_field(consumer, field, sub.data[field.id]))
                via = zen.id if (zen := device_by_identifier(self.hass, PANEL_TITLE)) else None  # the ZenMaster device
                dr.async_get(self.hass).async_get_or_create(config_entry_id=self.entry_id, config_subentry_id=sid, identifiers={(DOMAIN, sid)}, name=sub.title, manufacturer=PANEL_TITLE, model=cls.__name__, via_device_id=via)
                EntityDevice.__init__(consumer, self.hass, sid, name, subentry_id=sid)  # its own device: status, buttons and settings
                consumer.device_load(self.config.section("devices", consumer.device_id))  # the settings as they stood before the restart
                await consumer.restore(self.hass)
                self.persist_consumer(consumer)  # the restored state back into the subentry, so both sides agree from the start
                self.consumers.append(consumer)
                changed = True
                continue
            # hidden fields are state the consumer owns (armed, legionella_at): only the links follow the subentry
            for field in cls.CONFIG:
                if not field.persisted or field.hidden or field.id not in sub.data:
                    continue
                if getattr(consumer, field.id, None) != (value := read_field(consumer, field, sub.data[field.id])):
                    setattr(consumer, field.id, value)
                    changed = True
        self.release_boilers(existing.values())
        for gone in existing.values():
            self.consumers.remove(gone)  # HA already cleared its device and entities along with the subentry
            changed = True
        return changed

    def release_boilers(self, consumers) -> None:
        # nobody steers these any more: an electric boiler gets its switch back on, so its own thermostat keeps the water warm
        for c in consumers:
            if isinstance(c, BoilerElectric) and c.manage:
                c.release()

    async def resync(self, devices_changed: bool = False) -> None:
        # after any subentry change, from HA's dialogs or our own handlers: rebuild the LP when the structure moved,
        # and let the panel re-read its config either way
        if await self.sync_subentries() or devices_changed:
            await self._tick(rebuild=True)
        async_dispatcher_send(self.hass, f"{DOMAIN}_plan")

    def persist_consumer(self, consumer) -> None:
        # the links plus the state that must survive a restart (armed, legionella_at) go into the consumer's
        # subentry; a no-op when nothing changed. The settings are entities, HA keeps those.
        if self.entry is None or (sub := self.entry.subentries.get(consumer.id)) is None:
            return
        self.hass.config_entries.async_update_subentry(self.entry, sub, data={**sub.data, **field_values(consumer, type(consumer).CONFIG)})

    def setting_changed(self, _consumer) -> None:
        # a setting entity changed: one rebuild and one solve for everything that changes within the same second
        if self._settle is None:
            self._settle = async_call_later(self.hass, 1, self._settled)

    def capacity_changed(self) -> None:
        # the batteries in the regulation changed: one solve for every change within ten seconds, so a start with all devices reporting solves once
        if self._resolve is None:
            self._resolve = async_call_later(self.hass, 10, self._resolved)

    async def _resolved(self, _now) -> None:
        self._resolve = None
        await self._tick()

    async def _settled(self, _now) -> None:
        self._settle = None
        await self._tick(rebuild=True)
        await self._store_save()  # the new setting into the Store, so a restart finds it back

    async def consumer_command(self, consumer, action: str) -> None:
        # a row action, from the panel or from the button entity: the consumer acts, its state is saved, the plan follows
        await consumer.command(self.hass, action)
        self.persist_consumer(consumer)
        self.hass.async_create_task(self._tick())  # a row action changes no structure, so a fresh solve is enough

    def rebuild_solver(self) -> None:
        # Columns and rows are built once from the config, so a changed setting only lands after this runs.
        # init() clears the blackboard, so everything that lives there goes back right after. The entries register
        # their entity tracking in entry_config, so the registrations of the previous structure go first.
        self.distribution.planning = self.prices.provider != "none"  # a dynamic price provider is what the solver needs
        if not self.distribution.planning:
            self.release_boilers(self.consumers)
        for unsub in self._track_unsubs:
            unsub()
        self._track_unsubs.clear()
        # the history over the rebuild, at the first build the one the Store kept over the restart
        history = self.solver.history() or self.config.section("devices", "solver_history")
        # the consumer on a battery's off-grid socket: the HA device picked on the battery, by its ZenMaster identifier
        registry = dr.async_get(self.hass)
        for d in self.distribution.devices:
            picked = registry.async_get(d.off_grid_device) if d.off_grid_device else None
            d.off_grid_consumer = next((key for domain, key in picked.identifiers if domain == DOMAIN), "") if picked else ""
        self.solver.init([self.prices, self.forecast, self.baseload, self.battery, *[c for c in self.consumers if c.manage]])
        self.solver.restore(history)
        self.solver.globals["request_solve"] = lambda: self.hass.async_create_task(self._tick())
        dev_solar = {getattr(d.entities.get("solar"), "entity_id", None) for d in self.distribution.devices}
        self.solver.globals["optimize"] = lambda: self.distribution.optimize
        self.solver.globals["solar_ac"] = [p.power_entity for p in self.forecast.solar_panels if p.power_entity and p.power_entity not in dev_solar]
        self.solver.globals["consumers"] = self.consumers  # the baseload subtracts every metered consumer, managed or not

        # the live solar of the panels: every reading lands as the sum of all panel power entities on the distribution
        solar: dict[str, float] = {}

        def solar_sum(eid: str, watts: float) -> None:
            solar[eid] = watts
            self.distribution.solar = int(sum(solar.values()))

        for eid in {power_entity for power_entity, _ in self.distribution.solar_panels if power_entity}:
            self.track(eid, lambda w, e=eid: solar_sum(e, w))
        self.solver.globals["batteries"] = self.distribution.devices
        self.solver.globals["p1"] = self.p1_slots

    async def _tick(self, now=None, rebuild: bool = False) -> None:
        # the 15-min solve tick, after a rebuild when the structure changed, both under the lock so a rebuild never swaps the columns under a running solve; on a successful solve the panel re-fetches the plan
        async with self._solve_lock:
            # how long a run takes, rebuild included: the window around the planned run follows from it
            start = time.monotonic()
            if rebuild:
                self.rebuild_solver()
            if not self.distribution.planning:  # the solver is off: no plan, the fleet runs on its own control
                return
            x = await self.solver.run(now or dt_util.now())
            await self.solver.apply()  # only this run writes to the devices
            self.distribution.entity_update("run_duration", time.monotonic() - start)
        if x is not None:
            async_dispatcher_send(self.hass, f"{DOMAIN}_plan")

    async def play(self, values: dict, series: dict) -> dict | None:
        # a playground run on copies of the live entries, under the lock so it never reads them in the middle of a live run; nothing is written
        async with self._solve_lock:
            return await solve(self.solver, self.solver._entries, dt_util.now(), values, series) if self.distribution.planning else None

    async def unload(self) -> None:
        self.release_boilers(self.consumers)
        LOGGER.removeHandler(self.log)
        await self._store_save()
        if self._settle is not None:
            self._settle()
        if self._resolve is not None:
            self._resolve()
        if self._meteo is not None:
            self._meteo()
        for unsub in (*self._unsubs, *self._p1_unsubs, *self._track_unsubs):
            unsub()
        self._unsubs = []
        self._p1_unsubs = []
        self._track_unsubs = []
        if self._browser is not None:
            await self._browser.async_cancel()
            self._browser = None
        # stop the fleet and hand HEMS back, so no device keeps running on our last setpoint once we are gone
        for d in self.distribution.devices:
            d.power_off()
        # wait up to 5 s for the queued 0 W and HEMS release on zenSDK and BLE, before the device loops are cancelled
        with suppress(TimeoutError):
            async with asyncio.timeout(5):
                await asyncio.gather(*(d.device_queue.join() for d in self.distribution.devices if hasattr(d, "device_queue")))
        for d in self.devices:
            d.unload()
        for driver in self.drivers.values():
            await driver.unload()

    async def timer_elapsed(self, _now=None) -> None:
        await self._store_save()
        # every quarter a device with a loop of its own is watched
        for d in self.devices:
            if hasattr(d, "watch"):
                d.watch()

    async def _store_save(self) -> None:
        # the devices key is replaced as a whole, so removed devices drop out; every other setting in the payload stays.
        # Consumers and solar panels are no longer in this Store: their subentries hold them.
        devices = {}
        for d in self.devices:
            d.device_save(devices.setdefault(d.device_id, {}))
        self.battery.save(devices.setdefault("solver", {}))
        devices["solver_history"] = self.solver.history()
        self.config.payload["devices"] = devices
        self.config.payload.pop("consumers", None)
        self.config.payload.pop("solar_panels", None)
        for c in self.consumers:
            c.device_save(devices.setdefault(c.device_id, {}))
            self.persist_consumer(c)
        await self.config.save()

    async def _driver_save(self, driver) -> None:
        # a driver's settings it changed itself, stored the way the settings tab stores them
        self.config.serialize(driver, driver.id, self.config.payload)
        await self.config.save()

    def track(self, entity_id: str, callback: Callable[[float], None], factor: float | None = None, phase: Phase = Phase.all, keep: bool = False, back: bool = False, raw: bool = False) -> None:
        # the coordinator owns every entity-event registration; parses the state to float (x factor) so the caller only implements the value handler.
        # Without a factor the unit decides: kW becomes watts, and a current is converted with the voltage that follows from the phase.
        # keep: for the life of the coordinator (the P1 meter); otherwise until the next rebuild, like the entries that ask for it.
        @ha_callback
        def handler(event: Event) -> None:
            new = event.data.get("new_state")
            if new is None:
                return
            # back: only the first state after unavailable, the moment a device returns from a restart
            if back:
                if (old := event.data.get("old_state")) is not None and old.state == "unavailable" and new.state != "unavailable":
                    callback(new.state)
                return
            # raw: the state as it is, for an on/off or enum status
            if raw:
                callback(new.state)
                return
            try:
                value = float(new.state) * (factor or watt_factor(new, phase))
            except (ValueError, TypeError):
                return
            callback(value)

        if entity_id != "":
            (self._p1_unsubs if keep else self._track_unsubs).append(async_track_state_change_event(self.hass, [entity_id], handler))
        # the current value at once, so a restart does not leave the entry at 0; the P1 meter (keep) waits for its first real reading
        if entity_id != "" and not keep and (state := self.hass.states.get(entity_id)) is not None:
            handler(Event("state_changed", {"new_state": state}))

    def _track_p1(self, device_id: str) -> None:
        # the meter chosen before lets go first, so a new choice works without a restart
        for unsub in self._p1_unsubs:
            unsub()
        self._p1_unsubs.clear()
        # every power entity on the P1 device goes on its phase (0 = the grid total) with a signed watt factor, except the capacity tariff's peak and average; only the total entities trigger
        # its sub-devices count as the meter too: Shelly puts each phase of a Pro 3EM on a device via the meter, from HA 2026.12 on a child device, which HA keeps apart in child_devices
        registry = dr.async_get(self.hass)
        ids = [device_id, *(d.id for d in registry.devices if device_id in (d.via_device_id, getattr(d, "parent_device_id", None))), *(d.id for d in getattr(registry, "child_devices", ()) if d.parent_device_id == device_id)]
        entries = [e for i in ids for e in er.async_entries_for_device(er.async_get(self.hass), i)]
        states = getattr(self.hass, "states", None)  # absent offline (tests/tools), then the registry is all there is
        # the unique_id says what an entity is in every language; the name does not
        uids = {e.entity_id: re.sub(r"[^a-z0-9]+", "_", e.unique_id.lower()) for e in entries}
        entities = []
        for e in entries:
            attrs = getattr(states.get(e.entity_id) if states else None, "attributes", None) or {}
            unit = attrs.get("unit_of_measurement") or e.unit_of_measurement  # the integration sets both at runtime, so the state comes first
            if (attrs.get("device_class") or e.original_device_class or e.device_class) == "power" or unit in ("W", "kW", "kilowatt", "kilowatts"):
                entities.append((e.entity_id, 1000 if unit in ("kW", "kilowatt", "kilowatts") else 1))
        # the part every unique_id shares (the serial or MAC) goes, back to its last separator; a word that is no grid reading strikes the entity
        cut = max(os.path.commonprefix([uids[eid] for eid, _ in entities]).rfind("_"), 0) if len(entities) > 1 else 0
        keys = {eid: uids[eid][cut:] for eid, _ in entities}
        entities = [(eid, factor) for eid, factor in entities if not any(f in keys[eid] for f in NOT_METER)]
        # a way of naming the phases counts when all three occur; with one phase every match only stays out of the total
        frags = [t for t in PHASE_FRAGS if self.distribution.phases == 1 or all(any(f in keys[eid] for eid, _ in entities) for f in t)]
        platform = entries[0].platform if entries else ""
        flip = -1 if platform == "huawei_solar" else 1  # Huawei signs the grid the other way: positive is export

        # the sign of a total: the profile names it, else produced/consumed in the name does, and a net wins over the pair
        totals = [eid for eid, _ in entities if phase_of(keys[eid], frags) == Phase.all]
        has_net = any(not any(f in keys[eid] for f in PRODUCED + CONSUMED) for eid in totals)
        profile = P1_PROFILES.get(platform)
        if profile and profile[0] == "enum":
            # SolarEdge: an unsigned magnitude, its sign comes live from a separate direction enum; without that enum the magnitude is useless
            self.p1_direction = (next((e.entity_id for e in entries if profile[2] in uids[e.entity_id]), ""), profile[3])
            profile = [(profile[1], 1 if self.p1_direction[0] else 0)]

        # every entity on its phase with its signed factor: the profile signs what it names, else a phase entity is consumed unless its name says produced
        self.p1_entities = [[], [], [], []]
        for eid, factor in entities:
            phase = phase_of(keys[eid], frags)
            if profile and (match := next((s for frag, s in profile if frag in uids[eid]), 0)):
                sign = match
            elif phase != Phase.all:
                sign = -1 if any(f in keys[eid] for f in PRODUCED) else 1
            elif profile:
                sign = 0
            elif any(f in keys[eid] for f in PRODUCED):
                sign = 0 if has_net else -1
            else:
                sign = 0 if has_net and any(f in keys[eid] for f in CONSUMED) else 1
            if sign and (phase == Phase.all or self.distribution.phases != 1):
                self.p1_entities[phase].append((eid, sign * flip * factor))
        # the user's own entities are the total; derived it is one net entity or one pair, anything else is a guess the regulator does not run on
        total, d = self.p1_entities[Phase.all], self.distribution
        found = ", ".join(eid for eid, _ in total) or "none"
        if own := {"total": [(d.p1_total, 1)], "pair": [(d.p1_consumed, 1), (d.p1_produced, -1)]}.get(d.p1_source):
            total[:] = [(eid, sign * watt_factor(self.hass.states.get(eid))) for eid, sign in own if eid]
        elif sorted(f * flip > 0 for _, f in total) not in ([True], [False, True]):
            total.clear()
        self.distribution.p1_entities = self.p1_entities  # export_replay reads the total entities from it

        # only the total entities trigger; the phases are read along with them
        for eid, _ in self.p1_entities[Phase.all]:
            self.track(eid, self._p1_changed, keep=True)
        # a P1 entity renamed or removed in HA is followed instead of read as gone
        self._p1_unsubs.append(async_track_entity_registry_updated_event(self.hass, [eid for phase in self.p1_entities for eid, _ in phase], self._p1_renamed))
        # a new manual power or mode runs the distribution at once on the meter as it stands; a slow meter would hold it back until its next report
        for key in ("manual_power", "mode"):
            if isinstance(eid := self.distribution.entities[key].entity_id, str):
                self.track(eid, self._p1_changed, keep=True, raw=True)

        # the regulator never runs without a total: name the meter that gave none
        if not self.p1_entities[Phase.all]:
            persistent_notification.async_create(self.hass, f"P1 meter '{platform}' gave no single grid total (found: {found}). Choose the entities yourself under P1 source.", PANEL_TITLE, f"{DOMAIN}_p1")
        self.p1_slots = {"total" if p == Phase.all else p.name: list(self.p1_entities[p]) for p in Phase}  # each entity with its signed watt factor, so the base load reads a kW meter right
        self.solver.globals["p1"] = self.p1_slots
        EVENT.info("P1 meter %s (%s): %s", platform, d.p1_source, self.p1_slots)

    async def _p1_renamed(self, event: Event[er.EventEntityRegistryUpdatedData]) -> None:
        # only a new id or a removal matters, not another name shown
        data, d = event.data, self.distribution
        if data["action"] == "update" and "old_entity_id" not in data:
            return
        # an own P1 entity keeps its place under its new id, then the meter is collected again
        for key in ("p1_total", "p1_consumed", "p1_produced"):
            if getattr(d, key) == data.get("old_entity_id"):
                setattr(d, key, data["entity_id"])
                await self._driver_save(d)
        self._track_p1(d.p1_device)

    def _p1_changed(self, _: float) -> None:
        # a grid total entity reported: read the meter, each value its one net entity or consumed and produced added through their signed factors, and hand total and phases to the regulator
        power = [0.0] * 4
        for phase in Phase:
            for eid, factor in self.p1_entities[phase]:
                try:
                    power[phase] += float(self.hass.states.get(eid).state) * factor
                except (AttributeError, ValueError):
                    # a total part that cannot be read leaves the grid incomplete: skip this reading, the last setpoint stays as with a lone total that goes unavailable
                    if phase == Phase.all:
                        if not self._p1_missing:
                            _LOGGER.warning("P1 entity %s cannot be read: the grid total is incomplete, the setpoint stays", eid)
                        self._p1_missing = eid
                        return
        self._p1_missing = ""
        # the total leaves slot 0, which stays 0 for the distribution; a meter that reports a magnitude (SolarEdge) gets its sign from the direction enum
        p1 = power[Phase.all]
        power[Phase.all] = 0.0
        direction, export = self.p1_direction
        if direction and (state := self.hass.states.get(direction)) and state.state == export:
            p1 = -p1
        # one phase: the total is L1, also for a meter that reports no phases
        if self.distribution.phases == 1:
            power[Phase.l1] = p1
        # the short loads the regulation leaves out: their watts come off the demand only, the meter and the phase guard keep the real reading
        self.distribution.ignored = sum(float(s.state) * watt_factor(s, c.phase) for c in self.consumers if isinstance(c, ShortLoad) and (s := self.hass.states.get(c.power_entity)) and s.state not in ("unknown", "unavailable"))
        self.hass.async_create_task(self.distribution._process_p1(int(p1), power, now=time.time()))
