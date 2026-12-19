"""1.11.0, how an hourly experiment is judged: the same pre-registered pass mark as a daily one, with a day counted as decided at
12 of its 24 rounds, the main-desk comparison that really is a number, bounded state, and a caveat that matches the number of
trades an hourly desk makes."""
import json
import re

import pytest

from tests import ai_helpers as H
from tests.ai_hourly import ALL_HOLD, at, build, hour, hw, ids, letters, rnd, texts  # noqa: F401
from tests.test_ai_trader_review_fixes import no_skill_pass_share
from trader import aidesk_report as rep
from trader import aitrader as ai

DAY = "2026-12-16"


def stats(**kw):
    base = dict(elapsed_days=84, decided_days=84, closed=30, wins=20, return_after_bill_pct=2.0, main_return_pct=0.5,
                main_label="trend desk", profit_factor=1.6, max_drawdown_pct=6.0, ever_halted=False)
    base.update(kw)
    return base


# ---- the rule ----
def test_a_day_is_decided_at_twelve_decided_rounds_not_eleven(hw):
    desk, main, clock = hw.started(answer=ALL_HOLD)
    j = desk._journal
    desk._mark(j, [(f"2026-12-17T{h:02d}", "D", None, None) for h in range(11)])
    assert [d["outcome"] for d in j.get("ai_days") if d["day"] == "2026-12-17"] == ["not decided"]
    desk._mark(j, [("2026-12-17T11", "D", None, None)])
    assert [d["outcome"] for d in j.get("ai_days") if d["day"] == "2026-12-17"] == ["decided"]
    desk._mark(j, [("2026-12-17T12", "F", None, None), ("2026-12-17T11", "M", None, None)])   # a settled hour is never rewritten
    assert letters(desk, "2026-12-17")[11:13] == "DF"
    assert ai.AI_DECIDED_DAY_MIN_ROUNDS == 12 and ai.AI_ROUNDS_PER_DAY == 24


def test_elapsed_days_are_the_complete_days_after_the_start_day(hw):
    desk, main, clock = hw.started(answer=ALL_HOLD)           # started on the 16th at 13:20
    seen = {}
    for day, hh in (("2026-12-16", 14), ("2026-12-17", 0), ("2026-12-17", 23), ("2026-12-18", 0), ("2026-12-19", 5)):
        clock.go(day, hh, 30)
        seen[(day, hh)] = desk._stats(desk._journal, main.journal)["verdict_inputs"]["elapsed_days"]
    assert seen == {("2026-12-16", 14): 0, ("2026-12-17", 0): 0, ("2026-12-17", 23): 0, ("2026-12-18", 0): 1, ("2026-12-19", 5): 2}


def test_the_round_counts_sit_beside_the_days_and_a_daily_experiment_has_none_of_them(hw):
    desk, main, clock = hw.started(answer=ALL_HOLD)
    for hh in range(14, 20):
        hour(desk, clock, DAY, hh, 3)
    inputs = desk._stats(desk._journal, main.journal)["verdict_inputs"]
    assert inputs["cadence"] == "hourly" and inputs["decided_rounds"] == 6 and inputs["rounds_due"] == 6
    (hw.tmp_path / "daily").mkdir()
    daily, dmain, dclock = build(hw.tmp_path / "daily", hw.wall, cadence="daily", start="2026-12-15T22:00", answer=ALL_HOLD)
    hw.made.append(daily)
    daily.step()
    assert set(daily._stats(daily._journal, dmain.journal)["verdict_inputs"]) == {
        "elapsed_days", "decided_days", "closed", "wins", "return_after_bill_pct", "main_return_pct", "main_label", "profit_factor",
        "max_drawdown_pct", "ever_halted"}


def test_the_verdict_keeps_every_key_of_a_daily_one_and_an_hourly_one_adds_three():
    daily = ai.verdict(stats())
    hourly = ai.verdict(stats(cadence="hourly", decided_rounds=1900, rounds_due=2016))
    assert set(hourly) - set(daily) == {"cadence", "decided_rounds", "rounds_due"}
    assert {k: v for k, v in hourly.items() if k in daily} == daily and daily["verdict"] == "PASS"
    assert json.dumps(daily, sort_keys=True) == json.dumps(ai._verdict_core(stats()), sort_keys=True)


@pytest.mark.parametrize("elapsed,decided,closed,want", [(83, 83, 30, "TOO EARLY"), (84, 84, 29, "TOO EARLY"), (84, 84, 30, "PASS"),
                                                          (84, 66, 30, "TOO EARLY"), (182, 100, 30, "NOT ENOUGH DAYS DECIDED"),
                                                          (182, 182, 12, "INACTIVE")])
def test_the_pass_mark_is_the_same_at_both_rhythms(elapsed, decided, closed, want):
    hourly = dict(cadence="hourly", decided_rounds=decided * 20, rounds_due=elapsed * 24)
    s = stats(elapsed_days=elapsed, decided_days=decided, closed=closed)
    assert ai.verdict({**s, **hourly})["verdict"] == ai.verdict(s)["verdict"] == want


def test_the_hourly_latch_records_the_round_counts_and_a_daily_latch_records_nothing_new():
    s = stats()
    rec, changed = ai.latch_verdict(None, {**s, "cadence": "hourly", "decided_rounds": 1900, "rounds_due": 2016}, "2027-03-11T00:05:00+00:00")
    assert changed and rec["inputs"]["cadence"] == "hourly" and rec["inputs"]["decided_rounds"] == 1900 and rec["verdict"] == "PASS"
    legacy, _ = ai.latch_verdict(None, s, "2027-03-11T00:05:00+00:00")
    assert "cadence" not in legacy["inputs"] and "decided_rounds" not in legacy["inputs"]


# ---- the caveat and the pass mark's honesty at about 24 times the trades ----
@pytest.mark.parametrize("trades,low4,high4,low9,high9", [(30, 0.07, 0.14, 0.15, 0.25), (60, 0.03, 0.07, 0.07, 0.13), (100, 0.01, 0.035, 0.03, 0.07)])
def test_a_trader_with_no_skill_passes_less_often_the_more_trades_it_needs_and_the_caveat_says_so(trades, low4, high4, low9, high9):
    assert low4 <= no_skill_pass_share(4.0, trades=trades) <= high4
    assert low9 <= no_skill_pass_share(9.0, trades=trades) <= high9
    for phrase in ("one time in ten to one time in five with about 30 trades", "one in twenty to one in ten with about 60",
                   "one in fifty to one in twenty with about 100", "ignores the AI bill", "a pass does not prove skill"):
        assert phrase in ai.PASS_CAVEAT_HOURLY
    assert ai.PASS_CAVEAT_HOURLY != ai.PASS_CAVEAT and "one time in ten to one time in five" in ai.PASS_CAVEAT


# ---- the comparison with the main desk exists, and a winning AI can pass ----
def oracle(market):
    """An AI that looks one hour ahead (only a stand-in can): sells whatever it holds, buys a coin that is about to rise by more than
    the round trip costs, and never opens a position it cannot close inside the day's first twelve rounds."""
    def answer(prompt):
        brief = json.loads(prompt.split("<data>")[1].split("</data>")[0])
        h = market._hour(at(brief["hour"][:10], int(brief["hour"][11:13])))
        held = {p["coin"] for p in brief["positions"]}
        out = []
        for coin in brief["coins"]:
            sym = coin + "USDT"
            rising = market.closes[sym][h + 1] > market.closes[sym][h] * 1.012 and int(brief["hour"][11:13]) < 11
            action = "SELL" if coin in held else ("BUY" if rising else "HOLD")
            out.append(H.decision(sym, action, 0.9, "the next hour looks higher" if action == "BUY" else "taking the gain"))
        return {"decisions": out}
    return answer


def test_a_winning_hourly_ai_reaches_a_verdict_of_record_with_a_real_main_desk_comparison(hw):
    desk, main, clock = hw(swing=0.2)
    main.llm.answer = oracle(main.market)
    desk.step()
    j = desk._journal
    day = DAY
    clock.go(DAY, 14, 3)
    for hh in range(14, 24):                                  # the first day: the rounds after the start
        hour(desk, clock, DAY, hh, 3)
    n_day = 0
    while j.db.execute("SELECT COUNT(*) FROM closed_trades").fetchone()[0] < ai.AI_VERDICT_MIN_TRADES:
        n_day += 1
        day = (at(DAY) + __import__("datetime").timedelta(days=n_day)).date().isoformat()
        for hh in range(12):                                  # twelve rounds a day is enough for a decided day
            hour(desk, clock, day, hh, 3)
        assert n_day < 40, "the stand-in found too few rising hours"
    assert not j.positions()
    assert (j.get("ai_hold") or {}).get("start", {}).get("main_equity") == 10_000.0     # the comparison started with the first round
    # the weeks in between are written straight into the ledger (twelve decided rounds a day): the point here is the verdict
    last = at(day)
    while (at("2027-03-10") - last).days > 0:
        last += __import__("datetime").timedelta(days=1)
        d = last.date().isoformat()
        desk._mark(j, [(f"{d}T{h:02d}", "D", None, None) for h in range(12)])
    clock.go("2027-03-10", 0, 30)
    desk.step()
    early = desk.snapshot()
    assert early["stats"]["verdict_inputs"]["elapsed_days"] == 83 and early["verdict"]["verdict"] == "TOO EARLY"
    clock.go("2027-03-11", 0, 30)
    desk.step()
    snap = desk.snapshot()
    inputs = snap["stats"]["verdict_inputs"]
    assert inputs["elapsed_days"] == 84 and inputs["decided_days"] >= 84 and inputs["closed"] >= 30
    assert isinstance(inputs["main_return_pct"], float) and inputs["main_return_pct"] == 0.0
    assert inputs["return_after_bill_pct"] > 0 and inputs["ever_halted"] is False
    assert snap["verdict"]["verdict"] == "PASS" and snap["latched"] is True
    record = j.get("ai_verdict")
    assert record["final"] and record["inputs"]["cadence"] == "hourly" and record["verdict"] == "PASS"
    board = rep.scoreboard_text(snap)
    assert ai.PASS_CAVEAT_HOURLY in board and ai.PASS_CAVEAT not in board and "decided rounds" in board
    assert "holds are measured to the latest finished daily close (up to 24 hours old)" in board and "latest round's close" not in board


# ---- state stays bounded ----
def test_half_a_year_of_hourly_state_stays_small(hw):
    desk, main, clock = hw.started()
    names = ["AAAUSDT", "BBBUSDT", "BTCUSDT"]

    def answer(prompt):
        brief = json.loads(prompt.split("<data>")[1].split("</data>")[0])
        held = {p["coin"] for p in brief["positions"]}
        out = []
        for coin in brief["coins"]:
            if coin in held:
                out.append(H.decision(coin + "USDT", "SELL", 0.9))
            elif coin == names[int(brief["hour"][8:10]) % 3][:-4] and int(brief["hour"][11:13]) == 0:
                out.append(H.decision(coin + "USDT", "BUY", 0.9))
            else:
                out.append(H.decision(coin + "USDT", "HOLD", 0.5))
        return {"decisions": out}
    main.llm.answer = answer
    j = desk._journal
    import datetime as dt
    day0 = dt.date(2026, 12, 17)
    sizes = {"outbox": 0, "ids": 0}
    for n in range(180):
        day = (day0 + dt.timedelta(days=n)).isoformat()
        for hh in (0, 1):                                      # a buy, then its sale: two rounds a day are enough to fill every list
            hour(desk, clock, day, hh, 3)
        sizes["outbox"] = max(sizes["outbox"], len(desk.pending_messages()))
        sizes["ids"] = max(sizes["ids"], len(j.get("ai_msg_ids") or []))
    trades = j.db.execute("SELECT COUNT(*) FROM closed_trades").fetchone()[0]
    assert trades >= 150
    days = j.get("ai_days")
    assert len(days) <= ai.AI_DAYS_MAX and len(json.dumps(days)) < 100_000
    assert not any("t" in d for d in days[:-3])                # the per-hour tallies of days more than two days old are gone
    assert len(j.get("ai_hours")) <= ai.AI_HOURS_KEEP and sizes["ids"] <= 500 and sizes["outbox"] <= ai.AI_OUTBOX_HARD_MAX
    rows = j.db.execute("SELECT COUNT(*) FROM decisions").fetchone()[0]
    assert rows < 2 * trades + 50                              # a row per decision that acted, never one per coin per hour
    assert len(json.dumps(j.get("ai_round"))) < 6000 and len(json.dumps(j.get("ai_last_round"))) < 2000
    assert sum(len(json.dumps(j.get(k))) for k in ("ai_days", "ai_hours", "ai_msg_ids", "ai_outbox", "ai_round", "ai_last_round", "ai_hold",
                                                  "ai_bill", "ai_marks", "ai_lock_logged")) < 200_000
