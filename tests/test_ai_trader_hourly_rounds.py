"""1.11.0, the AI desk's HOURLY round (trader/aidesk.py): one decision per UTC hour on finished candles, idempotent across
restarts, never a second call or a second buy for an hour, never caught up, and the rhythm of an experiment is frozen when it
starts."""
import copy
import json

import pytest

from tests import ai_helpers as H
from tests import golden_default_off as golden
from tests.ai_hourly import (ALL_HOLD, BUY_AAA, SELL_AAA, at, build, hour, hw, ids, letters, rnd, texts)  # noqa: F401
from trader import aitrader as ai
from trader.aidesk import AIDesk
from trader.journal import Journal

DAY = "2026-12-16"


class Crash(BaseException):
    """The process dying: a BaseException passes every `except Exception` in the desk, as a kill would."""


# ---- when a round runs ----
def test_the_first_round_is_the_first_full_hour_after_the_start_and_waits_a_minute(hw):
    desk, main, clock = hw(answer=ALL_HOLD)
    desk.step()                                             # 13:20: the experiment starts, in hour 13
    assert desk.cadence(desk._journal) == "hourly" and ids(desk) == ["start"]
    for hh, mm, ss in ((13, 21, 0), (13, 50, 0), (13, 59, 59), (14, 0, 0), (14, 0, 30), (14, 0, 59)):
        clock.go(DAY, hh, mm, ss)
        desk.step()
        assert not main.llm.calls, (hh, mm, ss)             # hour 13 is the start hour: never; hour 14 waits until 14:01:00
    clock.go(DAY, 14, 1, 0)
    desk.step()
    assert len(main.llm.calls) == 1 and rnd(desk)["stage"] == "done" and letters(desk)[14] == "D"
    assert letters(desk)[13] == "-"                          # the start hour holds no round and is not an hour 'not run'


def test_one_call_an_hour_whatever_the_number_of_checks(hw):
    desk, main, clock = hw.started(answer=ALL_HOLD)
    for minute in (3, 4, 18, 33, 44, 59):
        clock.go(DAY, 14, minute)
        desk.step()
    assert len(main.llm.calls) == 1
    hour(desk, clock, DAY, 15, 1)
    hour(desk, clock, DAY, 16, 30, steps=5)
    assert len(main.llm.calls) == 3 and letters(desk)[14:17] == "DDD"


def test_the_one_call_is_made_with_the_hourly_limits(hw):
    desk, main, clock = hw.started(answer=ALL_HOLD)
    desk.step()
    call = main.llm.calls[0]
    assert call["caller"] == "aitrader" and call["effort"] == "medium"
    assert call["timeout"] == 90 and call["connect_timeout"] == 10 and call["retries"] == 0 and call["max_tokens"] == 6000
    assert call["timeout"] == ai.AI_CALL_TIMEOUT_S and call["max_tokens"] == ai.AI_HOURLY_MAX_TOKENS


def test_a_check_after_45_minutes_past_misses_the_hour_and_says_so_once_a_day(hw):
    desk, main, clock = hw.started(first="14:46", answer=ALL_HOLD)
    desk.step()
    assert not main.llm.calls and letters(desk)[14] == "M" and rnd(desk)["stage"] == "missed"
    assert ids(desk).count(f"{DAY}:fail:gap") == 1
    hour(desk, clock, DAY, 15, 47)                          # a second missed hour the same day: in the ledger, not a second message
    assert letters(desk)[15] == "M" and ids(desk).count(f"{DAY}:fail:gap") == 1
    hour(desk, clock, DAY, 16, 3)                           # and the next hour is a normal round again
    assert len(main.llm.calls) == 1 and letters(desk)[16] == "D"


def test_the_last_start_minute_is_44_and_a_call_is_never_started_at_45(hw):
    desk, main, clock = hw.started(first="14:44", answer=ALL_HOLD)
    desk.step()
    assert len(main.llm.calls) == 1 and letters(desk)[14] == "D"
    hour(desk, clock, DAY, 15, 45)
    assert len(main.llm.calls) == 1 and letters(desk)[15] == "M"


def test_a_desk_that_was_down_marks_every_hour_it_missed_and_catches_nothing_up(hw):
    desk, main, clock = hw.started(answer=ALL_HOLD)
    desk.step()
    clock.go("2026-12-17", 0, 30)                           # down from 15:00 to 00:30: nine whole hours and part of the tenth
    desk.step()
    assert letters(desk, DAY) == "-" * 14 + "D" + "M" * 9
    assert letters(desk, "2026-12-17")[0] == "D" and len(main.llm.calls) == 2
    assert ids(desk).count("2026-12-17:fail:gap") == 1 and not any(i.startswith(f"{DAY}:fail") for i in ids(desk))
    assert "9 hours" in [t for t in texts(desk) if "did not decide" in t][0]


def test_ten_hours_of_no_checks_make_ten_missed_letters(hw):
    desk, main, clock = hw.started(answer=ALL_HOLD)
    desk.step()
    clock.go("2026-12-17", 1, 30)                           # down from 15:00 to 01:30: ten whole hours (15..23 and 00)
    desk.step()
    assert letters(desk, DAY)[15:] == "M" * 9 and letters(desk, "2026-12-17")[:2] == "MD"
    assert len(main.llm.calls) == 2


def test_a_clock_that_steps_back_never_decides_an_hour_twice(hw):
    desk, main, clock = hw.started(answer=ALL_HOLD)
    desk.step()
    hour(desk, clock, DAY, 15, 5)
    assert len(main.llm.calls) == 2
    clock.go(DAY, 14, 30)                                   # the clock jumps back an hour
    desk.step()
    clock.go(DAY, 15, 10)
    desk.step()
    assert len(main.llm.calls) == 2 and letters(desk)[14:16] == "DD"


def test_a_clock_that_steps_back_cannot_give_a_later_hour_a_second_call(hw):
    """Review R1-N-5. A round of hour 15 whose call was started and lost to a crash, then the clock reads an earlier hour and
    comes back: the later hour's round is left alone (it is no longer expired with a lost hour, see the next test), and the
    one call that was made is the only one: the round's record says so and the desk does not make another."""
    desk, main, clock = hw.started(answer=ALL_HOLD)
    desk.step()
    clock.go(DAY, 15, 3)

    def die():
        raise Crash()
    main.llm.on_call = die
    with pytest.raises(Crash):
        desk.step()                                         # the call for hour 15 was made, the process died with it
    main.llm.on_call = None
    calls = len(main.llm.calls)                             # includes the call that was made for hour 15
    assert rnd(desk)["key"] == f"{DAY}T15" and rnd(desk)["tries"] == 1 and letters(desk)[15] == "-"
    desk = hw.again(desk)
    clock.go(DAY, 14, 50)                                   # the clock steps back into hour 14 (already lettered)
    desk.step()
    assert rnd(desk)["key"] == f"{DAY}T15" and rnd(desk)["tries"] == 1      # the later hour's record was not touched
    clock.go(DAY, 15, 10)                                   # and returns to hour 15
    desk.step()
    desk.step()
    assert len(main.llm.calls) == calls                      # no second call for hour 15, whatever the order of the clock
    assert letters(desk)[15] == "F" and rnd(desk)["kind"] == "call" and "restart" in rnd(desk)["why"]


def test_a_clock_that_steps_back_does_not_lose_the_hour_that_was_waiting_for_its_numbers(hw):
    """Review R1-N-5. A round of hour 15 that is waiting for a candle when the clock steps back used to be dropped (letter E,
    never decided); it now waits and is decided when the clock is back in its hour."""
    desk, main, clock = hw.started(answer=ALL_HOLD)
    desk.step()                                             # hour 14 decided at 14:03
    main.market.lag = {s: 1 for s in H.SYMBOLS}             # no finished candle at all yet in hour 15
    clock.go(DAY, 15, 3)
    desk.step()
    assert rnd(desk)["key"] == f"{DAY}T15" and rnd(desk)["stage"] == "new" and letters(desk)[15] == "-"
    clock.go(DAY, 14, 58)                                   # the clock steps back an hour
    desk.step()
    assert rnd(desk)["key"] == f"{DAY}T15" and rnd(desk)["stage"] == "new" and letters(desk)[14:16] == "D-"
    main.market.lag = {}
    calls = len(main.llm.calls)
    clock.go(DAY, 15, 8)
    desk.step()
    assert letters(desk)[14:16] == "DD" and len(main.llm.calls) == calls + 1 and "E" not in letters(desk)


def test_a_round_that_was_waiting_for_numbers_when_its_hour_ended_is_dropped_and_the_new_hour_runs(hw):
    desk, main, clock = hw.started(answer=ALL_HOLD)
    main.market.lag = {s: 1 for s in H.SYMBOLS}             # no finished candle at all in hour 14
    for minute in (3, 20, 40):
        clock.go(DAY, 14, minute)
        desk.step()
    assert not main.llm.calls and rnd(desk)["stage"] == "new" and letters(desk)[14] == "-"
    main.market.lag = {}
    hour(desk, clock, DAY, 15, 3)
    assert letters(desk)[14] == "E" and letters(desk)[15] == "D" and len(main.llm.calls) == 1
    assert ids(desk).count(f"{DAY}:fail:gap") == 1


# ---- the numbers are not ready ----
def test_a_coins_newest_candle_is_waited_for_for_ten_minutes_then_the_coin_is_left_out(hw):
    desk, main, clock = hw.started(first="14:02", answer=ALL_HOLD)
    main.market.lag = {"AAAUSDT": 1}
    for minute in (2, 5, 9):
        clock.go(DAY, 14, minute)
        desk.step()
    assert not main.llm.calls                               # still waiting for AAA's candle
    clock.go(DAY, 14, 10)
    desk.step()
    assert len(main.llm.calls) == 1
    prompt = main.llm.calls[0]["prompt"]
    assert '"AAA"' not in prompt and '"BBB"' in prompt and "AAAUSDT" in rnd(desk)["left_out"]


def test_a_candle_that_arrives_within_the_ten_minutes_is_used(hw):
    desk, main, clock = hw.started(first="14:02", answer=ALL_HOLD)
    main.market.lag = {"BBBUSDT": 1}
    clock.go(DAY, 14, 4)
    desk.step()
    assert not main.llm.calls
    main.market.lag = {}
    clock.go(DAY, 14, 6)
    desk.step()
    assert len(main.llm.calls) == 1 and '"BBB"' in main.llm.calls[0]["prompt"] and rnd(desk)["left_out"] == []


def test_a_round_whose_numbers_never_come_fails_at_45_with_a_data_message_and_no_call(hw):
    desk, main, clock = hw.started(first="14:02", answer=ALL_HOLD)
    main.market.lag = {s: 1 for s in H.SYMBOLS}
    for minute in (2, 12, 30, 44):
        clock.go(DAY, 14, minute)
        desk.step()
    assert not main.llm.calls and rnd(desk)["stage"] == "new"
    clock.go(DAY, 14, 46)
    desk.step()
    assert rnd(desk)["stage"] == "failed" and rnd(desk)["kind"] == "data" and letters(desk)[14] == "F" and not main.llm.calls
    assert ids(desk).count(f"{DAY}:fail:data") == 1


# ---- restarts ----
def test_a_restart_after_the_call_was_started_never_makes_a_second_call(hw):
    desk, main, clock = hw.started(answer=ALL_HOLD)

    def die():
        raise Crash()
    main.llm.on_call = die
    with pytest.raises(Crash):
        desk.step()
    assert rnd(desk)["tries"] == 1 and len(main.llm.calls) == 1
    main.llm.on_call = None
    desk2 = hw.again(desk)
    clock.go(DAY, 14, 20)
    desk2.step()
    assert len(main.llm.calls) == 1 and rnd(desk2)["stage"] == "failed" and letters(desk2)[14] == "F"
    assert rnd(desk2)["kind"] == "call" and "restart" in rnd(desk2)["why"]
    hour(desk2, clock, DAY, 15, 3)
    assert len(main.llm.calls) == 2 and letters(desk2)[15] == "D"


def test_a_restart_inside_the_hour_after_a_round_changes_nothing(hw):
    desk, main, clock = hw.started(answer=BUY_AAA)
    desk.step()
    positions, ledger = dict(desk._journal.positions()), letters(desk)
    desk2 = hw.again(desk)
    clock.go(DAY, 14, 40)
    desk2.step()
    assert len(main.llm.calls) == 1 and desk2._journal.positions().keys() == positions.keys() and letters(desk2) == ledger
    assert ids(desk2).count(f"{DAY}T14:round") == 1


def test_a_round_in_flight_is_cancelled_by_off_and_never_revived_by_on(hw):
    desk, main, clock = hw.started(answer=BUY_AAA)

    def owner_says_off():
        clock.advance(minutes=1)
        assert desk.set_switch("off")["changed"]
    main.llm.on_call = owner_says_off
    desk.step()
    assert not desk._journal.positions() and rnd(desk)["stage"] == "cancelled" and letters(desk)[14] == "C"
    main.llm.on_call = None
    desk.set_switch("on")
    clock.go(DAY, 14, 30)
    desk.step()
    assert len(main.llm.calls) == 1 and rnd(desk)["stage"] == "cancelled"        # the hour is over for good
    hour(desk, clock, DAY, 15, 3)
    assert len(main.llm.calls) == 2 and letters(desk)[15] == "D"


def test_the_hour_ending_during_the_call_cancels_the_round(hw):
    desk, main, clock = hw.started(first="14:44", answer=BUY_AAA)
    main.llm.on_call = lambda: clock.advance(minutes=20)       # the answer comes back in the next hour
    desk.step()
    assert rnd(desk)["stage"] == "cancelled" and not desk._journal.positions() and letters(desk)[14] == "C"
    assert "hour" in rnd(desk)["why"]


def test_a_stop_still_fires_in_an_hour_whose_round_failed(hw):
    desk, main, clock = hw.started(answer=BUY_AAA)
    desk.step()
    pos = desk._journal.positions()["AAAUSDT"]
    main.llm.answer = None
    main.market.ranges["AAAUSDT"] = (pos["stop_loss"] * 0.9, pos["entry_price"], 1_700_000_000_000)
    hour(desk, clock, DAY, 15, 3)
    assert rnd(desk)["stage"] == "failed" and not desk._journal.positions()


# ---- the rhythm of an experiment is frozen when it starts ----
def test_the_rhythm_is_stored_with_the_start_and_a_later_setting_changes_nothing(hw):
    desk, main, clock = hw.started(answer=ALL_HOLD)
    start = desk._journal.get("ai_start")
    assert start["cadence"] == "hourly" and start["constants"]["rebuy_cooldown_hours"] == 24
    assert start["constants"]["decided_day_min_rounds"] == 12 and start["constants"]["call_timeout_s"] == 90
    main.base.ai_trader_cadence = "daily"                   # the owner edits the setting afterwards
    desk.step()
    assert desk.cadence(desk._journal) == "hourly" and len(main.llm.calls) == 1
    hour(desk, clock, DAY, 15, 3)
    assert len(main.llm.calls) == 2


def test_a_daily_experiment_ignores_a_setting_that_says_hourly(hw):
    desk, main, clock = hw(cadence="daily", answer=ALL_HOLD, start="2026-12-15T22:00")
    desk.step()
    j = desk._journal
    assert j.get("ai_start")["cadence"] == "daily" and "rebuy_cooldown_hours" not in j.get("ai_start")["constants"]
    main.base.ai_trader_cadence = "hourly"
    for hh in (0, 1, 5, 9, 14):
        clock.go(DAY, hh, 5)
        desk.step()
    assert len(main.llm.calls) == 1                             # the daily rule: one call a day, never one an hour
    assert desk.cadence(j) == "daily" and j.get("ai_hours") is None and "hours" not in j.get("ai_days")[0]


@pytest.mark.parametrize("record", [{}, {"cadence": "weekly"}, {"cadence": None}, {"cadence": 7}])
def test_a_start_record_without_a_known_rhythm_is_a_daily_experiment(hw, record):
    desk, main, clock = hw.started(answer=ALL_HOLD)
    start = {k: v for k, v in desk._journal.get("ai_start").items() if k != "cadence"}
    desk._journal.set("ai_start", {**start, **record})
    assert desk.cadence(desk._journal) == "daily"


def test_with_no_start_record_the_setting_decides_and_it_defaults_to_hourly(hw):
    desk, main, clock = hw()
    assert desk.cadence(None) == "hourly"
    main.base.ai_trader_cadence = "daily"
    assert desk.cadence(None) == "daily"
    del main.base.ai_trader_cadence
    assert desk.cadence(None) == "hourly"
    main.base.ai_trader_cadence = "nonsense"
    assert desk.cadence(None) == "hourly"


# ---- state stays bounded ----
def test_the_hour_entries_and_the_day_record_stay_bounded(hw):
    desk, main, clock = hw.started(answer=ALL_HOLD)
    for h in range(14, 24):
        hour(desk, clock, DAY, h, 3)
    day = "2026-12-17"
    for h in range(0, 24):
        hour(desk, clock, day, h, 3)
    j = desk._journal
    assert len(j.get("ai_hours")) <= ai.AI_HOURS_KEEP and len(j.get("ai_days")) == 2
    assert len(json.dumps(j.get("ai_days"))) < 1500


# ---- a crash at every journal write of an hourly round ----
def one_round_with_a_crash(tmp_path, crash_at, then, answer):
    """Run the first hourly round, killing the process at its `crash_at`-th journal write; restart; carry on as `then` says."""
    with golden.frozen(at(DAY, 13, 20)) as wall:
        desk, main, clock = build(tmp_path, wall, answer=answer)
        desk.step()
        clock.go(DAY, 14, 3)
        real_set, n = Journal.set, {"n": 0}

        def dying(self, key, value):
            n["n"] += 1
            if n["n"] == crash_at:
                raise Crash()
            return real_set(self, key, value)
        Journal.set = dying
        crashed = False
        try:
            desk.step()
        except Crash:
            crashed = True
        finally:
            Journal.set = real_set
        stage = (desk._journal.get("ai_round") or {}).get("stage") if crashed else "done"
        desk.close()
        desk = AIDesk(main, clock=clock)
        if then == "next_hour":
            clock.go(DAY, 15, 4)
        elif then == "off":
            assert desk.set_switch("off")["changed"]
        for _ in range(3):
            desk.step()
            clock.advance(minutes=3)
        j = desk._journal
        out = {"stage_at_crash": stage, "calls": len(main.llm.calls), "ids": [m["id"] for m in desk.pending_messages()],
               "letters": letters(desk), "positions": list(j.positions()), "round": j.get("ai_round"),
               "buys": j.db.execute("SELECT COUNT(*) FROM orders WHERE side='BUY' AND ok=1").fetchone()[0],
               "cash": j.cash, "held_cost": sum(p["cost"] for p in j.positions().values()),
               "balance": float(j.get("starting_balance")), "days": j.get("ai_days")}
        desk.close()
        return out


def writes_in_a_round(tmp_path):
    with golden.frozen(at(DAY, 13, 20)) as wall:
        desk, main, clock = build(tmp_path, wall, answer=BUY_AAA)
        desk.step()
        clock.go(DAY, 14, 3)
        real_set, n = Journal.set, {"n": 0}

        def counting(self, key, value):
            n["n"] += 1
            return real_set(self, key, value)
        Journal.set = counting
        try:
            desk.step()
        finally:
            Journal.set = real_set
        desk.close()
        return n["n"]


@pytest.mark.parametrize("then", ["same_hour", "next_hour", "off"])
def test_a_crash_at_every_write_of_an_hourly_round_loses_nothing_and_repeats_nothing(tmp_path, then):
    total = writes_in_a_round(tmp_path / "count")
    assert total >= 12
    seen_finishing = 0
    for crash_at in range(1, total + 1):
        out = one_round_with_a_crash(tmp_path / f"{then}-{crash_at}", crash_at, then, BUY_AAA)
        # one Claude call an hour (two when a second hour followed), never two positions in a coin, the cash moved once
        assert out["calls"] <= (2 if then == "next_hour" else 1) and len(out["positions"]) <= 1, (crash_at, out)
        assert abs(out["cash"] + out["held_cost"] - out["balance"]) < 0.005, (crash_at, out)
        # the hour was dealt with: a letter, never left open, and a round that was carried out is counted and announced once
        allowed = {"same_hour": "DF", "next_hour": "DFCEM", "off": "-DFC"}[then]   # M: the crash came before anything was written
        assert out["letters"][14] in allowed, (crash_at, out["letters"], out["stage_at_crash"])
        if out["stage_at_crash"] in ("finishing", "done"):
            seen_finishing += 1
            assert out["letters"][14] == "D", (crash_at, out)
            assert out["ids"].count(f"{DAY}T14:round") == 1, (crash_at, out["ids"])
        assert out["ids"].count(f"{DAY}T14:round") <= 1 and sum(1 for i in out["ids"] if i == "start") == 1
        assert len([d for d in out["days"] or [] if d["day"] == DAY]) <= 1, crash_at
    assert seen_finishing >= 2                                # crash points inside the finish were really visited


def test_a_crash_between_the_order_and_the_position_moves_the_cash_exactly_once(hw, monkeypatch):
    desk, main, clock = hw.started(answer=BUY_AAA)
    real, calls = Journal.open_position, {"n": 0}

    def dying(self, *a, **k):
        calls["n"] += 1
        if calls["n"] == 1:
            raise Crash()
        return real(self, *a, **k)
    monkeypatch.setattr(Journal, "open_position", dying)
    with pytest.raises(Crash):
        desk.step()
    j = desk._journal
    assert j.cash == float(j.get("starting_balance")) and not j.positions()
    desk2 = hw.again(desk)
    clock.go(DAY, 14, 10)
    desk2.step()
    j = desk2._journal
    assert len(j.positions()) == 1 and abs(j.cash + sum(p["cost"] for p in j.positions().values()) - 5000.0) < 0.005
    assert len(main.llm.calls) == 1


# ---- the AI desk off, and the daily path, are not touched ----
def test_switched_off_there_is_no_round_no_call_and_no_new_file(hw, tmp_path):
    desk, main, clock = hw(setting="off")
    for hh in (14, 15, 16):
        hour(desk, clock, DAY, hh, 3)
    assert not main.llm.calls and not (tmp_path / "ai_desk.db").exists() and desk.pending_messages() == []


# ---- the desk says when it next wants a step ----
def test_the_pure_wake_up_rule():
    f = ai.next_step_seconds
    assert f(at(DAY, 14, 0, 30), True) == 35 and f(at(DAY, 14, 3), True) == 120.0               # waiting for the minute; then looking again
    assert f(at(DAY, 14, 3), False) == 58 * 60 + 5                                              # decided: the next hour's first minute
    assert f(at(DAY, 14, 46), True) == 14 * 60 + 5 + 60                                         # too late to start: the next hour
    assert f(at(DAY, 14, 59, 59), False) == 66.0


def test_the_desk_asks_for_a_step_at_the_next_hour_only_while_it_is_on_and_hourly(hw):
    desk, main, clock = hw.started(answer=ALL_HOLD)
    clock.go(DAY, 14, 3)
    assert desk.next_wake_seconds() == 120.0                  # this hour's round is still open
    desk.step()
    assert desk.next_wake_seconds() == 58 * 60 + 5            # decided: the next step is the next hour's first minute
    desk.set_switch("off")
    assert desk.next_wake_seconds() is None
    desk.set_switch("on")
    assert desk.next_wake_seconds() is not None
    daily_dir = hw.tmp_path / "daily"
    daily_dir.mkdir()
    daily, dmain, dclock = build(daily_dir, hw.wall, cadence="daily", start="2026-12-15T22:00", answer=ALL_HOLD)
    hw.made.append(daily)
    daily.step()
    assert daily.next_wake_seconds() is None


def test_nothing_exists_and_nothing_is_asked_for_a_desk_that_was_never_switched_on(hw, tmp_path):
    desk, main, clock = hw(setting="off")
    assert desk.next_wake_seconds() is None and not (hw.tmp_path / "ai_desk.db").exists()


def test_holds_are_not_written_to_the_decisions_table_but_a_trade_and_a_refusal_are(hw):
    desk, main, clock = hw.started(answer=ALL_HOLD)
    desk.step()
    assert desk._journal.db.execute("SELECT COUNT(*) FROM decisions").fetchone()[0] == 0 and letters(desk)[14] == "D"
    main.llm.answer = BUY_AAA
    hour(desk, clock, DAY, 15, 3)
    assert desk._journal.db.execute("SELECT COUNT(*) FROM decisions").fetchone()[0] == 1


def test_the_daily_snapshot_has_no_hourly_part_and_the_hourly_one_has_it(hw):
    desk, main, clock = hw.started(answer=ALL_HOLD)
    desk.step()
    snap = desk.snapshot()
    assert snap["cadence"] == "hourly" and snap["hourly"]["decided"] == 1 and snap["hourly"]["letters"][14] == "D"
    assert snap["hourly"]["now_key"] == f"{DAY}T14" and snap["hourly"]["first_hour"] == f"{DAY}T14"
    desk.close()
    (hw.tmp_path / "daily").mkdir()
    daily, dmain, dclock = build(hw.tmp_path / "daily", hw.wall, cadence="daily", start="2026-12-15T22:00", answer=ALL_HOLD)
    hw.made.append(daily)
    daily.step()
    dsnap = daily.snapshot()
    assert dsnap["cadence"] == "daily" and "hourly" not in dsnap and "cost_hourly" not in dsnap
