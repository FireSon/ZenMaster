from __future__ import annotations

import importlib
import logging
from contextlib import suppress

from homeassistant.components import persistent_notification
from homeassistant.config_entries import SIGNAL_CONFIG_ENTRY_CHANGED, ConfigEntryDisabler, ConfigEntryState, OperationNotAllowed
from homeassistant.core import callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect

from .const import DOMAIN, PANEL_TITLE
from .entity import migrate_unique_ids
from .log import LOGGER

_LOGGER = logging.getLogger(__name__)
PLATFORMS = ["sensor", "number", "binary_sensor", "select", "switch", "button", "time", "update"]
ZENDURE_HA = "zendure_ha"  # the Zendure-HA integration; in the entry's data the id of its entry that ZenMaster disabled


async def async_remove_config_entry_device(hass, entry, device) -> bool:
    # HA asks this before it lets the user delete a device from the entry
    return True


async def async_migrate_entry(hass, entry) -> bool:
    # 2.1 -> 2.2: the unique_ids move from the device name to the device identity, once; a newer minor version (a downgrade) is left alone
    if entry.version == 2 and entry.minor_version < 2:
        migrate_unique_ids(hass, entry.entry_id)
        hass.config_entries.async_update_entry(entry, minor_version=2)
    return True


async def zendure_ha_off(hass, entry) -> None:
    # Zendure-HA logs in to the Zendure cloud with the same client id and steers the same batteries: disabled as long as ZenMaster is active
    for other in hass.config_entries.async_entries(ZENDURE_HA, include_ignore=False, include_disabled=False):
        hass.config_entries.async_update_entry(entry, data={**entry.data, ZENDURE_HA: other.entry_id})
        with suppress(OperationNotAllowed):
            await hass.config_entries.async_set_disabled_by(other.entry_id, ConfigEntryDisabler.USER)
        # one that does not unload keeps running until Home Assistant restarts
        restart = "" if other.state is ConfigEntryState.NOT_LOADED else " It could not be stopped, restart Home Assistant to finish this."
        _LOGGER.warning("Zendure-HA is disabled while ZenMaster is active.%s", restart)
        persistent_notification.async_create(hass, f"The Zendure-HA integration is disabled, because it uses the same Zendure cloud connection and controls the same batteries as ZenMaster. It is enabled again when you disable or remove ZenMaster.{restart}", PANEL_TITLE, f"{DOMAIN}_{ZENDURE_HA}")


async def zendure_ha_on(hass, entry) -> None:
    # ZenMaster stops: Zendure-HA back on, only when ZenMaster disabled it
    if (other_id := entry.data.get(ZENDURE_HA)) is None:
        return
    # a removed entry is no longer known and cannot be updated
    if hass.config_entries.async_get_entry(entry.entry_id) is not None:
        hass.config_entries.async_update_entry(entry, data={k: v for k, v in entry.data.items() if k != ZENDURE_HA})
    persistent_notification.async_dismiss(hass, f"{DOMAIN}_{ZENDURE_HA}")
    if hass.config_entries.async_get_entry(other_id) is not None:
        with suppress(OperationNotAllowed):
            await hass.config_entries.async_set_disabled_by(other_id, None)


async def async_remove_entry(hass, entry) -> None:
    await zendure_ha_on(hass, entry)


async def async_setup_entry(hass, entry) -> bool:
    # Import in the executor, not on the loop: paho-mqtt/bleak do blocking I/O at import time.
    module = await hass.async_add_import_executor_job(importlib.import_module, ".coordinator", __package__)

    # The platforms must be wired before Coordinator.__init__ registers Distribution's entities.
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    coordinator = module.Coordinator(hass, entry)

    # disabling ZenMaster unloads it with disabled_by set, a reload does not; registered first, so it runs after the other unload callbacks
    @callback
    def stopped() -> None:
        if entry.disabled_by:
            hass.async_create_task(zendure_ha_on(hass, entry))

    # Zendure-HA enabled or added while ZenMaster runs
    @callback
    def changed(_change, other) -> None:
        if other.domain == ZENDURE_HA:
            hass.async_create_task(zendure_ha_off(hass, entry))

    entry.async_on_unload(stopped)
    try:
        await zendure_ha_off(hass, entry)
        await coordinator.async_setup()
    except Exception:
        # no unload follows a failed setup: a broker or connection a driver opened would keep its port for the retry
        for driver in coordinator.drivers.values():
            await driver.unload()
        LOGGER.removeHandler(coordinator.log)
        await zendure_ha_on(hass, entry)
        raise
    entry.async_on_unload(async_dispatcher_connect(hass, SIGNAL_CONFIG_ENTRY_CHANGED, changed))
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = coordinator
    await _async_register_frontend(hass)
    return True


async def _async_register_frontend(hass) -> None:
    # Static path + websocket commands are registered once; the sidebar panel re-registers every setup with an mtime cache-buster.
    from pathlib import Path
    from homeassistant.components import panel_custom, frontend
    from homeassistant.components.http import StaticPathConfig
    from .const import PANEL_TITLE, PANEL_ICON, STATIC_URL
    from .websocket import async_register_ws

    frontend_dir = Path(__file__).resolve().parent / "frontend"
    bundle = frontend_dir / "ZenMaster-panel.js"
    version = await hass.async_add_executor_job(lambda: int(bundle.stat().st_mtime) if bundle.exists() else 0)  # cache-buster: bundle mtime -> ?v=; stat off the event loop

    if not hass.data.get(f"{DOMAIN}_frontend"):
        hass.data[f"{DOMAIN}_frontend"] = True
        await hass.http.async_register_static_paths([StaticPathConfig(STATIC_URL, str(frontend_dir), False)])
        async_register_ws(hass)

    frontend.async_remove_panel(hass, DOMAIN, warn_if_unknown=False)  # a reload registers it again
    await panel_custom.async_register_panel(hass, frontend_url_path=DOMAIN, webcomponent_name="zenmaster-panel", module_url=f"{STATIC_URL}/ZenMaster-panel.js?v={version}", sidebar_title=PANEL_TITLE, sidebar_icon=PANEL_ICON, require_admin=True, config={})


async def async_unload_entry(hass, entry) -> bool:
    coordinator = hass.data.get(DOMAIN, {}).pop(entry.entry_id, None)
    if coordinator is not None:
        await coordinator.unload()
    if not hass.data.get(DOMAIN):
        from homeassistant.components import frontend

        frontend.async_remove_panel(hass, DOMAIN)
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
