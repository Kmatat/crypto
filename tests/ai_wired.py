"""Shared stand-ins for the AI desk's wired tests (not a test file: pytest does not collect it).

`build()` makes a REAL orchestrator on a file-backed journal under tmp_path, on the daily trend rule, online (offline is
off) but with stand-ins for the market and the broker, so nothing leaves the machine. `real_meter()` is the real Claude
meter (ClaudeJSON) with a stand-in for the service behind it, so the daily meter, the cost lines and the failure reasons
are the production code. Times are frozen with tests.golden_default_off.frozen()."""
import datetime as dt
from types import SimpleNamespace

import anthropic

from tests.ai_helpers import FakeMarket, rows_to, wavy
from trader.agents.execution import ExecutionAgent, PaperBroker
from trader.config import Settings
from trader.journal import Journal
from trader.llm import ClaudeJSON
from trader.orchestrator import Orchestrator

UTC = dt.timezone.utc
COINS = ["AAAUSDT", "BBBUSDT", "BTCUSDT"]
FIRST = dt.datetime(2026, 12, 17, 8, 7, tzinfo=UTC)     # the check that starts the practice account
ROUND = dt.datetime(2026, 12, 18, 0, 10, tzinfo=UTC)    # the first check after the next 00:00 UTC: the first round


def falling(day: str):
    """Daily candles for every coin whose last finished day is `day`, all below their 50-day average: the daily trend rule
    stays in cash."""
    return {s: rows_to(day, wavy(260, 400.0 * (i + 1), -0.004, 0.02, i)) for i, s in enumerate(COINS)}


def build(tmp_path, ai_on, llm=None, key="", cadence="daily", **kw):
    """(bot, market, settings): a real orchestrator on tmp_path/journal.db, the daily trend rule, online but with stand-ins
    for the market and the broker."""
    s = Settings(offline=False, symbols=list(COINS), strategy="trend", max_open_positions=3, starting_balance=10_000,
                 db_path=str(tmp_path / "journal.db"), anthropic_key=key, ai_trader="paper" if ai_on else "off",
                 ai_trader_cadence=cadence, **kw)     # the wired tests are about the daily rhythm unless told
    j = Journal(s.db_path, 10_000)
    bot = Orchestrator(s, j)
    market = FakeMarket(falling("2026-12-16"))
    bot.market = market
    bot.execution = ExecutionAgent(PaperBroker(lambda sym: bot.last_price[sym],
                                               range_fn=lambda sym, since: market.range_since(sym, since)))
    if llm is not None:
        bot.llm = llm
    return bot, market, s


def to(clock, when):
    clock.t = when.timestamp()


class FakeClient:
    """The surface of the real Claude client that ClaudeJSON uses: one answer, with a usage count."""

    def __init__(self, text, tokens_in=1600, tokens_out=300, stop="end_turn", raises=None):
        self.calls = 0
        self.text, self.tin, self.tout, self.stop, self.raises = text, tokens_in, tokens_out, stop, raises
        self.messages = SimpleNamespace(create=self.create)

    def create(self, **kw):
        self.calls += 1
        if self.raises:
            raise self.raises
        return SimpleNamespace(content=[SimpleNamespace(type="text", text=self.text)], stop_reason=self.stop,
                               usage=SimpleNamespace(input_tokens=self.tin, output_tokens=self.tout))


def real_meter(store, **kw):
    c = ClaudeJSON("test-model", "not-a-real-key", 5.0, store=store)
    c.client = FakeClient(**kw) if kw else FakeClient("{}")
    return c


def client_of(c):
    return c.client


SCHEMA = {"type": "object", "properties": {"x": {"type": "string"}}}


def status_error(code):
    """The service's error for an HTTP status, built without the HTTP library (its objects differ between versions)."""
    e = anthropic.APIStatusError.__new__(anthropic.APIStatusError)
    e.status_code, e.message = code, "refused"
    return e


def connection_error():
    e = anthropic.APIConnectionError.__new__(anthropic.APIConnectionError)
    e.message = "Connection error."
    return e
