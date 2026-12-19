"""1.11.0, the fixes made after the first independent review of the hourly AI desk. Each test names the finding it answers
(R1 = the guardrails review, R2 = the money and state review, R3 = the owner-experience review) and fails on the code as it
was when the finding was made. Tests of the Claude call itself are in test_ai_trader_hourly_llm.py."""
import datetime as dt
import re

import pytest

from tests import ai_helpers as H
from tests.ai_hourly import ALL_HOLD, BUY_AAA, SELL_AAA, at, hour, hw, ids, letters, rnd, texts  # noqa: F401
from tests.test_ai_trader_hourly_lockout import sold_at_15
from tests.test_ai_trader_hourly_messages import TWELVE, answer_for, busy_day, trade_ids
from trader import aitrader as ai
from trader import aidesk_report as rep
from trader.aidesk import _parse

DAY, NEXT = "2026-12-16", "2026-12-17"


def by_id(desk):
    return {m["id"]: m for m in desk.pending_messages()}


def a_decided_day(hw, **kw):
    """A desk that decided hours 14..23 of DAY (ten rounds) and is at 23:03."""
    desk, main, clock = hw.started(answer=kw.pop("answer", ALL_HOLD), **kw)
    desk.step()
    for hh in range(15, 24):
        hour(desk, clock, DAY, hh, 3)
    return desk, main, clock


# ---- R2-F1: the verdict of record carries the sentence of its own rhythm ----
HOURLY_PASS = dict(elapsed_days=90, decided_days=88, closed=120, wins=70, return_after_bill_pct=4.0, main_return_pct=-0.6,
                   main_label="hourly desk", profit_factor=1.5, max_drawdown_pct=5.0, ever_halted=False)


def test_the_verdict_message_of_an_hourly_pass_carries_the_hourly_sentence_and_the_decided_rounds():
    record, new = ai.latch_verdict(None, {**HOURLY_PASS, "cadence": "hourly", "decided_rounds": 2000, "rounds_due": 2160},
                                   "2027-03-11T00:05:00+00:00")
    assert new and record["verdict"] == "PASS"
    text = rep.verdict_message(record)
    assert ai.PASS_CAVEAT_HOURLY in text and ai.PASS_CAVEAT not in text
    assert "one time in ten to one time in five" in text and "with about 100" in text      # the hourly sentence, not the daily one
    assert "88 decided days (decided rounds 2000 of 2160)" in text


def test_the_verdict_message_of_a_daily_pass_is_the_1_10_0_text():
    record, _ = ai.latch_verdict(None, HOURLY_PASS, "2027-03-11T00:05:00+00:00")        # no cadence: a 1.10.0 start record
    text = rep.verdict_message(record)
    assert ai.PASS_CAVEAT in text and ai.PASS_CAVEAT_HOURLY not in text and "decided rounds" not in text
    assert text.endswith("120 closed trades in 88 decided days.")


# ---- R2-F2: the morning summary and /aitrader status print the same holding figures ----
def test_the_summarys_holding_figures_are_those_of_the_same_moment_as_the_status(hw):
    """Before the fix the summary was queued before the day's first round refreshed the 'holding' closes, so it printed the
    previous day's Bitcoin figure while /aitrader status, a moment later, printed the new one."""
    desk, main, clock = a_decided_day(hw)
    old_day = desk._journal.get("ai_hold")["last"]["day"]
    hour(desk, clock, NEXT, 0, 3)
    assert desk._journal.get("ai_hold")["last"]["day"] == NEXT.replace("17", "16") != old_day
    summary = by_id(desk)[f"{NEXT}:summary"]["text"]
    holds = desk.snapshot()["stats"]["holds"]
    assert f"holding Bitcoin {rep.pct(holds['bitcoin'])}" in summary, (summary, holds)


def test_the_summary_waits_for_the_closing_prices_but_is_never_lost(hw):
    """The day's closing prices are not in yet (no daily candle for yesterday): the summary is not queued at once with
    yesterday's figures, it is queued when the day's first round settles (here: fails at minute 45), with no holding figure
    it cannot stand behind."""
    desk, main, clock = a_decided_day(hw)
    main.market.daily_lag = {s: 1 for s in H.SYMBOLS}       # the market still shows the day before yesterday as the newest day
    hour(desk, clock, NEXT, 0, 3)
    assert letters(desk, NEXT)[0] == "-" and f"{NEXT}:summary" not in ids(desk)      # the round and the summary both wait
    hour(desk, clock, NEXT, 0, 46)
    assert letters(desk, NEXT)[0] == "F"
    summary = by_id(desk)[f"{NEXT}:summary"]["text"]
    assert "yesterday (2026-12-16 UTC)" in summary and "holding Bitcoin n/a" in summary
    desk.step()
    assert ids(desk).count(f"{NEXT}:summary") == 1


def test_the_summary_never_starts_the_comparison_with_the_main_desk_or_the_holds(hw):
    """A desk whose rounds all failed before the numbers were ready has no start for the holding comparison: the summary
    must not create one (the comparison starts at the first round that is asked, as for 1.10.0)."""
    desk, main, clock = hw.started(llm=None)                # no Claude key: every round fails before it reaches the prices
    for hh in range(14, 24):
        hour(desk, clock, DAY, hh, 3)
    hour(desk, clock, NEXT, 0, 3)
    assert letters(desk, DAY)[14:] == "F" * 10 and desk._journal.get("ai_hold") is None
    assert "holding Bitcoin n/a" in by_id(desk)[f"{NEXT}:summary"]["text"]


# ---- R3-F1: the halt message says what the re-buy wait really is after a resume ----
def test_the_halt_message_does_not_promise_a_wait_that_starts_at_the_resume(hw):
    text = rep.halt_message(4200.0, 5000.0, lockout_hours=ai.AI_REBUY_COOLDOWN_HOURS)
    assert "counted from the sale, not from your resume" in text and "no wait is left" in text and "overall-loss brake" in text
    assert "after you resume" not in text
    daily = rep.halt_message(4200.0, 5000.0)
    assert "wait" not in daily and daily == rep.halt_message(4200.0, 5000.0, lockout_hours=None)


def test_a_resume_long_after_the_halt_really_leaves_no_wait(hw):
    """The behaviour the new sentence describes: the wait is measured from the closing sale, so 30 hours later it is gone."""
    desk, main, clock = sold_at_15(hw)
    j = desk._journal
    sold = _parse(j.db.execute("SELECT closed_at FROM closed_trades").fetchone()[0])
    assert desk._lock_info(j, "AAAUSDT")[0] > 0                                     # right after the sale the wait is on
    clock.at = sold + dt.timedelta(hours=30)
    assert desk._lock_info(j, "AAAUSDT")[0] == 0


# ---- R3-F3 (and R1-N-3): the day's trades, as the book really holds them ----
def status_of(desk) -> str:
    return rep.status_text(desk.snapshot())


def test_the_note_that_trade_messages_ran_out_is_loud_and_names_stop_outs_and_status_lists_the_trades(hw):
    """The first build sent that note silently and said nothing of stop-outs, so a stop-out after the eighth trade message
    reached the owner by no message at all and nothing said where to look."""
    desk, main, clock = busy_day(hw)
    cap = by_id(desk)[f"{DAY}:trade-cap"]
    assert cap["silent"] is False
    assert "stop-out" in cap["text"] and "Trades today" in cap["text"] and "morning" in cap["text"]
    snap = desk.snapshot()
    n = snap["hourly"]["trades_today_n"]
    assert n > ai.AI_TRADES_SHOWN
    text = status_of(desk)
    head = next(ln for ln in text.splitlines() if ln.startswith("Trades today"))
    assert f"{n} in all" in head and f"trade messages stopped after the {ai.AI_TRADE_MESSAGES_PER_DAY}th, stop-outs included" in head
    listed = [ln for ln in text.splitlines() if re.match(r"\s+\d\d:\d\d (BUY|SELL) \w+ at ", ln)]
    assert len(listed) == ai.AI_TRADES_SHOWN and f"({n - ai.AI_TRADES_SHOWN} earlier ones are in the journal)" in text


def test_a_day_with_few_trades_lists_them_all_and_does_not_say_messages_stopped(hw):
    desk, main, clock = hw.started(answer=BUY_AAA)
    desk.step()
    main.llm.answer = SELL_AAA
    hour(desk, clock, DAY, 15, 3)
    text = status_of(desk)
    head = next(ln for ln in text.splitlines() if ln.startswith("Trades today"))
    assert head == "Trades today (UTC, 2 in all):"
    assert re.findall(r"^\s+\d\d:\d\d (BUY|SELL) (\w+) at ", text, re.M) == [("BUY", "AAA"), ("SELL", "AAA")]


def test_a_buy_order_that_never_became_a_position_is_not_a_trade_of_the_day(hw):
    """R1-N-3: the count of buys and sells came from the order log, where a process that died between the order and the
    position leaves an 'ok' row that is no trade. The book's positions and closed trades are the truth."""
    desk, main, clock = hw.started(answer=ALL_HOLD)
    desk.step()
    j = desk._journal
    j.log_order("AAAUSDT", "BUY", {"ok": True, "order_id": "orphan", "qty": 1.0, "avg_price": 100.0, "quote": 100.0, "fee_quote": 0.1}, "died")
    assert j.db.execute("SELECT COUNT(*) FROM orders WHERE ok=1").fetchone()[0] >= 1
    assert desk._trades_on(j, DAY) == []
    assert "Trades today" not in status_of(desk)
    main.llm.answer = BUY_AAA
    hour(desk, clock, DAY, 15, 3)                           # the AI buys AAA in this round
    assert [(t["side"], t["symbol"]) for t in desk._trades_on(j, DAY)] == [("BUY", "AAAUSDT")]
    hour(desk, clock, DAY, 16, 3)
    bought = lambda call: int(re.search(r'"buys_today":(\d+)', call["prompt"]).group(1))
    assert [bought(c) for c in main.llm.calls[-2:]] == [0, 1]       # what the AI is told: the real buy once, never the orphan order


# ---- R3-F2: the waiting list for Telegram never throws a trade message away before the quiet ones ----
def queue_days(desk, days: int, trades: int = ai.AI_TRADE_MESSAGES_PER_DAY):
    """What a day of an hourly desk queues at the most: its trade messages, the note that they ran out, three kinds of problem
    and the morning summary."""
    j = desk._journal
    want = []
    for d in range(days):
        day = f"2026-11-{10 + d:02d}"
        for n in range(trades):
            mid = f"{day}T{n + 2:02d}:round"
            desk._queue(j, mid, "trade")
            want.append(mid)
        for mid in (f"{day}:trade-cap", f"{day}:fail:call", f"{day}:fail:data", f"{day}:fail:answer"):
            desk._queue(j, mid, "problem")
            want.append(mid)
        desk._queue(j, f"{day}:summary", "quiet", silent=True)
    return want


def test_a_three_day_outage_of_telegram_keeps_every_trade_and_problem_message(hw):
    """43 messages wait after three days (one first message, 3 x 12 trade, cap and problem messages, 3 summaries): above 30, so
    the summaries go, and only they, and the notice counts them."""
    desk, main, clock = hw.started(answer=ALL_HOLD)
    want = queue_days(desk, 3)
    got = ids(desk)
    assert len(got) <= ai.AI_OUTBOX_HARD_MAX
    assert [i for i in got if not i.endswith(":summary") and not i.startswith("lost:")] == ["start"] + want    # every one, in order
    left = [i for i in got if i.endswith(":summary")]
    notice, n_lost = lost_notice(desk)
    assert n_lost == 3 - len(left) and n_lost >= 1           # only summaries were dropped, and they are counted


def lost_notice(desk):
    """(the one notice about lost messages, how many it says were not delivered)."""
    notices = [m for m in desk.pending_messages() if m["id"].startswith("lost:")]
    assert len(notices) == 1 and notices[0]["silent"] is False
    return notices[0], int(re.search(r"(\d+) older message", notices[0]["text"]).group(1))


def test_a_long_outage_counts_what_it_dropped_and_drops_the_quiet_summaries_first(hw):
    desk, main, clock = hw.started(answer=ALL_HOLD)
    want = queue_days(desk, 10)                              # 120 important messages and 10 summaries into a list of 60
    got = ids(desk)
    assert len(got) <= ai.AI_OUTBOX_HARD_MAX and not any(i.endswith(":summary") for i in got)       # every summary went first
    notice, n_lost = lost_notice(desk)
    kept = [i for i in got if not i.startswith("lost:")]
    assert n_lost + len(kept) == 1 + len(want) + 10          # the first message, the 120 and the 10 summaries: queued or counted, none vanishes
    assert got[-1] == want[-1] and kept == (["start"] + want)[-len(kept):]                          # the newest are the ones kept, in order
    assert "dropped first" in notice["text"] and "important ones are still queued" not in notice["text"]


def test_dropped_quiet_summaries_are_counted_too_so_the_gap_is_never_silent(hw):
    """Review R3-F2 asked for a notice whenever any message is dropped. Summaries go first and alone while nothing else is
    waiting, and they are counted in the notice like any other."""
    desk, main, clock = hw.started(answer=ALL_HOLD)
    j = desk._journal
    for d in range(40):
        desk._queue(j, f"2026-{9 + d // 28:02d}-{1 + d % 28:02d}:summary", "quiet", silent=True)
    got = ids(desk)
    assert len(got) <= ai.AI_OUTBOX_MAX and "start" in got
    notice, n_lost = lost_notice(desk)
    assert n_lost + len([i for i in got if not i.startswith("lost:")]) == 1 + 40
    assert n_lost >= 11 and got[-1].endswith(":summary")


# ---- R3-F7: each coin left out of a round says why ----
ACCOUNT = {"equity": 5000.0, "return_pct": 0.0, "cash_pct": 90.0, "open_positions": 1}


def test_the_coins_left_out_of_a_round_are_named_with_their_own_reason():
    text = rep.round_message_hourly(
        "2026-12-16T14", ["AAAUSDT", "BBBUSDT"], {"AAAUSDT": {"action": "BUY", "confidence": 0.8, "reason": "up"}},
        {"AAAUSDT": {"status": "bought", "text": "bought 10 at 100"}}, ACCOUNT, 0.3, left_out=["CCCUSDT", "DDDUSDT", "EEEUSDT"],
        left_out_why={"CCCUSDT": "its newest hourly candle was late", "DDDUSDT": "its newest hourly candle was late",
                      "EEEUSDT": "too few days of prices"})
    assert "Not asked (its newest hourly candle was late): CCC, DDD" in text and "Not asked (too few days of prices): EEE" in text
    plain = rep.round_message_hourly("2026-12-16T14", ["AAAUSDT"], {"AAAUSDT": {"action": "BUY", "confidence": 0.8, "reason": "up"}},
                                     {"AAAUSDT": {"status": "bought", "text": "bought 10 at 100"}}, ACCOUNT, 0.3, left_out=["CCCUSDT"])
    assert "Not asked (too little price history): CCC" in plain      # with no reasons kept, the one reason it always said


def test_a_coin_with_a_late_candle_is_told_with_that_reason_in_the_round_message(hw):
    """Before the fix the engine kept 'its newest finished candle was not there yet' and the message printed 'too little price
    history' for a coin whose only fault was a late candle."""
    desk, main, clock = hw.started(answer=BUY_AAA)
    main.market.lag = {"BBBUSDT": 3}
    clock.go(DAY, 14, 12)                                   # past the 10 minute wait: the round goes ahead without BBB
    desk.step()
    text = by_id(desk)[f"{DAY}T14:round"]["text"]
    assert "Not asked (its newest finished candle was not there yet): BBB" in text
    assert "too little price history" not in text


# ---- R3-F10: no daily Claude budget set ----
def test_the_first_message_does_not_describe_a_budget_guard_that_does_not_exist():
    cost = ai.cost_range_hourly("", 3)
    limits = {"max_open_positions": 3, "max_position_pct": 0.1, "min_confidence": 0.6}
    none = rep.first_message_hourly(5000.0, cost, limits, 0.0)
    assert "no daily Claude budget" in none and "nothing limits what the AI desk spends" in none and "75%" not in none
    some = rep.first_message_hourly(5000.0, cost, limits, 2.0)
    assert "at most 75% of the day's Claude budget" in some and "no daily Claude budget" not in some


# ---- R3-F11: a cost note is a note, not a problem ----
def test_a_cost_note_is_plain_information_and_a_real_problem_keeps_its_red_sign():
    from trader import config
    note = config.AI_COST_NOTE + "a busy day costs about $9.99"
    shown = config.format_problem(note, ". Fix it with `desk setup` on the server.")
    assert shown.startswith("ℹ️") and "🛑" not in shown and "desk setup" not in shown and "Settings problem" not in shown
    real = config.format_problem("STOP_LOSS_ATR and TAKE_PROFIT_ATR must be above 0", ". Fix it with `desk setup` on the server.")
    assert real == "🛑 Settings problem: STOP_LOSS_ATR and TAKE_PROFIT_ATR must be above 0. Fix it with `desk setup` on the server."
    assert config.format_problem("x") == "🛑 Settings problem: x"


# ---- R3-F12: the rounds of a halted or switched-off day add up ----
def test_the_hours_a_halt_covers_are_counted_in_the_rounds_line_of_the_status(hw):
    desk, main, clock = hw.started(answer=BUY_AAA)
    desk.step()
    desk._journal.set("cash", 3000.0)                       # the account falls through the floor at 15:00
    main.llm.answer = ALL_HOLD
    hour(desk, clock, DAY, 15, 3)
    for hh in (16, 17):
        hour(desk, clock, DAY, hh, 3)
    line = next(ln for ln in status_of(desk).splitlines() if "rounds today:" in ln)
    h = desk.snapshot()["hourly"]
    other = h["due"] - h["decided"] - h["failed"] - h["missed"]
    assert other > 0 and f", {other} while halted of {h['due']} due" in line


# ---- R3-F4: the owner is told how to switch rhythm, and what it costs him ----
def test_the_status_says_how_to_switch_a_running_experiment_to_the_other_rhythm_and_what_that_voids(hw):
    desk, main, clock = hw.started(answer=ALL_HOLD)
    desk.step()
    main.base.ai_trader_cadence = "daily"
    line = next(ln for ln in status_of(desk).splitlines() if ln.startswith("⚠️ The setting is daily"))
    for words in ("desk stop", "ai_desk.db", "ai_desk-old.db", "voids the pass mark", "start a new experiment"):
        assert words in line, words
