"""The diagnostics download of Home Assistant: the settings, the counts per device and the events and log lines."""

from __future__ import annotations

import json
from typing import Any

from homeassistant.components.diagnostics import async_redact_data

from .const import DOMAIN
from .log import sent

REDACTED = "**REDACTED**"
# never in a download: the account and what identifies a device; an ip address stays
TO_REDACT = {"access_token", "refresh_token", "username", "account", "email", "mqtt_user", "sn", "reader_sn", "device_id", "prodkey", "blemac"}
IDS = ("sn", "reader_sn", "device_id", "blemac")


async def async_get_config_entry_diagnostics(hass, entry) -> dict[str, Any]:
    coord = hass.data[DOMAIN][entry.entry_id]
    # only the settings the code knows now, as the panel gets them: a password is no more than True, and what an older version left in the Store stays there
    settings: dict = {"consumers": []}
    for item in (*coord.devices, coord.distribution, *coord.drivers.values(), coord.prices):
        coord.config.serialize_poly(item, settings, {})
    for c in coord.consumers:
        settings["consumers"].append(item := {"name": entry.subentries[c.id].title})
        coord.config.serialize(c, payload=item)
    data = async_redact_data({"settings": settings, "counts": sent(coord.devices)}, TO_REDACT) | {"log": list(coord.log.lines)}
    # what identifies a device is also a key of the settings and part of a log line: the field names above do not reach those
    text = json.dumps(data)
    for value in {str(s.data[k]) for s in entry.subentries.values() for k in IDS if s.data.get(k)}:
        text = text.replace(value, REDACTED)
    return json.loads(text)
