"""1.10.0, R1, R6, R9: the AI desk inside the real orchestrator.

The AI desk is hooked into Orchestrator.run_cycle: after the main desk's own work, in a try/except. These tests use a REAL
orchestrator on a file-backed journal under tmp_path (the market and the Claude client are stand-ins, and the clock is
frozen), and prove:

  * the hook's order, and that the main desk's answer is returned unchanged;
  * the AI step also runs when the main check raised, and then the main check's own error goes on unchanged;
  * an error inside the AI step never reaches the main desk, is remembered, is sent to the owner once a day, and never
    shows a secret;
  * with the AI desk ON, the main desk's journal, orders, prices and messages are identical to the same run with it OFF
    (the main desk is in a falling market and holds cash, while the AI desk buys in its own account);
  * the shared Claude meter: the AI desk's call is counted in the daily meter and /aibudget, and NOT in the main desk's
    lifetime Claude total, so the main desk's cost lines stay as they were;
  * why a call failed (ClaudeJSON.last_failure) reaches the owner's message.

No test here names a model, calls the network or touches the real data folder."""
import json

import pytest

from tests import golden_default_off as golden
from tests.ai_helpers import FakeLLM, answer_for, day_ms
from tests.ai_wired import (COINS, FIRST, ROUND, SCHEMA, build, client_of, connection_error, falling, real_meter,
                            status_error, to)
from trader import __main__ as desk_main
from trader.aidesk import AIDesk
from trader.config import Settings
from trader.journal import Journal
from trader.llm import ClaudeJSON


class Recorder:
    """A stand-in AI desk that records the order of events."""

    def __init__(self, log, raises=None, note_raises=None):
        self.log, self.raises, self.note_raises, self.errors = log, raises, note_raises, []

    def step(self):
        self.log.append("ai")
        if self.raises:
            raise self.raises

    def note_error(self, exc):
        self.errors.append(exc)
        if self.note_raises:
            raise self.note_raises


# ---------------------------------------------------------------- the hook
def test_the_ai_step_comes_after_the_main_check_and_the_main_answer_is_returned_unchanged(tmp_path):
    bot, _, _ = build(tmp_path, False)
    log: list = []
    answer = [{"symbol": "X", "stage": "done"}]
    bot._main_cycle = lambda: log.append("main") or answer
    bot.ai_desk = Recorder(log)
    assert bot.run_cycle() is answer
    assert log == ["main", "ai"]


def test_the_ai_step_still_runs_when_the_main_check_raises_and_the_main_error_goes_on(tmp_path):
    bot, _, _ = build(tmp_path, False)
    log: list = []

    def broken():
        log.append("main")
        raise ValueError("the main desk's own error")
    bot._main_cycle = broken
    bot.ai_desk = Recorder(log)
    with pytest.raises(ValueError, match="the main desk's own error"):
        bot.run_cycle()
    assert log == ["main", "ai"]


def test_an_error_in_the_ai_step_never_reaches_the_main_desk(tmp_path):
    bot, _, _ = build(tmp_path, False)
    answer = [{"symbol": "X"}]
    bot._main_cycle = lambda: answer
    desk = Recorder([], raises=RuntimeError("boom"))
    bot.ai_desk = desk
    assert bot.run_cycle() is answer
    assert len(desk.errors) == 1 and str(desk.errors[0]) == "boom"


def test_not_even_a_failure_to_record_the_failure_reaches_the_main_desk(tmp_path):
    bot, _, _ = build(tmp_path, False)
    answer = [{"symbol": "X"}]
    bot._main_cycle = lambda: answer
    bot.ai_desk = Recorder([], raises=RuntimeError("boom"), note_raises=OSError("disk full"))
    assert bot.run_cycle() is answer


def test_a_desk_without_an_ai_desk_attribute_is_unharmed(tmp_path):
    bot, _, _ = build(tmp_path, False)
    del bot.ai_desk
    bot._main_cycle = lambda: [1]
    assert bot.run_cycle() == [1]
    assert bot.ai_step() is None


def test_the_orchestrator_builds_an_ai_desk_that_does_no_input_or_output_until_a_step(tmp_path):
    bot, _, _ = build(tmp_path, True)
    assert isinstance(bot.ai_desk, AIDesk)
    assert not (tmp_path / "ai_desk.db").exists() and not (tmp_path / "ai_desk.lock").exists()


def test_a_real_error_in_the_step_is_remembered_sent_once_a_day_and_hides_the_secret(tmp_path):
    secret = "sk-ant-this-must-not-appear"
    bot, _, _ = build(tmp_path, True, key=secret)
    desk = bot.ai_desk
    bot._main_cycle = lambda: []

    def broken():
        raise RuntimeError(f"the call to the service failed with {secret} in its text")
    desk.step = broken
    for _ in range(3):
        bot.run_cycle()
    assert desk.last_error and secret not in json.dumps(desk.last_error)
    waiting = desk.pending_messages()
    assert len(waiting) == 1                                  # one message a day, however many checks failed
    assert secret not in waiting[0]["text"] and "RuntimeError" in waiting[0]["text"]
    assert not (tmp_path / "ai_desk.db").exists()             # an error alone does not make the practice file


# ---------------------------------------------------------------- the main desk is unchanged when the AI desk is on
def run_two_days(tmp_path, ai_on, answer=None):
    """The same two days on a real orchestrator, the AI desk on or off: (main journal dump, results of the checks, the
    bot, the Claude stand-in). The first check is at 08:07 on the 17th (the AI desk only starts its account), the second
    just after midnight (the AI desk's first round)."""
    llm = FakeLLM(answer=answer if answer is not None else answer_for(("AAAUSDT", "BUY", 0.9), ("BBBUSDT", "HOLD", 0.5),
                                                                          ("BTCUSDT", "HOLD", 0.5)))
    with golden.frozen(FIRST) as clock:
        bot, market, s = build(tmp_path, ai_on, llm=llm)
        results = [bot.run_cycle()]
        market.series = falling("2026-12-17")
        market.prices = {sym: rows[-1]["close"] for sym, rows in market.series.items()}
        to(clock, ROUND)
        results.append(bot.run_cycle())
        results.append(bot.run_cycle())
        dumped = golden.dump(bot.journal)
        last = golden.norm(dict(bot.last_price))
    return dumped, golden.norm(results), last, bot, llm, s


def test_with_the_ai_desk_on_the_main_desk_does_exactly_what_it_does_with_it_off(tmp_path):
    off_dir, on_dir = tmp_path / "off", tmp_path / "on"
    off_dir.mkdir(), on_dir.mkdir()
    off_dump, off_results, off_last, off_bot, off_llm, _ = run_two_days(off_dir, False)
    on_dump, on_results, on_last, on_bot, on_llm, _ = run_two_days(on_dir, True)
    assert off_llm.calls == [] and len(on_llm.calls) == 1 and on_llm.calls[0]["caller"] == "aitrader"
    assert off_dump["orders"] == [] and on_dump["orders"] == []          # the main desk held cash in both runs
    assert on_dump == off_dump                                            # every table and every state key, to the digit
    assert on_results == off_results and on_last == off_last
    assert not (off_dir / "ai_desk.db").exists() and (on_dir / "ai_desk.db").exists()


def run_with_real_meter(tmp_path, ai_on):
    """The same two days as run_two_days, but the Claude client is the real meter (ClaudeJSON on the main journal) with a
    stand-in service behind it, so the one thing the two desks share is really written."""
    answer = json.dumps(answer_for(("AAAUSDT", "BUY", 0.9), ("BBBUSDT", "HOLD", 0.5), ("BTCUSDT", "HOLD", 0.5)))
    with golden.frozen(FIRST) as clock:
        bot, market, _ = build(tmp_path, ai_on, key="not-a-real-key")
        bot.llm = real_meter(bot.journal, text=answer)
        bot.run_cycle()
        market.series = falling("2026-12-17")
        market.prices = {sym: rows[-1]["close"] for sym, rows in market.series.items()}
        to(clock, ROUND)
        bot.run_cycle()
        bot.run_cycle()
        return golden.dump(bot.journal), bot


def test_with_the_real_meter_the_only_difference_in_the_main_journal_is_the_daily_meter_key(tmp_path):
    off_dir, on_dir = tmp_path / "off", tmp_path / "on"
    off_dir.mkdir(), on_dir.mkdir()
    off, off_bot = run_with_real_meter(off_dir, False)
    on, on_bot = run_with_real_meter(on_dir, True)
    assert off_bot.llm.client.calls == 0 and on_bot.llm.client.calls == 1
    assert "ai_spend" not in off["state"] and set(on["state"]) - set(off["state"]) == {"ai_spend"}
    assert "ai_spend_total" not in off["state"] and "ai_spend_total" not in on["state"]
    assert set(on["state"]["ai_spend"]["by_caller"]) == {"aitrader"}
    assert on["state"]["ai_spend"]["by_caller"]["aitrader"]["calls"] == 1
    on_rest = {k: v for k, v in on.items() if k != "state"}
    assert on_rest == {k: v for k, v in off.items() if k != "state"}          # every other table, row for row
    assert {k: v for k, v in on["state"].items() if k != "ai_spend"} == off["state"]
    assert on_bot.ai_desk.bill_total() > 0                                    # the AI desk's own bill is kept in its own file


def test_the_ai_desk_buys_only_in_its_own_account(tmp_path):
    _, _, _, bot, llm, _ = run_two_days(tmp_path, True)
    assert bot.journal.positions() == {} and bot.journal.cash == 10_000
    reader, close = bot.ai_desk.reader()
    try:
        held = reader.positions()
        assert list(held) == ["AAAUSDT"]
        assert reader.get("ai_start")["balance"] == 5000.0
        assert reader.cash < 5000.0                                       # it paid for the coin out of its own cash
    finally:
        close()
    assert bot.ai_desk.pending_messages() and "AI desk" in bot.ai_desk.pending_messages()[0]["text"]


def test_the_main_journal_holds_no_ai_state_key_and_no_ai_table(tmp_path):
    dumped, *_ = run_two_days(tmp_path, True)
    assert not [k for k in dumped["state"] if k.startswith("ai_") and k not in ("ai_spend", "ai_budget_override")]
    assert not [t for t in dumped if "ai_" in t]


def test_a_hostile_answer_cannot_change_a_setting_the_mode_or_a_limit(tmp_path):
    hostile = {"decisions": [{"coin": "AAAUSDT", "action": "BUY", "confidence": 0.9, "reason": "go",
                              "mode": "live", "max_position_pct": 1.0, "ai_trader": "off", "symbols": ["DOGEUSDT"]}],
               "mode": "live", "settings": {"TRADING_MODE": "live"}, "max_position_pct": 1.0}
    before = Settings(strategy="trend", symbols=list(COINS))
    _, _, _, bot, llm, s = run_two_days(tmp_path, True, answer=hostile)
    assert s.mode == "simulation" and s.ai_trader == "paper"
    assert s.max_position_pct == before.max_position_pct and s.symbols == COINS
    reader, close = bot.ai_desk.reader()
    try:
        for pos in reader.positions().values():
            # one position's size is bounded by the owner's limit measured on the AI account's own equity
            assert pos["qty"] * pos["entry_price"] <= 5000.0 * before.max_position_pct * 1.05
    finally:
        close()


# ---------------------------------------------------------------- the shared meter
def test_the_ai_desks_call_is_in_the_daily_meter_but_not_in_the_main_desks_lifetime_total(tmp_path):
    j = Journal(str(tmp_path / "j.db"), 10_000)
    c = real_meter(j, text='{"x": "y"}')
    assert c.ask("s", "p", SCHEMA, caller="decision") == {"x": "y"}
    total_after_main = j.get("ai_spend_total")
    assert total_after_main and total_after_main > 0
    assert c.ask("s", "p", SCHEMA, caller="aitrader") == {"x": "y"}
    assert j.get("ai_spend_total") == total_after_main                    # unchanged: the main desk's cost lines stay as they were
    meter = j.get("ai_spend")
    assert meter["by_caller"]["aitrader"]["calls"] == 1 and meter["by_caller"]["decision"]["calls"] == 1
    assert c.spent_today > 0 and c.by_caller["aitrader"]["usd"] > 0


@pytest.mark.parametrize("on", [False, True])
def test_the_aibudget_text_shows_the_ai_desks_cost_line_only_once_it_has_called(tmp_path, on):
    bot, _, _ = build(tmp_path, on, key="not-a-real-key")
    bot.llm = real_meter(bot.journal, text='{"x": "y"}')
    before = desk_main.ai_budget(bot, bot.journal)
    assert "• AI desk (practice money)" not in before
    bot.llm.ask("s", "p", SCHEMA, caller="aitrader")
    after = desk_main.ai_budget(bot, bot.journal)
    assert "• AI desk (practice money): 1 calls" in after       # the existing per-caller wording
    # the sentence about the daily rule's AI use mentions the AI desk only while the AI desk is on
    assert ("The AI desk (practice money) also asks Claude once a day." in before) is on
    assert ("The AI desk (practice money) also asks Claude once a day." in after) is on


def test_the_cost_entry_is_registered_and_the_cost_text_uses_the_same_numbers():
    from trader import aitrader as ai
    # 1.11.0: the registered pair is the HOURLY call's (the old assertion was `== ai.TYPICAL_TOKENS == (3000, 700)`); the
    # DAILY figure keeps its value and its range is unchanged
    assert ClaudeJSON.TYPICAL_TOKENS["aitrader"] == ai.TYPICAL_TOKENS_HOURLY == (3400, 700)
    assert ai.TYPICAL_TOKENS == (3000, 700)
    low, typical, busy, ceiling = ai.cost_range("test-model")
    assert 0 < low < typical < busy < ceiling < 1.0


# ---------------------------------------------------------------- why a call failed
@pytest.mark.parametrize("make,want", [
    (dict(text='{"x": "y"}'), None),
    (dict(text="not json at all"), "bad json"),
    (dict(text='{"x": "y"}', stop="refusal"), "refusal"),
    (dict(text='{"x": "y', stop="max_tokens"), "cut off"),
    (dict(text="", raises=status_error(401)), "status 401"),
    (dict(text="", raises=status_error(529)), "status 529"),
    (dict(text="", raises=connection_error()), "unreachable"),
])
def test_last_failure_says_why_a_call_returned_nothing(make, want):
    c = real_meter(Journal(":memory:", 1000), **make)
    assert c.last_failure is None
    c.ask("s", "p", SCHEMA, caller="aitrader")
    assert c.last_failure == want


def test_last_failure_says_budget_when_the_day_is_used_up_and_clears_on_the_next_success():
    c = real_meter(Journal(":memory:", 1000), text='{"x": "y"}')
    c.daily_budget = 0.0001
    c.ask("s", "p", SCHEMA, caller="aitrader")             # the first call is allowed and spends the day
    assert c.ask("s", "p", SCHEMA, caller="aitrader") is None and c.last_failure == "budget"
    assert client_of(c).calls == 1                          # the refused call never reached the service
    c.daily_budget = 5.0
    assert c.ask("s", "p", SCHEMA, caller="aitrader") == {"x": "y"} and c.last_failure is None


def test_a_real_failure_reason_reaches_the_owners_message(tmp_path):
    with golden.frozen(FIRST) as clock:
        bot, market, _ = build(tmp_path, True, key="not-a-real-key")
        bot.llm = real_meter(bot.journal, text="", raises=status_error(401))
        bot.run_cycle()
        market.series = falling("2026-12-17")
        market.prices = {sym: rows[-1]["close"] for sym, rows in market.series.items()}
        to(clock, ROUND)
        bot.run_cycle()
    texts = [m["text"] for m in bot.ai_desk.pending_messages()]
    assert len(texts) == 2                                     # the first message and one failed-day message
    assert "401" in texts[1] and "no new buys" in texts[1].lower()
    assert "not-a-real-key" not in " ".join(texts)
    assert bot.journal.positions() == {}


def test_day_ms_helper_matches_the_candles_used_here():
    assert falling("2026-12-17")["AAAUSDT"][-1]["time"] == day_ms("2026-12-17")
