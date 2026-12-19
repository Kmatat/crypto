"""1.11.0, the 24-hour re-buy wait of the hourly AI desk: enforced in code, in the one place that can buy, whatever the AI
answers and however the position ended. A SELL is never blocked."""
import datetime as dt
import json
import re
from pathlib import Path

import pytest

from tests import ai_helpers as H
from tests.ai_hourly import ALL_HOLD, BUY_AAA, SELL_AAA, at, hour, hw, ids, letters, rnd, texts  # noqa: F401
from trader import aidesk

DAY, NEXT = "2026-12-16", "2026-12-17"


def sold_at_15(hw):
    """AAA is bought in the 14:00 round and sold by the AI in the 15:00 round; the answer is then BUY AAA every hour."""
    desk, main, clock = hw.started(answer=BUY_AAA)
    desk.step()
    main.llm.answer = SELL_AAA
    hour(desk, clock, DAY, 15, 3)
    j = desk._journal
    assert not j.positions() and j.db.execute("SELECT COUNT(*) FROM closed_trades").fetchone()[0] == 1
    main.llm.answer = BUY_AAA
    return desk, main, clock


def decision_rows(desk, word="bought back too soon"):
    return desk._journal.db.execute("SELECT COUNT(*) FROM decisions WHERE risk_reason LIKE ?", (f"%{word}%",)).fetchone()[0]


def test_a_coin_the_ai_sold_cannot_be_bought_back_for_24_hours_and_then_can(hw):
    desk, main, clock = sold_at_15(hw)
    left_seen = []
    for hh in range(16, 24):
        hour(desk, clock, DAY, hh, 3)
        done = rnd(desk)["done"]["AAAUSDT"]
        assert done["status"] == "locked" and not desk._journal.positions(), hh
        left_seen.append(done["left"])
    for hh in range(0, 15):
        hour(desk, clock, NEXT, hh, 3)
        assert not desk._journal.positions(), hh              # 14:03 the next day is 23 hours after the sale: still locked
    assert left_seen == [23, 22, 21, 20, 19, 18, 17, 16]
    assert rnd(desk)["done"]["AAAUSDT"]["left"] == 1 and "1 more hour" in rnd(desk)["done"]["AAAUSDT"]["text"]
    hour(desk, clock, NEXT, 15, 3)                            # exactly 24 hours after the sale: allowed
    assert "AAAUSDT" in desk._journal.positions() and rnd(desk)["done"]["AAAUSDT"]["status"] == "bought"
    assert decision_rows(desk) == 1                           # one decision row for the whole wait, not one an hour


def test_the_brief_tells_the_ai_how_many_hours_are_left_and_nothing_when_there_is_no_wait(hw):
    desk, main, clock = sold_at_15(hw)
    hour(desk, clock, DAY, 16, 3)
    hour(desk, clock, DAY, 20, 3)
    first = json.loads(main.llm.calls[-2]["prompt"].split("<data>")[1].split("</data>")[0])
    later = json.loads(main.llm.calls[-1]["prompt"].split("<data>")[1].split("</data>")[0])
    assert first["coins"]["AAA"]["hourly"]["rebuy_wait_hours"] == 23 and later["coins"]["AAA"]["hourly"]["rebuy_wait_hours"] == 19
    assert "rebuy_wait_hours" not in first["coins"]["BBB"]["hourly"]


def test_the_exact_edge_of_the_wait_is_24_hours_to_the_second(hw):
    desk, main, clock = sold_at_15(hw)
    j = desk._journal
    closed = j.db.execute("SELECT closed_at FROM closed_trades").fetchone()[0]
    sold = aidesk._parse(closed)
    for delta, left in ((dt.timedelta(minutes=1), 24), (dt.timedelta(hours=1), 23), (dt.timedelta(hours=23, minutes=59, seconds=59), 1),
                        (dt.timedelta(hours=24), 0), (dt.timedelta(hours=30), 0)):
        clock.at = sold + delta
        assert desk._lock_info(j, "AAAUSDT")[0] == left, delta
    assert desk._lock_info(j, "BBBUSDT") == (0, 0, None)


def test_a_stop_out_starts_the_wait(hw):
    desk, main, clock = hw.started(answer=BUY_AAA)
    desk.step()
    pos = desk._journal.positions()["AAAUSDT"]
    main.market.ranges["AAAUSDT"] = (pos["stop_loss"] * 0.9, pos["entry_price"], 1_700_000_000_000)
    hour(desk, clock, DAY, 15, 3)
    assert not desk._journal.positions() and rnd(desk)["done"]["AAAUSDT"]["status"] == "locked"
    assert any(i.startswith("exit:AAAUSDT:") for i in ids(desk))


@pytest.mark.parametrize("reason", ["stop-loss", "trailing stop", "backup exit", "take-profit", "ai decision", "halt"])
def test_every_way_a_position_ends_starts_the_wait(hw, reason):
    desk, main, clock = hw.started(answer=BUY_AAA)
    desk.step()
    j = desk._journal
    book = desk.book(j)
    book._sell("AAAUSDT", j.positions()["AAAUSDT"], reason)
    assert not j.positions() and desk._lock_info(j, "AAAUSDT")[0] == 24


def test_a_sell_is_never_blocked_and_a_locked_buy_is_a_refusal_in_the_message(hw):
    desk, main, clock = hw.started(answer={"decisions": [H.decision("BBBUSDT", "BUY", 0.8), H.decision("AAAUSDT", "HOLD", 0.5),
                                                          H.decision("BTCUSDT", "HOLD", 0.5)]})
    desk.step()
    main.llm.answer = {"decisions": [H.decision("AAAUSDT", "BUY", 0.8), H.decision("BBBUSDT", "HOLD", 0.5), H.decision("BTCUSDT", "HOLD", 0.5)]}
    hour(desk, clock, DAY, 15, 3)                           # AAA bought
    main.llm.answer = SELL_AAA
    hour(desk, clock, DAY, 16, 3)                           # AAA sold: locked from 16:03
    main.llm.answer = {"decisions": [H.decision("AAAUSDT", "BUY", 0.9), H.decision("BBBUSDT", "SELL", 0.9), H.decision("BTCUSDT", "HOLD", 0.5)]}
    hour(desk, clock, DAY, 17, 3)
    done = rnd(desk)["done"]
    assert done["BBBUSDT"]["status"] == "sold" and done["AAAUSDT"]["status"] == "locked" and not desk._journal.positions()
    text = [t for t in texts(desk) if "17:00 UTC" in t][0]
    assert "SELL BBB" in text and "BUY AAA" in text and "was refused" in text and "bought back too soon" in text
    assert "AI's words" in text


def test_a_sell_of_a_coin_that_is_not_held_is_a_harmless_no_op_during_the_wait(hw):
    desk, main, clock = sold_at_15(hw)
    main.llm.answer = SELL_AAA
    hour(desk, clock, DAY, 16, 3)
    assert rnd(desk)["done"]["AAAUSDT"]["status"] == "noop" and letters(desk)[16] == "D"


def test_there_is_one_place_that_buys_and_the_wait_comes_before_it():
    source = (Path(__file__).resolve().parent.parent / "trader" / "aidesk.py").read_text()
    calls = [m.start() for m in re.finditer(r"book\._buy\(", source)]
    assert len(calls) == 1
    act = source[source.index("def _act("):]
    assert act.index("self._lock_info(j, sym)") < act.index("book._buy(")
    assert "_lock_info(" in act and "_buy" not in source.split("def _round_hourly")[1].split("def _fail_hourly")[0]


def test_the_daily_brake_refuses_an_hourly_buy_but_a_sell_goes_through(hw):
    desk, main, clock = hw.started(answer={"decisions": [H.decision("BBBUSDT", "BUY", 0.8), H.decision("AAAUSDT", "HOLD", 0.5),
                                                          H.decision("BTCUSDT", "HOLD", 0.5)]})
    desk.step()
    j = desk._journal
    j.log_equity(5000.0)
    desk.book(j).portfolio()                                # the day's anchor
    j.set("cash", j.cash - 300.0)                           # a loss of about 6% of the account since
    main.llm.answer = {"decisions": [H.decision("AAAUSDT", "BUY", 0.9), H.decision("BBBUSDT", "SELL", 0.9), H.decision("BTCUSDT", "HOLD", 0.5)]}
    hour(desk, clock, DAY, 15, 3)
    done = rnd(desk)["done"]
    assert done["AAAUSDT"]["status"] == "refused" and "daily loss limit" in done["AAAUSDT"]["text"]
    assert done["BBBUSDT"]["status"] == "sold" and not j.positions()


def test_a_halt_sells_everything_once_and_blocks_rounds_until_the_owner_resumes_and_the_wait_still_holds(hw):
    desk, main, clock = hw.started(answer=BUY_AAA)
    desk.step()
    j = desk._journal
    j.set("cash", 3000.0)                                   # the account falls through the 85% floor
    main.llm.answer = ALL_HOLD
    hour(desk, clock, DAY, 15, 3)
    assert j.get("ai_halt") and not j.positions() and ids(desk).count("halt:1") == 1
    calls = len(main.llm.calls)
    for hh in (16, 17):
        hour(desk, clock, DAY, hh, 3, steps=2)
    assert len(main.llm.calls) == calls and ids(desk).count("halt:1") == 1           # no rounds while halted, no second message
    assert desk.request_resume() == "requested"
    j.set("cash", 5000.0)                                   # (a resume needs an account above the floor)
    main.llm.answer = BUY_AAA
    hour(desk, clock, DAY, 18, 3, steps=2)
    assert j.get("ai_halt") is None and ids(desk).count("resume:1") == 1
    hour(desk, clock, DAY, 19, 3)
    assert rnd(desk)["done"]["AAAUSDT"]["status"] == "locked"                       # the halt's sale started the wait
    assert letters(desk)[16:18] == "MM"
