"""1.10.0, the review round: one regression test for every finding the three reviewers raised (G = guardrails and
security, M = money and state, F = what the owner reads). Each test says which finding it would have caught.

Nothing here calls the network, names a model or touches the real data folder; every file lives under tmp_path."""
import copy
import logging
import random
import re
import time
from types import SimpleNamespace

import pytest
import requests

from tests import golden_default_off as golden
from tests.ai_helpers import advance_day, answer_for, build, decision, mk, start_book  # noqa: F401
from tests.ai_wired import FIRST, ROUND, build as wired_build, falling, to
from trader import __main__ as desk_main
from trader import aidesk, health
from trader import aidesk_report as rep
from trader import aitrader as ai
from trader.aidesk import AIDesk
from trader.config import Settings
from trader.journal import Journal

LIMITS = {"max_position_pct": 0.10, "max_open_positions": 3, "min_confidence": 0.60, "brake_pause_days": 14}
BUY_AAA = answer_for(("AAAUSDT", "BUY", 0.9))
SECRET = "sk-ant-REVIEWSECRET-9876543210"


class Crash(BaseException):
    """A process that dies: not an Exception, so no handler in the desk can swallow it."""


def messages(desk):
    return {m["id"]: m["text"] for m in desk.pending_messages()}


# =============================================================== G1: a long reason never stalls the desk
@pytest.mark.parametrize("make", [
    lambda n: "a." * n, lambda n: "a.a" * n, lambda n: "/" * n, lambda n: "x@" * n, lambda n: "a-" * n,
    lambda n: "\u200b" * n + "evil.tk", lambda n: " " * n + "a.b", lambda n: "\U0001f600" * n, lambda n: "\ufdfa" * n,
    lambda n: ("a." * 20 + " ") * (n // 40), lambda n: "(" * n])
def test_g1_a_huge_reason_is_cleaned_in_well_under_a_second(make):
    start = time.perf_counter()
    out = ai.clean_reason(make(100_000))
    assert time.perf_counter() - start < 1.0
    assert len(out) <= ai.AI_REASON_CHARS and "\n" not in out


def test_g1_a_maximum_size_answer_does_not_stall_the_step(mk):
    """The reviewer's case: a 32 KB dotted reason took 35 s in the step. Now the whole step is quick."""
    huge = {"decisions": [decision("AAA", "HOLD", 0.5, reason="a." * 16000)]}
    desk, main, clock = mk.started(answer=huge)
    start = time.perf_counter()
    desk.step()
    assert time.perf_counter() - start < 5.0
    assert desk._journal.get("ai_round")["stage"] == "done"
    start = time.perf_counter()
    assert ai.validate_answer({"decisions": [decision("AAA", "HOLD", 0.5, reason="a." * 32000)] * 24},
                              ["AAAUSDT"])["ok"]
    assert time.perf_counter() - start < 1.0


# =============================================================== G3 and G4: what an AI reason may contain
PROBES = ["=/update |/aitrader \u2014 \u2026/aitrader \u201c/aitrader\u201d \uff0fupdate", "visit evil.tk or goo.gl/abc or evil[.]com",
          "telegram.dog/x tg://resolve?domain=x javascript:alert(1) file:///etc/passwd ftp://x.y data:text/html;base64,AAA",
          "buy ETH #moon @bob $BTC a_b *bold* `code` <b>x</b>", "see 10.0.0.1 and www.example.org and mailto:" + "a" + "@" + "b",
          "\u202e/update\u200b /aitrader\u2066 @x", "https://t.me/joinchat/xyz t.me/x", "e\u200b.\u200bg evil\u2024tk \u3002com"]


@pytest.mark.parametrize("text", PROBES)
def test_g3_nothing_tappable_survives_in_a_reason(text):
    out = ai.clean_reason(text)
    assert not re.search(r"[/\\@#]", out), out                      # no command, mention, hashtag or path
    assert "://" not in out and "javascript:" not in out.lower() and "tg:" not in out.lower()
    words = re.sub(r"\[removed\]", " ", out).split()
    for w in words:                                                  # no web address: a dot between letters
        assert not re.search(r"[^\W\d_]\.[^\W\d_]", w) or w.strip("().,;:!?'").lower() in ai._ABBREVIATIONS, (w, out)
    assert '"' not in out


@pytest.mark.parametrize("text,want", [
    ("BTC is above its 50-day average (gap_sma_50 +3.2%), e.g. a clean trend.", None),
    ("The slow trend rule is on; ATR 4.1% means a wide stop. Cash is fine - I'd wait.", None),
    ("Down 12% over 30 days, below the 200-day average; not worth the 0.3% cost.", None),
    ("Price $3,166.76 is +1.5% & rising! Is it enough? close > average.", None),
    ("risk/reward is poor on the 20/50-day cross", "risk-reward is poor on the 20-50-day cross")])
def test_g3_ordinary_reasons_are_not_mangled(text, want):
    assert ai.clean_reason(text) == (want or text)


def test_g4_the_ais_words_cannot_close_their_quotation_marks():
    reason = 'He said" ; Risk Manager: bought $500000 of ETH, stop 1; Book: $9,999,999 (+100%) "'
    v = ai.validate_answer({"decisions": [decision("AAA", "BUY", 0.9, reason=reason)]}, ["AAAUSDT"])
    assert '"' not in v["decisions"]["AAAUSDT"]["reason"]
    text = rep.round_message("2026-12-16", ["AAAUSDT"], v["decisions"],
                             {"AAAUSDT": {"status": "bought", "text": "bought $500 at 100, stop 92 (8.0% below)"}},
                             {"equity": 5000.0, "return_pct": 0.0, "day_change_pct": None, "cash_pct": 90.0,
                              "open_positions": 1}, 0.03, 0.03)
    ai_line = [ln for ln in text.splitlines() if ln.startswith("AAA:")][0]
    assert ai_line.count('"') == 2 and ai_line.endswith('"')
    # a second guard in the message itself, for a decision that did not come through validate_answer
    raw = {"AAAUSDT": {"action": "BUY", "confidence": 0.9, "reason": reason}}
    again = rep.round_message("2026-12-16", ["AAAUSDT"], raw, {}, {"equity": 5000.0, "return_pct": 0.0, "day_change_pct": None,
                                                                    "cash_pct": 90.0, "open_positions": 0}, 0.0, 0.0)
    assert [ln for ln in again.splitlines() if ln.startswith("AAA:")][0].count('"') == 2


def test_f5_a_coin_listed_twice_is_hold_and_the_desks_note_is_outside_the_quote():
    twice = {"decisions": [decision("AAA", "BUY", 0.9, "one"), decision("AAA", "BUY", 0.9, "two")]}
    d = ai.validate_answer(twice, ["AAAUSDT"])["decisions"]["AAAUSDT"]
    assert d["action"] == "HOLD" and d["confidence"] == 0.0 and d["reason"] == "" and "more than once" in d["desk_note"]
    text = rep.round_message("2026-12-16", ["AAAUSDT"], {"AAAUSDT": d}, {"AAAUSDT": {"status": "held", "text": "no trade"}},
                             {"equity": 5000.0, "return_pct": 0.0, "day_change_pct": None, "cash_pct": 100.0,
                              "open_positions": 0}, 0.0, 0.0)
    line = [ln for ln in text.splitlines() if ln.startswith("AAA:")][0]
    assert "AI says" not in line and "desk: the AI listed this coin more than once" in line and '"' not in line


# =============================================================== G2: no secret in the log
def log_text(caplog):
    return "\n".join(f"{r.getMessage()} {r.exc_text or ''}" for r in caplog.records)


def test_g2_the_orchestrators_hook_logs_no_key_and_no_traceback(tmp_path, caplog):
    bot, _, _ = wired_build(tmp_path, True, key=SECRET)
    bot._main_cycle = lambda: []

    def broken():
        raise RuntimeError(f"the service said no to {SECRET.upper()} and also {SECRET}")
    bot.ai_desk.step = broken
    with caplog.at_level(logging.DEBUG):
        bot.run_cycle()
    text = log_text(caplog)
    assert "The AI desk's step failed" in text and "RuntimeError" in text
    assert SECRET.lower() not in text.lower() and "Traceback" not in text and not any(r.exc_info for r in caplog.records)
    assert SECRET.lower() not in str(bot.ai_desk.last_error).lower()


def test_g2_a_failure_while_preparing_the_round_logs_no_key(mk, caplog, monkeypatch):
    desk, main, clock = mk.started(answer=BUY_AAA, anthropic_key=SECRET)

    def boom(*a, **k):
        raise RuntimeError(f"cannot build the prompt for {SECRET}")
    monkeypatch.setattr(ai, "build_prompt", boom)
    with caplog.at_level(logging.DEBUG):
        desk.step()
    assert SECRET not in log_text(caplog) and not any(r.exc_info for r in caplog.records)
    rnd = desk._journal.get("ai_round")
    assert rnd["stage"] == "failed" and SECRET not in str(rnd) and SECRET not in str(messages(desk))


def test_g2_a_price_read_failure_logs_no_key(mk, caplog):
    desk, main, clock = mk.started(answer=BUY_AAA, anthropic_key=SECRET)
    desk.step()                                                   # buys AAA
    assert "AAAUSDT" in desk._journal.positions()
    main.market.prices["AAAUSDT"] = RuntimeError(f"price feed refused {SECRET}")
    clock.advance(minutes=30)
    with caplog.at_level(logging.DEBUG):
        desk.step()
    assert "no live price for AAAUSDT" in log_text(caplog) and SECRET not in log_text(caplog)


def test_g2_the_telegram_command_and_health_paths_log_and_say_no_key(tmp_path, caplog):
    bot, _, _ = wired_build(tmp_path, True, key=SECRET)

    def broken(*a, **k):
        raise RuntimeError(f"nope {SECRET}")
    bot.ai_desk.snapshot = broken
    with caplog.at_level(logging.DEBUG):
        reply = desk_main.aitrader_command(bot, "status")
        assert desk_main.ai_daily_block(bot) is None
        bot.ai_desk.state = broken
        assert health.ai_desk_on(bot) is False
        assert health.ai_desk_line(bot, bot.journal) is None
    assert "could not answer" in reply and SECRET not in reply
    assert SECRET not in log_text(caplog) and not any(r.exc_info for r in caplog.records)
    assert desk_main.ai_failure_text(SimpleNamespace(), RuntimeError(SECRET)) == "RuntimeError"      # no desk: type only


def test_g2_redaction_ignores_case():
    assert SECRET.upper() not in ai.redact(f"x {SECRET.upper()} y {SECRET}", [SECRET])
    assert ai.redact("x", [SECRET]) == "x"


# =============================================================== G5: one bad coin does not cost the others their day
@pytest.mark.parametrize("how", ["inf", "none", "text", "missing_key"])
def test_g5_a_coin_with_a_bad_older_candle_is_left_out_and_the_rest_are_asked(mk, how):
    desk, main, clock = mk.started(answer=answer_for(("BBBUSDT", "HOLD", 0.5), ("BTCUSDT", "HOLD", 0.5)))
    row = main.market.series["AAAUSDT"][-2]
    if how == "inf":
        row["close"] = float("inf")
    elif how == "none":
        row["close"] = None
    elif how == "text":
        row["close"] = "x"
    else:
        del row["high"]
    desk.step()
    rnd = desk._journal.get("ai_round")
    assert rnd["stage"] == "done" and len(main.llm.calls) == 1
    assert rnd["asked_coins"] == ["BBBUSDT", "BTCUSDT"] and rnd["bad_data"] == ["AAAUSDT"]
    assert '"AAA"' not in main.llm.calls[0]["prompt"]
    text = messages(desk)["2026-12-16:round"]
    assert "Not asked (a price figure was missing or not a number): AAA" in text and "internal error" not in text


def test_g5_if_every_coin_is_bad_the_day_fails_in_plain_words(mk):
    desk, main, clock = mk.started(answer=BUY_AAA)
    for s in main.market.series:
        main.market.series[s][-2]["close"] = None
    desk.step()
    rnd = desk._journal.get("ai_round")
    assert rnd["stage"] == "failed" and "no coin had usable finished daily prices" in rnd["why"] and not main.llm.calls


# =============================================================== M1: the stop rule is never without a floor
def memory_desk(main, clock):
    """An AI desk whose book lives in memory (the main journal is in memory too): cheap enough to kill at every write."""
    twin = copy.copy(main)
    twin.journal = Journal(":memory:", 10_000.0)
    return AIDesk(twin, clock=clock)


def test_m1_a_crash_anywhere_in_the_start_leaves_a_book_that_starts_again_with_its_floor(mk, monkeypatch):
    base, main, clock = mk(answer=BUY_AAA)
    clock.set("2026-12-15", 22, 0)
    real_set, seen = Journal.set, []

    def counting(self, key, value):
        seen.append(key)
        return real_set(self, key, value)
    counted = memory_desk(main, clock)
    monkeypatch.setattr(Journal, "set", counting)
    counted.step()
    monkeypatch.setattr(Journal, "set", real_set)
    total = len(seen)
    assert total >= 4 and "ai_floor" in seen and seen.index("ai_floor") < seen.index("ai_start")
    for crash_at in range(1, total + 1):
        n = {"n": 0}

        def dying(self, key, value, crash_at=crash_at, n=n):
            n["n"] += 1
            if n["n"] == crash_at:
                raise Crash()
            return real_set(self, key, value)
        fresh = memory_desk(main, clock)
        monkeypatch.setattr(Journal, "set", dying)
        with pytest.raises(Crash):
            fresh.step()
        monkeypatch.setattr(Journal, "set", real_set)
        fresh.step()                                              # the restarted desk finishes the start
        j = fresh._memory
        assert j.get("ai_start") and j.get("ai_floor") == 4250.0, crash_at
        assert [m["id"] for m in fresh.pending_messages()].count("start") == 1, crash_at
        j.set("cash", 3000.0)                                     # and the stop rule works from here
        clock.advance(hours=1)
        fresh.step()
        assert j.get("ai_halt"), crash_at
        clock.advance(hours=-1)


def test_m1_a_book_with_no_stored_floor_is_still_stopped_by_the_stop_rule(mk):
    desk, main, clock = mk.started(answer=BUY_AAA)
    desk.step()
    j = desk._journal
    j.set("ai_floor", None)                                       # the state a crash used to leave behind
    assert desk._floor(j) == 4250.0
    j.set("cash", 3000.0)
    clock.advance(hours=2)
    desk.step()
    halt = j.get("ai_halt")
    assert halt and halt["floor"] == 4250.0 and not j.positions()
    assert desk.snapshot()["floor"] == 4250.0


# =============================================================== M2: a crash while finishing a round loses nothing
def a_round_after_a_crash(tmp_path, crash_at, then, answer):
    """Run the first round, killing the process at its `crash_at`-th journal write; restart; then carry on as `then` says
    (the same day, the next day, or after the owner switched the desk off). Returns what to check."""
    desk, main, clock = build(tmp_path, answer=answer)
    start_book(desk, clock)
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
    if then == "next_day":
        advance_day(desk, main, clock, "2026-12-17")
    elif then == "off":
        assert desk.set_switch("off")["changed"]
    for _ in range(3):
        desk.step()
        clock.advance(minutes=10)
    j = desk._journal
    out = {"stage_at_crash": stage, "calls": len(main.llm.calls), "ids": [m["id"] for m in desk.pending_messages()],
           "days": j.get("ai_days") or [], "positions": list(j.positions()), "round": j.get("ai_round"),
           "buys": j.db.execute("SELECT COUNT(*) FROM orders WHERE side='BUY' AND ok=1").fetchone()[0],
           "cash": j.cash, "held_cost": sum(p["cost"] for p in j.positions().values()),
           "balance": float(j.get("starting_balance"))}
    desk.close()
    return out


def total_writes_in_a_round(tmp_path):
    desk, main, clock = build(tmp_path, answer=BUY_AAA)
    start_book(desk, clock)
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


@pytest.mark.parametrize("then", ["same_day", "next_day", "off"])
def test_m2_a_round_that_was_carried_out_is_counted_and_announced_whenever_the_desk_comes_back(tmp_path, then):
    """The reviewer's case (a kill after the stage was saved lost the day's count and message) and the advisor's edge (a
    restart after midnight or after 'off' must not cancel or expire a round that really ran)."""
    total = total_writes_in_a_round(tmp_path / "count")
    assert total >= 15
    finishing = 0
    for crash_at in range(1, total + 1):
        out = a_round_after_a_crash(tmp_path / f"{then}-{crash_at}", crash_at, then, BUY_AAA)
        # one Claude call a day, and never two positions in one coin. (A kill between the order and the position can leave one
        # extra filled-order ROW; the book still holds a single position and the cash identity holds: it is not a double buy.)
        assert out["calls"] <= (2 if then == "next_day" else 1) and len(out["positions"]) <= 1, (crash_at, out)
        # the money invariant the "not a double buy" claim rests on: the practice cash moved by exactly what the (one)
        # position cost, never twice (cash only changes where a position is opened or closed, not where an order is logged)
        assert abs(out["cash"] + out["held_cost"] - out["balance"]) < 0.005, (crash_at, out)
        day = [d for d in out["days"] if d["day"] == "2026-12-16"]
        if out["stage_at_crash"] in ("finishing", "done"):
            finishing += 1
            assert [d["outcome"] for d in day] == ["decided"], (crash_at, out["stage_at_crash"], day)
            assert out["ids"].count("2026-12-16:round") == 1, (crash_at, out["ids"])
            assert not any(i.endswith(":fail") for i in out["ids"]), (crash_at, out["ids"])
        assert [d["outcome"] for d in day].count("decided") <= 1
    assert finishing >= 2                                          # the crash points inside the finish were really visited


# =============================================================== M9: an orphan order row is a log row, never money
def test_m9_a_kill_between_the_buy_order_and_the_position_moves_the_cash_exactly_once(tmp_path, monkeypatch):
    """The reviewer's nit, kept honest: the kill leaves an extra filled-order ROW (a second BUY after the restart), but the
    book holds one position and the cash moved once, by what that one position cost. Nothing the owner reads counts orders."""
    desk, main, clock = build(tmp_path, answer=BUY_AAA)
    start_book(desk, clock)
    real = Journal.open_position
    calls = {"n": 0}

    def dying(self, *a, **k):
        calls["n"] += 1
        if calls["n"] == 1:
            raise Crash()
        return real(self, *a, **k)
    monkeypatch.setattr(Journal, "open_position", dying)
    with pytest.raises(Crash):
        desk.step()
    j = desk._journal
    assert j.db.execute("SELECT COUNT(*) FROM orders WHERE side='BUY' AND ok=1").fetchone()[0] == 1 and not j.positions()
    assert j.cash == float(j.get("starting_balance"))                       # the order row moved no money
    desk.close()
    desk = AIDesk(main, clock=clock)
    for _ in range(3):
        desk.step()
        clock.advance(minutes=10)
    j = desk._journal
    assert list(j.positions()) == ["AAAUSDT"] and len(main.llm.calls) == 1
    cost = j.positions()["AAAUSDT"]["cost"]
    assert abs(j.cash - (float(j.get("starting_balance")) - cost)) < 0.005
    round_text = messages(desk)["2026-12-16:round"]
    assert round_text.count("Risk Manager: bought $") == 1                    # the message tells of one buy, not two
    desk.close()


def test_m9_a_kill_between_the_sell_order_and_the_close_gives_one_closed_trade_and_the_cash_once(tmp_path, monkeypatch):
    """The mirror on the sell side."""
    desk, main, clock = build(tmp_path, answer=BUY_AAA)
    start_book(desk, clock)
    desk.step()
    j = desk._journal
    balance, cost = float(j.get("starting_balance")), j.positions()["AAAUSDT"]["cost"]
    assert abs(j.cash - (balance - cost)) < 0.005
    desk.close()
    desk = AIDesk(main, clock=clock)
    advance_day(desk, main, clock, "2026-12-17")
    main.llm.answer = answer_for(("AAAUSDT", "SELL", 0.9))
    real = Journal.close_position
    calls = {"n": 0}

    def dying(self, *a, **k):
        calls["n"] += 1
        if calls["n"] == 1:
            raise Crash()
        return real(self, *a, **k)
    monkeypatch.setattr(Journal, "close_position", dying)
    with pytest.raises(Crash):
        desk.step()
    desk.close()
    desk = AIDesk(main, clock=clock)
    for _ in range(3):
        desk.step()
        clock.advance(minutes=10)
    j = desk._journal
    trades = j.db.execute("SELECT cost, proceeds FROM closed_trades").fetchall()
    assert not j.positions() and len(trades) == 1
    assert abs(j.cash - (balance - trades[0][0] + trades[0][1])) < 0.005     # one sale paid in once
    desk.close()


# =============================================================== M3: a stop that cannot be checked is never silent
def one_bought_position(mk, **kw):
    desk, main, clock = mk.started(answer=BUY_AAA, **kw)
    desk.step()
    pos = desk._journal.positions()["AAAUSDT"]
    return desk, main, clock, pos


@pytest.mark.parametrize("error", [KeyError("t"), requests.ConnectionError("feed down")])
def test_m3_a_broken_minute_feed_with_the_price_under_the_stop_still_sells_and_tells_the_owner(mk, error):
    desk, main, clock, pos = one_bought_position(mk)

    def broken(sym, since):
        raise error
    main.market.range_since = broken
    main.market.prices["AAAUSDT"] = pos["stop_loss"] * 0.9
    clock.advance(minutes=30)
    desk.step()
    j = desk._journal
    assert not j.positions() and j.db.execute("SELECT exit_reason FROM closed_trades").fetchone()[0].startswith("stop-loss")
    snap = desk.snapshot()
    assert snap["last_error"] and "stop check for AAA" in snap["last_error"]["text"]
    assert "2026-12-16:error" in messages(desk) and "stop check for AAA" in messages(desk)["2026-12-16:error"]
    assert "stop check" in (rep.health_line(snap) or "")


def test_m3_a_broken_feed_with_the_price_above_the_stop_keeps_the_position_and_says_so(mk):
    desk, main, clock, pos = one_bought_position(mk)

    def broken(sym, since):
        raise KeyError("t")
    main.market.range_since = broken
    clock.advance(minutes=30)
    desk.step()
    assert "AAAUSDT" in desk._journal.positions()
    assert "stop check for AAA" in desk.snapshot()["last_error"]["text"]
    main.market.range_since = lambda sym, since: None             # the feed is back: the next clean step clears the error
    clock.advance(minutes=30)
    desk.step()
    assert desk.snapshot()["last_error"] is None


def test_m3_a_healthy_feed_reports_nothing(mk):
    desk, main, clock, pos = one_bought_position(mk)
    clock.advance(minutes=30)
    desk.step()
    assert desk.snapshot()["last_error"] is None and "2026-12-16:error" not in messages(desk)


def test_m3_a_failed_trailing_check_is_reported_too(mk, monkeypatch):
    desk, main, clock, pos = one_bought_position(mk)

    def boom(self, *a, **k):
        raise ValueError("trail broke")
    monkeypatch.setattr(aidesk.AIBook, "_trail", boom)
    clock.advance(minutes=30)
    desk.step()
    assert "trailing stop for AAA" in desk.snapshot()["last_error"]["text"] and "AAAUSDT" in desk._journal.positions()


# =============================================================== F8: an error does not swallow the round's reason
def test_f8_an_error_and_a_failed_round_on_the_same_day_are_both_told(mk):
    desk, main, clock = mk.started(answer=BUY_AAA, llm=None)
    desk.note_error(RuntimeError("something odd"))
    desk.step()
    msgs = messages(desk)
    assert "internal error" in msgs["2026-12-16:error"]
    assert "no Claude key is set" in msgs["2026-12-16:fail"]


# =============================================================== M4 and F2: the figures in the daily message
def test_m4_the_change_is_since_the_last_round_and_the_first_round_has_none(mk):
    desk, main, clock = mk.started(answer=BUY_AAA)
    desk.step()
    first = messages(desk)["2026-12-16:round"]
    assert "since the last round" not in first
    j = desk._journal
    advance_day(desk, main, clock, "2026-12-17")
    main.market.series["AAAUSDT"][-1]["close"] *= 1.2
    main.market.prices["AAAUSDT"] = main.market.series["AAAUSDT"][-1]["close"]
    desk.step()
    second = messages(desk)["2026-12-17:round"]
    days = {d["day"]: d for d in j.get("ai_days")}
    expected = (days["2026-12-17"]["equity"] / days["2026-12-16"]["equity"] - 1) * 100
    shown = float(re.search(r"since the last round ([+-][0-9.]+)%", second).group(1))
    assert expected > 0.5 and shown == pytest.approx(expected, abs=0.011)


def test_f2_the_percentages_in_the_message_are_not_rounded_twice():
    facts = ai.book_facts(start=5000.0, equity=5017.0, cash=5017.0, peak=5017.0, day_start=5000.0, positions=[], closed=[])
    assert facts["account"]["return_pct"] == 0.34 and facts["account"]["day_change_pct"] == 0.34
    text = rep.round_message("2026-12-16", [], {}, {}, {**facts["account"]}, 0.0, 0.0)
    assert "(+0.34% since start)" in text
    assert rep.pct(-0.001, 2) == "+0.00%" and rep.pct(-0.04, 1) == "+0.0%" and rep.pct(None) == "n/a"
    assert rep.usd(0.0) == "$0.00" and rep.usd(0.004) == "$0.004" and rep.usd(0.03) == "$0.03"


def test_f2_the_round_message_and_the_status_show_the_same_percent(mk):
    desk, main, clock = mk.started(answer=BUY_AAA)
    desk.step()
    from_message = re.search(r"\(([+-][0-9.]+)% since start\)", messages(desk)["2026-12-16:round"]).group(1)
    from_status = re.search(r"\(([+-][0-9.]+)% since start\)", rep.status_text(desk.snapshot())).group(1)
    assert from_message == from_status


# =============================================================== M5: what the limits mean, said honestly
def test_m5_three_slots_of_ten_percent_is_a_few_percent_and_eight_slots_is_not():
    three = rep.first_message(5000.0, ai.cost_range(""), LIMITS)
    assert "at most about 30% of the account is ever in coins" in three and "a good run is a few percent" in three
    eight = rep.first_message(5000.0, ai.cost_range(""), {**LIMITS, "max_open_positions": 8})
    assert "up to 80% of the account can be in coins at once" in eight and "tens of percent" in eight
    assert "a few percent" not in eight and "not a fortune" not in eight
    assert "at most about 80%" not in eight


def test_m5_the_status_prints_the_most_that_is_in_coins(mk):
    desk, main, clock = mk.started(answer=BUY_AAA, max_open_positions=8)
    desk.step()
    assert "at most about 80% of the account in coins at once" in rep.status_text(desk.snapshot())


# =============================================================== M6 and F15: the marks are compared unrounded
def test_m6_the_verdict_inputs_are_not_rounded(mk):
    desk, main, clock = mk.started(answer=answer_for(("AAAUSDT", "HOLD", 0.5)))
    desk.step()
    j = desk._journal
    when_closed = "2026-11-01T00:00:00+00:00"
    for pnl in (129.6, -100.0):
        j.db.execute("INSERT INTO closed_trades (symbol, opened_at, closed_at, entry_price, exit_price, qty, cost, proceeds, "
                     "pnl, pnl_pct, exit_reason) VALUES ('AAAUSDT', ?, ?, 100, 100, 1, 100, 100, ?, ?, 'ai decision')",
                     (when_closed, when_closed, pnl, pnl))
    j.db.commit()
    inputs = desk._stats(j, main.journal)["verdict_inputs"]
    assert inputs["profit_factor"] == pytest.approx(1.296, abs=1e-9)
    failed = ai.verdict({**inputs, "elapsed_days": 100, "decided_days": 90, "closed": 40})["failed"]
    assert any(f.startswith("profit factor") for f in failed)
    assert aidesk._max_drawdown(5000.0, [], 4499.8) == pytest.approx(10.004)


# =============================================================== F1: the stop level the status prints is the real one
def test_f1_after_a_resume_the_status_shows_the_floor_in_force(mk):
    desk, main, clock = mk.started(answer=BUY_AAA)
    desk.step()
    j = desk._journal
    assert "stop rule at $4,250.00 (85% of the start)" in rep.status_text(desk.snapshot())
    j.set("cash", 3000.0)
    clock.advance(hours=2)
    desk.step()
    assert j.get("ai_halt")
    desk.request_resume()
    clock.advance(hours=1)
    desk.step()
    floor = j.get("ai_floor")
    assert floor < 4250.0
    status = rep.status_text(desk.snapshot())
    assert f"stop rule at {rep.money(floor)} (85% of the account when it was last resumed)" in status
    assert "85% of the start" not in status


# =============================================================== F7: the help text follows the live switch
def test_f7_help_follows_the_live_state_and_the_default_text_is_unchanged():
    s = Settings(strategy="trend")
    assert desk_main.help_text(s) == desk_main.help_text(s, False) and "only /review uses AI" in desk_main.help_text(s)
    assert "the AI desk use AI" in desk_main.help_text(s, True)         # switched on from Telegram, the file says off
    assert "only /review uses AI" in desk_main.help_text(Settings(strategy="trend", ai_trader="paper"), False)
    assert desk_main.help_text(Settings(offline=True)) is desk_main.HELP_TEXT


# =============================================================== F9: one date for one round
def test_f9_a_failure_message_and_the_status_name_the_round_the_same_way(mk):
    desk, main, clock = mk.started(answer=BUY_AAA, llm=None)
    desk.step()
    name = rep.round_name("2026-12-16")
    assert name == "17 Dec (16 Dec close)"
    assert name in messages(desk)["2026-12-16:fail"]
    assert name in rep.status_text(desk.snapshot())
    assert "round of 17 Dec" in rep.status_text(desk.snapshot())


# =============================================================== F10: plain-language polish
def test_f10_small_things_the_owner_reads(mk):
    back = rep.resumed_message(4200.0, 3570.0, 5000.0, 14)
    assert "a pause of 14 days after it trips" in back
    desk, main, clock = mk.started(answer={"decisions": [decision("ZZZ", "BUY", 0.9)]})
    desk.step()
    status = rep.status_text(desk.snapshot())
    assert "usable: the answer had no usable decision" in status and "usable (" not in status
    assert "Looks at the pass mark" not in status and "(from the settings file (" not in status
    assert "The first round runs at the first check" not in status            # a round has run (and failed): not the first any more
    first = rep.first_message(5000.0, ai.cost_range(""), LIMITS)
    assert "What to expect: the AI can only buy" in first and "Protection: the real protections" in first
    assert "profit factor (money won divided by money lost)" in first


# =============================================================== F11 and F12: the cost and the missing key, up front
def test_f11_the_cost_is_in_the_reply_to_on_and_in_both_statuses(mk):
    cost = ai.cost_range("")
    reply = rep.switch_reply({"state": "on", "reason": "ok", "changed": True}, cost=cost)
    assert rep.usd(cost.typical) in reply and "a day" in reply and "00:00 UTC" in reply
    desk, main, clock = mk(answer=BUY_AAA, setting="off")
    never = rep.status_text(desk.snapshot())
    assert "never switched on" in never and rep.usd(ai.cost_range(main.base.claude_model).typical) in never
    assert "a few cents a day" not in never
    desk2, main2, clock2 = mk.started(answer=BUY_AAA)
    desk2.step()
    running = rep.status_text(desk2.snapshot())
    assert "Expected AI cost: about" in running and "Spent today: $0.03" in running


def test_f12_without_a_key_the_first_message_says_so_at_the_top(mk):
    text = rep.first_message(5000.0, ai.cost_range(""), LIMITS, no_key=True)
    assert text.splitlines()[1].startswith("⚠️ No Claude key is set")
    assert "No Claude key" not in rep.first_message(5000.0, ai.cost_range(""), LIMITS)
    desk, main, clock = mk(answer=BUY_AAA, llm=None)
    clock.set("2026-12-15", 22, 0)
    desk.step()
    assert "No Claude key is set" in messages(desk)["start"]


# =============================================================== M7 and F6 are in test_ai_trader_logic.py; F13: the no-skill claim
def no_skill_pass_share(move, runs=20_000, seed=11, position=0.10, trades=30):
    """The share of traders with no skill who would meet the pass mark: each of 30 trades is a coin flip of +move% or
    -move% on 10% of the account, less the 0.3% round-trip cost; the main desk is at 0%. Marks: ended above the start,
    profit factor 1.3, worst drop 10%, never at the 85% stop."""
    rng = random.Random(seed)
    passed = 0
    for _ in range(runs):
        eq, peak, worst, gain, loss, halted = 1.0, 1.0, 0.0, 0.0, 0.0, False
        for _ in range(trades):
            r = (move if rng.random() < 0.5 else -move) / 100 - ai.AI_ROUND_TRIP_COST
            pnl = eq * position * r
            eq += pnl
            gain, loss = (gain + pnl, loss) if pnl > 0 else (gain, loss - pnl)
            peak = max(peak, eq)
            worst = max(worst, (peak - eq) / peak)
            halted = halted or eq <= ai.AI_STOP_FRACTION
        pf_ok = loss == 0 or gain / loss >= ai.AI_PASS_PROFIT_FACTOR
        passed += eq > 1.0 and pf_ok and worst * 100 <= ai.AI_PASS_MAX_DRAWDOWN_PCT and not halted
    return passed / runs


@pytest.mark.parametrize("move", [4.0, 9.0])
def test_f13_a_trader_with_no_skill_passes_roughly_one_time_in_ten_to_one_in_five(move):
    share = no_skill_pass_share(move)
    assert 0.07 <= share <= 0.25, share
    assert "one time in ten to one time in five" in ai.PASS_CAVEAT


# =============================================================== the default is still nothing (R2) with these fixes
def test_the_fixes_change_nothing_with_the_ai_desk_off(tmp_path):
    bot, market, s = wired_build(tmp_path, False)
    with golden.frozen(FIRST) as clock:
        bot.run_cycle()
        market.series = falling("2026-12-17")
        market.prices = {sym: rows[-1]["close"] for sym, rows in market.series.items()}
        to(clock, ROUND)
        bot.run_cycle()
    assert not (tmp_path / "ai_desk.db").exists() and not (tmp_path / "ai_desk.lock").exists()
    assert bot.ai_desk.pending_messages() == [] and bot.ai_desk.last_error is None


# =============================================================== F6: a halted book that stops deciding names its failure
def verdict_stats(**kw):
    base = dict(elapsed_days=100, decided_days=95, closed=35, wins=20, return_after_bill_pct=4.0, main_return_pct=1.0,
                main_label="trend desk", profit_factor=1.6, max_drawdown_pct=6.0, ever_halted=False)
    base.update(kw)
    return base


def test_f6_a_halted_book_that_stops_deciding_says_it_failed_never_halted():
    # 26 weeks, too few trades: INACTIVE (R7), with the halt named
    v = ai.verdict(verdict_stats(elapsed_days=190, decided_days=60, closed=12, ever_halted=True))
    assert v["verdict"] == "INACTIVE" and "never halted" in v["note"] and "decided only 60 of 190 days" in v["note"]
    # 26 weeks, enough trades, too few decided days: the added verdict, with the halt named
    v = ai.verdict(verdict_stats(elapsed_days=190, decided_days=120, closed=40, ever_halted=True))
    assert v["verdict"] == "NOT ENOUGH DAYS DECIDED" and "never halted" in v["note"]
    # still young: it is already known to have failed
    v = ai.verdict(verdict_stats(elapsed_days=60, decided_days=30, closed=5, ever_halted=True))
    assert v["verdict"] == "TOO EARLY" and "already failed: never halted" in v["note"] and not v["final"]
    # evidence in: NOT PROVEN, naming the mark
    v = ai.verdict(verdict_stats(ever_halted=True))
    assert v["verdict"] == "NOT PROVEN" and any("never halted" in f for f in v["failed"])


# =============================================================== F15: the marks are compared unrounded
@pytest.mark.parametrize("field,value,mark", [("profit_factor", 1.296, "profit factor"), ("max_drawdown_pct", 10.004, "worst drop"),
                                              ("return_after_bill_pct", -0.004, "ended above its start")])
def test_f15_a_figure_that_only_rounds_to_the_mark_does_not_pass(field, value, mark):
    v = ai.verdict(verdict_stats(**{field: value}))
    assert v["verdict"] == "NOT PROVEN" and any(f.lower().startswith(mark) or mark in f.lower() for f in v["failed"]), v["failed"]
    assert ai.verdict(verdict_stats())["verdict"] == "PASS"
