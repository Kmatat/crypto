"""Shared helpers for the hourly AI desk tests (not a test file: pytest does not collect it).

`ClockMarket` is a fake exchange whose FINISHED candles follow the desk's clock: ask it at 14:07 and the newest finished hourly
candle is the one that opened at 13:00, the newest finished daily candle is yesterday's. Prices are a deterministic wave, so a
run of weeks costs nothing. A test makes a coin's newest candle late (`lag`), makes a coin's feed fail (`down`) or counts the
downloads (`hourly_calls`).

`SyncClock` is the desk's injected clock kept equal to the frozen wall clock (the journals stamp rows with the wall clock, the
re-buy wait is measured with it), so a test moves ONE clock. Use the `hw` fixture: it freezes time for the test and builds
desks the way tests.ai_helpers.mk does, on the hourly rhythm."""
from __future__ import annotations

import datetime as dt
import math

import pytest

from tests import ai_helpers as H
from tests import golden_default_off as golden
from trader.aidesk import AIDesk
from trader.journal import Journal

UTC = dt.timezone.utc
T0 = dt.datetime(2025, 1, 1, tzinfo=UTC)
HOUR_MS = 3_600_000
DAY_MS = 24 * HOUR_MS


def at(day: str, hour: int = 0, minute: int = 0, second: int = 0) -> dt.datetime:
    d = dt.date.fromisoformat(day)
    return dt.datetime(d.year, d.month, d.day, hour, minute, second, tzinfo=UTC)


class SyncClock(H.Clock):
    """The desk's injected clock, kept equal to the frozen wall clock (datetime.now and time.time)."""

    def __init__(self, when: dt.datetime, wall):
        self._wall = wall
        super().__init__(when)

    @property
    def at(self):
        return self._at

    @at.setter
    def at(self, value):
        self._at = value
        self._wall.t = value.timestamp()

    def go(self, day: str, hour: int = 0, minute: int = 0, second: int = 0) -> None:
        self.at = at(day, hour, minute, second)


class ClockMarket(H.FakeMarket):
    """Daily and hourly candles that follow `clock`: only FINISHED candles are returned, plus a live price."""

    def __init__(self, clock, names=H.SYMBOLS, swing: float = 0.01):
        self.clock = clock
        n = 24 * 900
        self.closes = {s: [100.0 * (i + 1) * (1.00012 ** h) * (1 + swing * math.sin(h / 7 + i)) for h in range(n)]
                       for i, s in enumerate(names)}
        self.series, self.prices, self.ranges = {}, {}, {}
        self.daily_calls = self.hourly_calls = 0
        self.lag: dict[str, int] = {}        # coin -> hours its newest finished candle is late
        self.daily_lag: dict[str, int] = {}  # coin -> days its newest finished daily candle is late
        self.down: dict[str, Exception] = {}  # coin -> the error every read raises
        self.price_now: dict[str, float] = {}  # a test pins a live price
        self.forming = False                  # True: hourly_rows ends with the still-forming candle (with a wild close)
        self._rows: dict = {}

    def _hour(self, when: dt.datetime) -> int:
        return int((when - T0).total_seconds() // 3600)

    def _row(self, sym: str, h: int) -> dict:
        r = self._rows.get((sym, h))
        if r is None:
            c = self.closes[sym][h]
            o = self.closes[sym][h - 1] if h else c
            r = self._rows[(sym, h)] = {"time": int((T0 + dt.timedelta(hours=h)).timestamp() * 1000), "open": o,
                                        "high": max(o, c) * 1.002, "low": min(o, c) * 0.998, "close": c, "volume": 1.0}
        return r

    def hourly_rows(self, sym, limit=260):
        self.hourly_calls += 1
        if sym in self.down:
            raise self.down[sym]
        if sym not in self.closes:
            raise ConnectionError("no data")
        last = self._hour(self.clock()) - 1 - self.lag.get(sym, 0)    # the newest finished hour
        rows = [self._row(sym, h) for h in range(last - limit + 1, last + 1)]
        if self.forming:                                              # the exchange's still-forming candle, as it sends it
            rows.append({**self._row(sym, last + 1), "close": self._row(sym, last + 1)["close"] * 10})
        return rows

    def daily_candles(self, sym, limit=130):
        self.daily_calls += 1
        if sym in self.down:
            raise self.down[sym]
        if sym not in self.closes:
            raise ConnectionError("no data")
        last = (self.clock().date() - T0.date()).days - 1 - self.daily_lag.get(sym, 0)   # yesterday
        out = []
        for d in range(last - limit + 1, last + 1):
            c = self.closes[sym][d * 24 + 23]
            o = self.closes[sym][d * 24 - 1]
            out.append({"time": int((T0 + dt.timedelta(days=d)).timestamp() * 1000), "open": o, "high": max(o, c) * 1.01,
                        "low": min(o, c) * 0.99, "close": c, "volume": 1.0})
        return out

    def price(self, sym):
        if sym in self.price_now:
            return self.price_now[sym]
        if sym in self.down:
            raise self.down[sym]
        return self.closes[sym][self._hour(self.clock())]


def build(tmp_path, wall, start="2026-12-16T13:20", answer=None, llm=True, cost=0.03, setting="paper", names=None,
          cadence="hourly", budget=5.0, swing=0.01, **kw):
    """(desk, main, clock): an AI desk on the hourly rhythm on a file-backed main journal under tmp_path, a fake exchange that
    follows the clock, a fake Claude, and the clock at `start` (an ISO date and hour:minute, UTC)."""
    names = list(names or H.SYMBOLS)
    day, hm = start.split("T")
    hour, minute = (int(x) for x in hm.split(":"))
    clock = SyncClock(at(day, hour, minute), wall)
    market = ClockMarket(clock, names, swing=swing)
    s = H.make_settings(ai_trader_cadence=cadence, symbols=names, **kw)
    s.ai_trader = setting
    j = Journal(":memory:" if tmp_path is None else str(tmp_path / "journal.db"), 10_000.0)
    fake = H.FakeLLM(answer=answer, cost=cost, budget=budget) if llm is True else llm
    if llm is True:
        fake.roll_days, fake._day = True, clock().date()      # the meter's day follows the (frozen) clock
    main = H.FakeMain(s, j, market, fake)
    return AIDesk(main, clock=clock), main, clock


class HourlyFactory:
    """Builds hourly AI desks for a test and closes them afterwards."""

    def __init__(self, tmp_path, wall):
        self.tmp_path, self.wall, self.made = tmp_path, wall, []

    def __call__(self, **kw):
        desk, main, clock = build(self.tmp_path, self.wall, **kw)
        self.made.append(desk)
        return desk, main, clock

    def again(self, desk):
        """A new AI desk on the same main desk and clock, as after a restart (the first one is closed first)."""
        desk.close()
        new = AIDesk(desk.main, clock=desk._clock)
        self.made.append(new)
        return new

    def started(self, first="14:03", **kw):
        """A desk whose book exists (the experiment started at 13:20 on the 16th), the clock at `first` on the 16th, in the
        first hour that may hold a round (14:00)."""
        desk, main, clock = self(**kw)
        desk.step()
        hh, mm = (int(x) for x in first.split(":"))
        clock.go("2026-12-16", hh, mm)
        return desk, main, clock


@pytest.fixture
def hw(tmp_path):
    with golden.frozen(at("2026-12-16", 13, 20)) as wall:
        f = HourlyFactory(tmp_path, wall)
        yield f
        for d in f.made:
            d.close()


# ---- what a test asks about the desk ----
def ids(desk) -> list[str]:
    return [m["id"] for m in desk.pending_messages()]


def texts(desk) -> list[str]:
    return [m["text"] for m in desk.pending_messages()]


def rnd(desk) -> dict:
    return desk._journal.get("ai_round")


def letters(desk, day: str = "2026-12-16") -> str:
    for d in desk._journal.get("ai_days") or []:
        if d["day"] == day:
            return d["hours"]
    return "-" * 24


def hour(desk, clock, day: str, hh: int, minute: int = 2, steps: int = 1) -> None:
    """Move the clock to hh:minute of the day and give the desk `steps` checks."""
    clock.go(day, hh, minute)
    for _ in range(steps):
        desk.step()


ALL_HOLD = {"decisions": [H.decision(c, "HOLD", 0.5, "no edge") for c in H.SYMBOLS]}
BUY_AAA = {"decisions": [H.decision("AAAUSDT", "BUY", 0.8), H.decision("BBBUSDT", "HOLD", 0.5), H.decision("BTCUSDT", "HOLD", 0.5)]}
SELL_AAA = {"decisions": [H.decision("AAAUSDT", "SELL", 0.8), H.decision("BBBUSDT", "HOLD", 0.5), H.decision("BTCUSDT", "HOLD", 0.5)]}
