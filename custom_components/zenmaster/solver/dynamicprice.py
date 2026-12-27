from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from datetime import datetime, time, timedelta
from pathlib import Path

from homeassistant.components import persistent_notification

import numpy as np
from aiohttp import ClientError, ClientTimeout
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .solver import LpSolver, SolverEntry
from ..config import ConfigField
from ..const import DOMAIN, PANEL_TITLE

_LOGGER = logging.getLogger(__name__)
_EPEX_URL = "https://epexpredictor.batzill.com/prices_short"  # EpexPredictor (b3nn0): indicative 7-day curve
_HTTP_TIMEOUT = ClientTimeout(total=15)
OUTLOOK_DAYS = 60  # fetch days the outlook is kept


def _offpeak_spans(text: str) -> list[tuple[int, int]] | None:
    # off-peak ranges as a French bill writes them ("22h00-6h00", "23h30 à 7h30", "2h-7h ; 14h-17h"): every two times are one range, in minutes
    times = [int(h) * 60 + int(m or 0) for h, m in re.findall(r"(\d{1,2})(?:\s*[:hH]\s*(\d{2})?)?", text)]
    return list(zip(times[::2], times[1::2])) if times and len(times) % 2 == 0 and max(times) < 1440 else None


def _optional_float(v) -> float | None:
    # an empty card field is no override
    return float(v) if v not in (None, "") else None


# the providers whose price is wholesale spot plus a tariff offset; the manual offset overrides only apply to these
_SPOT_PROVIDERS = ["EnergyChartsProvider", "NordPoolProvider", "NextEnergyProvider", "wholesale", "anwb", "vandebron", "eneco", "enbw", "ebem", "octaplus", "eneco_be", "sobry", "frank_fr", "awattar", "smartenergy"]


class DynamicPrice(SolverEntry):
    CONFIG = [
        ConfigField("id", {"text": {}}, cast=str, is_key=True, readonly=True),
        ConfigField("provider", {"select": {"options": [
            {"value": "none", "label": "Geen"},
            {"value": "FrankProvider", "label": "Frank Energie"},
            {"value": "TibberProvider", "label": "Tibber"},
            {"value": "ZonneplanProvider", "label": "Zonneplan"},
            {"value": "EnergyChartsProvider", "label": "Energy-Charts (spot)"},
            {"value": "NordPoolProvider", "label": "Nord Pool (spot)"},
            {"value": "NextEnergyProvider", "label": "NextEnergy"},
            {"value": "wholesale", "label": "Groothandel (spot, kaal)"},
            {"value": "anwb", "label": "ANWB Energie"},
            {"value": "vandebron", "label": "Vandebron"},
            {"value": "eneco", "label": "Eneco"},
            {"value": "enbw", "label": "EnBW (DE)"},
            {"value": "ebem", "label": "Ebem (BE)"},
            {"value": "octaplus", "label": "Octa+ (BE)"},
            {"value": "eneco_be", "label": "Eneco (BE)"},
            {"value": "sobry", "label": "Sobry (FR)"},
            {"value": "frank_fr", "label": "Frank Énergie (FR)"},
            {"value": "awattar", "label": "aWATTar (AT)"},
            {"value": "smartenergy", "label": "smartENERGY (AT)"},
            {"value": "NomosProvider", "label": "NOMOS (DE)"},
            {"value": "OctopusProvider", "label": "Octopus Energy (DE)"},
            {"value": "TempoProvider", "label": "EDF Tempo (FR)"},
            {"value": "FixedProvider", "label": "Vast tarief"},
        ]}}, cast=str),
        ConfigField("saldering", {"boolean": {}}, cast=bool),
        ConfigField("fixed_price", {"number": {"step": 0.001, "unit_of_measurement": "EUR/kWh"}}, cast=_optional_float, required=False, visible_when={"provider": ["FixedProvider"]}),
        ConfigField("fixed_offpeak_price", {"number": {"step": 0.001, "unit_of_measurement": "EUR/kWh"}}, cast=_optional_float, required=False, visible_when={"provider": ["FixedProvider"]}),
        ConfigField("fixed_offpeak_hours", {"text": {}}, cast=str, required=False, visible_when={"provider": ["FixedProvider"]}),
        ConfigField("fixed_feedin_price", {"number": {"step": 0.001, "unit_of_measurement": "EUR/kWh"}}, cast=_optional_float, required=False, visible_when={"provider": ["FixedProvider"]}),
        ConfigField("import_markup", {"number": {"step": 0.001, "unit_of_measurement": "EUR/kWh"}}, cast=_optional_float, required=False, visible_when={"provider": _SPOT_PROVIDERS}),
        ConfigField("fixed_cost_per_day", {"number": {"step": 0.01, "unit_of_measurement": "EUR/dag"}}, cast=_optional_float, required=False, visible_when={"provider": _SPOT_PROVIDERS}),
        ConfigField("country", {"text": {}}, cast=str, required=False, readonly=True, hidden=True),
        ConfigField("grid_fee", {"number": {"step": 0.001, "unit_of_measurement": "EUR/kWh"}}, cast=_optional_float, required=False, visible_when={"country": ["BE", "DE", "AT"]}),
        ConfigField("offpeak_hours", {"text": {}}, cast=str, required=False, visible_when={"country": ["FR"]}),
        ConfigField("offpeak_hours_summer", {"text": {}}, cast=str, required=False, visible_when={"country": ["FR"]}),
        ConfigField("export_factor", {"number": {"step": 0.001}}, cast=_optional_float, required=False, visible_when={"country": ["DE", "FR", "AT"]}),
        ConfigField("export_markup", {"number": {"step": 0.001, "unit_of_measurement": "EUR/kWh"}}, cast=_optional_float, required=False, visible_when={"country": ["DE", "FR", "AT"]}),
        ConfigField("email", {"text": {}}, cast=str, required=False, visible_when={"provider": ["ZonneplanProvider", "FrankProvider", "OctopusProvider"]}),
        ConfigField("password", {"text": {"type": "password"}}, cast=str, required=False, transient=True, visible_when={"provider": ["FrankProvider", "OctopusProvider"]}),
        ConfigField("access_token", {"text": {"type": "password"}}, cast=str, required=False, visible_when={"provider": ["TibberProvider"]}),
        ConfigField("client_id", {"text": {}}, cast=str, required=False, visible_when={"provider": ["NomosProvider"]}),
        ConfigField("client_secret", {"text": {"type": "password"}}, cast=str, required=False, visible_when={"provider": ["NomosProvider"]}),
        ConfigField("request_code", {"button": {"label": "Vraag code aan", "command": "price_auth", "icon": "mail"}}, cast=None, required=False, readonly=True, visible_when={"provider": ["ZonneplanProvider"]}),
        ConfigField("needcode", {"boolean": {}}, cast=bool, required=False, readonly=True, hidden=True),
        ConfigField("otp", {"text": {}}, cast=str, required=False, transient=True, visible_when={"provider": ["ZonneplanProvider"], "needcode": [True]}),
    ]

    def __init__(self):
        super().__init__()
        self.id = "price"
        self.provider = "none"  # no dynamic price: no solver, the fleet runs on its own control
        self.email = ""
        self.access_token = ""
        self.client_id = ""  # NOMOS: client credentials issued by NOMOS support
        self.client_secret = ""
        # the login attempt lives in memory only, like the official integration does: a restart in the
        # middle of it simply starts over. The token itself is kept in the entry store, out of the form.
        self.auth_uuid = ""
        self.code_verifier = ""
        self.token: dict = {}
        self.needcode = False  # a code is being waited for; the card shows the otp field while this is set
        self.saldering = False  # net metering: exported kWh settled at the import price -> sell = buy
        self.fixed_price = None  # fixed contract: the normal price incl. tax and VAT, the off-peak price in "23:00-07:00[,...]", the feed-in price
        self.fixed_offpeak_price = None
        self.fixed_offpeak_hours = ""
        self.fixed_feedin_price = None
        self.import_markup = None  # offset overrides for spot providers; None = use the tariffs.json default
        self.fixed_cost_per_day = None
        self.grid_fee = None  # card overrides; None = the supplier's value, then the country's
        self.offpeak_hours = ""  # FR: the off-peak hours Enedis set for this address, "22:00-06:00[,...]"; empty = the country default
        self.offpeak_hours_summer = ""  # FR: the summer (April-October) off-peak hours when they differ; empty = the same as winter
        self.export_factor = None
        self.export_markup = None
        self.country = "NL"  # set by the coordinator from the HA config; drives which fields the card shows
        self.price_entities: dict[str, str] = {}  # our own published price sensors, per series
        self.on_save = None  # set by the coordinator: persists the config after a new token
        self.lat = 0.0  # location for the shape model, taken from the solver blackboard
        self.lon = 0.0
        self.hass = None  # set by the coordinator; needed for the background task
        self.outlook: dict[str, list[float]] = {}  # per fetch day: where the real prices end, then the lowest bare price of each day from tomorrow on

    def entry_config(self, lp):
        self.price_buy = lp.price_buy = lp.data("price_buy", "euro", 7, source=self.provider)
        self.price_sell = lp.price_sell = lp.data("price_sell", "euro", 7, source=self.provider)
        providers = {c.__name__.removesuffix("Provider").casefold(): c for c in Provider.__subclasses__()}
        name = self.provider.removesuffix("Provider").casefold()
        if name not in providers and self.provider not in _SPOT_PROVIDERS and self.provider != "none":
            _LOGGER.warning("Unknown price provider %r, falling back to energycharts (wholesale)", self.provider)
        self._provider = providers.get(name, providers["energycharts"])()
        self._provider.init(self)

    async def entry_prerun(self, lp: LpSolver, now: datetime):
        # cold start, then refresh each new day once the market publish time has passed (to catch tomorrow)
        self.lat = lp.globals.get("latitude", 0.0)  # Forecast publishes these; needed before the refresh
        self.lon = lp.globals.get("longitude", 0.0)
        device = lp.globals.get("price_device")  # the device that publishes our price sensors
        if device is not None:
            self.price_entities = {k: e for k in ("buy", "sell") if (e := getattr(device.entities.get(f"price_{k}"), "entity_id", None))}
        p = self._provider
        if self.hass is not None:
            if p.last_fetch is None:
                await self._refresh(now)
            # after the publish time a refresh, and again every quarter until tomorrow is in
            elif (publish := datetime.combine(now.date(), p.publish, now.tzinfo)) <= now and (p.last_fetch < publish or not p.complete(now)):
                self.hass.async_create_task(self._refresh(now, lp.globals["request_solve"]))
        lp.globals["price_valid"] = self._provider.last_fetch is not None
        if self.saldering:  # net metering: exported kWh are settled at the import price
            self.price_sell.data[:] = self.price_buy.data[:]

    async def authorise(self, hass, otp: str) -> None:
        # A code typed into the price card, submitted with that save. It is exchanged straight away and
        # never stored; what is stored is the token. Asking for a code is the button, not this.
        provider = self._provider
        if not otp or not hasattr(provider, "submit_otp"):
            return
        try:
            await provider.submit_otp(self, otp.strip())
        except ProviderError as err:
            _LOGGER.warning("price authorisation: %s", err)
            persistent_notification.async_create(hass, f"Linking failed: {err}", PANEL_TITLE, f"{DOMAIN}_auth")
            return
        self.needcode = False
        await self._store(hass)
        _LOGGER.info("price authorisation: token received")
        persistent_notification.async_create(hass, f"{type(provider).__name__.removesuffix('Provider')} is linked.", PANEL_TITLE, f"{DOMAIN}_auth")
        await self._refresh(datetime.now().astimezone())  # pull the prices now, not at the next tick

    async def request_code(self, hass) -> bool:
        # The "vraag code aan" button on the price card: mails a fresh code and opens a new attempt.
        # Nothing else sends mail, so saving another field on that card never triggers one.
        provider = self._provider
        if not hasattr(provider, "request_otp"):
            return False
        self.auth_uuid = self.code_verifier = ""
        try:
            await provider.request_otp(self)
        except ProviderError as err:
            _LOGGER.warning("price authorisation: %s", err)
            await self._store(hass)
            persistent_notification.async_create(hass, f"Requesting a code failed: {err}", PANEL_TITLE, f"{DOMAIN}_auth")
            return False
        self.needcode = True
        await self._store(hass)
        persistent_notification.async_create(hass, f"{type(provider).__name__.removesuffix('Provider')} mailed a code. Enter it and save.", PANEL_TITLE, f"{DOMAIN}_auth")
        return True

    async def _store(self, hass) -> None:
        await self.save_params(hass, {"token": self.token, "auth_session": self.auth_uuid, "code_verifier": self.code_verifier, "outlook": self.outlook})

    async def restore(self, hass) -> None:
        # token and open attempt both come back, so a restart between the two saves is harmless
        data = await self.load_params(hass)
        self.token = data.get("token") or {}
        self.auth_uuid = data.get("auth_session") or ""
        self.code_verifier = data.get("code_verifier") or ""
        self.outlook = data.get("outlook") or {}
        self.needcode = False  # a restart drops the attempt: press the button again

    async def _refresh(self, now: datetime, resolve=None) -> None:
        # last_fetch marks a FULLY completed refresh; any failure leaves it unset so the next tick retries
        try:
            buy, sell = await self._provider.fetch(self, now)
        except ProviderError as err:
            _LOGGER.warning("price refresh: %s", err)
            return
        # the whole fetch succeeded: only now the new prices replace the last good ones
        self.price_buy.data[:], self.price_sell.data[:] = buy, sell
        # buy and sell never cross, for every provider and every quarter: crossing reads as free money to the solver
        np.minimum(self.price_sell.data, self.price_buy.data, out=self.price_sell.data)
        self.price_buy.known = self.price_sell.known = self._provider.known_until  # the outlook dashes the prices past this point
        if resolve:
            resolve()  # new prices: trigger a fresh solve, which applies saldering in entry_prerun
        self._provider.last_fetch = now
        # the day lows per fetch day, to hold the forecast against the real prices later
        if lows := self._provider.lows:
            self.outlook = dict(list(self.outlook.items())[1 - OUTLOOK_DAYS:]) | {now.date().isoformat(): [self._provider.known_until, *lows]}
            await self._store(self.hass)


class Provider:
    def __init__(self):
        # buy = (spot * import_factor + import_markup + energy_tax + tou) * (1 + vat/100), energy_tax incl. the grid fee
        # sell = spot * export_factor + export_markup, unless saldering settles export at the buy price
        self.import_factor: float = 1.0
        self.import_markup: float = 0.0
        self.energy_tax: float = 0.0
        self.vat: float = 21.0
        self.fixed_cost_per_day: float = 0.0
        self.export_factor: float = 1.0
        self.export_markup: float = 0.0
        self.tou = np.zeros(0)  # time-of-use grid fee per slot (FR TURPE), zero elsewhere
        self.last_fetch = None  # actual datetime of the last completed refresh
        self.known_until = 0  # epoch where the real prices end; 0 = none are real, the whole curve is indicative (NextEnergy)
        self.publish = time(13, 0)  # market publish time of the day-ahead prices
        self.lows: list[float] = []  # the lowest bare price of each local day in the curve, from tomorrow on; empty without a curve

    def init(self, dynamic_price: DynamicPrice):
        pass

    def complete(self, now: datetime) -> bool:
        # the real prices run through tomorrow, or the provider has none at all
        return not self.known_until or self.known_until >= datetime.combine(now.date() + timedelta(days=2), time(0), now.tzinfo).timestamp()

    def extend_buy(self, buy: np.ndarray, sell: np.ndarray, tail: int, base_ts: int) -> None:
        self.known_until = base_ts + tail * 900  # the real prices end here, past this the forecast runs
        if tail <= 12:
            raise ProviderError("no real prices to map on the forecast")
        # per quarter of the day the known price without VAT over the curve; the latest day wins, a quarter without a known price gets the mean
        vat, quarter = 1 + self.vat / 100.0, (np.arange(buy.size) + base_ts // 900) % 96
        delta = np.full(96, np.nan)
        delta[quarter[12:tail]] = buy[12:tail] / vat - self.curve[12:tail]
        # the forecast plus that delta, seven days on, then the VAT
        buy[tail:] = (self.curve[tail:] + np.where(np.isnan(delta), np.nanmean(delta), delta)[quarter[tail:]]) * vat

    def fill_spot(self, buy: np.ndarray, sell: np.ndarray, now: datetime, points) -> tuple[np.ndarray, np.ndarray]:
        # the day-ahead points (start in unix s, quarters long, EUR/MWh) into buy and sell, then the forecast tail behind them
        markup, vat = self.import_markup + self.energy_tax, 1 + self.vat / 100.0
        base = int(now.timestamp()) // 900 * 900 - 12 * 900  # slot 12 = the quarter containing now
        tail = 12
        for ts, step, p in points:
            if p is None:
                continue
            w = float(p) / 1000.0  # EUR/MWh -> EUR/kWh
            for slot in range((int(ts) - base) // 900, (int(ts) - base) // 900 + step):
                if 0 <= slot < buy.size:
                    buy[slot] = (w * self.import_factor + markup + self.tou[slot]) * vat
                    sell[slot] = w
                    tail = max(tail, slot + 1)

        sell[12:] = sell[12:] * self.export_factor + self.export_markup  # the feed-in price; buy above was built on the bare spot
        self.extend_buy(buy, sell, tail, base)
        return buy, sell

    async def fetch(self, dynamic_price: DynamicPrice, now: datetime):
        # read the tariff information for this provider
        tariffs_path = os.path.join(os.path.dirname(__file__), "dynamicprices", "tariffs.json")
        tariffs = json.loads(await asyncio.get_running_loop().run_in_executor(None, Path(tariffs_path).read_text, "utf-8"))

        # look up settings by HA country code + provider name (strip "Provider"), case-insensitive; fall back to wholesale
        country = dynamic_price.country
        land = next((v for k, v in tariffs.items() if k.casefold() == country.casefold()), None) or tariffs["NL"]
        name = dynamic_price.provider.removesuffix("Provider").casefold()
        entry = next((v for k, v in land["providers"].items() if k.casefold() == name), None) or land["providers"]["wholesale"]
        # a value on the card wins over the supplier's, the supplier's over the country's
        pick = lambda key, default=0.0: v if (v := getattr(dynamic_price, key, None)) is not None else entry.get(key, land.get(key, default))
        self.energy_tax = land["energy_tax"] + pick("grid_fee")
        self.vat = land["vat"]
        self.zone = land["wholesale_zone"]
        self.import_factor = pick("import_factor", 1.0)
        self.import_markup = pick("import_markup")
        self.fixed_cost_per_day = pick("fixed_cost_per_day")
        self.export_factor = pick("export_factor", 1.0)
        self.export_markup = pick("export_markup")
        self.publish = time.fromisoformat(entry.get("publish", land.get("publish", "13:00")))

        # fetch EpexPredictor's indicative 7-day wholesale curve, from now
        size = dynamic_price.price_buy.data.size
        params = {"country": country, "surcharge": 0, "taxPercent": 0, "evaluation": "false",
                  "unit": "EUR_PER_KWH", "hourly": "false", "hours": size // 4, "timezone": "UTC"}
        try:
            session = async_get_clientsession(dynamic_price.hass)  # HA's shared session, never closed here
            async with session.get(_EPEX_URL, params=params, timeout=_HTTP_TIMEOUT) as resp:
                resp.raise_for_status()
                d = await resp.json(content_type=None)
        except (ClientError, asyncio.TimeoutError, KeyError) as err:
            raise ProviderError(f"EpexPredictor fetch failed: {err}") from err
        # the raw EpexPredictor wholesale price in working copies of buy and sell; the provider turns buy into an all-in price
        buy, sell = dynamic_price.price_buy.data.copy(), dynamic_price.price_sell.data.copy()
        base = int(now.timestamp()) // 900 * 900 - 12 * 900  # slot 12 = current quarter (12 history slots before now)
        for ts, val in zip(d.get("s") or [], d.get("t") or []):
            idx = (int(ts) - base) // 900
            if val is not None and 0 <= idx < size:
                buy[idx] = sell[idx] = val
        self.curve = buy.copy()  # the bare curve: the real market price where it is known, the forecast after it
        # the lowest bare price of each local day in the curve, from tomorrow on
        first = (int(datetime.combine(now.date() + timedelta(days=1), time(0), now.tzinfo).timestamp()) - base) // 900
        self.lows = [round(float(self.curve[i:i + 96].min()), 4) for i in range(first, size - 95, 96)]

        # a time-of-use grid fee (FR TURPE): off-peak in the address's hours, else peak, winter or summer by month; zero elsewhere
        self.tou = np.zeros(size)
        if tou := land.get("grid_tou"):
            # the address's off-peak hours for winter and summer; unreadable input falls back to the country default with a warning
            spans = []
            for text in (dynamic_price.offpeak_hours, dynamic_price.offpeak_hours_summer or dynamic_price.offpeak_hours):
                if (found := _offpeak_spans(text or tou["offpeak"])) is None:
                    _LOGGER.warning("Off-peak hours %r are not readable, using %s", text, tou["offpeak"])
                spans.append(found or _offpeak_spans(tou["offpeak"]))
            for i in range(size):
                local = datetime.fromtimestamp(base + i * 900, now.tzinfo)
                minute, season = local.hour * 60 + local.minute, 0 if local.month in tou["winter"] else 1
                offpeak = any(a <= minute < b if a < b else minute >= a or minute < b for a, b in spans[season])
                self.tou[i] = tou["offpeak_fee" if offpeak else "peak_fee"][season]
        return buy, sell


class ProviderError(Exception):
    pass


# import the provider implementations so they register as Provider subclasses (used in entry_config)
from .dynamicprices import energycharts, frank, tibber, zonneplan, nextenergy, nordpool, nomos, octopus, tempo, fixed  # noqa: E402,F401
