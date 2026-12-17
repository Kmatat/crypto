"""The 'nothing changes by default' record for 1.10.0 (not a test file: pytest does not collect it).

Why this exists. The AI desk (trader/aidesk.py) ships switched off, and the owner was promised that with the default
settings the main desk writes the same journal rows, sends the same messages and places the same orders as before
(version 1.9.1). A test that compares "the new code with the AI step stubbed out" against "the new code as it is" can
never catch a change made anywhere else (the cycle's hook, the Claude meter, the settings loader, the reports), because
both sides use the new code. So the comparison is against a recording made on the UNTOUCHED 1.9.1 tree, before any file
was edited: tests/fixtures/default_off_golden.json. tests/test_ai_trader_default_off.py replays the same scenario on
the current code and demands an identical record.

The scenario uses only code that existed in 1.9.1 (no import of the AI desk and nothing from another test file), so
this file can regenerate the record on the old tree:  python -m tests.golden_default_off --write   (do that only on an
untouched tree, for instance a copy made with `git archive`: the record is the promise).

It runs the daily trend rule offline, the hourly agents offline and the daily trend rule with the offline switch off
(no Claude key; its market is a stand-in, and every attempt to reach the network is counted and refused), for several
checks each, with a buy, a stop-out and a sale, a Telegram double, the daily report, /health, /aibudget and the status
lines. It records every journal table and state key, every message text and every order.

The clock is FROZEN for the whole run (datetime.datetime.now and time.time), 15 minutes further at every check, so the
record is the same at any hour of any day and on any machine. Three things are still normalised, and only these: the
random part of a paper order's id, a model name inside the desk's own help text, and numbers rounded to six significant
digits (the last bit of a sine or a random draw can differ between machines)."""
from __future__ import annotations

import contextlib
import datetime as dt
import json
import math
import re
import sys
import time
from pathlib import Path
from types import SimpleNamespace

from trader import __main__ as desk_main
from trader import trend
from trader.agents.execution import ExecutionAgent, PaperBroker
from trader.config import Settings
from trader.health import health_text
from trader.journal import Journal
from trader.llm import ClaudeJSON
from trader.notify import trade_messages
from trader.orchestrator import Orchestrator

FIXTURE = Path(__file__).parent / "fixtures" / "default_off_golden.json"
DAY = trend.DAY_MS
START = dt.datetime(2026, 12, 17, 8, 7, tzinfo=dt.timezone.utc)   # the frozen first instant (after the daily close)
CHECK_SECONDS = 15 * 60
_ORDER_ID = re.compile(r"\b(paper|agent)-[0-9a-f]{8,}\b")
_MODEL = re.compile("clau" + r"de-[a-z0-9.-]+")   # the desk's own texts name a model; a record of them need not
SIGNIFICANT = 6


class Clock:
    def __init__(self, start: dt.datetime):
        self.t = start.timestamp()

    def tick(self, seconds: float = CHECK_SECONDS) -> None:
        self.t += seconds


@contextlib.contextmanager
def frozen(start: dt.datetime = START):
    """datetime.datetime.now() and time.time() stand still (a test or the generator moves them with clock.tick())."""
    clock = Clock(start)
    real_datetime, real_time = dt.datetime, time.time

    class FrozenDateTime(real_datetime):
        @classmethod
        def now(cls, tz=None):
            return cls.fromtimestamp(clock.t, tz)

    dt.datetime, time.time = FrozenDateTime, lambda: clock.t
    try:
        yield clock
    finally:
        dt.datetime, time.time = real_datetime, real_time


def norm(value):
    """The record in a comparable form: random order ids and model names out, numbers to six significant digits, and a
    text that is itself JSON (a position's protection, a decision's reports) read as data so its numbers are rounded too."""
    if isinstance(value, dict):
        return {str(k): norm(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [norm(v) for v in value]
    if isinstance(value, bool) or value is None or isinstance(value, int):
        return value
    if isinstance(value, float):
        return value if not math.isfinite(value) or value == 0 else float(f"{value:.{SIGNIFICANT}g}")
    if isinstance(value, str):
        if value[:1] in "{[" and value[-1:] in "}]":
            try:
                return {"json": norm(json.loads(value))}
            except ValueError:
                pass
        return _MODEL.sub("<MODEL>", _ORDER_ID.sub(lambda m: m.group(1) + "-<ID>", value))
    return repr(value)


def dump(j: Journal) -> dict:
    """Every table row and every state key of a journal, in a fixed order."""
    out: dict = {}
    for (name,) in j.db.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name").fetchall():
        if name == "state":
            out["state"] = {k: json.loads(v) for k, v in j.db.execute("SELECT key, value FROM state ORDER BY key")}
        else:
            out[name] = [dict(r) for r in j.db.execute(f"SELECT * FROM {name} ORDER BY rowid")]
    return norm(out)


def today_ms() -> int:
    return int(dt.datetime.now(dt.timezone.utc).timestamp() * 1000) // DAY * DAY


def candles(closes, forming=None):
    """Finished daily candles ending yesterday (and the forming day), as the desk's tests build them."""
    end, n = today_ms(), len(closes)
    rows = [{"time": end - (n - i) * DAY, "open": c, "high": c * 1.01, "low": c * 0.99, "close": c, "volume": 1.0}
            for i, c in enumerate(closes)]
    if forming is not None:
        rows.append({"time": end, "open": closes[-1], "high": forming, "low": forming, "close": forming, "volume": 1.0})
    return rows


def wavy(n=130, start=100.0, step=0.01, swing=0.03):
    return [start * (1 + step) ** i * (1 + swing * math.sin(i)) for i in range(n)]


class Market:
    """A fixed daily history per coin and a live price per coin; `ranges` is what the paper broker's stop emulation
    sees (a coin that crashed between two checks)."""
    client = None
    interval = "1h"

    def __init__(self, series):
        self.series = series
        self.prices = {sym: rows[-1]["close"] for sym, rows in series.items()}
        self.ranges: dict = {}

    def daily_candles(self, sym, limit=130):
        if sym not in self.series:
            raise ConnectionError("no data")
        return self.series[sym][-limit:]

    def price(self, sym):
        return self.prices[sym]

    def range_since(self, sym, since_ms):
        return self.ranges.get(sym)


def _trend_series():
    return {"AAAUSDT": candles(wavy(130, 100, 0.02)), "BBBUSDT": candles(wavy(130, 100, 0.01)),
            "CCCUSDT": candles(list(reversed(wavy(130)))), "DDDUSDT": candles(wavy(40))}


def _phone():
    sent: list = []
    tg = SimpleNamespace(enabled=True, send=lambda text, silent=False: sent.append(["send", text, silent]) or True,
                         send_once=lambda key, text, every_hours=6: sent.append(["send_once", key, text]) or True,
                         send_long=lambda text, **kw: sent.append(["send_long", text]) or True)
    return sent, tg


def _record(bot, summary, trend_mode, full=True) -> dict:
    """One check: what it returned, the alerts made from it, the journal (all of it, or only the row counts and the
    orders for a long run) and the prices and pace it left behind."""
    rec = {"summary": norm(summary), "messages": norm([list(m) for m in trade_messages(summary, trend=trend_mode)]),
           "last_price": norm(dict(bot.last_price)), "pace": norm(bot.pace)}
    if full:
        rec["journal"] = dump(bot.journal)
    else:
        whole = dump(bot.journal)
        rec["rows"] = {k: len(v) for k, v in whole.items() if isinstance(v, list)}
        rec["orders"] = whole["orders"]
        rec["cash"] = whole["state"].get("cash")
    return rec


def _texts(bot, s, j) -> dict:
    """The owner-facing texts the main desk makes around a cycle, for a desk with no AI desk switched on."""
    bot.llm = ClaudeJSON("test-model", "not-a-real-key", 5.0, store=j)   # the Claude meter, as a desk with a key has it
    bot.llm.by_caller = {"decision": {"calls": 2, "usd": 0.05}}
    bot.llm._spent = 0.05
    bot.llm._day = dt.datetime.now(dt.timezone.utc).date()
    s.daily_report_hour_utc = 0
    sent, tg = _phone()
    desk_main.maybe_daily_report(bot, tg, s)
    return {
        "daily_report": norm(sent),
        "health": norm(health_text(bot, j, "1.9.1", "2026-01-01T00:00:00+00:00", None, None)),
        "aibudget": norm(desk_main.ai_budget(bot, j)),
        "aibudget_set": norm(desk_main.ai_budget(bot, j, "3")),
        "status_extra": norm(desk_main.status_extra(bot, s, j)),
        "start_summary": norm(desk_main.start_summary(bot, s)),
        "report": norm(desk_main.report_message(bot, s, j)),
        "after": dump(j),
    }


def _trend_desk(offline: bool):
    s = Settings(offline=offline, symbols=list(_trend_series()), strategy="trend", max_open_positions=8,
                 starting_balance=10_000, db_path=":memory:")
    j = Journal(":memory:", 10_000)
    bot = Orchestrator(s, j)
    bot.market = Market(_trend_series())
    bot.execution = ExecutionAgent(PaperBroker(lambda sym: bot.last_price[sym],
                                               range_fn=lambda sym, since: bot.market.range_since(sym, since)))
    return s, j, bot


def trend_scenario(clock, offline: bool = True) -> dict:
    """The daily trend rule: buys on the first check, nothing on the second, an emergency stop-out on the third, a
    sale on the first check of the next day."""
    s, j, bot = _trend_desk(offline)
    steps = []

    def check():
        clock.tick()
        steps.append(_record(bot, bot.run_cycle(), True))

    check()
    check()
    price = bot.market.prices["BBBUSDT"]
    bot.market.ranges["BBBUSDT"] = (price * 0.4, price, int(time.time() * 1000))
    bot.market.prices["BBBUSDT"] = price * 0.5
    check()
    bot.market.ranges.clear()
    up = wavy(130, 100, 0.02)
    bot.market.series["AAAUSDT"] = candles(up + [up[-1] * 0.5])
    bot.market.prices["AAAUSDT"] = up[-1] * 0.5
    j.set("trend_day", "2000-01-01")   # as if a new day had begun
    check()
    return {"steps": steps, "texts": _texts(bot, s, j)}


def hourly_scenario(clock) -> dict:
    """The hourly agents on the offline market (made-up prices, a fixed random walk per coin): twelve checks."""
    s = Settings(offline=True, symbols=["BTCUSDT", "ETHUSDT"], auto_coins=False, starting_balance=10_000,
                 db_path=":memory:")
    j = Journal(":memory:", 10_000)
    bot = Orchestrator(s, j)
    steps = []
    for _ in range(12):
        clock.tick()
        steps.append(_record(bot, bot.run_cycle(), False, full=False))
    return {"steps": steps, "texts": _texts(bot, s, j)}


def scenario() -> dict:
    """The whole record. Every attempt to reach the network is counted and refused; a desk with the AI desk off must
    make none that the 1.9.1 desk did not make."""
    import requests
    attempts: list = []

    def refuse(self, request, **kw):
        attempts.append(f"{request.method} {request.url}")
        raise requests.ConnectionError("the golden run has no network")

    real_send = requests.Session.send
    requests.Session.send = refuse
    try:
        with frozen() as clock:
            out = {"trend_offline": trend_scenario(clock, True)}
        with frozen() as clock:
            out["trend_online_no_key"] = trend_scenario(clock, False)
        with frozen() as clock:
            out["hourly_offline"] = hourly_scenario(clock)
    finally:
        requests.Session.send = real_send
    out["network_attempts"] = sorted(attempts)
    return out


if __name__ == "__main__":
    if "--write" not in sys.argv:
        raise SystemExit("run with --write on an UNTOUCHED tree to record the golden file")
    FIXTURE.parent.mkdir(parents=True, exist_ok=True)
    FIXTURE.write_text(json.dumps(scenario(), sort_keys=True, separators=(",", ":")) + "\n")
    print(f"recorded {FIXTURE}")
