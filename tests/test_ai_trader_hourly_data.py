"""1.11.0, what the hourly round reads: finished one-hour candles (never the forming one), finished daily candles, a bounded
gathering, and no download at all when there is no key."""
import json

import pytest

from tests import ai_helpers as H
from tests import golden_default_off as golden
from tests.ai_hourly import ALL_HOLD, BUY_AAA, at, hour, hw, ids, letters, rnd, texts  # noqa: F401
from trader.agents.market import MarketDataAgent
from trader.aitrader import HOUR_MS

DAY = "2026-12-16"


# ---- the market agent's hourly rows ----
class RowsClient:
    """The surface of the exchange client the market agent uses: hourly candles up to and including the forming one."""

    def __init__(self, now_s):
        self.now_s, self.calls = now_s, []

    def klines(self, symbol, interval, limit=500, start_ms=None):
        self.calls.append((symbol, interval, limit))
        hour0 = int(self.now_s // 3600) * HOUR_MS          # the forming candle opened at the full hour: it is the last row
        return [{"time": hour0 - (limit - 1 - i) * HOUR_MS, "open": 1.0, "high": 1.0, "low": 1.0, "close": float(i), "volume": 1.0}
                for i in range(limit)]


def test_the_forming_hourly_candle_is_dropped_by_its_time_not_by_its_position():
    with golden.frozen(at(DAY, 14, 7)) as wall:
        agent = MarketDataAgent(RowsClient(wall.t))
        rows = agent.hourly_rows("AAAUSDT", 260)
        assert rows[-1]["time"] == int(at(DAY, 13).timestamp() * 1000)             # the candle of 13:00 is the newest finished one
        assert all(r["time"] + HOUR_MS <= int(wall.t * 1000) for r in rows) and len(rows) == 259


def test_a_read_is_kept_for_the_hour_only_when_it_is_complete_and_a_minute_old():
    with golden.frozen(at(DAY, 14, 0, 20)) as wall:
        client = RowsClient(wall.t)
        agent = MarketDataAgent(client)
        agent.hourly_rows("AAAUSDT")
        agent.hourly_rows("AAAUSDT")
        assert len(client.calls) == 2                                              # before hh:01 nothing is kept
        wall.t = at(DAY, 14, 3).timestamp()
        client.now_s = wall.t
        agent.hourly_rows("AAAUSDT")
        agent.hourly_rows("AAAUSDT")
        agent.hourly_rows("AAAUSDT", 100)
        assert len(client.calls) == 3                                              # read once at 14:03, then served from the cache
        wall.t = at(DAY, 15, 3).timestamp()
        client.now_s = wall.t
        agent.hourly_rows("AAAUSDT")
        assert len(client.calls) == 4                                              # a new hour is a new read


def test_a_read_whose_newest_finished_candle_is_missing_is_not_kept():
    class Late(RowsClient):
        def klines(self, symbol, interval, limit=500, start_ms=None):
            return super().klines(symbol, interval, limit)[:-2]                   # the newest finished hour has not arrived
    with golden.frozen(at(DAY, 14, 5)) as wall:
        client = Late(wall.t)
        agent = MarketDataAgent(client)
        agent.hourly_rows("AAAUSDT")
        agent.hourly_rows("AAAUSDT")
        assert len(client.calls) == 2


def test_offline_there_are_no_hourly_rows_and_no_request():
    assert MarketDataAgent(None, offline=True).hourly_rows("AAAUSDT") == []
    client = RowsClient(0)
    assert MarketDataAgent(client, offline=True).hourly_rows("AAAUSDT") == [] and not client.calls


# ---- what the desk does with them ----
def test_the_still_forming_candle_never_reaches_the_prompt(hw):
    desk, main, clock = hw.started(answer=ALL_HOLD)
    finished = main.market.closes["AAAUSDT"][main.market._hour(clock()) - 1]
    main.market.forming = True
    desk.step()
    assert len(main.llm.calls) == 1
    brief = json.loads(main.llm.calls[0]["prompt"].split("<data>")[1].split("</data>")[0])
    assert brief["coins"]["AAA"]["hourly"]["close"] == pytest.approx(finished, rel=1e-3)


def test_a_dead_feed_costs_one_request_a_check_and_fails_at_45_without_a_call(hw):
    desk, main, clock = hw.started(first="14:02", answer=ALL_HOLD)
    main.market.down = {"AAAUSDT": ConnectionError("exchange down")}
    for minute in (2, 17, 32, 44):
        clock.go(DAY, 14, minute)
        before = main.market.daily_calls + main.market.hourly_calls
        desk.step()
        assert main.market.daily_calls + main.market.hourly_calls - before <= 2     # the first failing read ends the gathering
    assert not main.llm.calls and rnd(desk)["stage"] == "new"
    clock.go(DAY, 14, 46)
    desk.step()
    assert rnd(desk)["stage"] == "failed" and rnd(desk)["kind"] == "data" and not main.llm.calls
    assert "ConnectionError" in rnd(desk)["why"] and ids(desk).count(f"{DAY}:fail:data") == 1


def test_a_gathering_that_takes_longer_than_30_seconds_is_given_up_and_looked_at_again(hw):
    desk, main, clock = hw.started(first="14:02", answer=ALL_HOLD)
    ticks = {"t": 0.0}

    def slow():
        ticks["t"] += 20.0                                  # every look at the stopwatch finds 20 seconds gone
        return ticks["t"]
    desk._mono = slow
    desk.step()
    assert not main.llm.calls and "longer than 30 seconds" in (rnd(desk).get("wait") or "")
    desk._mono = lambda: 0.0
    clock.go(DAY, 14, 9)
    desk.step()
    assert len(main.llm.calls) == 1 and letters(desk)[14] == "D"


def test_a_coin_with_a_gap_in_its_hours_is_left_out_with_the_reason(hw):
    desk, main, clock = hw.started(first="14:02", answer=ALL_HOLD)
    real = main.market.hourly_rows

    def gappy(sym, limit=260):
        rows = real(sym, limit)
        return rows[:100] + rows[101:] if sym == "BBBUSDT" else rows
    main.market.hourly_rows = gappy
    desk.step()
    assert len(main.llm.calls) == 1 and '"BBB"' not in main.llm.calls[0]["prompt"] and '"AAA"' in main.llm.calls[0]["prompt"]
    assert "BBBUSDT" in rnd(desk)["left_out"]


def test_a_coin_with_too_few_hours_of_history_is_left_out(hw):
    desk, main, clock = hw.started(first="14:02", answer=ALL_HOLD)
    real = main.market.hourly_rows
    main.market.hourly_rows = lambda sym, limit=260: real(sym, limit)[-150:] if sym == "AAAUSDT" else real(sym, limit)
    desk.step()
    assert '"AAA"' not in main.llm.calls[0]["prompt"] and "AAAUSDT" in rnd(desk)["left_out"]


def test_a_price_that_is_not_a_number_leaves_that_coin_out_and_the_others_are_asked(hw):
    desk, main, clock = hw.started(first="14:02", answer=ALL_HOLD)
    real = main.market.hourly_rows

    def bad(sym, limit=260):
        rows = [dict(r) for r in real(sym, limit)]
        if sym == "AAAUSDT":
            rows[-1]["close"] = float("nan")
        return rows
    main.market.hourly_rows = bad
    desk.step()
    assert len(main.llm.calls) == 1 and '"AAA"' not in main.llm.calls[0]["prompt"] and rnd(desk)["bad_data"] == ["AAAUSDT"]


def test_a_missing_daily_candle_is_waited_for_then_the_coin_is_left_out(hw):
    desk, main, clock = hw.started(first="14:02", answer=ALL_HOLD)
    main.market.daily_lag = {"BBBUSDT": 1}
    desk.step()
    assert not main.llm.calls
    clock.go(DAY, 14, 10)
    desk.step()
    assert len(main.llm.calls) == 1 and '"BBB"' not in main.llm.calls[0]["prompt"]


def test_bitcoin_that_cannot_be_read_is_context_only_and_never_holds_a_round_back(hw):
    desk, main, clock = hw.started(first="14:02", answer={"decisions": [H.decision("AAAUSDT", "HOLD", 0.5), H.decision("BBBUSDT", "HOLD", 0.5)]},
                                   names=["AAAUSDT", "BBBUSDT"])
    desk.step()
    assert len(main.llm.calls) == 1 and "BTC" not in main.llm.calls[0]["prompt"].split("<data>")[1] and letters(desk)[14] == "D"


def test_a_held_coin_the_owner_stopped_watching_is_still_asked_about(hw):
    desk, main, clock = hw.started(answer=BUY_AAA)
    desk.step()
    assert "AAAUSDT" in desk._journal.positions()
    main.base.symbols = ["BBBUSDT", "BTCUSDT"]               # the owner took AAA off the list
    main.llm.answer = ALL_HOLD
    hour(desk, clock, DAY, 15, 3)
    assert '"AAA"' in main.llm.calls[1]["prompt"]


def test_with_no_key_nothing_is_downloaded_and_the_owner_hears_once_a_day(hw):
    desk, main, clock = hw.started(llm=None)
    main.llm = None
    for hh in (14, 15, 16):
        hour(desk, clock, DAY, hh, 3)
    assert main.market.daily_calls == 0 and main.market.hourly_calls == 0
    assert letters(desk)[14:17] == "FFF" and ids(desk).count(f"{DAY}:fail:nokey") == 1
    msg = [t for t in texts(desk) if "no Claude key" in t and "no Claude key is set, so the AI desk" in t]
    assert len(msg) == 1 and "never falls back" not in msg[0] and "rules" not in msg[0].lower().replace("stops", "")
