from __future__ import annotations

import asyncio
from datetime import datetime, timedelta

import aiohttp
from aiohttp import ClientTimeout
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from ..dynamicprice import DynamicPrice, Provider, ProviderError, _offpeak_spans

_URL = "https://www.api-couleur-tempo.fr/api/"
_HTTP_TIMEOUT = ClientTimeout(total=10)
_OFFPEAK = "22:00-06:00"  # the Tempo off-peak hours when the card gives none
_COLOURS = ("bleu", "blanc", "rouge")  # codeJour 1, 2, 3; 0 is a day RTE has not published yet


class TempoProvider(Provider):
    async def fetch(self, dynamic_price: DynamicPrice, now: datetime):
        buy, sell = await super().fetch(dynamic_price, now)  # raw wholesale forecast in working copies

        # the six rates incl. VAT, and the colour of yesterday, today and tomorrow: a colour runs from 06:00 to 06:00
        tariffs = await self._get(dynamic_price, "tarifs")
        days = await self._get(dynamic_price, "joursTempo", [("dateJour[]", (now + timedelta(days=d)).date().isoformat()) for d in (-1, 0, 1)])
        spans = _offpeak_spans(dynamic_price.offpeak_hours) or _offpeak_spans(_OFFPEAK)

        # each quarter of a published colour day at its off-peak or peak rate (slot 12 = the quarter containing now)
        base = int(now.timestamp()) // 900 * 900 - 12 * 900
        tail = 12
        try:
            colours = {d["dateJour"]: _COLOURS[d["codeJour"] - 1] for d in days if d["codeJour"]}
            blue, white = ({rate: float(tariffs[c + rate]) for rate in ("HC", "HP")} for c in _COLOURS[:2])
            for slot in range(buy.size):
                day, rate = _quarter(datetime.fromtimestamp(base + slot * 900, now.tzinfo), spans)
                if not (colour := colours.get(day.isoformat())):
                    continue
                buy[slot] = float(tariffs[colour + rate])
                tail = max(tail, slot + 1)
        except (KeyError, IndexError, TypeError, ValueError) as err:
            raise ProviderError(f"Tempo data malformed: {err}") from err

        sell[12:] = sell[12:] * self.export_factor + self.export_markup
        self.extend_buy(buy, sell, tail, base)

        # the tail within the Tempo rules: Sunday is always blue, Saturday and a weekday from April to October never red
        for slot in range(tail, buy.size):
            day, rate = _quarter(datetime.fromtimestamp(base + slot * 900, now.tzinfo), spans)
            if day.weekday() == 6:
                buy[slot] = blue[rate]
            elif day.weekday() == 5 or 4 <= day.month <= 10:
                buy[slot] = min(buy[slot], white[rate])
        return buy, sell

    async def _get(self, dynamic_price, path: str, params=None):
        # one call to the public Tempo API, which needs no login
        try:
            session = async_get_clientsession(dynamic_price.hass)  # HA's shared session, never closed here
            async with session.get(_URL + path, params=params, timeout=_HTTP_TIMEOUT) as resp:
                resp.raise_for_status()
                return await resp.json()
        except (aiohttp.ClientError, asyncio.TimeoutError) as err:
            raise ProviderError(f"Tempo fetch failed: {err}") from err


def _quarter(local: datetime, spans):
    # the colour day of a quarter runs from 06:00 to 06:00, and the quarter is at its off-peak or peak rate
    minute = local.hour * 60 + local.minute
    offpeak = any(a <= minute < b if a < b else minute >= a or minute < b for a, b in spans)
    return (local - timedelta(hours=6)).date(), "HC" if offpeak else "HP"
