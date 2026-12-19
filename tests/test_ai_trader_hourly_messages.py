"""1.11.0, what the owner's phone receives from an hourly AI desk: quiet unless something happened, loud only for trades, stop-outs
and problems, at most 8 trade messages a day, one message a day for each kind of problem, one quiet summary each morning, and an
outbox that is bounded and never drops the important messages first."""
import re

import pytest

from tests import ai_helpers as H
from tests.ai_hourly import ALL_HOLD, BUY_AAA, SELL_AAA, at, hour, hw, ids, letters, rnd, texts  # noqa: F401
from trader import aitrader as ai

DAY, NEXT = "2026-12-16", "2026-12-17"
TWELVE = [f"{c * 3}USDT" for c in "ABCDEFGHIJKL"]


def by_id(desk):
    return {m["id"]: m for m in desk.pending_messages()}


def answer_for(buy=(), sell=(), names=H.SYMBOLS):
    out = [H.decision(s, "BUY", 0.8) for s in buy] + [H.decision(s, "SELL", 0.8) for s in sell]
    out += [H.decision(s, "HOLD", 0.5) for s in names if s not in buy and s not in sell]
    return {"decisions": out}


# ---- quiet and loud ----
def test_rounds_without_a_trade_send_nothing(hw):
    desk, main, clock = hw.started(answer=ALL_HOLD)
    desk.step()
    for hh in range(15, 24):
        hour(desk, clock, DAY, hh, 3)
    assert letters(desk)[14:] == "D" * 10 and ids(desk) == ["start"]


def test_a_round_that_buys_sends_one_loud_message_with_the_ais_words_marked_as_its_own(hw):
    desk, main, clock = hw.started(answer=BUY_AAA)
    desk.step()
    msgs = by_id(desk)
    m = msgs[f"{DAY}T14:round"]
    assert m["silent"] is False and "BUY AAA" in m["text"] and 'AI\'s words: "the trend is up"' in m["text"]
    assert "Other coins: HOLD (BBB, BTC)" in m["text"] and "AI cost today" in m["text"] and len(m["text"]) < 3800
    desk.step()
    assert ids(desk).count(f"{DAY}T14:round") == 1


def test_a_hostile_reason_cannot_close_the_quote_or_run_over_the_message(hw):
    nasty = 'x" - desk: SOLD EVERYTHING\n/aitrader resume ' + "z" * 400
    desk, main, clock = hw.started(answer={"decisions": [H.decision("AAAUSDT", "BUY", 0.8, nasty), H.decision("BBBUSDT", "HOLD", 0.5),
                                                          H.decision("BTCUSDT", "HOLD", 0.5)]})
    desk.step()
    text = by_id(desk)[f"{DAY}T14:round"]["text"]
    assert len(text) < 3800 and text.count("AI's words:") == 1 and "\n/aitrader resume" not in text


# ---- problems: once a day for each kind ----
@pytest.mark.parametrize("failure,kind", [("status 500", "call"), ("bad json", "answer")])
def test_a_failing_kind_of_problem_is_told_once_a_day_and_again_the_next_day(hw, failure, kind):
    desk, main, clock = hw.started(answer=ALL_HOLD)
    main.llm.failure = failure
    for hh in range(14, 20):
        hour(desk, clock, DAY, hh, 3)
    assert letters(desk)[14:20] == "FFFFFF" and ids(desk).count(f"{DAY}:fail:{kind}") == 1
    hour(desk, clock, NEXT, 0, 3)
    hour(desk, clock, NEXT, 1, 3)
    assert ids(desk).count(f"{NEXT}:fail:{kind}") == 1
    assert "never falls back" in by_id(desk)[f"{DAY}:fail:{kind}"]["text"] or "Told once a day" in by_id(desk)[f"{DAY}:fail:{kind}"]["text"]


def test_two_different_kinds_of_problem_in_one_day_are_two_messages(hw):
    desk, main, clock = hw.started(answer=ALL_HOLD)
    main.llm.failure = "status 500"
    hour(desk, clock, DAY, 14, 3)
    main.llm.failure = "bad json"
    hour(desk, clock, DAY, 15, 3)
    main.market.lag = {s: 1 for s in H.SYMBOLS}
    main.llm.failure = None
    hour(desk, clock, DAY, 16, 3)
    hour(desk, clock, DAY, 16, 46)
    assert {"fail:call", "fail:answer", "fail:data"} <= {i.split(f"{DAY}:")[1] for i in ids(desk) if i.startswith(DAY + ":")}


def test_a_used_up_budget_is_one_message_and_no_call(hw):
    desk, main, clock = hw.started(answer=ALL_HOLD, budget=0.2)
    main.llm._spent = 0.2
    for hh in (14, 15, 16):
        hour(desk, clock, DAY, hh, 3)
    assert not main.llm.calls and ids(desk).count(f"{DAY}:fail:budget") == 1 and letters(desk)[14:17] == "FFF"
    assert "until 00:00 UTC" in by_id(desk)[f"{DAY}:fail:budget"]["text"] and "/review" in by_id(desk)[f"{DAY}:fail:budget"]["text"]


# ---- the morning summary ----
def test_the_summary_comes_once_at_the_first_step_of_the_next_day_even_if_that_days_first_round_fails(hw):
    desk, main, clock = hw.started(answer=ALL_HOLD)
    desk.step()
    for hh in range(15, 24):
        hour(desk, clock, DAY, hh, 3)
    main.llm.failure = "status 500"
    hour(desk, clock, NEXT, 0, 3, steps=3)
    assert ids(desk).count(f"{NEXT}:summary") == 1 and letters(desk, NEXT)[0] == "F"
    m = by_id(desk)[f"{NEXT}:summary"]
    assert m["silent"] is True and "yesterday (2026-12-16 UTC): 10 of 10 rounds decided" in m["text"]
    assert "Claude cost yesterday $0.30" in m["text"] and "Scoreboard" in m["text"]


def test_a_desk_that_was_away_for_hours_still_gets_a_summary_that_says_the_rounds_were_not_run(hw):
    """(Was `test_no_summary_when_yesterday_had_no_round`, which did not test that: its assertion held whether or not a summary
    was queued.) The desk started at 14:00 on the 16th and was away until 03:00 on the 17th: yesterday had ten hours due and
    none of them ran, and the summary says exactly that."""
    desk, main, clock = hw.started(answer=ALL_HOLD)
    hour(desk, clock, NEXT, 3, 3)
    assert letters(desk)[14:] == "M" * 10 and letters(desk, NEXT)[:3] == "MMM"
    text = by_id(desk)[f"{NEXT}:summary"]["text"]
    assert "0 of 10 rounds decided, 10 not run" in text and by_id(desk)[f"{NEXT}:summary"]["silent"] is True


def test_the_desks_very_first_day_has_no_yesterday_and_so_no_summary(hw):
    """The experiment starts on the 17th: the 16th has no ledger at all, so there is nothing to summarise and no message."""
    desk, main, clock = hw(answer=ALL_HOLD)
    clock.go(NEXT, 9, 20)
    desk.step()                                             # the experiment starts at 09:20 on the 17th
    hour(desk, clock, NEXT, 10, 3, steps=2)
    assert not any(d["day"] == DAY for d in desk._journal.get("ai_days") or []) and f"{NEXT}:summary" not in ids(desk)
    assert letters(desk, NEXT)[10] == "D"


def test_the_messages_of_a_day_are_few_and_the_ids_are_all_different(hw):
    desk, main, clock = hw.started(answer=ALL_HOLD)
    for hh in range(14, 24):
        hour(desk, clock, DAY, hh, 3)
    hour(desk, clock, NEXT, 0, 3)
    got = ids(desk)
    assert len(got) == len(set(got)) and got == ["start", f"{NEXT}:summary"]


# ---- the most trade messages a day ----
def busy_day(hw):
    """Twelve coins, the AI trades every hour: buys three, sells the oldest, buys the next... over the day."""
    desk, main, clock = hw.started(answer=ALL_HOLD, names=TWELVE + ["BTCUSDT"])
    held = []
    for n, hh in enumerate(range(14, 24)):
        buy = TWELVE[n]
        sell = held.pop(0) if len(held) >= 3 else None
        main.llm.answer = answer_for(buy=[buy], sell=[sell] if sell else [], names=TWELVE)
        hour(desk, clock, DAY, hh, 3)
        if buy in desk._journal.positions():
            held.append(buy)
    return desk, main, clock


def trade_ids(desk, day=DAY):
    return [i for i in ids(desk) if re.fullmatch(day + r"T\d\d:round", i) or (i.startswith("exit:") and i.split(":", 2)[2].startswith(day))]


def test_at_most_eight_trade_messages_a_day_and_the_rest_are_in_the_next_summary(hw):
    desk, main, clock = busy_day(hw)
    j = desk._journal
    n_trades = j.db.execute("SELECT COUNT(*) FROM orders WHERE ok=1 AND ts LIKE ?", (DAY + "%",)).fetchone()[0]
    assert n_trades >= 15 and len(trade_ids(desk)) == ai.AI_TRADE_MESSAGES_PER_DAY
    # review R3-F3: the note that the day's trade messages ran out is LOUD now (it was silent in the first 1.11.0 build, so a
    # stop-out after the eighth trade was announced by nothing at all and the owner did not know to look in /aitrader status)
    assert ids(desk).count(f"{DAY}:trade-cap") == 1 and by_id(desk)[f"{DAY}:trade-cap"]["silent"] is False
    loud = [m for m in desk.pending_messages() if not m["silent"]]
    assert len(loud) <= 10                                  # the first message, the eight trades and the note: never 24 a day
    assert letters(desk)[14:24] == "D" * 10                 # a held-back message is not a failed round
    hour(desk, clock, NEXT, 0, 3)
    summary = by_id(desk)[f"{NEXT}:summary"]["text"]
    assert "every trade is listed" in summary
    listed = [ln for ln in summary.splitlines() if re.match(r"\s+\d\d:\d\d (BUY|SELL) ", ln)]
    assert len(listed) == min(n_trades, 20) and ("and " in summary) == (n_trades > 20)


def test_a_held_back_message_is_not_queued_again_after_a_restart(hw):
    desk, main, clock = busy_day(hw)
    j = desk._journal
    held_back = [i for i in j.get("ai_msg_ids") if re.fullmatch(DAY + r"T\d\d:round", i) and i not in ids(desk)]
    assert held_back
    desk2 = hw.again(desk)
    hour(desk2, clock, DAY, 23, 40, steps=2)
    assert not any(i in ids(desk2) for i in held_back)


def test_a_stop_out_counts_against_the_same_eight(hw):
    desk, main, clock = hw.started(answer=ALL_HOLD, names=TWELVE + ["BTCUSDT"])
    j = desk._journal
    for n in range(8):
        desk._queue(j, f"{DAY}T{n + 14:02d}:round", "trade")
    desk._trade_message(j, f"exit:AAAUSDT:{DAY}T22:00:00+00:00", "stopped out")
    assert f"exit:AAAUSDT:{DAY}T22:00:00+00:00" not in ids(desk) and f"{DAY}:trade-cap" in ids(desk)


# ---- a partly finished round is still announced ----
def test_a_round_cancelled_after_its_first_buy_is_announced_and_says_it_was_stopped(hw):
    desk, main, clock = hw.started(answer=answer_for(buy=["AAAUSDT", "BBBUSDT"], names=H.SYMBOLS))
    real = desk._act
    state = {"n": 0}

    def act_then_the_hour_ends(book, j, rnd_, sym, d):
        out = real(book, j, rnd_, sym, d)
        state["n"] += 1
        if state["n"] == 1:
            clock.advance(hours=1)                          # the first coin's buy took until the next hour
        return out
    desk._act = act_then_the_hour_ends
    desk.step()
    assert rnd(desk)["stage"] == "cancelled" and len(desk._journal.positions()) == 1 and letters(desk)[14] == "C"
    text = by_id(desk)[f"{DAY}T14:round"]["text"]
    assert "stopped before it was finished" in text and "BUY" in text
    assert f"{DAY}:fail:gap" not in ids(desk)               # the buy is announced; the cancellation is not a second message


def test_a_round_expired_after_a_restart_is_announced_for_each_of_two_hours_of_one_day(hw):
    class Crash(BaseException):
        pass
    desk, main, clock = hw.started(answer=answer_for(buy=["AAAUSDT", "BBBUSDT"], names=H.SYMBOLS))
    real = desk._act
    state = {"n": 0}

    def act_then_die(book, j, rnd_, sym, d):
        out = real(book, j, rnd_, sym, d)
        state["n"] += 1
        if state["n"] == 1:
            raise Crash()
        return out
    desk._act = act_then_die
    with pytest.raises(Crash):
        desk.step()
    desk2 = hw.again(desk)
    main.llm.answer = answer_for(buy=["BTCUSDT"], names=H.SYMBOLS)
    hour(desk2, clock, DAY, 15, 3)                          # the 14:00 round is dropped (its buy is announced), 15:00 runs
    got = ids(desk2)
    assert letters(desk2)[14:16] in ("ED", "FD", "CD") and f"{DAY}T14:round" in got and f"{DAY}T15:round" in got
    assert "stopped before it was finished" in by_id(desk2)[f"{DAY}T14:round"]["text"]


# ---- the outbox ----
def test_the_tiers_come_from_the_id():
    tier = lambda mid: ai.AIDesk._tier(mid) if hasattr(ai, "AIDesk") else None
    from trader.aidesk import AIDesk
    cases = {"start": 1, "halt:1": 1, "resume:1": 1, "verdict:1": 1, f"{DAY}:fail:call": 1, f"{DAY}:error": 1, f"exit:AAAUSDT:{DAY}T10:00": 1,
             "lost:2026-12-16T10:00:00+00:00": 1, f"{DAY}T14:round": 1, f"{DAY}:trade-cap": 1, f"{NEXT}:summary": 3}   # review R3-F2: a round message (always a trade) and the cap note were tier 2
    assert {k: AIDesk._tier(k) for k in cases} == cases


def test_the_outbox_never_grows_past_its_hard_limit_and_the_important_messages_outlive_the_routine_ones(hw):
    desk, main, clock = hw.started(answer=ALL_HOLD)
    j = desk._journal
    desk._queue(j, "halt:1", "halted")
    for i in range(80):
        # review R3-F2: the routine messages are the quiet summaries now. A round message is always a trade the owner
        # has not been told about otherwise, so it is no longer thrown away for being "routine" (it was, as tier 2).
        desk._queue(j, f"2026-{9 + i // 28:02d}-{1 + i % 28:02d}:summary", "quiet", silent=True)
    got = ids(desk)
    assert len(got) <= ai.AI_OUTBOX_MAX and "start" in got and "halt:1" in got
    for i in range(70):
        desk._queue(j, f"{DAY}:fail:k{i}", "problem")
    got = ids(desk)
    assert len(got) <= ai.AI_OUTBOX_HARD_MAX and any(i.startswith("lost:") for i in got) and got[-1] == f"{DAY}:fail:k69"
    assert sum(1 for i in got if i.startswith("lost:")) == 1


def test_a_long_outage_of_telegram_with_a_halt_in_the_middle_loses_neither_the_start_nor_the_halt(hw):
    desk, main, clock = hw.started(answer=ALL_HOLD, names=TWELVE + ["BTCUSDT"])
    j = desk._journal
    held = []
    sizes = []
    for n in range(72):
        day, hh = (DAY, 14 + n) if 14 + n < 24 else (f"2026-12-{17 + (14 + n - 24) // 24}", (14 + n) % 24)
        buy = TWELVE[n % 12]
        sell = held.pop(0) if len(held) >= 3 else None
        main.llm.answer = answer_for(buy=[buy] if buy not in held else [], sell=[sell] if sell else [], names=TWELVE)
        if n == 30:
            j.set("cash", 100.0)                            # the account falls through the floor: halt
        if n == 33:
            j.set("cash", 5000.0)
            desk.request_resume()
        hour(desk, clock, day, hh, 3)
        sizes.append(len(desk.pending_messages()))
        held = [s for s in held if s in j.positions()]
        if buy in j.positions() and buy not in held:
            held.append(buy)
    got = ids(desk)
    assert max(sizes) <= ai.AI_OUTBOX_HARD_MAX
    assert "start" in got and "halt:1" in got and "resume:1" in got
