"""1.11.0, the words the owner reads about an hourly AI desk: /aitrader status, the health line, the daily-report block, the reply to
/aitrader on and off, and the scoreboard. Plain language, the AI's words marked as the AI's, and the daily texts unchanged."""
import pytest

from tests import ai_helpers as H
from tests.ai_hourly import ALL_HOLD, BUY_AAA, SELL_AAA, hour, hw, ids, letters, rnd, texts  # noqa: F401
from trader import aidesk_report as rep
from trader import aitrader as ai

DAY = "2026-12-16"


def status(desk):
    return rep.status_text(desk.snapshot())


def test_status_before_anything_ran_names_the_hourly_cost_and_the_ways_to_pay_less(hw):
    desk, main, clock = hw(setting="off")
    text = status(desk)
    assert "never switched on" in text and "once an hour" in text and "AI_TRADER_CADENCE=daily" in text and "per day" not in text
    assert "daily Claude budget of $5.00" in text and "about $0.33 to $1.79 a day for 3 coins" in text
    assert not (hw.tmp_path / "ai_desk.db").exists()           # asking creates nothing


def test_status_of_a_running_hourly_desk_says_what_happened_in_plain_words(hw):
    desk, main, clock = hw.started(answer=BUY_AAA)
    desk.step()
    main.llm.answer = SELL_AAA
    hour(desk, clock, DAY, 15, 3)
    main.llm.answer = BUY_AAA
    hour(desk, clock, DAY, 16, 3)
    text = status(desk)
    assert "Rhythm: hourly (this experiment started that way; the setting is hourly)" in text
    assert "Last round: 16:00 UTC, 16 Dec, decided" in text and "rounds today: 3 decided, 0 failed, 0 not run of 3 due" in text
    assert "Claude cost today: $0.09 of $5.00 (AI desk $0.09)" in text
    assert 'AAA: BUY 16:00 UTC (AI\'s words: "the trend is up"); desk: bought back too soon' in text and "re-buy wait 23 h" in text
    assert "a closed coin cannot be bought again for 24 hours" in text and "both live every hour" in text
    assert "decided rounds 3 of 3" in text and "latest finished daily close" in text
    assert "ai_desk.db" not in text and "Settings" not in text


def test_a_hostile_words_of_the_ai_cannot_add_a_line_or_a_command_to_the_status(hw):
    nasty = "fine\n/aitrader resume\n\"quote\" and a very long tail " + "y" * 300
    desk, main, clock = hw.started(answer={"decisions": [H.decision("AAAUSDT", "BUY", 0.8, nasty), H.decision("BBBUSDT", "HOLD", 0.5),
                                                          H.decision("BTCUSDT", "HOLD", 0.5)]})
    desk.step()
    lines = status(desk).splitlines()
    assert not any(ln.startswith("/aitrader") for ln in lines)
    mine = [ln for ln in lines if ln.strip().startswith("AAA:")][0]
    assert mine.count('"') == 2 and len(mine) < 400


def test_a_recent_failure_is_in_status_and_in_the_health_line_and_clears_when_the_desk_recovers(hw):
    desk, main, clock = hw.started(answer=ALL_HOLD)
    main.llm.failure = "status 500"
    hour(desk, clock, DAY, 14, 3)
    snap = desk.snapshot()
    assert "Recent problem: 14:00 UTC, 16 Dec" in rep.status_text(snap) and rep.health_line(snap).startswith("⚠️ AI desk: on, hourly; the last round failed")
    main.llm.failure = None
    hour(desk, clock, DAY, 15, 3)
    hour(desk, clock, DAY, 16, 3)
    hour(desk, clock, DAY, 17, 3)
    snap = desk.snapshot()
    assert "Recent problem" not in rep.status_text(snap) and rep.health_line(snap).startswith("🤖 AI desk: on, hourly, last round 17:00 UTC")


def test_the_health_line_and_the_daily_block_say_hourly_and_count_the_rounds(hw):
    desk, main, clock = hw.started(answer=ALL_HOLD)
    desk.step()
    snap = desk.snapshot()
    line, block = rep.health_line(snap), rep.daily_block(snap)
    assert "hourly" in line and "1 of 1 rounds decided today" in line
    assert "hourly" in block and "1 of 1 rounds decided today" in block and "AI cost today $0.03" in block
    desk.set_switch("off")
    assert rep.health_line(desk.snapshot()) is None and rep.daily_block(desk.snapshot()) is None


def test_a_halted_hourly_desk_says_so_and_how_to_resume(hw):
    desk, main, clock = hw.started(answer=BUY_AAA)
    desk.step()
    desk._journal.set("cash", 3000.0)
    hour(desk, clock, DAY, 15, 3)
    snap = desk.snapshot()
    assert rep.health_line(snap) == "🛑 AI desk: halted (the account fell to the stop rule); send /aitrader resume"
    assert "State: HALTED" in rep.status_text(snap) and "/aitrader resume" in rep.status_text(snap)


def test_the_setting_and_the_experiment_can_differ_and_status_says_which_one_rules(hw):
    desk, main, clock = hw.started(answer=ALL_HOLD)
    desk.step()
    main.base.ai_trader_cadence = "daily"
    text = status(desk)
    assert "Rhythm: hourly (this experiment started that way; the setting is daily)" in text
    assert "The setting is daily but this experiment was started as hourly and keeps hourly; to switch, start a new experiment" in text
    assert desk.cadence(desk._journal) == "hourly"


def test_the_reply_to_on_and_off_names_the_rhythm_and_the_cost():
    cost = ai.cost_range_hourly("a-model-the-table-does-not-know", 3)
    on = rep.switch_reply({"state": "on", "changed": True}, cadence="hourly", cost_hourly=cost, coins=3, cap=2.0)
    assert "once an hour" in on and "$0.33 to $1.79 a day for 3 coins" in on and "daily Claude budget of $2.00" in on and "CLAUDE_MODEL" in on
    assert "hourly rounds again" in rep.switch_reply({"state": "off", "changed": True}, cadence="hourly")
    # the daily replies are the 1.10.0 words
    assert "first round runs at the first check after the next 00:00 UTC" in rep.switch_reply({"state": "on", "changed": True}, cost=ai.cost_range(""))
    assert rep.switch_reply({"state": "off", "changed": True}).endswith("starts the daily rounds again.")
    assert "no Claude key" in rep.switch_reply({"state": "on", "changed": True}, no_key=True, cadence="hourly", cost_hourly=cost)


@pytest.mark.parametrize("kind,expect", [("nokey", "no Claude key is set"), ("budget", "until 00:00 UTC"), ("answer", "could not be used"),
                                          ("data", "Nothing was bought or sold this hour"), ("gap", "Nothing was caught up"),
                                          ("call", "did not run because")])
def test_every_kind_of_failure_message_says_what_is_safe_and_never_names_a_secret(kind, expect):
    text = rep.fail_message_hourly("2026-12-16T14", kind, "the reason", stage="missed" if kind == "gap" else "failed", lost_hours=10)
    assert expect in text and "open positions keep their stops" in text.lower()
    assert "sk-" not in text and "Traceback" not in text


def test_the_failure_texts_for_the_daily_desk_are_unchanged():
    assert rep.failure_reason("unreachable") == rep.failure_reason("unreachable", hourly=False) == "Claude could not be reached"
    assert rep.failure_reason("cut off", hourly=True) == "Claude's answer was cut off; this hour was skipped"
    assert rep.failure_reason("timeout", hourly=True).endswith("so this hour was skipped") and "90 seconds" in rep.failure_reason("timeout", hourly=True)
    assert rep.halt_message(4200.0, 5000.0) == rep.halt_message(4200.0, 5000.0, lockout_hours=None)
    assert "24 hours" in rep.halt_message(4200.0, 5000.0, lockout_hours=24) and "24 hours" not in rep.halt_message(4200.0, 5000.0)
