"""1.10.0, what the AI desk tells the owner (trader/aidesk_report.py) and the verdict of record (trader/aidesk.py).
The words are tested for what they promise and what they must never say."""
import datetime as dt
import re


from trader import aidesk_report as rep
from trader import aitrader as ai

from tests.ai_helpers import advance_day, answer_for, mk, when  # noqa: F401

AAA_BUY = answer_for(("AAAUSDT", "BUY", 0.8))
LIMITS = {"max_position_pct": 0.10, "max_open_positions": 3, "min_confidence": 0.60}
MODEL_ID = re.compile("clau" + r"de-[a-z0-9]", re.I)


def all_text(desk):
    return "\n".join(m["text"] for m in desk.pending_messages())


# ---- the first message ----
def test_the_first_message_states_cost_expectation_pass_mark_and_stop_rule():
    text = rep.first_message(5000.0, ai.cost_range("a-model-the-table-does-not-list"), LIMITS)
    assert len(text) < 4000
    for part in ("practice money", "$5,000.00", "not touched", "00:00 UTC", "BUY, SELL or HOLD", "Risk Manager",
                 "cannot change any limit", "a day for the AI's answers", "about 30%", "a few percent",
                 "17 days, real money, leveraged", "not comparable", "This is a test, not a promise", "85%",
                 "/aitrader resume", "12 weeks", "84 days with a decision", "30 closed trades", "profit factor (money won divided by money lost) of at least 1.3",
                 "worst drop of at most 10%", "never halted", "INACTIVE", "would not prove skill", "daily 3% brake",
                 "rarely act"):
        assert part in text, part
    assert not MODEL_ID.search(text)
    assert "trend desk" in text
    assert "hourly desk" in rep.first_message(5000.0, ai.cost_range(""), LIMITS, main_label="hourly desk")
    again = rep.first_message(5000.0, ai.cost_range(""), LIMITS, looks=2)
    assert "attempt 2" in again


def test_the_cost_in_the_first_message_comes_from_the_price_table():
    c = ai.cost_range("a-model-the-table-does-not-list")
    text = rep.cost_text(c)
    assert rep.usd(c.typical) in text and rep.usd(c.ceiling) in text and "estimate" in text


# ---- the round message ----
def done_for(coins):
    return {s: {"status": "bought", "text": "bought $500 at 100, stop 92 (8.0% below)"} for s in coins}


ACCOUNT = {"equity": 5012.34, "return_pct": 0.25, "day_change_pct": 0.1, "cash_pct": 80.0, "open_positions": 2}


def test_the_round_message_marks_the_ais_words_and_keeps_them_apart_from_the_desks():
    answers = {"AAAUSDT": {"action": "BUY", "confidence": 0.8, "reason": "trend is up"},
               "BBBUSDT": {"action": "BUY", "confidence": 0.5, "reason": "a guess"}}
    done = {"AAAUSDT": {"status": "bought", "text": "bought $500 at 100, stop 92 (8.0% below)"},
            "BBBUSDT": {"status": "refused", "text": "confidence 0.50 < minimum 0.6"}}
    text = rep.round_message("2026-12-16", ["AAAUSDT", "BBBUSDT", "BTCUSDT"], answers, done, ACCOUNT, 0.03, 0.12)
    assert 'AAA: BUY (0.80) - AI says: "trend is up"' in text
    assert "Risk Manager: bought $500 at 100" in text and "Risk Manager: refused - confidence 0.50" in text
    assert "BTC: no answer from the AI" in text
    assert "round of 17 Dec (16 Dec close)" in text
    assert "Book: $5,012.34 (+0.25% since start)" in text and "AI cost today: $0.03 (total $0.12)" in text
    assert text.count("AI says:") == 2


def test_the_round_message_for_eight_long_answers_still_fits_one_telegram_message():
    coins = [f"C{i}USDT" for i in range(8)]
    answers = {c: {"action": "BUY", "confidence": 0.7, "reason": "x" * 200} for c in coins}
    text = rep.round_message("2026-12-16", coins, answers, done_for(coins), ACCOUNT, 0.03, 0.03,
                             left_out=["ZZZUSDT"], dropped=2)
    assert len(text) <= 4000
    assert "ZZZ" in text and "ignored" in text


def test_a_failure_message_says_what_happened_and_what_is_still_safe():
    text = rep.fail_message("2026-12-16", "the daily AI budget is used up ($5.01 of $5.00)", "failed")
    assert "no decisions in the round of 17 Dec (16 Dec close)" in text and "Reason: the daily AI budget is used up" in text
    assert "No new buys today" in text and "stops" in text and "never falls back to rules" in text
    done = [("AAAUSDT", {"status": "bought", "text": "bought $500 at 100"})]
    assert "Already done before it stopped: AAA: bought $500 at 100" in rep.fail_message("2026-12-16", "x", "cancelled", done)
    for stage in ("cancelled", "expired", "missed"):
        assert rep.fail_message("2026-12-16", "why", stage).startswith("⚠️ AI desk")


def test_the_reason_codes_are_plain_language():
    assert "budget" in rep.failure_reason("budget")
    assert "key" in rep.failure_reason("status 401") and "key" in rep.failure_reason("status 403")
    assert "service returned an error (status 529)" in rep.failure_reason("status 529")
    assert "declined" in rep.failure_reason("refusal") and "cut off" in rep.failure_reason("cut off")
    assert "could not be read" in rep.failure_reason("bad json") and "could not be reached" in rep.failure_reason("unreachable")
    assert "returned an error" in rep.failure_reason(None)


def test_exit_halt_resume_and_error_messages():
    trade = {"symbol": "AAAUSDT", "exit_reason": "stop-loss (emulated)", "pnl": -12.5, "pnl_pct": -2.5, "entry_price": 100.0,
             "exit_price": 97.5}
    assert "AAA" in rep.exit_message(trade) and "stop-loss was hit" in rep.exit_message(trade) and "-2.5%" in rep.exit_message(trade)
    assert "the AI decided to sell" in rep.exit_message({**trade, "exit_reason": "ai decision"})
    assert "price cap" in rep.exit_message({**trade, "exit_reason": "take-profit (emulated)"})
    halt = rep.halt_message(4200.0, 5000.0)
    assert "84%" in halt and "85%" in halt and "/aitrader resume" in halt and "can no longer PASS" in halt
    back = rep.resumed_message(4200.0, 3570.0, 5000.0)
    assert "$3,570.00" in back and "original $5,000.00" in back and "can no longer PASS" in back
    err = rep.error_message("2026-12-16", "RuntimeError: boom")
    assert "main desk is unaffected" in err and "RuntimeError: boom" in err


def test_replies_to_the_commands():
    assert "switched on" in rep.switch_reply({"state": "on", "reason": "ok"}) and "00:00 UTC" in rep.switch_reply({"state": "on", "reason": "ok"})
    assert "no Claude key" in rep.switch_reply({"state": "on", "reason": "ok"}, no_key=True)
    off = rep.switch_reply({"state": "off", "reason": "ok"})
    assert "NOT sold" in off and "stops keep" in off
    assert "halted" in rep.switch_reply({"state": "halted", "reason": "halted"})
    assert "already on" in rep.switch_reply({"state": "on", "reason": "already"})
    assert "never been switched on" in rep.switch_reply({"state": "never", "reason": "never_on"})
    for code in ("requested", "already_requested", "not_halted", "never_on"):
        assert rep.resume_reply(code)
    assert rep.resume_reply("zzz") == rep.USAGE


# ---- status, health and the daily report from a real desk ----
def test_status_health_and_daily_block_for_a_running_book(mk):
    desk, main, clock = mk.started(answer=AAA_BUY)
    desk.step()
    snap = desk.snapshot()
    status = rep.status_text(snap)
    for part in ("State: ON", "decided 1 of 2 days", "AAA: bought", "AI desk scoreboard", "Bitcoin hold", "8-coin hold", "Cash",
                 "Trend desk", "likely true win rate", "Profit factor", "Never halted: yes", "Pass mark, fixed in advance",
                 "Limits in force", "AI bill so far"):
        assert part in status, part
    assert "Looks at the pass mark" not in status and "attempt" not in status       # attempt 1 is not worth a line
    assert not MODEL_ID.search(status) and len(status) < 4000
    health = rep.health_line(snap)
    assert health.startswith("🤖 AI desk: on") and "1 open" in health
    block = rep.daily_block(snap)
    assert block.startswith("🤖 AI desk (practice, on)") and "verdict TOO EARLY" in block
    snap["last_error"] = {"at": "2026-12-17T00:00:00", "text": "RuntimeError: boom"}
    assert "AI desk step error" in rep.health_line(snap) and "main desk is unaffected" in rep.health_line(snap)
    assert "Last internal error" in rep.status_text(snap)


def test_status_for_a_desk_that_was_never_switched_on(mk):
    desk, main, clock = mk(answer=AAA_BUY, setting="off")
    text = rep.status_text(desk.snapshot())
    assert "never switched on" in text and "off by default" in text and "/aitrader on" in text
    assert rep.health_line(desk.snapshot()) is None and rep.daily_block(desk.snapshot()) is None
    desk2, main2, clock2 = mk(answer=AAA_BUY, setting="paper")
    assert "has not run yet" in rep.status_text(desk2.snapshot())


def test_status_when_off_and_when_halted(mk):
    desk, main, clock = mk.started(answer=AAA_BUY)
    desk.step()
    desk.set_switch("off")
    status = rep.status_text(desk.snapshot())
    assert "State: OFF" in status and "not sold" in status
    assert rep.health_line(desk.snapshot()) is not None                      # a position is still open
    desk.set_switch("on")
    desk._journal.set("cash", 3000.0)
    clock.advance(hours=2)
    desk.step()
    snap = desk.snapshot()
    status = rep.status_text(snap)
    assert "State: HALTED" in status and "/aitrader resume" in status and "Never halted: no" in status
    assert "halted" in rep.health_line(snap) and "resume" in rep.health_line(snap)
    desk.request_resume()
    assert "already requested" in rep.status_text(desk.snapshot())


def test_the_scoreboard_names_the_main_strategy(mk):
    desk, main, clock = mk.started(answer=AAA_BUY, strategy="hourly")
    desk.step()
    text = rep.scoreboard_text(desk.snapshot())
    assert "Hourly desk" in text and "Trend desk" not in text and "beats your hourly desk" in text


def test_the_scoreboard_shows_a_partial_basket_honestly(mk):
    desk, main, clock = mk.started(answer=AAA_BUY)
    desk.step()
    text = rep.scoreboard_text(desk.snapshot())
    assert "of 8 coins" in text                                                # only Bitcoin has prices in this fake market


# ---- the verdict of record ----
def age(desk, clock, days, decided, trades_won, trades_lost, cash):
    """Make the book look `days` old with `decided` decided days and a record of closed trades."""
    j = desk._journal
    start = j.get("ai_start")
    start["ts"] = (clock.at - dt.timedelta(days=days)).isoformat(timespec="seconds")
    j.set("ai_start", start)
    j.set("ai_days", [{"day": f"d{i}", "outcome": "decided"} for i in range(decided)])
    when_closed = "2026-11-01T00:00:00+00:00"
    for i in range(trades_won + trades_lost):
        win = i < trades_won
        pnl = 20.0 if win else -5.0
        j.db.execute("INSERT INTO closed_trades (symbol, opened_at, closed_at, entry_price, exit_price, qty, cost, proceeds, pnl, "
                     "pnl_pct, exit_reason) VALUES ('AAAUSDT', ?, ?, 100, 100, 1, 100, 100, ?, ?, 'ai decision')",
                     (when_closed, when_closed, pnl, pnl))
    j.db.commit()
    j.set("cash", cash)


def test_a_pass_is_latched_once_with_its_caveat_and_never_recomputed(mk):
    desk, main, clock = mk.started(answer=answer_for(("AAAUSDT", "HOLD", 0.5)))
    desk.step()
    age(desk, clock, 100, 90, 25, 10, 5300.0)
    advance_day(desk, main, clock, "2026-12-17")
    desk.step()
    j = desk._journal
    rec = j.get("ai_verdict")
    assert rec and rec["verdict"] == "PASS" and rec["final"] and rec["inputs"]["closed"] == 35 and rec["inputs"]["decided_days"] == 91
    texts = [m["text"] for m in desk.pending_messages() if m["id"] == "verdict"]
    assert len(texts) == 1 and "PASS" in texts[0] and ai.PASS_CAVEAT in texts[0] and "will not change it" in texts[0]
    j.set("cash", 100.0)                                                   # a collapse afterwards
    clock.advance(hours=1)
    desk.step()
    assert j.get("ai_verdict") == rec and len([m for m in desk.pending_messages() if m["id"] == "verdict"]) == 1
    snap = desk.snapshot()
    assert snap["latched"] and snap["verdict"]["verdict"] == "PASS"
    status = rep.status_text(snap)
    assert "Verdict of record" in status and "PASS" in status and ai.PASS_CAVEAT in status
    assert rep.daily_block(snap).endswith("verdict PASS")


def test_a_book_that_did_not_beat_the_main_desk_is_not_proven_and_names_the_failed_marks(mk):
    desk, main, clock = mk.started(answer=answer_for(("AAAUSDT", "HOLD", 0.5)))
    desk.step()
    age(desk, clock, 100, 90, 25, 10, 5100.0)                              # +2% but the trend desk made more
    main.journal.set("cash", 11_500.0)
    advance_day(desk, main, clock, "2026-12-17")
    desk.step()
    rec = desk._journal.get("ai_verdict")
    assert rec["verdict"] == "NOT PROVEN" and any("beat the trend desk" in f for f in rec["failed"])
    text = [m["text"] for m in desk.pending_messages() if m["id"] == "verdict"][0]
    assert "NOT PROVEN" in text and "Marks not met: " in text and "beat the trend desk" in text and ai.PASS_CAVEAT not in text


def test_a_book_that_traded_too_little_in_26_weeks_is_inactive(mk):
    desk, main, clock = mk.started(answer=answer_for(("AAAUSDT", "HOLD", 0.5)))
    desk.step()
    age(desk, clock, 190, 180, 3, 2, 5000.0)
    advance_day(desk, main, clock, "2026-12-17")
    desk.step()
    rec = desk._journal.get("ai_verdict")
    assert rec["verdict"] == "INACTIVE" and "5 of 30" in rec["note"]
    assert "INACTIVE" in [m["text"] for m in desk.pending_messages() if m["id"] == "verdict"][0]


def test_too_few_decided_days_is_reported_as_such(mk):
    desk, main, clock = mk.started(answer=answer_for(("AAAUSDT", "HOLD", 0.5)))
    desk.step()
    age(desk, clock, 130, 90, 25, 10, 5300.0)
    advance_day(desk, main, clock, "2026-12-17")
    desk.step()
    rec = desk._journal.get("ai_verdict")
    assert not (rec or {}).get("final")                                    # 130 days in and 70% decided: it can still heal
    assert desk.snapshot()["verdict"]["verdict"] == "TOO EARLY"
    age(desk, clock, 190, 100, 30, 10, 5300.0)                             # 26 weeks and still under 80% decided
    clock.advance(hours=1)
    desk.step()
    assert desk._journal.get("ai_verdict")["verdict"] == "NOT ENOUGH DAYS DECIDED"


def test_the_main_desks_return_is_not_shown_after_a_reset_of_its_record(mk):
    desk, main, clock = mk.started(answer=answer_for(("AAAUSDT", "HOLD", 0.5)))
    main.journal.log_equity(10_000.0)
    desk.step()
    assert desk._journal.get("ai_hold")["start"]["main_marker"] is not None
    main.journal.db.execute("DELETE FROM equity")                          # a desk reset replaced the record
    main.journal.db.commit()
    main.journal.log_equity(9_000.0)
    stats = desk.snapshot()["stats"]
    assert stats["main_return_pct"] is None and "reset" in stats["main_note"]
    text = rep.scoreboard_text(desk.snapshot())
    assert "reset" in text


def test_status_right_after_switching_on_says_it_has_not_run_yet(mk):
    desk, main, clock = mk(answer=AAA_BUY, setting="off")
    assert desk.set_switch("on")["changed"]
    snap = desk.snapshot()
    assert snap["state"] == "on" and snap["started"] is None
    text = rep.status_text(snap)
    assert "switched on but has not run yet" in text and "never switched on" not in text and "off by default" not in text
