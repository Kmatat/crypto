"""1.11.0: the owner's side of an hourly AI desk: /aitrader (on, off, status, resume), who may use it, the older texts that say how
often the AI asks Claude, /health, the daily report and /aibudget.

The rule these tests pin: a running DAILY experiment (a start record without a rhythm, or with 'daily') gets the 1.10.0 words
everywhere, whatever AI_TRADER_CADENCE says now; a NEW experiment (no start record yet) and an hourly one get the hourly words,
the real cost against the owner's budget, the re-buy wait and the ways to pay less."""
import json
from types import SimpleNamespace

import pytest

from tests import golden_default_off as golden
from tests.ai_hourly import ALL_HOLD, hw, texts  # noqa: F401
from tests.ai_wired import FIRST, build, real_meter
from tests.test_ai_trader_telegram import OWNER, Phone, files, upd
from trader import __main__ as desk_main
from trader import aidesk_report as rep
from trader import aitrader as ai
from trader.health import ai_desk_line, ai_desk_on, ai_rhythm, health_text
from trader.notify import Telegram


def health(bot):
    return health_text(bot, bot.journal, "1.11.0", "2026-12-17T00:00:00+00:00", None, None)


# ---- /aitrader on and off ----
def test_on_for_a_new_experiment_says_hourly_the_real_cost_the_wait_before_a_buy_back_and_how_to_pay_less(tmp_path):
    bot, _, s = build(tmp_path, False, key="k", cadence="hourly", ai_daily_budget_usd=2.0)
    text = desk_main.aitrader_command(bot, "on")
    cost = ai.cost_range_hourly(s.claude_model, 3)
    assert "switched on" in text and "once an hour" in text and "00:00 UTC" not in text.split("Cost:")[0]
    assert f"${cost.low:.2f} to ${cost.busy:.2f} a day for 3 coins" in text and f"about ${cost.ceiling:.2f}" in text
    assert "daily Claude budget of $2.00" in text
    assert f"cannot be bought again for {ai.AI_REBUY_COOLDOWN_HOURS} hours" in text
    assert "AI_TRADER_CADENCE=daily" in text and "CLAUDE_MODEL" in text and "SYMBOLS" in text
    assert (tmp_path / "ai_desk.db").exists() and bot.ai_desk.state() == ("on", "telegram")


def test_on_for_a_new_experiment_with_the_daily_setting_says_the_1_10_0_words(tmp_path):
    bot, _, s = build(tmp_path, False, key="k", cadence="daily")
    text = desk_main.aitrader_command(bot, "on")
    assert text == rep.switch_reply({"state": "on", "reason": "ok", "changed": True}, no_key=False, cost=ai.cost_range(s.claude_model))
    assert "first round runs at the first check after the next 00:00 UTC" in text and "once an hour" not in text


def test_a_running_daily_experiment_keeps_its_words_whatever_the_setting_says(tmp_path):
    bot, _, s = build(tmp_path, False, key="k", llm=None, cadence="daily")
    with golden.frozen(FIRST):
        desk_main.aitrader_command(bot, "on")
        bot.run_cycle()                       # the first step writes the start record: a DAILY experiment
    assert bot.ai_desk.cadence(bot.ai_desk._memory or bot.ai_desk.reader()[0]) == "daily"
    s.ai_trader_cadence = "hourly"            # the owner edits the settings file afterwards
    off = desk_main.aitrader_command(bot, "off")
    assert off.endswith("starts the daily rounds again.") and "hourly" not in off
    on = desk_main.aitrader_command(bot, "on")
    assert on == rep.switch_reply({"state": "on", "reason": "ok", "changed": True}, cost=ai.cost_range(s.claude_model))
    assert "once an hour" not in on and "00:00 UTC" in on
    status = desk_main.aitrader_command(bot, "status")
    assert "setting is hourly but this experiment was started as daily and keeps daily" in status


def test_a_legacy_start_record_without_a_rhythm_is_daily_for_every_text(tmp_path):
    bot, _, s = build(tmp_path, True, key="k", llm=None, cadence="daily")
    with golden.frozen(FIRST):
        bot.run_cycle()
    j, close = bot.ai_desk.reader(write=True)
    start = j.get("ai_start")
    start.pop("cadence", None)
    j.set("ai_start", start)
    close()
    s.ai_trader_cadence = "hourly"
    assert bot.ai_desk.rhythm() == "daily" and ai_rhythm(bot) == "once a day"
    assert "once an hour" not in desk_main.aitrader_command(bot, "off") + desk_main.aitrader_command(bot, "on")


def test_status_and_resume_for_an_hourly_book_speak_hourly(hw):
    desk, main, clock = hw.started(answer=ALL_HOLD)
    clock.go("2026-12-16", 14, 3)
    desk.step()
    bot = SimpleNamespace(ai_desk=desk, llm=main.llm, base=main.base, journal=main.journal)
    text = desk_main.aitrader_command(bot, "status")
    assert "Rhythm: hourly" in text and "rounds today: 1 decided" in text and "Claude cost today" in text
    assert desk_main.aitrader_command(bot, "resume") == rep.resume_reply("not_halted") == \
        "🤖 The AI desk is not halted; there is nothing to resume."              # the command's own answer, not the helper's
    assert desk_main.aitrader_command(bot, "off").endswith("starts the hourly rounds again.")
    assert desk.state() == ("off", "telegram")


def test_a_command_from_another_chat_cannot_start_an_hourly_experiment(tmp_path):
    bot, _, _ = build(tmp_path, False, key="k", cadence="hourly")
    tg = Telegram("token", OWNER)
    out: list = []
    tg.send = lambda text, **kw: out.append(text) or True
    handlers = {**desk_main.ai_handlers(bot), "/help": lambda: "help"}
    tg.handle([upd(1, 999, "/aitrader on"), upd(2, -1001, "/aitrader on"), upd(3, 999, "/aitrader resume")], handlers, None)
    assert out == [] and files(tmp_path) == ["journal.db"] and bot.ai_desk.state() == ("never", "setting")
    tg.handle([upd(4, 123, "/aitrader on")], handlers, None)
    assert out and "once an hour" in out[0] and (tmp_path / "ai_desk.db").exists()


def test_the_rhythm_cannot_be_changed_from_the_phone_or_by_a_command_word(tmp_path):
    bot, _, _ = build(tmp_path, False, key="k", cadence="hourly")
    for word in ("hourly", "daily", "cadence", "on hourly", "on daily", "daily on"):
        assert desk_main.aitrader_command(bot, word) == rep.USAGE
    assert files(tmp_path) == ["journal.db"]


# ---- the older texts that say how often the AI asks Claude ----
def with_meter(tmp_path, cadence, on=True):
    bot, _, s = build(tmp_path, on, key="not-a-real-key", cadence=cadence)
    bot.llm = real_meter(bot.journal, text='{"x": "y"}')
    return bot, s


@pytest.mark.parametrize("cadence,words", [("daily", "once a day"), ("hourly", "once an hour")])
def test_aibudget_the_start_message_and_ai_say_how_often_the_ai_desk_asks(tmp_path, cadence, words):
    bot, s = with_meter(tmp_path, cadence)
    assert ai_rhythm(bot) == words
    assert f"The AI desk (practice money) also asks Claude {words}." in desk_main.ai_budget(bot, bot.journal)
    assert desk_main.start_summary(bot, s)["ai"].endswith(f"; the AI desk (practice money) asks Claude {words}")
    assert desk_main.ai_command(bot, bot.journal).count(f"and the AI desk (practice money) {words}.") == 1


def test_with_the_ai_desk_off_or_missing_the_old_texts_are_the_old_texts(tmp_path):
    bot, s = with_meter(tmp_path, "hourly", on=False)
    assert ai_desk_on(bot) is False and "AI desk" not in desk_main.start_summary(bot, s)["ai"]
    assert "also asks Claude" not in desk_main.ai_budget(bot, bot.journal)
    assert ai_rhythm(SimpleNamespace()) == "once a day"
    assert ai_rhythm(SimpleNamespace(ai_desk=SimpleNamespace())) == "once a day"           # a stand-in desk in a test

    class Broken:
        def rhythm(self):
            raise RuntimeError("unreadable")
    assert ai_rhythm(SimpleNamespace(ai_desk=Broken())) == "once a day"


# ---- /health and the daily report ----
def test_health_and_the_daily_report_carry_the_hourly_line(hw):
    desk, main, clock = hw.started(answer=ALL_HOLD)
    clock.go("2026-12-16", 14, 3)
    desk.step()
    bot = SimpleNamespace(ai_desk=desk)
    line = ai_desk_line(bot, main.journal)
    assert line.startswith("🤖 AI desk: on, hourly, last round 14:00 UTC decided; 1 of 1 rounds decided today")
    assert "once a day" not in line
    block = desk_main.ai_daily_block(SimpleNamespace(ai_desk=desk, journal=main.journal))
    assert "hourly" in block and "1 of 1 rounds decided today" in block and "AI cost today" in block


def test_health_names_the_real_reason_of_a_failed_hour(hw):
    desk, main, clock = hw.started(answer=ALL_HOLD)
    main.llm.raises = RuntimeError("boom")
    clock.go("2026-12-16", 14, 3)
    desk.step()
    line = ai_desk_line(SimpleNamespace(ai_desk=desk), main.journal)
    assert line.startswith("⚠️ AI desk: on, hourly; the last round failed (") and "boom" in line
    status = rep.status_text(desk.snapshot(main_journal=main.journal))
    assert "boom" in status and "failed" in status


def test_the_full_health_text_has_the_hourly_row_only_while_the_ai_desk_is_on(tmp_path):
    off, on = tmp_path / "off", tmp_path / "on"
    off.mkdir(), on.mkdir()
    with golden.frozen(FIRST):
        bot_off, _ = with_meter(off, "hourly", on=False)
        bot_off.run_cycle()
        bot_on, _ = with_meter(on, "hourly")
        bot_on.run_cycle()
        text_off, text_on = health(bot_off), health(bot_on)
    assert "AI desk" not in text_off
    assert "🤖 AI desk: on, hourly" in text_on and "no round yet" in text_on
    assert "(trend mode: only /review and the AI desk use Claude)" in text_on


def test_a_broken_ai_file_never_breaks_the_rhythm_words_or_the_commands(tmp_path, monkeypatch):
    bot, _ = with_meter(tmp_path, "hourly")
    monkeypatch.setattr(type(bot.ai_desk), "reader", lambda self, **kw: (_ for _ in ()).throw(RuntimeError("no file")))
    assert ai_rhythm(bot) == "once an hour"      # the setting is the fallback when the file cannot be read
    assert desk_main.aitrader_command(bot, "on")  # still answers


# ---- the hourly cost warning does not reach an experiment that is running daily ----
def settings_problem_lines(bot, s):
    return [m for m in desk_main.start_checks(bot, s) if "AI_TRADER_CADENCE=hourly" in m] + \
           [ln for ln in health(bot).splitlines() if "AI_TRADER_CADENCE=hourly" in ln]


def test_a_running_daily_experiment_is_not_told_about_an_hourly_cost_it_does_not_have(tmp_path):
    """The default setting is now hourly. A daily experiment (started under 1.10.0: no rhythm in its start record) on a small
    daily Claude budget must see exactly the same start message, /health text and main journal as with the setting daily."""
    seen = {}
    for setting in ("daily", "hourly"):
        folder = tmp_path / setting
        folder.mkdir()
        bot, _, s = build(folder, True, key="k", llm=None, cadence="daily", ai_daily_budget_usd=2.0)
        with golden.frozen(FIRST):
            bot.run_cycle()                                   # the first step writes the start record: a daily experiment
        j, close = bot.ai_desk.reader(write=True)
        start = j.get("ai_start")
        start.pop("cadence", None)                            # as 1.10.0 wrote it
        j.set("ai_start", start)
        close()
        s.ai_trader_cadence = setting
        with golden.frozen(FIRST):
            dump = golden.dump(bot.journal)
            dump["state"].pop("memory_backfilled", None)         # stamped with the real clock when the desk was built: not part of the claim
            seen[setting] = (desk_main.start_checks(bot, s), health(bot), dump)
    from tests.test_ai_trader_default_off import first_difference
    assert first_difference(list(seen["daily"]), list(seen["hourly"])) is None       # names the first place that differs
    assert seen["hourly"] == seen["daily"]
    assert not any("AI_TRADER_CADENCE=hourly" in m for m in seen["hourly"][0]) and "AI_TRADER_CADENCE=hourly" not in seen["hourly"][1]


def test_a_new_experiment_and_a_running_hourly_one_are_told_about_a_budget_that_is_too_small(tmp_path):
    new_bot, _, new_s = build(tmp_path / "a", True, key="k", llm=None, cadence="hourly", ai_daily_budget_usd=2.0) \
        if (tmp_path / "a").mkdir() is None else None
    lines = settings_problem_lines(new_bot, new_s)
    # A cost note is information, not an error (review R3-F11): the start message and /health's line, and no error row, so no
    # third line (1.11.0 first counted it as an error and showed it a third time in /health's error count). It is a plain note.
    assert len(lines) == 2, lines                    # the start message and /health's line
    assert all("busy day" in ln for ln in lines)
    assert all(ln.startswith("ℹ️") and "🛑" not in ln and "desk setup" not in ln for ln in lines), lines
    assert not [e for e in new_bot.journal.events() if e["kind"] == "error"]      # and no error row for it in the journal
    running, _, run_s = build(tmp_path / "b", True, key="k", llm=None, cadence="hourly", ai_daily_budget_usd=2.0) \
        if (tmp_path / "b").mkdir() is None else None
    with golden.frozen(FIRST):
        running.run_cycle()
    assert running.ai_desk.rhythm() == "hourly"
    assert len(settings_problem_lines(running, run_s)) == 2      # as above: a note, not an error (review R3-F11)


def test_the_budget_message_names_the_right_reason_in_each_of_the_three_cases():
    from trader.aidesk import AIDesk
    from tests.test_ai_trader_hourly_docs import FakeMeter
    cases = {
        "share": AIDesk._budget_refusal(None, FakeMeter(1.45, 1.45, 2.0), 0.13),         # the AI desk's own share is used
        "used up": AIDesk._budget_refusal(None, FakeMeter(2.0, 1.0, 2.0), 0.13),          # the whole budget is used
        "left": AIDesk._budget_refusal(None, FakeMeter(1.95, 0.5, 2.0), 0.13),            # less is left than one call could cost
    }
    assert "share" in cases["share"] and "used up" in cases["used up"] and "not enough" in cases["left"]
    texts_ = {k: rep.fail_message_hourly("2026-12-18T14", "budget", why, lost_hours=2) for k, why in cases.items()}
    assert "stays for the main desk and the /review report" in texts_["share"] and "also waits" not in texts_["share"]
    assert "/review report also waits until then, because the whole budget is used" in texts_["used up"]
    assert "also waits" not in texts_["left"] and "because the whole budget is used" not in texts_["left"]
    assert "little is left" in texts_["left"] and "/review" in texts_["left"]
