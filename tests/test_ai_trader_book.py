"""1.10.0, the AI desk's second book (trader/aidesk.py): its own money, its costs, its stops, its brakes, the stop rule
and the price sanity checks. Everything is offline; file-backed tests live under tmp_path."""
import ast
import inspect
import textwrap

import pytest

from trader import aidesk, aitrader as ai
from trader.agents.execution import PAPER_FEE
from trader.orchestrator import Orchestrator

from tests.ai_helpers import (DAY, FakeMarket, advance_day, answer_for, build, day_ms, make_series, mk,  # noqa: F401
                              rows_to, start_book, wavy, when)

AAA_BUY = answer_for(("AAAUSDT", "BUY", 0.8))


def hist(day="2026-12-16"):
    return make_series(day)


def trade_rows(j):
    return [dict(r) for r in j.db.execute("SELECT * FROM closed_trades ORDER BY id")]


# ---- the paper broker charges what the AI is told ----
def test_a_flat_round_trip_costs_what_the_prompt_says(mk):
    desk, main, clock = mk.started(answer=AAA_BUY)
    desk.step()
    j = desk._journal
    assert "AAAUSDT" in j.positions()
    spent = 5000.0 - j.cash                                         # what the buy took out of cash
    advance_day(desk, main, clock, "2026-12-17")
    main.llm.answer = answer_for(("AAAUSDT", "SELL", 0.9))
    desk.step()
    assert not j.positions()
    loss_pct = (5000.0 - j.cash) / spent * 100
    assert abs(loss_pct - ai.AI_ROUND_TRIP_COST * 100) < 0.01, loss_pct
    t = trade_rows(j)[0]
    assert t["exit_reason"].startswith("ai decision")


def test_the_broker_slips_each_side_by_five_basis_points():
    prices = {"XUSDT": 100.0}
    b = aidesk.AIPaperBroker(lambda s: prices[s])
    buy = b.buy("XUSDT", 1000.0)
    assert abs(buy["avg_price"] - 100.0 * (1 + ai.AI_SLIPPAGE)) < 1e-9
    assert abs(buy["qty"] * buy["avg_price"] - 1000.0 * (1 - PAPER_FEE)) < 1e-6
    sell = b.sell("XUSDT", buy["qty"])
    assert abs(sell["avg_price"] - 100.0 * (1 - ai.AI_SLIPPAGE)) < 1e-9
    back = sell["quote"] / 1000.0
    assert abs((1 - back) - ai.AI_ROUND_TRIP_COST) < 2e-5


# ---- the book is its own ----
def test_the_ai_book_has_its_own_balance_and_never_touches_the_main_journal(mk):
    desk, main, clock = mk.started(answer=AAA_BUY)
    before = {t: [tuple(r) for r in main.journal.db.execute(f"SELECT * FROM {t}")]
              for t in ("decisions", "orders", "positions", "closed_trades", "equity", "events", "state")}
    desk.step()
    after = {t: [tuple(r) for r in main.journal.db.execute(f"SELECT * FROM {t}")] for t in before}
    assert before == after                                          # R1: nothing written to the main journal
    j = desk._journal
    assert j.get("starting_balance") == 5000.0 and main.journal.cash == 10_000.0
    assert desk.path().endswith("ai_desk.db") and desk.path() != main.journal.path
    assert main.last_price == {}                                    # the main desk's own price dict is untouched
    sources = {r[0] for r in j.db.execute("SELECT source FROM decisions")}
    assert sources == {"aitrader"}


def test_the_balance_comes_from_the_setting_and_a_bad_value_falls_back(mk):
    desk, main, clock = mk(answer=AAA_BUY)
    main.base.ai_trader_balance_usd = 12_345.0
    assert desk.balance() == 12_345.0
    for bad in (50, "x", None, float("nan"), -5, 1e400):
        main.base.ai_trader_balance_usd = bad
        assert desk.balance() == ai.AI_BALANCE_DEFAULT, bad


def test_the_loss_brakes_are_pinned_and_the_owners_limits_are_frozen_at_the_start(mk):
    desk, main, clock = mk.started(answer=AAA_BUY, max_daily_loss_pct=0.5, max_drawdown_pct=0.9)
    j = desk._journal
    s = desk.book(j).s
    assert s.max_daily_loss_pct == ai.AI_DAILY_LOSS_PCT and s.max_drawdown_pct == ai.AI_BRAKE_DRAWDOWN_PCT
    assert s.starting_balance == 5000.0 and s.strategy == "hourly"
    assert j.get("ai_start")["limits"]["max_position_pct"] == 0.10
    main.base.max_position_pct = 0.9                                  # the owner edits a limit later
    desk._book_obj = None
    assert desk.book(j).s.max_position_pct == 0.10                    # the book keeps the limit it started with
    snap = desk.snapshot()
    assert any("MAX_POSITION_PCT" in c for c in snap["limits_changed"])


def test_position_size_is_capped_and_open_positions_are_limited(mk):
    desk, main, clock = mk.started(answer=answer_for(("AAAUSDT", "BUY", 0.9), ("BBBUSDT", "BUY", 0.8), ("BTCUSDT", "BUY", 0.7)),
                                   max_open_positions=2)
    desk.step()
    j = desk._journal
    assert len(j.positions()) == 2
    done = j.get("ai_round")["done"]
    assert done["BTCUSDT"]["status"] == "refused" and "open positions" in done["BTCUSDT"]["text"]
    for p in j.positions().values():
        assert p["cost"] <= 5000.0 * 0.10 + 0.01                      # never above MAX_POSITION_PCT of the account


def test_a_low_confidence_buy_is_refused_with_the_reason_in_the_message(mk):
    desk, main, clock = mk.started(answer=answer_for(("AAAUSDT", "BUY", 0.55)))
    desk.step()
    j = desk._journal
    assert not j.positions()
    out = j.get("ai_round")["done"]["AAAUSDT"]
    assert out["status"] == "refused" and "confidence 0.55" in out["text"]
    text = [m["text"] for m in desk.pending_messages() if m["id"].endswith(":round")][0]
    assert "refused" in text and "confidence 0.55" in text
    row = j.db.execute("SELECT risk_approved, risk_reason, source FROM decisions WHERE symbol='AAAUSDT'").fetchone()
    assert row["risk_approved"] == 0 and row["source"] == "aitrader"


def test_the_daily_brake_trips_when_the_days_anchor_was_set_before_the_loss(mk):
    desk, main, clock = mk.started(answer=AAA_BUY)
    j = desk._journal
    j.log_equity(5000.0)
    desk.book(j).portfolio()                                          # the first check of the day anchors the day
    j.set("cash", 4800.0)                                             # a 4% loss since (more than the 3% brake)
    desk.step()
    out = j.get("ai_round")["done"]["AAAUSDT"]
    assert out["status"] == "refused" and "daily loss limit" in out["text"]


def test_the_overall_brake_refuses_buys_and_counts_from_the_ai_books_own_start(mk):
    desk, main, clock = mk.started(answer=AAA_BUY, max_drawdown_pct=0.99)    # the owner's looser value is ignored
    j = desk._journal
    j.log_equity(5000.0)
    desk.book(j).portfolio()
    j.set("cash", 4400.0)
    import datetime as dt
    j.set("day_start", {"date": dt.datetime.now(dt.timezone.utc).date().isoformat(), "equity": 4400.0})
    desk.step()
    out = j.get("ai_round")["done"]["AAAUSDT"]
    assert out["status"] == "refused" and "overall loss limit" in out["text"]
    assert not j.positions()


def test_no_volatility_reading_means_no_buy(mk):
    series = hist()
    flat = [{"time": r["time"], "open": 100.0, "high": 100.0, "low": 100.0, "close": 100.0, "volume": 1.0}
            for r in series["AAAUSDT"]]
    series["AAAUSDT"] = flat
    desk, main, clock = mk.started(answer=AAA_BUY, series=series)
    desk.step()
    out = desk._journal.get("ai_round")["done"]["AAAUSDT"]
    assert out["status"] == "refused" and "volatility" in out["text"]
    assert not desk._journal.positions()


# ---- stops ----
def test_an_emulated_stop_loss_closes_the_position_and_tells_the_owner(mk):
    desk, main, clock = mk.started(answer=AAA_BUY)
    desk.step()
    j = desk._journal
    pos = j.positions()["AAAUSDT"]
    assert pos["protected"] == "emulated" and pos["stop_loss"] < pos["entry_price"] < pos["take_profit"]
    clock.advance(hours=3)
    main.market.ranges["AAAUSDT"] = (pos["stop_loss"] * 0.99, pos["entry_price"], 1_700_000_000_000)
    desk.step()
    assert not j.positions()
    t = trade_rows(j)[0]
    assert t["exit_reason"].startswith("stop-loss") and t["pnl"] < 0
    assert abs(t["exit_price"] - pos["stop_loss"] * 0.998) < 1e-6      # the existing 0.2% stop slippage
    msgs = [m for m in desk.pending_messages() if m["id"].startswith("exit:AAAUSDT")]
    assert len(msgs) == 1 and "stop-loss was hit" in msgs[0]["text"]
    desk.step()
    assert len([m for m in desk.pending_messages() if m["id"].startswith("exit:AAAUSDT")]) == 1


def test_a_take_profit_price_cap_closes_the_position(mk):
    desk, main, clock = mk.started(answer=AAA_BUY)
    desk.step()
    j = desk._journal
    pos = j.positions()["AAAUSDT"]
    main.market.ranges["AAAUSDT"] = (pos["entry_price"], pos["take_profit"] * 1.01, 1_700_000_000_000)
    desk.step()
    assert not j.positions() and trade_rows(j)[0]["exit_reason"].startswith("take-profit") and trade_rows(j)[0]["pnl"] > 0


def test_the_trailing_stop_follows_daily_closes_up_and_never_down(mk):
    desk, main, clock = mk.started(answer=AAA_BUY)
    desk.step()
    j = desk._journal
    pos = j.positions()["AAAUSDT"]
    j.db.execute("UPDATE positions SET opened_at=? WHERE symbol='AAAUSDT'", (when("2026-12-17").isoformat(),))
    j.db.commit()
    rows = main.market.series["AAAUSDT"]
    start_close = rows[-1]["close"]
    for i, k in enumerate((1.03, 1.055)):                             # two firm finished days after the buy
        c = start_close * k
        rows.append({"time": day_ms("2026-12-17") + i * DAY, "open": c, "high": c * 1.01, "low": c * 0.99, "close": c,
                     "volume": 1.0})
    main.market.prices["AAAUSDT"] = rows[-1]["close"]
    clock.set("2026-12-19", 0, 5)
    desk.step()
    raised = j.positions()["AAAUSDT"]["stop_loss"]
    assert raised > pos["stop_loss"] * 1.05
    main.market.prices["AAAUSDT"] = rows[-1]["close"] * 0.97
    desk.step()
    assert j.positions()["AAAUSDT"]["stop_loss"] >= raised


def test_the_desk_side_stop_sells_a_position_nothing_protects(mk):
    desk, main, clock = mk.started(answer=AAA_BUY)
    desk.step()
    j = desk._journal
    pos = j.positions()["AAAUSDT"]
    j.set_protection("AAAUSDT", None, "none")                         # as if the emulated order were lost
    main.market.prices["AAAUSDT"] = pos["stop_loss"] * 0.99
    desk.step()                                                       # a fall of under 30% is believable at once
    assert not j.positions() and trade_rows(j)[0]["exit_reason"].startswith("stop-loss")


# ---- the stop rule ----
def test_the_stop_rule_sells_everything_halts_and_blocks_switching_on(mk):
    desk, main, clock = mk.started(answer=answer_for(("AAAUSDT", "BUY", 0.8), ("BBBUSDT", "BUY", 0.8)))
    desk.step()
    j = desk._journal
    assert len(j.positions()) == 2
    j.set("cash", 3000.0)                                             # the account has fallen below 85% of its start
    clock.advance(hours=2)
    desk.step()
    assert not j.positions()
    assert j.get("ai_halt")["equity"] <= 0.85 * 5000.0 and len(j.get("ai_halts")) == 1
    reasons = {t["exit_reason"] for t in trade_rows(j)}
    assert reasons == {"ai desk stop"}
    ids = [m["id"] for m in desk.pending_messages()]
    assert ids.count("halt:1") == 1
    assert desk.set_switch("on") == {"changed": False, "state": "halted", "reason": "halted"}
    assert desk.state() == ("halted", "halt")
    calls = len(main.llm.calls)
    advance_day(desk, main, clock, "2026-12-17")
    desk.step()
    assert len(main.llm.calls) == calls and not j.positions()         # a halted book asks nothing and buys nothing
    assert desk.snapshot()["stats"]["verdict_inputs"]["ever_halted"]


def test_a_sale_without_a_believable_price_waits_for_one_while_halted(mk):
    desk, main, clock = mk.started(answer=AAA_BUY)
    desk.step()
    j = desk._journal
    j.set("cash", 3500.0)
    main.market.prices["AAAUSDT"] = 0.0                               # a dead feed at the moment of the halt
    clock.advance(hours=2)
    desk.step()
    assert j.get("ai_halt") is None                                   # nothing is decided on a stale price
    main.market.prices["AAAUSDT"] = main.market.series["AAAUSDT"][-1]["close"]
    desk.step()
    assert j.get("ai_halt") and not j.positions()


def test_resume_reanchors_the_floor_and_the_book_can_no_longer_pass(mk):
    desk, main, clock = mk.started(answer=AAA_BUY)
    desk.step()
    j = desk._journal
    j.set("cash", 3500.0)
    clock.advance(hours=2)
    desk.step()
    assert desk.request_resume() == "requested" and desk.request_resume() == "already_requested"
    clock.advance(hours=1)
    desk.step()
    assert j.get("ai_halt") is None and desk.state()[0] == "on"
    floor = j.get("ai_floor")
    assert 0.84 * j.cash < floor < 0.86 * j.cash + 1                  # 85% of the equity at the resume, not of the start
    assert j.get("ai_resume_request") is None and len(j.get("ai_resumes")) == 1
    assert "resume:1" in [m["id"] for m in desk.pending_messages()]
    inputs = desk.snapshot()["stats"]["verdict_inputs"]
    assert inputs["ever_halted"] is True and ai.verdict({**inputs, "elapsed_days": 100, "decided_days": 95, "closed": 35,
                                                         "return_after_bill_pct": 9.0, "main_return_pct": 1.0,
                                                         "profit_factor": 3.0, "max_drawdown_pct": 1.0})["verdict"] == "NOT PROVEN"
    assert desk.request_resume() == "not_halted"


def test_the_overall_brake_still_counts_from_the_original_start_after_a_resume(mk):
    desk, main, clock = mk.started(answer=AAA_BUY)
    desk.step()
    j = desk._journal
    j.set("cash", 3500.0)
    clock.advance(hours=2)
    desk.step()
    desk.request_resume()
    desk.step()
    assert desk.book(j).s.starting_balance == 5000.0
    assert j.get("starting_balance") == 5000.0


# ---- switched off: the stops still watch ----
def test_off_with_a_position_keeps_the_stops_and_sells_nothing(mk):
    desk, main, clock = mk.started(answer=AAA_BUY)
    desk.step()
    j = desk._journal
    assert desk.set_switch("off")["changed"]
    calls = len(main.llm.calls)
    advance_day(desk, main, clock, "2026-12-17")
    desk.step()
    assert "AAAUSDT" in j.positions() and len(main.llm.calls) == calls         # not sold, not asked
    pos = j.positions()["AAAUSDT"]
    main.market.ranges["AAAUSDT"] = (pos["stop_loss"] * 0.9, pos["entry_price"], 1_700_000_000_000)
    desk.step()
    assert not j.positions() and trade_rows(j)[0]["exit_reason"].startswith("stop-loss")


def test_off_and_flat_does_nothing_at_all(mk):
    desk, main, clock = mk(answer=AAA_BUY, setting="off")
    desk.step()
    assert not desk.exists() and main.market.daily_calls == 0 and main.llm.calls == []


# ---- price sanity ----
def test_a_bad_tick_is_refused_and_a_repeated_crash_is_accepted(mk):
    desk, main, clock = mk.started(answer=AAA_BUY)
    desk.step()
    j = desk._journal
    good = main.market.series["AAAUSDT"][-1]["close"]
    for bad in (0.0, float("nan"), -5.0, ConnectionError("down")):
        main.market.prices["AAAUSDT"] = bad
        n = j.db.execute("SELECT COUNT(*) FROM equity").fetchone()[0]
        desk.step()
        assert j.db.execute("SELECT COUNT(*) FROM equity").fetchone()[0] == n, bad     # no equity row on a stale coin
        assert j.get("ai_halt") is None and "AAAUSDT" in j.positions()
    main.market.prices["AAAUSDT"] = good * 0.10                       # a 90% 'drop': one tick
    desk.step()
    assert j.get("ai_halt") is None and "AAAUSDT" in j.positions()
    assert desk.book(j).last_price["AAAUSDT"] > good * 0.5            # the book kept its last believable price
    desk.step()                                                       # the same crash again: it is real now
    assert desk.book(j).last_price["AAAUSDT"] == pytest.approx(good * 0.10)


def test_a_position_is_never_valued_at_its_entry_price(mk):
    desk, main, clock = mk.started(answer=AAA_BUY)
    desk.step()
    j = desk._journal
    pos = j.positions()["AAAUSDT"]
    j.set("ai_marks", {"AAAUSDT": {"price": 1000.0, "ts": clock.stamp() if hasattr(clock, "stamp") else desk.stamp()}})
    desk2 = mk.again(desk)                                            # a restart loads the stored marks, not the entry price
    book = desk2.book(desk2._open(create=False))
    assert book.last_price["AAAUSDT"] == 1000.0
    assert book.equity() == pytest.approx(book.journal.cash + pos["qty"] * 1000.0) and book.unpriced == set()
    # no mark at all and no believable live price: the book is unpriced, so nothing is logged and the stop rule is not applied
    book.journal.set("ai_marks", {})
    book.last_price.pop("AAAUSDT")
    assert book.equity() and book.unpriced == {"AAAUSDT"}
    desk3 = mk.again(desk2)
    main.market.prices["AAAUSDT"] = 0.0
    j3 = desk3._open(create=False)
    j3.set("cash", 3000.0)                                            # at the entry price the book would look halted
    n = j3.db.execute("SELECT COUNT(*) FROM equity").fetchone()[0]
    clock.advance(hours=2)
    desk3.step()
    assert j3.get("ai_halt") is None and "AAAUSDT" in j3.positions()
    assert j3.db.execute("SELECT COUNT(*) FROM equity").fetchone()[0] == n


def test_a_stale_held_coin_blocks_the_equity_log_and_the_discretionary_sell(mk):
    desk, main, clock = mk.started(answer=AAA_BUY)
    desk.step()
    j = desk._journal
    advance_day(desk, main, clock, "2026-12-17")
    main.llm.answer = answer_for(("AAAUSDT", "SELL", 0.9), ("BBBUSDT", "HOLD", 0.5))
    main.market.prices["AAAUSDT"] = 0.0
    n = j.db.execute("SELECT COUNT(*) FROM equity").fetchone()[0]
    desk.step()
    assert "AAAUSDT" in j.positions()                                 # not sold at a made-up price
    assert j.db.execute("SELECT COUNT(*) FROM equity").fetchone()[0] == n
    rnd = j.get("ai_round")
    assert "AAAUSDT" not in rnd["asked_coins"] and rnd["dropped"] >= 1     # a coin without a believable price is not asked


# ---- the reused money code ----
def methods_of(cls):
    return {name: node for name, node in ((n.name, n) for n in ast.parse(textwrap.dedent(inspect.getsource(cls))).body[0].body
                                          if isinstance(n, ast.FunctionDef))}


ROOTS = ("_buy", "_sell", "_protect", "_sync_protection", "_record_exchange_exit", "_move_exits", "_trail", "_exit_event",
         "_note_brake", "portfolio", "_is_protected", "_book_unrecorded_sells", "_booked_sells", "_record_context")


def test_every_attribute_the_reused_orchestrator_methods_read_exists_on_the_ai_book(mk):
    """The AI book subclasses the Orchestrator without running its constructor. If a later release makes one of the reused
    methods read something new, this test fails at once instead of the AI step failing at 00:05 UTC."""
    desk, main, clock = mk.started(answer=AAA_BUY)
    book = desk.book(desk._journal)
    parent = methods_of(Orchestrator)
    seen, todo, attrs = set(), list(ROOTS), {}
    while todo:
        name = todo.pop()
        if name in seen or name not in parent:
            continue
        seen.add(name)
        if name in aidesk.AIBook.__dict__ and name not in ROOTS:
            continue                                                   # replaced by the AI book itself
        for node in ast.walk(parent[name]):
            if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == "self":
                attrs.setdefault(node.attr, name)
                todo.append(node.attr)
    missing = {a: via for a, via in attrs.items() if not hasattr(book, a)}
    assert not missing, f"the AI book lacks what these Orchestrator methods read: {missing}"
    assert seen >= set(ROOTS)
