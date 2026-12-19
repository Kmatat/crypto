"""The 'a daily experiment behaves exactly as it did in 1.10.0' record (not a test file: pytest does not collect it).

Why this exists. Version 1.11.0 gives the AI desk an hourly rhythm next to the daily one. An experiment that was started
as DAILY (every experiment from 1.10.0) must go on exactly as before: the same rounds, the same prompts, the same messages,
the same journal rows, the same verdict. A comparison of the new code with itself could never show that, so the record is
the one made on the UNTOUCHED 1.10.0 tree: tests/fixtures/ai_daily_golden.json holds, for every scenario below, the
SHA-256 of its normalised record plus a short readable summary. tests/test_ai_trader_hourly_legacy.py replays the same
scenarios on the current code and demands the same digests.

The scenarios use only code that existed in 1.10.0 (the shared helpers' `build`, `advance_day`, `answer_for`, the wired
`build`/`real_meter`), so this file can regenerate the record on an old tree:
    python -m tests.ai_daily_golden --write <path of the fixture>      (run it in a copy made with `git archive` of 1.10.0)
Do that only on an untouched 1.10.0 copy: the record is the promise.

Scenarios: D1 a scripted week (buy, sell, a failed call, an unusable answer, a missed day, a re-buy), S1 a stop-out with its
exit message, S2 a halt and a resume, S3 more than 30 queued messages, S4 an 85-day run that latches a verdict of record, S5
the REAL Claude meter whose call times out on a daily round. The clock is frozen and moved together with the desk's clock.
The one normalisation beyond rounding to six digits and hiding random order ids: the key 'cadence' of the stored start
record is left out (1.11.0 writes it, 1.10.0 did not); the number left out is part of the record."""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import re
import sys
import tempfile
from pathlib import Path

from tests import ai_helpers as H
from tests import ai_wired as W
from tests import golden_default_off as golden
from trader import aidesk_report as rep

UTC = dt.timezone.utc
FIXTURE = Path(__file__).parent / "fixtures" / "ai_daily_golden.json"
ORDER_ID = re.compile(r"\b(paper|agent)-[0-9a-f]{8,}\b")


def norm(v):
    if isinstance(v, dict):
        return {str(k): norm(x) for k, x in sorted(v.items(), key=lambda kv: str(kv[0]))}
    if isinstance(v, (list, tuple)):
        return [norm(x) for x in v]
    if isinstance(v, float):
        return float(f"{v:.6g}")
    if isinstance(v, str):
        return ORDER_ID.sub(lambda m: m.group(1) + "-<ID>", v)
    return v


class SyncClock(H.Clock):
    """The desk's injected clock, kept equal to the frozen wall clock."""

    def __init__(self, at, wall):
        self._wall = wall
        super().__init__(at)

    @property
    def at(self):
        return self._at

    @at.setter
    def at(self, value):
        self._at = value
        self._wall.t = value.timestamp()


class Record:
    def __init__(self):
        self.sections: dict = {}
        self.dropped_cadence_keys = 0

    def dump(self, j) -> dict:
        out = {"state": {}}
        for row in j.db.execute("SELECT key, value FROM state ORDER BY key"):
            val = json.loads(row[1])
            if row[0] == "ai_start" and isinstance(val, dict) and "cadence" in val:
                val = {k: x for k, x in val.items() if k != "cadence"}
                self.dropped_cadence_keys += 1
            out["state"][row[0]] = norm(val)
        for table, cols in (("decisions", "symbol, action, confidence, source, combined_score, reasoning, risk_approved, risk_reason, reports"),
                            ("orders", "symbol, side, ok, qty, avg_price, quote, fee, reason, error"),
                            ("positions", "symbol, qty, entry_price, cost, stop_loss, take_profit, protected"),
                            ("closed_trades", "symbol, entry_price, exit_price, qty, cost, proceeds, pnl, pnl_pct, exit_reason"),
                            ("equity", "equity, cash"), ("events", "kind, text")):
            out[table] = [norm(list(r)) for r in j.db.execute(f"SELECT {cols} FROM {table} ORDER BY rowid")]
        return out

    def finish(self, name: str, desk, extra: dict | None = None) -> None:
        j = desk._journal
        snap = desk.snapshot()
        self.sections[name] = {
            "outbox": norm([{"id": m["id"], "silent": m.get("silent"), "text": m["text"]} for m in desk.pending_messages()]),
            "journal": self.dump(j), "status_text": rep.status_text(snap), "health_line": rep.health_line(snap),
            "daily_block": rep.daily_block(snap), "scoreboard": rep.scoreboard_text(snap), "verdict": norm(snap["verdict"]),
            **(extra or {})}
        desk.close()


def _fresh(tmp, wall, answer):
    desk, main_, clock0 = H.build(Path(tmp), answer=answer)
    clock = SyncClock(clock0.at, wall)
    desk._clock = clock
    return desk, main_, clock


def _start(desk, clock):
    clock.set("2026-12-15", 22, 0)
    desk.step()
    clock.set("2026-12-17", 0, 5)


def scenario_week(rec: Record, wall, flip_setting: bool = False) -> None:
    """D1: the scripted daily week. With flip_setting the owner changes the rhythm SETTING to hourly after the daily
    experiment began; nothing may change except one line of /aitrader status."""
    with tempfile.TemporaryDirectory() as tmp:
        desk, main_, clock = _fresh(tmp, wall, H.answer_for(("AAAUSDT", "BUY", 0.8), ("BTCUSDT", "BUY", 0.7), ("BBBUSDT", "HOLD", 0.5)))
        llm, steps = main_.llm, []

        def step(label):
            desk.step()
            j = desk._journal
            steps.append({"label": label, "clock": clock.at.isoformat(), "calls": len(llm.calls),
                          "outbox": norm(desk.pending_messages()),
                          "ai_round": norm(j.get("ai_round")) if j else None,
                          "ai_days": norm(j.get("ai_days")) if j else None})

        clock.set("2026-12-15", 22, 0)
        step("start")
        clock.set("2026-12-17", 0, 5)
        if flip_setting:
            main_.s.ai_trader_cadence = "hourly"
        step("day 1 round: buy AAA and BTC, hold BBB")
        clock.advance(hours=1)
        step("same day again: nothing more")
        H.advance_day(desk, main_, clock, "2026-12-17")
        llm.answer = H.answer_for(("AAAUSDT", "SELL", 0.9), ("BTCUSDT", "HOLD", 0.5), ("BBBUSDT", "BUY", 0.65))
        step("day 2 round: sell AAA, buy BBB")
        H.advance_day(desk, main_, clock, "2026-12-18")
        llm.failure = "status 401"
        step("day 3: the call fails")
        H.advance_day(desk, main_, clock, "2026-12-19")
        llm.failure = None
        llm.answer = {"decisions": []}
        step("day 4: an unusable answer")
        H.advance_day(desk, main_, clock, "2026-12-20")
        clock.set("2026-12-21", 7, 0)
        step("day 5: the desk was not there in the first 6 hours (missed)")
        H.advance_day(desk, main_, clock, "2026-12-21")
        llm.answer = H.answer_for(("AAAUSDT", "BUY", 0.85), ("BTCUSDT", "SELL", 0.7), ("BBBUSDT", "HOLD", 0.5))
        step("day 6 round: buy AAA again (daily has no re-buy lockout), sell BTC")
        prompts = [{"caller": c["caller"], "system": c["system"], "prompt": c["prompt"]} for c in llm.calls]
        snap = desk.snapshot()
        extra = {"steps": steps, "prompts": prompts, "cost_text": rep.cost_text(snap["cost"])}
        name = "d1_week_flipped" if flip_setting else "d1_week"
        rec.finish(name, desk, extra)


def scenario_stop_out(rec: Record, wall) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        desk, main_, clock = _fresh(tmp, wall, H.answer_for(("AAAUSDT", "BUY", 0.8), ("BTCUSDT", "BUY", 0.7), ("BBBUSDT", "HOLD", 0.5)))
        _start(desk, clock)
        desk.step()
        pos = desk._journal.positions()["AAAUSDT"]
        H.advance_day(desk, main_, clock, "2026-12-17")
        main_.llm.answer = H.answer_for(("AAAUSDT", "HOLD", 0.5), ("BTCUSDT", "HOLD", 0.5), ("BBBUSDT", "HOLD", 0.5))
        main_.market.ranges["AAAUSDT"] = (pos["stop_loss"] * 0.9, pos["entry_price"], 1_700_000_000_000)
        desk.step()
        desk.step()
        rec.finish("s1_stop_out", desk, {"calls": len(main_.llm.calls)})


def scenario_halt_resume(rec: Record, wall) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        desk, main_, clock = _fresh(tmp, wall, H.answer_for(("AAAUSDT", "BUY", 0.8), ("BTCUSDT", "BUY", 0.7), ("BBBUSDT", "HOLD", 0.5)))
        _start(desk, clock)
        desk.step()
        j = desk._journal
        j.set("cash", 3000.0)
        clock.advance(minutes=10)
        desk.step()
        halt = norm(j.get("ai_halt"))
        reply = desk.request_resume()
        clock.advance(minutes=10)
        desk.step()
        desk.step()
        after = norm(j.get("ai_halt"))
        H.advance_day(desk, main_, clock, "2026-12-17")
        main_.llm.answer = H.answer_for(("AAAUSDT", "BUY", 0.8), ("BTCUSDT", "HOLD", 0.7), ("BBBUSDT", "HOLD", 0.5))
        desk.step()
        rec.finish("s2_halt_resume", desk, {"halt": halt, "resume_reply": reply, "halt_after_resume": after})


def scenario_many_messages(rec: Record, wall) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        desk, main_, clock = _fresh(tmp, wall, None)
        _start(desk, clock)
        day = "2026-12-16"
        for i in range(40):
            main_.llm.failure = "status 500" if i % 2 else "status 401"
            desk.step()
            day = (dt.date.fromisoformat(day) + dt.timedelta(days=1)).isoformat()
            H.advance_day(desk, main_, clock, day)
        rec.finish("s3_many_messages", desk, {"pending": len(desk.pending_messages())})


def scenario_latch(rec: Record, wall) -> None:
    buy = H.answer_for(("AAAUSDT", "BUY", 0.8), ("BTCUSDT", "HOLD", 0.7), ("BBBUSDT", "BUY", 0.7))
    sell = H.answer_for(("AAAUSDT", "SELL", 0.8), ("BTCUSDT", "HOLD", 0.7), ("BBBUSDT", "SELL", 0.7))
    with tempfile.TemporaryDirectory() as tmp:
        desk, main_, clock = _fresh(tmp, wall, buy)
        _start(desk, clock)
        day = "2026-12-16"
        for i in range(92):
            main_.llm.answer = buy if i % 2 == 0 else sell
            desk.step()
            day = (dt.date.fromisoformat(day) + dt.timedelta(days=1)).isoformat()
            H.advance_day(desk, main_, clock, day)
        rec.finish("s4_latch", desk, {"verdict_of_record": norm(desk._journal.get("ai_verdict"))})


def scenario_real_meter_timeout(rec: Record) -> None:
    import anthropic
    e = anthropic.APITimeoutError.__new__(anthropic.APITimeoutError)
    e.message = "Request timed out."
    with golden.frozen(W.FIRST) as clock, tempfile.TemporaryDirectory() as tmp:
        bot, market, _ = W.build(Path(tmp), True, key="not-a-real-key")
        bot.llm = W.real_meter(bot.journal, text="", raises=e)
        bot.run_cycle()
        market.series = W.falling("2026-12-17")
        market.prices = {sym: rows[-1]["close"] for sym, rows in market.series.items()}
        W.to(clock, W.ROUND)
        bot.run_cycle()
        rec.sections["s5_real_meter_timeout"] = {
            "texts": [m["text"] for m in bot.ai_desk.pending_messages()], "last_failure": bot.llm.last_failure,
            "spent_today": norm(bot.llm.spent_today), "main_journal": norm(golden.dump(bot.journal))}
        bot.ai_desk.close()


def run_all(flip_setting: bool = False) -> Record:
    rec = Record()
    with golden.frozen(dt.datetime(2026, 12, 15, 22, 0, tzinfo=UTC)) as wall:
        scenario_week(rec, wall, flip_setting=flip_setting)
        scenario_stop_out(rec, wall)
        scenario_halt_resume(rec, wall)
        scenario_many_messages(rec, wall)
        scenario_latch(rec, wall)
    scenario_real_meter_timeout(rec)
    return rec


def digest(section) -> str:
    return hashlib.sha256(json.dumps(section, sort_keys=True, default=str).encode()).hexdigest()


def summary(rec: Record) -> dict:
    """A short, human-readable account of each scenario, kept next to the digests so a failing test says what changed."""
    s = rec.sections
    week = s.get("d1_week") or s.get("d1_week_flipped")
    return {
        "d1_week": {"calls": [x["calls"] for x in week["steps"]], "outbox_ids": [m["id"] for m in week["outbox"]],
                    "orders": len(week["journal"]["orders"]), "closed_trades": len(week["journal"]["closed_trades"])},
        "s1_stop_out": {"outbox_ids": [m["id"] for m in s["s1_stop_out"]["outbox"]]},
        "s2_halt_resume": {"outbox_ids": [m["id"] for m in s["s2_halt_resume"]["outbox"]],
                           "resume_reply": s["s2_halt_resume"]["resume_reply"]},
        "s3_many_messages": {"pending": s["s3_many_messages"]["pending"]},
        "s4_latch": {"verdict": s["s4_latch"]["verdict_of_record"]["verdict"],
                     "closed_trades": len(s["s4_latch"]["journal"]["closed_trades"])},
        "s5_real_meter_timeout": {"last_failure": s["s5_real_meter_timeout"]["last_failure"]},
    }


def build_fixture(rec: Record) -> dict:
    sections = {k: v for k, v in rec.sections.items() if k != "d1_week_flipped"}
    return {"what": "SHA-256 of each scenario's normalised record, made on the untouched 1.10.0 tree",
            "digests": {name: digest(section) for name, section in sorted(sections.items())},
            "summary": summary(rec)}


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--write":
        record = run_all()
        Path(sys.argv[2]).write_text(json.dumps(build_fixture(record), indent=1, sort_keys=True) + "\n")
        print("wrote", sys.argv[2], "with", len(record.sections), "scenarios")
    else:
        print(__doc__)
