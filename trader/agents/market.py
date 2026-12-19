"""Market Data agent: collects price candles for each crypto pair."""
from __future__ import annotations

import math
import random
import time
import zlib

from ..binance_client import BinanceClient

_SEED_PRICES = {"BTCUSDT": 65_000.0, "ETHUSDT": 3_200.0, "SOLUSDT": 150.0, "BNBUSDT": 580.0}


class MarketDataAgent:
    name = "market"

    def __init__(self, client: BinanceClient | None, interval: str = "1h", offline: bool = False):
        self.client = client
        self.interval = interval
        self.offline = offline
        self._synthetic: dict[str, list[dict]] = {}
        self._daily: dict[str, tuple[float, list[dict]]] = {}   # coin -> (read at, the raw daily rows)
        self._daily_candles: dict[str, tuple[float, int, list[dict]]] = {}   # coin -> (read at, rows asked, rows)
        self._daily_aside: dict[str, tuple[float, list[dict]]] = {}   # the records' own copy (daily_rows_aside)
        self._hourly: dict[str, tuple[int, int, list[dict]]] = {}   # coin -> (UTC hour read in, rows asked, finished rows)
        self._rng: dict[str, random.Random] = {}

    def candles(self, symbol: str, limit: int = 200) -> list[dict]:
        if self.offline or self.client is None:
            return self._synthetic_candles(symbol, limit)
        return self.client.klines(symbol, self.interval, limit)

    def closed(self, candles: list[dict]) -> list[dict]:
        """Binance returns the still-forming candle as the last row. Indicators and decisions use finished
        candles only, exactly as the backtester and the laboratory do (otherwise the live desk would be an
        unmeasured, more trade-happy variant of the strategy). Offline synthetic candles are all finished."""
        if self.offline or self.client is None or len(candles) < 2:
            return candles
        return candles[:-1]

    def daily_rows(self, symbol: str, limit: int = 260) -> list[dict]:
        """The daily candles, the newest (still forming) day last, for the checklist's 50- and 200-day averages and
        the chart reader's daily frame. One download per coin per hour, shared by both; offline: none."""
        if self.offline or self.client is None:
            return []
        cached = self._daily.get(symbol)
        if cached and time.time() - cached[0] < 3600:
            return cached[1]
        rows = self.client.klines(symbol, "1d", limit)
        self._daily[symbol] = (time.time(), rows)
        return rows

    def hourly_rows(self, symbol: str, limit: int = 260) -> list[dict]:
        """The FINISHED hourly candles, oldest first, for the AI desk's hourly rounds. The still-forming candle is dropped by its
        opening time (a candle counts as finished only when its hour has ended), never just 'the last row', so a late or early
        answer of the exchange cannot let a forming candle through. Read again at most once per UTC hour: the rows are kept only
        when they end with the hour that has just closed and at least a minute after it closed (before that the exchange may
        still be settling that candle), so a row read too early is never served later. Offline: none."""
        if self.offline or self.client is None:
            return []
        now_s = time.time()
        hour = int(now_s // 3600)
        cached = self._hourly.get(symbol)
        if cached and cached[0] == hour and cached[1] >= limit:
            return cached[2][-limit:]
        rows = [r for r in self.client.klines(symbol, "1h", limit) if r["time"] + 3_600_000 <= int(now_s * 1000)]
        if rows and rows[-1]["time"] == (hour - 1) * 3_600_000 and now_s - hour * 3600 >= 60:
            self._hourly[symbol] = (hour, limit, rows)   # one entry per coin: memory stays flat
        return rows

    def daily_cached(self, symbol: str) -> list[dict]:
        """The daily rows read less than an hour ago, or none: never a download. The hour matters: an older read
        would hold a day that has since finished as a still-forming row with a stale price. Used for coins the
        checklist does not download for (held coins, or the checklist switched off), so a check makes no extra
        request for them."""
        cached = self._daily.get(symbol)
        return cached[1] if cached and time.time() - cached[0] < 3600 else []

    def daily_rows_aside(self, symbol: str, limit: int = 260, download: bool = True) -> list[dict]:
        """The daily rows for the post-mortem's records only (an entry record's and the memory's Bitcoin side), kept in
        a cache of their own: a read here never fills the cache the checklist and the chart reader use, so it cannot
        change a trade or what an AI reads. One download per coin per hour at most; `download=False`: this cache or
        none; offline: none."""
        if self.offline or self.client is None:
            return []
        cached = self._daily_aside.get(symbol)
        if cached and time.time() - cached[0] < 3600:
            return cached[1]
        if not download:
            return []
        rows = self.client.klines(symbol, "1d", limit)
        self._daily_aside[symbol] = (time.time(), rows)
        return rows

    def daily_closes(self, symbol: str, limit: int = 260) -> list[float]:
        """Daily closing prices (for the 50- and 200-day averages). Cached for an hour; offline: none."""
        return [c["close"] for c in self.daily_rows(symbol, limit)]

    def daily_candles(self, symbol: str, limit: int = 130) -> list[dict]:
        """Daily candles, the newest (still forming) day last, for the daily trend strategy. Cached for an hour.
        Offline: a deterministic synthetic series, so the trend mode can be tried without a network."""
        if self.offline or self.client is None:
            return self._synthetic_daily(symbol, limit)
        cached = self._daily_candles.get(symbol)
        # never across midnight UTC: a day read before its close must not pass for the finished day afterwards
        if cached and cached[1] >= limit and time.time() - cached[0] < 3600 \
                and int(cached[0] // 86400) == int(time.time() // 86400):
            return cached[2][-limit:]
        rows = self.client.klines(symbol, "1d", limit)
        self._daily_candles[symbol] = (time.time(), limit, rows)   # one entry per coin: memory stays flat
        return rows

    def price(self, symbol: str) -> float:
        """The live price (offline: the newest synthetic price)."""
        if self.offline or self.client is None:
            return self.candles(symbol)[-1]["close"]
        return float(self.client.price(symbol))

    def _synthetic_daily(self, symbol: str, limit: int) -> list[dict]:
        rng = random.Random(zlib.crc32(b"daily-" + symbol.encode()))
        day = 86_400_000
        today = int(time.time() * 1000) // day * day
        price, out = _SEED_PRICES.get(symbol, 100.0), []
        for i in range(limit):
            close = price * (1 + 0.004 * math.sin(i / 20) + rng.gauss(0, 0.03))
            out.append({"time": today - (limit - 1 - i) * day, "open": price, "high": max(price, close) * 1.01,
                        "low": min(price, close) * 0.99, "close": close, "volume": rng.uniform(1000, 5000)})
            price = close
        return out

    def range_since(self, symbol: str, since_ms: int) -> tuple | None:
        """(lowest, highest, time of the last minute, the minute candles) traded since `since_ms` - the price path
        between two checks, used to emulate exchange-side stop orders in paper trading (and when they filled)."""
        if self.offline or self.client is None:
            series = self._synthetic.get(symbol)
            if not series:
                return None
            last = series[-1]  # offline: the newest synthetic candle is "what happened since the last check"
            return last["low"], last["high"], last["time"]
        rows = self.client.klines(symbol, "1m", limit=1000, start_ms=since_ms)
        if not rows:
            return None
        return min(r["low"] for r in rows), max(r["high"] for r in rows), rows[-1]["time"], rows

    def _synthetic_candles(self, symbol: str, limit: int) -> list[dict]:
        """Random-walk prices for offline testing. Each call advances one candle."""
        series = self._synthetic.get(symbol)
        # one deterministic generator per coin: offline runs and tests repeat exactly
        rng = self._rng.setdefault(symbol, random.Random(zlib.crc32(symbol.encode())))
        if series is None:
            price, series = _SEED_PRICES.get(symbol, 100.0), []
            now = int(time.time() * 1000)
            for i in range(limit):
                series.append(self._next(price, now - (limit - i) * 3_600_000, rng, i))
                price = series[-1]["close"]
            self._synthetic[symbol] = series
        else:
            last = series[-1]
            series.append(self._next(last["close"], last["time"] + 3_600_000, rng, len(series)))
        return series[-limit:]

    @staticmethod
    def _next(price: float, t: int, rng: random.Random, i: int) -> dict:
        drift = 0.002 * math.sin(i / 15)  # gentle trending regimes so signals appear
        close = price * (1 + drift + rng.gauss(0, 0.01))
        high = max(price, close) * (1 + abs(rng.gauss(0, 0.004)))
        low = min(price, close) * (1 - abs(rng.gauss(0, 0.004)))
        return {"time": t, "open": price, "high": high, "low": low, "close": close, "volume": rng.uniform(100, 1000)}
