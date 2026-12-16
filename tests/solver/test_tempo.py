"""EDF Tempo (FR) over the public colour API: six fixed rates, a colour day from 06:00 to 06:00, the tail past the published colours."""

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import numpy as np
import pytest

from custom_components.zenmaster.solver import dynamicprice as dp
from custom_components.zenmaster.solver.dynamicprice import DynamicPrice, ProviderError
from custom_components.zenmaster.solver.dynamicprices import tempo

NOW = datetime(2026, 12, 7, 15, 0, tzinfo=timezone.utc)  # slot 12; slot 0 is 12:00 UTC
TARIFFS = {"bleuHC": 0.1356, "bleuHP": 0.1654, "blancHC": 0.1536, "blancHP": 0.1921, "rougeHC": 0.1615, "rougeHP": 0.7295}


class _Resp:
    def __init__(self, payload):
        self._payload = payload

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def raise_for_status(self):
        pass

    async def json(self):
        return self._payload


class _Session:
    """Records every get with its params and answers per path."""

    def __init__(self, answers):
        self.answers = answers
        self.calls = []

    def get(self, url, params=None, timeout=None):
        self.calls.append((url, params))
        return _Resp(self.answers[url.rsplit("/", 1)[1]])


async def _stub_base(self, dynamic_price, now):
    # the wholesale base the provider overlays: flat, with the FR feed-in tariff
    self.vat, self.export_factor, self.export_markup = 20.0, 0.0, 0.011
    self.tou = np.zeros(7 * 96)
    self.last_fetch = now
    self.curve = np.full(7 * 96, 0.10)  # the bare curve the base keeps for the tail
    return np.full(7 * 96, 0.10), np.full(7 * 96, 0.10)


def _fetch(monkeypatch, codes, now=NOW, offpeak_hours="", tariffs=TARIFFS):
    # codes are the codeJour of yesterday, today and tomorrow
    monkeypatch.setattr(dp.Provider, "fetch", _stub_base)
    days = [{"dateJour": (now + timedelta(days=d)).date().isoformat(), "codeJour": code} for d, code in zip((-1, 0, 1), codes)]
    session = _Session({"tarifs": tariffs, "joursTempo": days})
    monkeypatch.setattr(tempo, "async_get_clientsession", lambda *a, **k: session)
    o = DynamicPrice()
    o.provider, o.offpeak_hours = "TempoProvider", offpeak_hours
    o.price_buy, o.price_sell = SimpleNamespace(data=np.zeros(7 * 96)), SimpleNamespace(data=np.zeros(7 * 96))
    provider = tempo.TempoProvider()
    buy, sell = asyncio.run(provider.fetch(o, now))
    return provider, buy, sell, session


def test_the_rate_follows_the_colour_and_the_off_peak_hours(monkeypatch):
    provider, buy, sell, session = _fetch(monkeypatch, (1, 3, 2))
    assert buy[12] == pytest.approx(0.7295) and buy[39] == pytest.approx(0.7295)  # red peak, 15:00 until 21:45
    assert buy[40] == pytest.approx(0.1615) and buy[71] == pytest.approx(0.1615)  # the night until 06:00 is still red
    assert buy[72] == pytest.approx(0.1921) and buy[136] == pytest.approx(0.1536)  # white from 06:00, off-peak from 22:00
    assert np.allclose(sell[12:], 0.011)  # feed-in from the country's export tariff, as the other providers
    assert session.calls[1][1] == [("dateJour[]", "2026-12-06"), ("dateJour[]", "2026-12-07"), ("dateJour[]", "2026-12-08")]


def test_before_six_the_colour_of_yesterday_still_counts(monkeypatch):
    _, buy, _, _ = _fetch(monkeypatch, (3, 1, 1), now=NOW.replace(hour=4))
    assert buy[12] == pytest.approx(0.1615)  # 04:00 is the red night of yesterday
    assert buy[20] == pytest.approx(0.1654)  # 06:00 starts the blue day


def test_a_published_tomorrow_completes_the_prices(monkeypatch):
    provider, _, _, _ = _fetch(monkeypatch, (1, 3, 2))
    assert provider.known_until == int((NOW + timedelta(days=2)).replace(hour=6).timestamp())
    assert provider.complete(NOW)


def test_an_unpublished_tomorrow_leaves_a_forecast_tail(monkeypatch):
    provider, buy, _, _ = _fetch(monkeypatch, (1, 3, 0))
    assert provider.known_until == int((NOW + timedelta(days=1)).replace(hour=6).timestamp())
    assert not provider.complete(NOW)  # so the refresh comes back every quarter after the publish time
    assert (buy[72:] > 0.10).all()  # the tail is the spot forecast lifted by the average buy-spot delta


def test_the_off_peak_hours_of_the_card_win(monkeypatch):
    _, buy, _, _ = _fetch(monkeypatch, (1, 1, 1), offpeak_hours="23h00-7h00")
    assert buy[40] == pytest.approx(0.1654) and buy[44] == pytest.approx(0.1356)  # 22:00 is peak, 23:00 off-peak
    assert buy[72] == pytest.approx(0.1356) and buy[76] == pytest.approx(0.1654)  # 06:00 is off-peak, 07:00 peak


def _tail_days(provider, buy, now):
    # per tail slot its Tempo day (local time shifted back 06:00) and its rate; off-peak 22:00 to 06:00 is 16:00 and later shifted
    base = int(now.timestamp()) - 12 * 900
    days = {s: now + timedelta(minutes=15 * (s - 12), hours=-6) for s in range((provider.known_until - base) // 900, buy.size)}
    return {s: (d, "HC" if d.hour >= 16 else "HP") for s, d in days.items()}


def test_a_tail_sunday_is_blue_and_a_tail_saturday_never_above_white(monkeypatch):
    provider, buy, _, _ = _fetch(monkeypatch, (1, 3, 0))
    days = _tail_days(provider, buy, NOW)
    assert len(sunday := [s for s, (d, _) in days.items() if d.weekday() == 6]) == 96
    assert all(buy[s] == pytest.approx(TARIFFS["bleu" + days[s][1]]) for s in sunday)
    assert len(saturday := [s for s, (d, _) in days.items() if d.weekday() == 5]) == 96
    assert all(buy[s] <= TARIFFS["blanc" + days[s][1]] + 1e-9 for s in saturday)
    assert buy[12] == pytest.approx(0.7295) and buy[71] == pytest.approx(0.1615)  # the published red day is untouched


def test_a_tail_weekday_is_never_red_outside_november_to_march(monkeypatch):
    july = NOW.replace(year=2026, month=7, day=6)  # a Monday, as NOW
    provider, buy, _, _ = _fetch(monkeypatch, (1, 3, 0), now=july)
    assert all(buy[s] <= TARIFFS["blanc" + rate] + 1e-9 for s, (d, rate) in _tail_days(provider, buy, july).items() if d.weekday() < 5)
    january = NOW.replace(year=2026, month=1, day=5)  # a Monday, as NOW
    provider, buy, _, _ = _fetch(monkeypatch, (1, 3, 0), now=january)
    assert any(buy[s] > TARIFFS["blanc" + rate] for s, (d, rate) in _tail_days(provider, buy, january).items() if d.weekday() < 5)


def test_a_missing_rate_is_refused(monkeypatch):
    with pytest.raises(ProviderError, match="malformed"):
        _fetch(monkeypatch, (1, 3, 2), tariffs={"bleuHC": 0.1356})
