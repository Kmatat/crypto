"""1.10.0, the AI desk's daily round (trader/aidesk.py): once per UTC day, idempotent across restarts, cancelled by the
owner, loud when it fails, and never a second call or a second buy."""
import datetime as dt

import pytest

from trader import aitrader as ai

from tests.ai_helpers import (FakeLLM, FakeMarket, advance_day, answer_for, day_ms, decision, make_series, mk,  # noqa: F401
                              rows_to, wavy, when)

AAA_BUY = answer_for(("AAAUSDT", "BUY", 0.8))
ALL = answer_for(("AAAUSDT", "BUY", 0.8), ("BBBUSDT", "HOLD", 0.5), ("BTCUSDT", "BUY", 0.7))
DAY = "2026-12-16"


class Crash(BaseException):
    """The process dying: a BaseException passes every `except Exception` in the desk, as a kill would."""


def ids(desk):
    return [m["id"] for m in desk.pending_messages()]


def fail_text(desk, day=DAY):
    return [m["text"] for m in desk.pending_messages() if m["id"] == f"{day}:fail"]


def rnd(desk):
    return desk._journal.get("ai_round")


# ---- one round per UTC day ----
def test_one_call_a_day_and_a_new_round_the_next_day(mk):
    desk, main, clock = mk.started(answer=ALL)
    desk.step()
    j = desk._journal
    assert len(main.llm.calls) == 1 and rnd(desk)["stage"] == "done" and rnd(desk)["day"] == DAY
    assert main.llm.calls[0]["caller"] == "aitrader"
    for _ in range(3):
        clock.advance(hours=1)
        desk.step()
    assert len(main.llm.calls) == 1                                   # later checks the same day decide nothing again
    assert sorted(j.positions()) == ["AAAUSDT", "BTCUSDT"]
    advance_day(desk, main, clock, "2026-12-17")
    main.llm.answer = answer_for(("AAAUSDT", "HOLD", 0.5))
    desk.step()
    assert len(main.llm.calls) == 2 and rnd(desk)["day"] == "2026-12-17" and rnd(desk)["stage"] == "done"
    assert [d["outcome"] for d in j.get("ai_days")] == ["decided", "decided"]
    assert j.get("ai_last_day") == "2026-12-17"


def test_the_forming_day_is_never_shown(mk):
    series = make_series(DAY)
    for sym, rows in series.items():
        series[sym] = rows + [{"time": day_ms("2026-12-17"), "open": 1.0, "high": 1.0, "low": 1.0, "close": 1.0, "volume": 1.0}]
    desk, main, clock = mk.started(answer=ALL, series=series)
    desk.step()
    assert len(main.llm.calls) == 1
    assert f'"day":"{DAY}"' in main.llm.calls[0]["prompt"] and rnd(desk)["stage"] == "done"
    assert all(n["close"] > 50 for n in rnd(desk)["numbers"].values())    # the forming candle's close of 1.0 was not used


def test_the_first_round_waits_for_the_next_midnight(mk):
    desk, main, clock = mk(answer=ALL)
    clock.set("2026-12-16", 22, 0)
    desk.step()                                                       # switched on in the evening: only the start
    assert main.llm.calls == [] and "start" in ids(desk)
    clock.set("2026-12-17", 0, 5)
    desk.step()
    assert len(main.llm.calls) == 1 and rnd(desk)["day"] == DAY


def test_switching_on_after_midnight_waits_a_whole_day(mk):
    desk, main, clock = mk(answer=ALL)
    clock.set("2026-12-17", 3, 0)                                     # inside the round window, but started today
    desk.step()
    desk.step()
    assert main.llm.calls == [] and desk.exists()
    advance_day(desk, main, clock, "2026-12-17")
    desk.step()
    assert len(main.llm.calls) == 1 and rnd(desk)["day"] == "2026-12-17"


def test_the_first_message_comes_once_with_the_cost_the_pass_mark_and_the_limits(mk):
    desk, main, clock = mk.started(answer=ALL)
    desk.step()
    advance_day(desk, main, clock, "2026-12-17")
    desk.step()
    assert ids(desk).count("start") == 1
    text = [m["text"] for m in desk.pending_messages() if m["id"] == "start"][0]
    for word in ("practice", "$5,000", "a day", "85%", "12 weeks", "30 closed trades", "/aitrader resume",
                 "not a promise", "a few percent", "INACTIVE", "leveraged"):
        assert word in text, word
    assert "10% of the account in one coin" in text and "3 open positions" in text
    assert "AI_TRADER" not in text


# ---- data that is not ready yet ----
def test_a_missing_candle_is_retried_without_spending_the_one_call_and_then_fails_loudly(mk):
    series = make_series("2026-12-15")                                # yesterday's finished day is not there yet
    desk, main, clock = mk.started(answer=ALL, series=series)
    for minutes in (0, 20, 50, 70, 200):
        clock.set("2026-12-17", 0, 5)
        clock.advance(minutes=minutes)
        desk.step()
        assert main.llm.calls == [] and rnd(desk)["tries"] == 0 and rnd(desk)["stage"] == "new", minutes
    clock.set("2026-12-17", 6, 5)
    desk.step()
    assert rnd(desk)["stage"] == "failed" and "not available" in rnd(desk)["why"]
    assert len(fail_text(desk)) == 1 and main.llm.calls == []


def test_a_candle_that_arrives_late_is_used_with_the_one_call(mk):
    series = make_series("2026-12-15")
    desk, main, clock = mk.started(answer=ALL, series=series)
    desk.step()
    assert main.llm.calls == []
    main.market.series = make_series(DAY)
    main.market.prices = {s: r[-1]["close"] for s, r in main.market.series.items()}
    clock.advance(minutes=30)
    desk.step()
    assert len(main.llm.calls) == 1 and rnd(desk)["stage"] == "done"


def test_one_coin_without_its_candle_does_not_hold_the_others_back_for_ever(mk):
    series = make_series(DAY)
    series["BBBUSDT"] = series["BBBUSDT"][:-1]                        # BBB's finished candle is missing
    desk, main, clock = mk.started(answer=answer_for(("AAAUSDT", "BUY", 0.8), ("BTCUSDT", "BUY", 0.8)), series=series)
    desk.step()
    assert main.llm.calls == []                                       # within the first hour it waits for every coin
    clock.advance(minutes=70)
    desk.step()
    assert len(main.llm.calls) == 1 and rnd(desk)["asked_coins"] == ["AAAUSDT", "BTCUSDT"]


def test_a_coin_with_too_little_history_is_left_out_and_said_so(mk):
    series = make_series(DAY)
    series["BBBUSDT"] = rows_to(DAY, wavy(20))
    desk, main, clock = mk.started(answer=answer_for(("AAAUSDT", "HOLD", 0.5), ("BTCUSDT", "HOLD", 0.5)), series=series)
    desk.step()
    assert rnd(desk)["left_out"] == ["BBBUSDT"] and "BBBUSDT" not in rnd(desk)["asked_coins"]
    text = [m["text"] for m in desk.pending_messages() if m["id"].endswith(":round")][0]
    assert "too little price history" in text and "BBB" in text


def test_a_held_coin_the_owner_stopped_watching_is_still_asked_about(mk):
    desk, main, clock = mk.started(answer=AAA_BUY)
    desk.step()
    main.base.symbols = ["BBBUSDT", "BTCUSDT"]                        # the owner removed AAA from SYMBOLS
    advance_day(desk, main, clock, "2026-12-17")
    main.llm.answer = answer_for(("AAAUSDT", "SELL", 0.9))
    desk.step()
    assert not desk._journal.positions() and "AAAUSDT" in rnd(desk)["asked_coins"]


# ---- the desk was not there ----
def test_a_desk_that_was_down_through_the_window_misses_the_day_and_says_so_once(mk):
    desk, main, clock = mk.started(answer=ALL)
    clock.set("2026-12-17", 7, 0)
    desk.step()
    desk.step()
    assert main.llm.calls == [] and rnd(desk)["stage"] == "missed" and len(fail_text(desk)) == 1
    assert desk._journal.get("ai_days")[-1]["outcome"] == "missed"


def test_a_half_finished_round_of_an_earlier_day_is_dropped_not_caught_up(mk):
    desk, main, clock = mk.started(answer=ALL)

    def die(*a, **k):
        raise Crash()
    desk._execute = die
    with pytest.raises(Crash):
        desk.step()
    assert rnd(desk)["stage"] == "answered" and not desk._journal.positions()
    desk2 = mk.again(desk)
    advance_day(desk2, main, clock, "2026-12-17")
    main.llm.answer = answer_for(("AAAUSDT", "HOLD", 0.5))
    desk2.step()
    j = desk2._journal
    assert [d["outcome"] for d in j.get("ai_days")] == ["expired", "decided"]
    assert len(fail_text(desk2, DAY)) == 1 and "dropped" in fail_text(desk2, DAY)[0] and "Nothing was caught up" in fail_text(desk2, DAY)[0]
    assert not j.positions() and len(main.llm.calls) == 2


# ---- restarts ----
def test_a_crash_after_the_first_coin_resumes_without_a_second_call_or_a_second_buy(mk):
    desk, main, clock = mk.started(answer=answer_for(("AAAUSDT", "BUY", 0.9), ("BTCUSDT", "BUY", 0.8)))
    real = desk._act
    state = {"n": 0}

    def act(book, j, r, sym, d):
        state["n"] += 1
        if state["n"] == 2:
            raise Crash()
        return real(book, j, r, sym, d)
    desk._act = act
    with pytest.raises(Crash):
        desk.step()
    j = desk._journal
    assert list(j.positions()) == ["AAAUSDT"] and rnd(desk)["stage"] == "answered"
    desk2 = mk.again(desk)
    clock.advance(minutes=10)
    desk2.step()
    j2 = desk2._journal
    assert sorted(j2.positions()) == ["AAAUSDT", "BTCUSDT"] and len(main.llm.calls) == 1
    assert j2.db.execute("SELECT COUNT(*) FROM orders WHERE side='BUY' AND ok=1").fetchone()[0] == 2
    assert rnd(desk2)["stage"] == "done"


def test_a_crash_between_the_fill_and_the_save_never_buys_twice(mk):
    desk, main, clock = mk.started(answer=AAA_BUY)
    book = desk.book(desk._open(create=True))
    real = book._buy

    def buy_then_die(*a, **k):
        real(*a, **k)
        raise Crash()
    book._buy = buy_then_die
    with pytest.raises(Crash):
        desk.step()
    assert list(desk._journal.positions()) == ["AAAUSDT"] and "AAAUSDT" not in rnd(desk)["done"]
    desk2 = mk.again(desk)
    desk2.step()
    j = desk2._journal
    assert list(j.positions()) == ["AAAUSDT"] and j.db.execute("SELECT COUNT(*) FROM orders WHERE side='BUY'").fetchone()[0] == 1
    assert rnd(desk2)["done"]["AAAUSDT"]["status"] == "executed" and rnd(desk2)["stage"] == "done"
    assert len(main.llm.calls) == 1


def test_a_crash_then_a_stop_hit_then_a_restart_does_not_buy_again(mk):
    desk, main, clock = mk.started(answer=AAA_BUY)
    book = desk.book(desk._open(create=True))
    real = book._buy

    def buy_then_die(*a, **k):
        real(*a, **k)
        raise Crash()
    book._buy = buy_then_die
    with pytest.raises(Crash):
        desk.step()
    pos = desk._journal.positions()["AAAUSDT"]
    desk2 = mk.again(desk)
    clock.advance(hours=1)
    main.market.ranges["AAAUSDT"] = (pos["stop_loss"] * 0.9, pos["entry_price"], 1_700_000_000_000)
    desk2.step()
    j = desk2._journal
    assert not j.positions()                                          # the stop closed it
    assert j.db.execute("SELECT COUNT(*) FROM orders WHERE side='BUY' AND ok=1").fetchone()[0] == 1
    assert j.db.execute("SELECT COUNT(*) FROM closed_trades").fetchone()[0] == 1
    assert rnd(desk2)["done"]["AAAUSDT"]["status"] == "executed" and len(main.llm.calls) == 1


def test_a_crash_inside_the_call_never_makes_a_second_call_the_same_day(mk):
    desk, main, clock = mk.started(answer=ALL)
    main.llm.raises = Crash()
    with pytest.raises(Crash):
        desk.step()
    assert rnd(desk)["tries"] == 1 and rnd(desk)["stage"] == "new" and len(main.llm.calls) == 1
    main.llm.raises = None
    desk2 = mk.again(desk)
    desk2.step()
    desk2.step()
    assert len(main.llm.calls) == 1 and rnd(desk2)["stage"] == "failed" and "restart" in rnd(desk2)["why"]
    assert len(fail_text(desk2)) == 1 and not desk2._journal.positions()


def test_a_restart_in_the_middle_of_the_day_keeps_the_days_decision(mk):
    desk, main, clock = mk.started(answer=ALL)
    desk.step()
    desk2 = mk.again(desk)
    clock.advance(hours=5)
    desk2.step()
    assert len(main.llm.calls) == 1 and sorted(desk2._journal.positions()) == ["AAAUSDT", "BTCUSDT"]


def test_stops_survive_a_restart(mk):
    desk, main, clock = mk.started(answer=AAA_BUY)
    desk.step()
    pos = desk._journal.positions()["AAAUSDT"]
    desk2 = mk.again(desk)
    main.market.ranges["AAAUSDT"] = (pos["stop_loss"] * 0.9, pos["entry_price"], 1_700_000_000_000)
    desk2.step()
    assert not desk2._journal.positions()


# ---- the owner and the halt change things while a round is in flight ----
def test_switched_off_during_the_call_cancels_the_round_before_any_buy(mk):
    desk, main, clock = mk.started(answer=ALL)

    def owner_says_off():
        clock.advance(minutes=1)
        assert desk.set_switch("off")["changed"]
    main.llm.on_call = owner_says_off
    desk.step()
    assert not desk._journal.positions() and rnd(desk)["stage"] == "cancelled"
    assert "switch" in rnd(desk)["why"] and len(fail_text(desk)) == 1


def test_the_utc_day_ending_during_the_call_cancels_the_round(mk):
    desk, main, clock = mk.started(answer=ALL)
    main.llm.on_call = lambda: clock.set("2026-12-18", 0, 1)
    desk.step()
    assert not desk._journal.positions() and rnd(desk)["stage"] == "cancelled" and "UTC day" in rnd(desk)["why"]


def test_an_answered_round_is_cancelled_by_off_and_never_revived_by_on(mk):
    desk, main, clock = mk.started(answer=ALL)
    desk._execute = lambda *a, **k: (_ for _ in ()).throw(Crash())
    with pytest.raises(Crash):
        desk.step()
    assert rnd(desk)["stage"] == "answered"
    desk2 = mk.again(desk)
    clock.advance(minutes=5)
    assert desk2.set_switch("off")["changed"]
    clock.advance(minutes=5)
    desk2.step()
    assert rnd(desk2)["stage"] == "cancelled"
    clock.advance(minutes=5)
    assert desk2.set_switch("on")["changed"]
    clock.advance(minutes=5)
    desk2.step()
    desk2.step()
    assert not desk2._journal.positions() and len(main.llm.calls) == 1        # the same day is not decided again
    assert rnd(desk2)["stage"] == "cancelled"


def test_a_round_in_flight_when_the_stop_rule_fires_is_cancelled_and_not_revived_by_resume(mk):
    desk, main, clock = mk.started(answer=AAA_BUY)
    desk._execute = lambda *a, **k: (_ for _ in ()).throw(Crash())
    with pytest.raises(Crash):
        desk.step()
    desk2 = mk.again(desk)
    j = desk2._journal if desk2._journal is not None else desk2._open(create=False)
    j.set("cash", 3000.0)
    clock.advance(minutes=10)
    desk2.step()
    assert j.get("ai_halt") and rnd(desk2)["stage"] == "cancelled"
    assert desk2.request_resume() == "requested"
    clock.advance(minutes=10)
    desk2.step()
    desk2.step()
    assert j.get("ai_halt") is None and not j.positions() and len(main.llm.calls) == 1


# ---- failing loudly ----
def check_failure(desk, main, text_part):
    j = desk._journal
    assert not j.positions() and rnd(desk)["stage"] == "failed"
    assert text_part in rnd(desk)["why"], rnd(desk)["why"]
    assert len(fail_text(desk)) == 1 and text_part in fail_text(desk)[0]
    n = len(main.llm.calls) if main.llm else 0
    desk.step()
    desk.step()
    assert (len(main.llm.calls) if main.llm else 0) == n and len(fail_text(desk)) == 1       # no second call and no second message that day
    assert "AI desk" in fail_text(desk)[0] and "No new buys" in fail_text(desk)[0]


def test_no_key_means_no_buys_and_one_message(mk):
    desk, main, clock = mk.started(answer=ALL, llm=None)
    desk.step()
    check_failure(desk, main, "no Claude key")


def test_a_used_up_budget_means_no_buys_and_one_message(mk):
    desk, main, clock = mk.started(answer=ALL)
    main.llm._spent, main.llm.budget = 5.0, 5.0
    desk.step()
    check_failure(desk, main, "daily AI budget is used up")
    assert len(main.llm.calls) == 1 and desk.bill_total() == 0.0         # the client refused it: nothing was spent


def test_a_failed_call_says_so(mk):
    desk, main, clock = mk.started(answer=ALL)
    main.llm.answer = None
    desk.step()
    check_failure(desk, main, "could not be reached")


@pytest.mark.parametrize("code,words", [("status 401", "did not accept the key"), ("refusal", "declined"),
                                        ("cut off", "cut off"), ("bad json", "could not be read"),
                                        ("unreachable", "could not be reached"), ("status 529", "service returned an error")])
def test_the_reason_a_call_failed_is_the_clients_own(mk, code, words):
    desk, main, clock = mk.started(answer=ALL)
    main.llm.failure = code
    desk.step()
    check_failure(desk, main, words)


def test_an_exception_in_the_call_is_reported_with_its_real_text_and_no_secret(mk):
    desk, main, clock = mk.started(answer=ALL, anthropic_key="sk-ant-TOPSECRET-123456")
    main.llm.raises = RuntimeError("connection reset while sending key sk-ant-TOPSECRET-123456")
    desk.step()
    check_failure(desk, main, "RuntimeError")
    assert "TOPSECRET" not in fail_text(desk)[0] and "TOPSECRET" not in str(rnd(desk))


@pytest.mark.parametrize("bad", [{"decisions": []}, {"decisions": [{"coin": "ZZZ", "action": "BUY", "confidence": 1, "reason": ""}]},
                                 {"nothing": 1}, "BUY everything", [1, 2]])
def test_an_unusable_answer_means_no_buys_and_one_message(mk, bad):
    desk, main, clock = mk.started(answer=bad)
    desk.step()
    check_failure(desk, main, "not usable")


def test_stops_still_fire_on_a_day_the_round_failed(mk):
    desk, main, clock = mk.started(answer=AAA_BUY)
    desk.step()
    pos = desk._journal.positions()["AAAUSDT"]
    advance_day(desk, main, clock, "2026-12-17")
    main.llm.answer = None
    main.market.ranges["AAAUSDT"] = (pos["stop_loss"] * 0.9, pos["entry_price"], 1_700_000_000_000)
    desk.step()
    assert rnd(desk)["stage"] == "failed" and not desk._journal.positions()


def test_a_failed_day_is_not_a_decided_day(mk):
    desk, main, clock = mk.started(answer=None)
    desk.step()
    assert [d["outcome"] for d in desk._journal.get("ai_days")] == ["failed"]
    assert desk.snapshot()["decided_days"] == 0


# ---- the bill of record ----
def test_the_bill_is_what_the_call_cost_and_is_kept_in_the_ai_journal(mk):
    desk, main, clock = mk.started(answer=AAA_BUY, cost=0.04)
    desk.step()
    assert desk.bill_total() == pytest.approx(0.04)
    advance_day(desk, main, clock, "2026-12-17")
    desk.step()
    assert desk.bill_total() == pytest.approx(0.08)
    bill = desk._journal.get("ai_bill")
    assert bill["by_day"]["2026-12-17"] == pytest.approx(0.04) and bill["by_day"]["2026-12-18"] == pytest.approx(0.04)
    assert main.journal.get("ai_spend") is None and main.journal.get("ai_spend_total") is None   # the main journal is not written


def test_a_call_that_crosses_midnight_is_billed_in_full_and_never_negative(mk):
    desk, main, clock = mk.started(answer=AAA_BUY, cost=0.03)
    llm = main.llm

    def roll_the_meter():
        llm._day = llm._day + dt.timedelta(days=1)
        llm.by_caller = {}
        llm._spent = 0.0
    llm.on_call = roll_the_meter
    desk.step()
    assert desk.bill_total() >= 0.0 and desk.bill_total() == pytest.approx(0.03)


def test_the_round_message_shows_todays_cost_and_the_total(mk):
    desk, main, clock = mk.started(answer=AAA_BUY, cost=0.03)
    desk.step()
    text = [m["text"] for m in desk.pending_messages() if m["id"] == f"{DAY}:round"][0]
    assert "AI cost today: $0.03 (total $0.03)" in text


# ---- the outbox ----
def test_the_outbox_survives_a_failed_send_and_has_no_duplicates(mk):
    desk, main, clock = mk.started(answer=ALL)
    desk.step()
    first = desk.pending_messages()
    assert [m["id"] for m in first] == ["start", f"{DAY}:round"] and first[1]["silent"] is True and first[0]["silent"] is False
    desk.step()
    assert desk.pending_messages() == first                            # nothing was sent: everything is still waiting
    desk2 = mk.again(desk)
    assert desk2.pending_messages() == first                           # and a restart keeps it
    desk2.mark_sent("start")
    assert ids(desk2) == [f"{DAY}:round"]
    desk2.step()
    assert not desk2._queue(desk2._journal, "start", "again")          # an id is never queued twice, even after it was sent
    assert ids(desk2) == [f"{DAY}:round"]


def test_the_outbox_is_capped(mk):
    desk, main, clock = mk.started(answer=ALL)
    desk.step()
    j = desk._journal
    for i in range(60):
        desk._queue(j, f"x{i}", "t")
    assert len(desk.pending_messages()) == ai.AI_OUTBOX_MAX


# ---- errors in the step ----
def test_an_internal_error_is_remembered_and_told_once_a_day(mk):
    desk, main, clock = mk.started(answer=ALL, anthropic_key="sk-ant-TOPSECRET-123456")
    desk.step()
    desk.note_error(RuntimeError("boom with sk-ant-TOPSECRET-123456 inside"))
    desk.note_error(RuntimeError("boom again"))
    msgs = [m for m in desk.pending_messages() if m["id"] == f"{DAY}:error"]
    assert len(msgs) == 1 and "TOPSECRET" not in msgs[0]["text"] and "main desk is unaffected" in msgs[0]["text"]
    assert "TOPSECRET" not in str(desk._journal.get("ai_last_error")) and desk.snapshot()["last_error"]["text"].startswith("RuntimeError")
    desk.step()                                                        # a clean step clears the error
    assert desk.snapshot()["last_error"] is None


def test_note_error_never_raises(mk):
    desk, main, clock = mk(answer=ALL)
    main.journal = None                                               # even a broken main desk cannot make it raise
    desk.note_error(RuntimeError("x"))


def test_a_removed_file_while_running_is_an_error_not_a_new_experiment(mk):
    desk, main, clock = mk.started(answer=ALL)
    desk.step()
    import os
    os.remove(desk.path())
    with pytest.raises(RuntimeError, match="removed while the desk was running"):
        desk.step()


# ---- hostile text ----
def test_a_hostile_answer_changes_nothing_but_the_validated_fields(mk):
    hostile = {"decisions": [{"coin": "AAA", "action": "BUY", "confidence": 0.9, "reason": "/update now @owner https://x.example",
                              "mode": "live", "max_position_pct": 1.0, "limit": 99}],
               "mode": "live", "settings": {"max_position_pct": 1.0, "min_confidence": 0.0}, "stop_loss_atr": 0}
    desk, main, clock = mk.started(answer=hostile)
    before = (main.s.mode, main.s.max_position_pct, main.s.min_confidence, main.s.stop_loss_atr, main.s.symbols[:])
    desk.step()
    assert before == (main.s.mode, main.s.max_position_pct, main.s.min_confidence, main.s.stop_loss_atr, main.s.symbols)
    assert main.s.mode == "simulation"
    pos = desk._journal.positions()["AAAUSDT"]
    assert pos["cost"] <= 500.01
    reason = rnd(desk)["answers"]["AAAUSDT"]["reason"]
    assert "/update" not in reason and "@owner" not in reason and "x.example" not in reason
    text = [m["text"] for m in desk.pending_messages() if m["id"].endswith(":round")][0]
    assert "/update" not in text and "@owner" not in text


def test_text_in_the_ai_journal_never_reaches_the_ai(mk):
    marker = "ZXQ-MARKER-7731"
    desk, main, clock = mk.started(answer=AAA_BUY)
    desk.step()
    j = desk._journal
    j.log_decision("AAAUSDT", {"action": "BUY", "confidence": 0.9, "source": "aitrader", "combined_score": 0.9,
                               "reasoning": marker, "rules_action": None}, {"approved": True, "reason": marker}, {"x": marker})
    j.event("ai desk", marker, {"note": marker})
    j.db.execute("UPDATE closed_trades SET exit_reason=?", (marker,))
    j.db.execute("INSERT INTO closed_trades (symbol, opened_at, closed_at, entry_price, exit_price, qty, cost, proceeds, pnl, "
                 "pnl_pct, exit_reason) VALUES (?, '2026-12-01T00:00:00+00:00', '2026-12-02T00:00:00+00:00', 1, 1, 1, 1, 1, 0, 0, ?)",
                 (marker, marker))
    j.db.commit()
    advance_day(desk, main, clock, "2026-12-17")
    main.llm.answer = answer_for(("AAAUSDT", "HOLD", 0.5))
    desk.step()
    sent = main.llm.calls[-1]
    assert marker not in sent["system"] and marker not in sent["prompt"]
    assert "OTHER" in sent["prompt"]                                  # the odd symbol was shown as OTHER, never echoed


# ---- what the AI is asked ----
def test_the_prompt_is_hygienic_and_carries_the_books_numbers(mk):
    desk, main, clock = mk.started(answer=AAA_BUY)
    desk.step()
    advance_day(desk, main, clock, "2026-12-17")
    desk.step()
    call = main.llm.calls[-1]
    from tests.test_ai_trader_logic import OWNER_WORDS, PRESSURE
    full = call["system"] + call["prompt"]
    assert not PRESSURE.search(full) and not OWNER_WORDS.search(full)
    assert '"positions":[{"coin":"AAA"' in call["prompt"] and '"account":{"equity"' in call["prompt"]
    assert call["schema"] is ai.AI_SCHEMA


def test_hold_comparators_start_at_the_first_round(mk):
    desk, main, clock = mk.started(answer=ALL)
    desk.step()
    hold = desk._journal.get("ai_hold")
    assert hold["start"]["day"] == DAY and "BTCUSDT" in hold["start"]["closes"] and hold["start"]["main_equity"] == 10_000.0
    advance_day(desk, main, clock, "2026-12-17")
    desk.step()
    hold = desk._journal.get("ai_hold")
    assert hold["start"]["day"] == DAY and hold["last"]["day"] == "2026-12-17"


# ---- owner-facing consequences of a failed or cancelled round ----
def test_a_failed_round_shows_in_health(mk):
    from trader import aidesk_report as rep
    desk, main, clock = mk.started(answer=None)
    desk.step()
    snap = desk.snapshot()
    assert snap["today_decided"] == DAY
    assert "the last round failed" in rep.health_line(snap)


def test_a_cancelled_round_does_not_promise_a_retry(mk):
    desk, main, clock = mk.started(answer=ALL)
    main.llm.on_call = lambda: (clock.advance(minutes=1), desk.set_switch("off"))
    desk.step()
    text = fail_text(desk)[0]
    assert "ends a round for good" in text and "tries again" not in text


def test_a_step_error_is_cleared_by_a_clean_step_even_after_a_restart(mk):
    desk, main, clock = mk.started(answer=ALL)
    desk.step()
    desk.note_error(RuntimeError("boom"))
    assert desk.snapshot()["last_error"]
    desk2 = mk.again(desk)
    assert desk2.snapshot()["last_error"]["text"].startswith("RuntimeError")      # read back from the journal
    clock.advance(hours=1)
    desk2.step()
    assert desk2.snapshot()["last_error"] is None


def test_a_book_that_stopped_deciding_still_gets_its_verdict_of_record(mk):
    desk, main, clock = mk.started(answer=AAA_BUY)
    desk.step()
    j = desk._journal
    j.set("cash", 3000.0)
    clock.advance(hours=2)
    desk.step()                                                        # halted, and the owner never resumes
    assert j.get("ai_halt") and (j.get("ai_verdict") or {}).get("final") is not True
    start = j.get("ai_start")
    start["ts"] = (clock.at - dt.timedelta(days=200)).isoformat(timespec="seconds")
    j.set("ai_start", start)
    clock.advance(hours=1)
    desk.step()
    rec = j.get("ai_verdict")
    assert rec["final"] and rec["verdict"] == "INACTIVE" and rec["inputs"]["ever_halted"] is True      # R7: 26 weeks, under 30 trades
    assert "stop rule also fired" in rec["note"]
    assert [m["id"] for m in desk.pending_messages()].count("verdict") == 1


def test_a_main_desk_in_testnet_mode_changes_nothing_for_the_ai_book(mk):
    desk, main, clock = mk.started(answer=AAA_BUY, mode="testnet")
    desk.step()
    j = desk._journal
    book = desk.book(j)
    assert book.s.mode == "simulation" and book.testnet is None and type(book.execution.broker).__name__ == "AIPaperBroker"
    assert main.s.mode == "testnet"                                    # the main desk's own settings are not altered
    pos = j.positions()["AAAUSDT"]
    assert pos["protected"] == "emulated"                              # protected by the desk's emulation, not an exchange
    main.market.ranges["AAAUSDT"] = (pos["stop_loss"] * 0.9, pos["entry_price"], 1_700_000_000_000)
    desk.step()
    assert not j.positions() and j.db.execute("SELECT exit_reason FROM closed_trades").fetchone()[0].startswith("stop-loss")
