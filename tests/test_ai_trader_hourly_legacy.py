"""A daily experiment goes on exactly as in 1.10.0 (the owner's promise: nothing running changes behind his back).

The digests in tests/fixtures/ai_daily_golden.json were made on the untouched 1.10.0 tree (see tests/ai_daily_golden.py):
the scripted week with every kind of day, a stop-out with its message, a halt and a resume, more than 30 waiting messages, an
85-day run that latches its verdict, and the real Claude meter timing out on a daily round."""
import json

import pytest

from tests import ai_daily_golden as G

GOLDEN = json.loads(G.FIXTURE.read_text())


@pytest.fixture(scope="module")
def replay():
    return G.run_all()


@pytest.mark.parametrize("name", sorted(GOLDEN["digests"]))
def test_a_daily_scenario_replays_exactly_as_in_1_10_0(replay, name):
    got = G.digest(replay.sections[name])
    assert got == GOLDEN["digests"][name], (
        f"scenario {name} no longer matches the 1.10.0 record; what it did then: {GOLDEN['summary'].get(name)}")


def test_the_only_thing_a_new_experiment_adds_to_its_start_record_is_the_cadence_key(replay):
    # one stored start record per scenario that has an AI journal dump (the five scenarios with a journal)
    assert replay.dropped_cadence_keys == 5


def test_the_readable_summary_still_describes_the_replay(replay):
    assert G.summary(replay) == GOLDEN["summary"]


def test_flipping_the_setting_to_hourly_changes_one_line_of_status_and_nothing_else(replay):
    flipped = G.run_all(flip_setting=True)
    same, other = replay.sections["d1_week"], flipped.sections["d1_week_flipped"]
    assert other["status_text"].startswith(same["status_text"] + "\n")
    extra = other["status_text"][len(same["status_text"]) + 1:]
    assert extra.count("\n") == 0 and "setting is hourly" in extra and "started as daily" in extra and "start a new" in extra
    for key in same:
        if key != "status_text":
            assert other[key] == same[key], key


def test_a_daily_round_whose_call_times_out_fails_with_the_old_words_and_books_no_estimate(tmp_path):
    import anthropic
    from tests import ai_wired as W
    from tests import golden_default_off as golden
    timeout = anthropic.APITimeoutError.__new__(anthropic.APITimeoutError)
    timeout.message = "Request timed out."
    with golden.frozen(W.FIRST) as clock:
        bot, market, _ = W.build(tmp_path, True, key="not-a-real-key")
        bot.llm = W.real_meter(bot.journal, text="", raises=timeout)
        bot.run_cycle()
        market.series = W.falling("2026-12-17")
        market.prices = {sym: rows[-1]["close"] for sym, rows in market.series.items()}
        W.to(clock, W.ROUND)
        bot.run_cycle()
    assert bot.llm.last_failure == "unreachable" and bot.llm.spent_today == 0 and bot.llm.client.calls == 1
    text = [m["text"] for m in bot.ai_desk.pending_messages()][-1]
    assert "Reason: Claude could not be reached." in text and "timeout" not in text.lower() and "90 seconds" not in text
    assert bot.journal.positions() == {}
