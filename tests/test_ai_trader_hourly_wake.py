"""1.11.0: how an HOURLY AI desk gets its step inside every hour without touching the main desk.

An hourly round can only run inside hh:01 to hh:44, and the main desk's checks can be an hour apart (its pace is the head
trader's to set). So between two main checks the main loop wakes the AI desk ONLY: its own step and its waiting messages. It
never runs a main check there, never changes the main desk's pace or heartbeat, and goes on waiting for the SAME main deadline.
With no hourly AI desk the wait is the one `stop.wait(seconds)` the loop always made."""
import datetime as dt
import inspect
import json
import math
from types import SimpleNamespace

import pytest

from tests import golden_default_off as golden
from tests.ai_hourly import ALL_HOLD, BUY_AAA, at, hw, letters, rnd  # noqa: F401
from tests.test_ai_trader_hourly_llm import Recorder
from trader import __main__ as desk_main
from trader.llm import ClaudeJSON


class Stop:
    """threading.Event's wait(), driven by a fake clock: waiting moves the clock forward by what was waited. `set_at` stops it."""

    def __init__(self, clock, set_at=None):
        self.clock, self.waits, self.set_at = clock, [], set_at

    def wait(self, seconds):
        self.waits.append(seconds)
        end = self.clock.t + seconds
        if self.set_at is not None and self.set_at <= end:
            self.clock.t = max(self.clock.t, self.set_at)
            return True
        self.clock.t = end
        return False


class Tick:
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t


def bot_with(wakes, calls=None):
    """A stand-in main desk whose AI desk answers next_wake_seconds from a list (the last answer repeats)."""
    seq = list(wakes)

    def next_wake():
        value = seq.pop(0) if len(seq) > 1 else seq[0]
        if isinstance(value, Exception):
            raise value
        return value
    return SimpleNamespace(ai_desk=SimpleNamespace(next_wake_seconds=next_wake))


# ---- when the AI desk wants a step of its own ----
@pytest.mark.parametrize("bot", [SimpleNamespace(), SimpleNamespace(ai_desk=None), SimpleNamespace(ai_desk=SimpleNamespace())])
def test_a_desk_without_an_ai_desk_never_asks_for_a_wake(bot):
    assert desk_main.ai_wake_in(bot, 3600) is None


@pytest.mark.parametrize("wake", [None, float("nan"), float("inf"), RuntimeError("the file is busy")])
def test_a_desk_that_wants_nothing_or_fails_or_is_not_a_number_asks_for_no_wake(wake):
    assert desk_main.ai_wake_in(bot_with([wake]), 3600) is None


def test_a_wake_is_never_closer_than_the_floor_and_never_later_than_the_main_check():
    assert desk_main.ai_wake_in(bot_with([5.0]), 3600) == desk_main.AI_WAKE_FLOOR_SECONDS == 60.0
    assert desk_main.ai_wake_in(bot_with([600.0]), 3600) == 600.0
    assert desk_main.ai_wake_in(bot_with([3600.0]), 3600) is None          # the main check comes first and steps the AI desk itself
    assert desk_main.ai_wake_in(bot_with([5000.0]), 3600) is None
    assert desk_main.ai_wake_in(bot_with([5.0]), 50) is None               # the floor would pass the main check
    assert desk_main.ai_wake_in(bot_with([600.0]), 601) == 600.0


# ---- the wait ----
def test_with_no_hourly_ai_desk_the_wait_is_the_one_single_wait_it_always_was():
    for bot in (SimpleNamespace(), bot_with([None])):
        clock, ran = Tick(), []
        stop = Stop(clock)
        assert desk_main.wait_for_next_check(stop, 900, bot, lambda: ran.append(1), clock=clock) is False
        assert stop.waits == [900] and ran == []
    clock = Tick()
    assert desk_main.wait_for_next_check(Stop(clock, set_at=clock.t + 5), 900, bot_with([None]), lambda: None, clock=clock) is True


def test_an_hourly_ai_desk_is_woken_between_two_main_checks_and_the_main_deadline_does_not_move():
    clock, ran = Tick(), []
    stop = Stop(clock)
    start = clock.t
    bot = bot_with([600.0, 600.0, 600.0, 600.0, 300.0, None])        # the desk asks again after each of its steps
    assert desk_main.wait_for_next_check(stop, 3600, bot, lambda: ran.append(clock.t - start), clock=clock) is False
    assert ran == [600.0, 1200.0, 1800.0, 2400.0, 2700.0]
    assert clock.t - start == 3600 and sum(stop.waits) == 3600          # the whole wait is the main desk's pace, to the second


def test_the_time_the_ai_step_takes_is_inside_the_main_wait_not_added_to_it():
    clock = Tick()
    stop = Stop(clock)
    start = clock.t

    def slow_step():
        clock.t += 100                                                 # a step that takes 100 s under the trade lock
    bot = bot_with([600.0, 600.0, None])
    assert desk_main.wait_for_next_check(stop, 3600, bot, slow_step, clock=clock) is False
    assert stop.waits[:2] == [600.0, 600.0] and abs(sum(stop.waits) + 200 - 3600) < 1e-6
    assert clock.t - start == 3600


def test_a_stuck_ai_desk_cannot_spin_it_is_woken_at_most_once_a_minute():
    clock, ran = Tick(), []
    stop = Stop(clock)
    assert desk_main.wait_for_next_check(stop, 1800, bot_with([1.0]), lambda: ran.append(1), clock=clock) is False
    assert len(ran) <= 1800 / 60 and min(stop.waits[:-1]) == 60.0


def test_stopping_the_desk_ends_the_wait_at_once_and_runs_no_step():
    clock, ran = Tick(), []
    stop = Stop(clock, set_at=clock.t + 100)
    assert desk_main.wait_for_next_check(stop, 3600, bot_with([600.0]), lambda: ran.append(1), clock=clock) is True
    assert ran == []
    clock = Tick()
    stop = Stop(clock, set_at=clock.t + 700)                           # stopped during the second wait: one step ran
    assert desk_main.wait_for_next_check(stop, 3600, bot_with([600.0]), lambda: ran.append(1), clock=clock) is True
    assert ran == [1]


def test_the_main_loop_uses_the_wait_and_its_own_ai_only_step_runs_nothing_of_the_main_desk():
    loop = inspect.getsource(desk_main.cmd_run)
    assert "wait_for_next_check(stop, bot.pace[\"minutes\"] * 60, bot, run_ai_only)" in loop
    assert "stop.wait(bot.pace" not in loop and "args.fast" in loop
    own = loop[loop.index("def run_ai_only"):loop.index("limit = 1 if args.once")]
    assert "bot.ai_step()" in own and "trade_lock" in own and "maybe_ai_messages(bot, tg)" in own
    for forbidden in ("run_cycle", "heartbeat", "pace", "_main_cycle", "events_step", "watch_live"):
        assert forbidden not in own, forbidden
    waiting = inspect.getsource(desk_main.wait_for_next_check).split('"""')[2]       # the code, not its docstring
    assert "run_cycle" not in waiting and "bot.pace" not in waiting and "heartbeat(" not in waiting and "bot.ai_step" not in waiting


# ---- with the real AI desk ----
def test_the_real_desks_wake_time_follows_its_hour(hw):
    desk, main, clock = hw.started(first="13:21")
    bot = SimpleNamespace(ai_desk=desk)
    clock.go("2026-12-16", 13, 21)
    assert math.isclose(desk_main.ai_wake_in(bot, 7200), 39 * 60 + 65, abs_tol=1)           # the first round is the next hour's
    clock.go("2026-12-16", 14, 0, 10)
    assert desk_main.ai_wake_in(bot, 7200) == desk_main.AI_WAKE_FLOOR_SECONDS               # inside the settle minute: the floor
    clock.go("2026-12-16", 14, 50)
    assert desk_main.ai_wake_in(bot, 7200) == 10 * 60 + 65                                  # a missed hour: wait for the next one


def test_a_daily_experiment_and_a_switched_off_desk_ask_for_no_wake(hw):
    daily, main, clock = hw(cadence="daily")
    daily.step()
    assert desk_main.ai_wake_in(SimpleNamespace(ai_desk=daily), 7200) is None


def test_a_switched_off_desk_asks_for_no_wake(hw):
    off, _, _ = hw(setting="off")
    assert desk_main.ai_wake_in(SimpleNamespace(ai_desk=off), 7200) is None


def test_with_a_slow_main_pace_the_hourly_ai_desk_still_decides_in_every_hour(hw):
    """The main desk checks every 3 hours; the loop wakes the AI desk alone, so each of the 3 hours between has its round."""
    desk, main, clock = hw.started(first="13:21", answer=ALL_HOLD)
    main.market.hourly_calls = 0
    bot = SimpleNamespace(ai_desk=desk, run_cycle=lambda: pytest.fail("a main check ran in an AI-only wake"))
    wall = clock._wall
    stop = Stop(wall)
    moving = stop.wait

    def wait(seconds):                                       # the desk's clock follows the frozen wall clock
        out = moving(seconds)
        clock.at = dt.datetime.fromtimestamp(wall.t, dt.timezone.utc)
        return out
    stop.wait = wait
    steps = []

    def run_ai():
        steps.append(clock().strftime("%H:%M"))
        desk.step()
    assert desk_main.wait_for_next_check(stop, 3 * 3600, bot, run_ai, clock=lambda: wall.t) is False
    done = [i for i, c in enumerate(letters(desk, "2026-12-16")) if c == "D"]
    assert done == [14, 15, 16], (letters(desk), steps)
    assert len(steps) >= 3 and all(s[3:] != "00" for s in steps)         # never in the first minute of an hour


# ---- the main journal is not touched ----
def real_meter_for(main, **client):
    main.llm = ClaudeJSON("test-model", "not-a-real-key", 5.0, store=main.journal)
    main.llm.client = Recorder(**client)
    return main.llm


def test_an_hourly_round_changes_nothing_in_the_main_journal_but_the_shared_spend_meter(hw):
    desk, main, clock = hw.started(first="13:21")
    real_meter_for(main, text=json.dumps(BUY_AAA))
    before = golden.dump(main.journal)
    clock.go("2026-12-16", 14, 3)
    desk.step()
    assert rnd(desk)["stage"] == "done" and desk._journal.positions()           # the round bought: the AI book moved
    clock.go("2026-12-16", 15, 3)
    desk.step()
    after = golden.dump(main.journal)
    spend = after["state"].pop("ai_spend")
    assert "ai_spend" not in before["state"] and spend["by_caller"]["aitrader"]["calls"] == 2
    assert after == before                                                   # every other table and key is as it was
    assert main.last_price == {} and main.journal.cash == 10_000.0


def test_the_wake_and_the_main_desks_rows_are_not_even_asked_when_the_ai_desk_is_off(hw):
    desk, main, clock = hw(setting="off")
    before = golden.dump(main.journal)
    for hh in range(14, 17):
        clock.go("2026-12-16", hh, 3)
        assert desk_main.ai_wake_in(SimpleNamespace(ai_desk=desk), 3600) is None
        desk.step()
    assert golden.dump(main.journal) == before and not desk.exists()
    assert main.market.hourly_calls == 0 and main.market.daily_calls == 0
