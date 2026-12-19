"""Shared helpers for the AI desk tests (not a test file: pytest does not collect it).

A duck-typed 'main desk' is enough for the AI desk: it reads `s`/`base` (settings), `journal`, `market`, `llm`,
`last_price` and `equity()`. Building the real Orchestrator would drag in notes, memory, the lab and news readers that
these tests do not exercise, and would hide what the AI desk really needs from its owner. Every file-backed test lives
under pytest's tmp_path; the real data folder is never touched (a test asserts that).

Time is injected: `Clock` is the UTC time the AI desk uses to decide the round's day, its expiry and the weeks. The
journals still stamp rows with the real clock, which is why the desk never compares the two."""
from __future__ import annotations

import datetime as dt
import math

from trader import trend
from trader.aidesk import AIDesk
from trader.config import Settings
from trader.journal import Journal

DAY = trend.DAY_MS
UTC = dt.timezone.utc
SYMBOLS = ["AAAUSDT", "BBBUSDT", "BTCUSDT"]


def when(day: str, hour: int = 0, minute: int = 5) -> dt.datetime:
    d = dt.date.fromisoformat(day)
    return dt.datetime(d.year, d.month, d.day, hour, minute, tzinfo=UTC)


def day_ms(day: str) -> int:
    return int(when(day, 0, 0).timestamp() * 1000)


class Clock:
    """The AI desk's injectable UTC time."""

    def __init__(self, at: dt.datetime):
        self.at = at

    def __call__(self) -> dt.datetime:
        return self.at

    def set(self, day: str, hour: int = 0, minute: int = 5) -> None:
        self.at = when(day, hour, minute)

    def advance(self, **kw) -> None:
        self.at += dt.timedelta(**kw)


def wavy(n=260, start=100.0, step=0.004, swing=0.02, phase=0.0):
    return [start * (1 + step) ** i * (1 + swing * math.sin(i / 3 + phase)) for i in range(n)]


def rows_to(day: str, closes, forming=None):
    """Finished daily candles whose LAST finished day is `day` (Binance's open time = the day's 00:00 UTC), plus an
    optional forming row for the next day."""
    end = day_ms(day)
    n = len(closes)
    rows = [{"time": end - (n - 1 - i) * DAY, "open": c, "high": c * 1.01, "low": c * 0.99, "close": c, "volume": 1.0}
            for i, c in enumerate(closes)]
    if forming is not None:
        rows.append({"time": end + DAY, "open": closes[-1], "high": forming, "low": forming, "close": forming,
                     "volume": 1.0})
    return rows


class FakeMarket:
    """Daily candles and a live price per coin; `ranges` is what range_since reports (None = nothing happened). A value
    that is an Exception instance is raised, to test a failing feed."""
    client = None
    interval = "1h"

    def __init__(self, series: dict, prices: dict | None = None):
        self.series = series
        self.prices = prices if prices is not None else {s: r[-1]["close"] for s, r in series.items()}
        self.ranges: dict = {}
        self.daily_calls = 0

    def daily_candles(self, sym, limit=130):
        self.daily_calls += 1
        if sym not in self.series:
            raise ConnectionError("no data")
        rows = self.series[sym]
        if isinstance(rows, Exception):
            raise rows
        return rows[-limit:]

    def price(self, sym):
        v = self.prices[sym]
        if isinstance(v, Exception):
            raise v
        return v

    def range_since(self, sym, since_ms):
        return self.ranges.get(sym)


def decision(coin, action="BUY", confidence=0.8, reason="the trend is up"):
    return {"coin": coin, "action": action, "confidence": confidence, "reason": reason}


class FakeLLM:
    """Has the real client's surface the AI desk uses (ask, spent_today, effective_daily_budget, by_caller, last_failure,
    _day) and records every call. `answer` is what ask returns (a dict, None for a failure, or a callable); `raises` makes
    ask raise; `cost` is added to the meter for each call, as the real client does."""

    def __init__(self, answer=None, cost=0.03, budget=5.0, raises=None, failure=None):
        self.answer = answer
        self.cost = cost
        self.budget = budget
        self.raises = raises
        self.failure = failure
        self.last_failure = None
        self.calls: list[dict] = []
        self.by_caller: dict = {}
        self._spent = 0.0
        self._day = dt.datetime.now(UTC).date()
        self.on_call = None    # a hook a test uses to change the world in the middle of the call
        self.roll_days = False  # True: the meter starts a new day when the (frozen) wall clock's UTC date changes, as the real one does

    def _roll(self):
        today = dt.datetime.now(UTC).date()
        if self.roll_days and today != self._day:
            self._day, self._spent, self.by_caller = today, 0.0, {}

    @property
    def spent_today(self):
        self._roll()
        return self._spent

    def effective_daily_budget(self):
        return self.budget

    def ask(self, system, prompt, schema, effort="medium", caller="other", **options):
        """`options` are the extra limits an hourly call passes (timeout, connect_timeout, retries, max_tokens); they are
        recorded so a test can check what was asked for."""
        self._roll()
        self.calls.append({"system": system, "prompt": prompt, "schema": schema, "caller": caller, "effort": effort,
                           **options})
        if self.on_call:
            self.on_call()
        if self.raises:
            raise self.raises
        if self.budget and self._spent >= self.budget:   # the real client refuses a call once the day's budget is used
            self.last_failure = "budget"
            return None
        if self.failure:                       # a call that did not produce an answer: the real client's last_failure
            self.last_failure = self.failure
            if self.failure in ("refusal", "cut off", "bad json"):
                self._charge(caller)           # these were answered (and billed) but unusable
            return None
        ans = self.answer(prompt) if callable(self.answer) else self.answer
        if ans is not None:                    # an unreachable service is not billed
            self._charge(caller)
        return ans

    def _charge(self, caller):
        c = self.by_caller.setdefault(caller, {"calls": 0, "usd": 0.0})
        c["calls"] += 1
        c["usd"] = round(c["usd"] + self.cost, 6)
        self._spent += self.cost


class FakeMain:
    """What the AI desk needs of the main desk."""

    def __init__(self, settings: Settings, journal: Journal, market: FakeMarket, llm):
        self.s = self.base = settings
        self.journal = journal
        self.market = market
        self.llm = llm
        self.last_price: dict = {}

    def equity(self):
        return float(self.journal.cash)


def make_settings(**kw) -> Settings:
    base = dict(offline=False, symbols=list(SYMBOLS), strategy="trend", starting_balance=10_000.0, max_open_positions=3,
                max_position_pct=0.10, min_confidence=0.60)
    base.update(kw)
    cadence = base.pop("ai_trader_cadence", "daily")   # the existing tests are about the DAILY rhythm: pin it
    s = Settings(ai_trader="paper", ai_trader_balance_usd=5000.0, ai_trader_cadence=cadence, **base)
    return s


def make_series(day="2026-12-16", n=260, names=SYMBOLS):
    return {s: rows_to(day, wavy(n, 100.0 * (i + 1), 0.004, 0.02, i)) for i, s in enumerate(names)}


def build(tmp_path=None, day="2026-12-16", hour=0, minute=5, answer=None, llm=True, series=None, setting="paper",
          cost=0.03, **kw):
    """(desk, main, clock): an AI desk on a file-backed main journal under tmp_path (in memory without tmp_path), a
    fake market whose last finished day is `day`, a fake Claude that answers `answer`, and a clock at
    (day + 1) hour:minute UTC."""
    series = series if series is not None else make_series(day)
    market = FakeMarket(series)
    path = ":memory:" if tmp_path is None else str(tmp_path / "journal.db")
    j = Journal(path, 10_000.0)
    s = make_settings(**kw)
    s.ai_trader = setting
    fake = FakeLLM(answer=answer, cost=cost) if llm is True else llm
    main = FakeMain(s, j, market, fake)
    nxt = (dt.date.fromisoformat(day) + dt.timedelta(days=1)).isoformat()
    clock = Clock(when(nxt, hour, minute))
    return AIDesk(main, clock=clock), main, clock


def start_book(desk, clock, day_before="2026-12-15"):
    """Switch the experiment on the evening before the first round, run the first step (it only starts the book)."""
    here = clock.at
    clock.set(day_before, 22, 0)
    desk.step()
    clock.at = here


def answer_for(*pairs):
    """An AI answer from (coin, action, confidence) triples."""
    return {"decisions": [decision(c, a, conf) for c, a, conf in pairs]}


def advance_day(desk, main, clock, day):
    """Move the world to the next day: new finished candle for `day`, the clock to day+1 00:05, a live price."""
    for sym, rows in list(main.market.series.items()):
        last = rows[-1]["close"]
        main.market.series[sym] = rows + [{"time": day_ms(day), "open": last, "high": last * 1.01, "low": last * 0.99,
                                           "close": last, "volume": 1.0}]
        main.market.prices[sym] = last
    nxt = (dt.date.fromisoformat(day) + dt.timedelta(days=1)).isoformat()
    clock.set(nxt, 0, 5)


class Factory:
    """Builds AI desks for a test and closes them all afterwards (an flock lives as long as the file it was taken on)."""

    def __init__(self, tmp_path):
        self.tmp_path = tmp_path
        self.made: list = []

    def __call__(self, **kw):
        desk, main, clock = build(self.tmp_path, **kw)
        self.made.append(desk)
        return desk, main, clock

    def again(self, desk):
        """A new AI desk on the same main desk and clock, as after a restart (the first one is closed first)."""
        desk.close()
        new = AIDesk(desk.main, clock=desk._clock)
        self.made.append(new)
        return new

    def started(self, **kw):
        """A desk whose book exists (started the evening before the first round), clock at the round time."""
        desk, main, clock = self(**kw)
        start_book(desk, clock)
        return desk, main, clock


def _make_factory(tmp_path):
    f = Factory(tmp_path)
    yield f
    for d in f.made:
        d.close()


import pytest  # noqa: E402

mk = pytest.fixture(_make_factory)   # `from tests.ai_helpers import mk` gives a test the factory fixture
