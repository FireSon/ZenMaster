"""The diagnostics download of Home Assistant: the settings, the counts per device and the events and log lines."""

from __future__ import annotations

from functools import reduce
from typing import Any

from homeassistant.components.diagnostics import async_redact_data

from .const import DOMAIN
from .log import sent

REDACTED = "**REDACTED**"
# never in a download: secrets, the account and what identifies a device; an ip address stays
TO_REDACT = {"apptoken", "access_token", "client_secret", "password", "mqtt_psw", "otp", "username", "email", "sn", "device_id", "prodkey", "blemac"}


async def async_get_config_entry_diagnostics(hass, entry) -> dict[str, Any]:
    coord = hass.data[DOMAIN][entry.entry_id]
    data = {"settings": coord.config.payload, "devices": [{"type": s.subentry_type, "title": s.title} | dict(s.data) for s in entry.subentries.values()], "counts": sent(coord.devices)}
    # a serial number in a log line is replaced as well: the field names above do not reach free text
    serials = [str(s.data["sn"]) for s in entry.subentries.values() if s.data.get("sn")]
    return async_redact_data(data, TO_REDACT) | {"log": [line | {"msg": reduce(lambda msg, sn: msg.replace(sn, REDACTED), serials, line["msg"])} for line in list(coord.log.lines)]}
