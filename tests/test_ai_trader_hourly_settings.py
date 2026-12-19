"""1.11.0: the one new setting, AI_TRADER_CADENCE, how it is read, and what it can never do.

AI_TRADER_CADENCE is hourly or daily and only decides the rhythm of a NEW AI desk experiment (the rhythm is then written into
that experiment's start record). Like AI_TRADER it is tolerant: anything else is hourly with a plain note, never an error and
never a stop (the phone setup loads the settings to check a change). It is in the loader's list of names and the example file,
and it is NOT one of the settings the phone's /setup may change. The AI never sees it.

Every loader test points the settings file at an empty one under tmp_path, so an owner's real .env can never change a result."""
import pytest
from dotenv import dotenv_values

from tests import ai_helpers as H
from tests.ai_hourly import ALL_HOLD, hw  # noqa: F401
from trader import aitrader as ai
from trader import config, remote_setup, setup_wizard
from trader.config import ENV_KEYS, Settings

ALL_KEYS = ("AI_TRADER", "AI_TRADER_BALANCE_USD", "AI_TRADER_CADENCE", "TRADING_MODE", "ANTHROPIC_API_KEY")


@pytest.fixture
def env(monkeypatch, tmp_path):
    empty = tmp_path / ".env"
    empty.write_text("")
    monkeypatch.setattr(config, "ENV_PATH", empty)
    for k in ALL_KEYS:
        monkeypatch.delenv(k, raising=False)

    def load(**values):
        for k, v in values.items():
            monkeypatch.setenv(k, v)
        return Settings.load()
    return load


def cadence_notes(s):
    return [m for m in s.migrations if "AI_TRADER_CADENCE" in m]


# ---- the name is where the loader's own tests expect it ----
def test_the_name_is_in_the_loaders_list_once_after_the_balance():
    assert "AI_TRADER_CADENCE" in ENV_KEYS and len(ENV_KEYS) == len(set(ENV_KEYS))
    assert ENV_KEYS.index("AI_TRADER_CADENCE") == ENV_KEYS.index("AI_TRADER_BALANCE_USD") + 1


def test_the_example_file_lists_it_and_says_what_it_costs():
    example = dotenv_values(config.ROOT / ".env.example")
    assert example["AI_TRADER_CADENCE"] == "hourly" and example["AI_TRADER"] == "off"
    raw = (config.ROOT / ".env.example").read_text()
    assert "AI_TRADER_CADENCE=daily" in raw and "CLAUDE_MODEL" in raw and "SYMBOLS" in raw
    assert "not a way to make more money" in raw


def test_the_phone_setup_cannot_change_it():
    assert "AI_TRADER_CADENCE" not in remote_setup.ALLOWED and len(remote_setup.ALLOWED) == 10
    for key in ("AI_TRADER", "AI_TRADER_BALANCE_USD", "AI_TRADER_CADENCE"):
        assert key not in remote_setup.ALLOWED


def test_the_setup_wizard_keeps_a_cadence_the_owner_chose(tmp_path):
    env_file = tmp_path / ".env"
    setup_wizard.write_env(env_file, {"STRATEGY": "trend", "AI_TRADER": "paper", "AI_TRADER_CADENCE": "daily"})
    wiz = setup_wizard.Wizard(env_file, say=lambda *a, **k: None)
    assert wiz.v.get("AI_TRADER_CADENCE") == "daily"
    setup_wizard.write_env(env_file, {**wiz.v, "STRATEGY": "hourly"})
    assert dotenv_values(env_file)["AI_TRADER_CADENCE"] == "daily"


# ---- the values ----
def test_nothing_set_means_hourly_without_a_note(env):
    s = env()
    assert s.ai_trader_cadence == "hourly" and cadence_notes(s) == []
    assert Settings().ai_trader_cadence == "hourly"


@pytest.mark.parametrize("raw,want", [("hourly", "hourly"), ("daily", "daily"), (" DAILY ", "daily"), ("Hourly", "hourly"),
                                      ("daily\t", "daily"), ("", "hourly"), ("   ", "hourly")])
def test_hourly_and_daily_are_read_in_any_case_with_spaces_and_empty_is_hourly(env, raw, want):
    s = env(AI_TRADER_CADENCE=raw)
    assert s.ai_trader_cadence == want and cadence_notes(s) == []


@pytest.mark.parametrize("raw", ["weekly", "live", "real", "paper", "on", "true", "1", "hour", "day", "dayly", "hourly,daily", "0"])
def test_anything_else_is_hourly_with_a_plain_note_and_never_a_stop(env, raw):
    s = env(AI_TRADER_CADENCE=raw)           # no SystemExit, no exception
    assert s.ai_trader_cadence == "hourly"
    notes = cadence_notes(s)
    assert len(notes) == 1 and "only hourly and daily exist" in notes[0] and "hourly is used" in notes[0]
    assert "NEW AI desk experiment" in notes[0]


def test_live_is_not_a_cadence_and_not_a_way_to_a_live_mode(env):
    s = env(AI_TRADER_CADENCE="live", AI_TRADER="paper")
    assert s.ai_trader_cadence == "hourly" and s.ai_trader == "paper" and s.mode == "simulation"
    for bad in ("live", "real", "paper", "mainnet"):
        with pytest.raises(SystemExit):
            env(TRADING_MODE=bad)


def test_the_cadence_does_not_change_the_other_two_ai_settings(env):
    s = env(AI_TRADER="paper", AI_TRADER_BALANCE_USD="2500", AI_TRADER_CADENCE="daily")
    assert (s.ai_trader, s.ai_trader_balance_usd, s.ai_trader_cadence) == ("paper", 2500.0, "daily") and s.migrations == ()
    off = env(AI_TRADER="off", AI_TRADER_CADENCE="daily")
    assert off.ai_trader == "off"


def test_a_cadence_in_the_settings_file_is_read_like_one_in_the_environment(monkeypatch, tmp_path):
    envfile = tmp_path / ".env"
    envfile.write_text("AI_TRADER=paper\nAI_TRADER_CADENCE=daily\n")
    monkeypatch.setattr(config, "ENV_PATH", envfile)
    for k in ALL_KEYS:
        monkeypatch.delenv(k, raising=False)
    s = Settings.load()
    assert (s.ai_trader, s.ai_trader_cadence) == ("paper", "daily")


# ---- the problem list ----
def ai_lines(s):
    return [p for p in s.problems() if "AI_TRADER" in p]


def test_the_problem_list_is_quiet_at_the_defaults_and_for_every_other_setting():
    assert ai_lines(Settings()) == []
    assert ai_lines(Settings(ai_trader="paper", anthropic_key="k")) == []           # the default budget is plenty
    for cadence in ("hourly", "daily"):
        assert ai_lines(Settings(ai_trader="off", ai_trader_cadence=cadence, ai_daily_budget_usd=0.1, anthropic_key="k")) == []
    assert ai_lines(Settings(ai_trader="paper", ai_trader_cadence="daily", ai_daily_budget_usd=0.1, anthropic_key="k")) == []
    assert ai_lines(Settings(ai_trader="paper", offline=True, ai_daily_budget_usd=0.1, anthropic_key="k")) == []
    assert ai_lines(Settings(ai_trader="paper", ai_daily_budget_usd=0.0, anthropic_key="k")) == []   # 0 = no daily cap
    # a missing key is the older, single line (the cost is not discussed without one)
    only = ai_lines(Settings(ai_trader="paper", ai_daily_budget_usd=0.1))
    assert len(only) == 1 and "no Claude key" in only[0]


def test_a_budget_the_hourly_rhythm_cannot_live_on_is_said_plainly_for_a_new_experiment():
    tiny = ai_lines(Settings(ai_trader="paper", anthropic_key="k", ai_daily_budget_usd=0.3))
    assert len(tiny) == 1 and "NEW AI desk experiment" in tiny[0] and "no decided days" in tiny[0]
    assert "AI_TRADER_CADENCE=daily" in tiny[0] and "CLAUDE_MODEL" in tiny[0] and "SYMBOLS" in tiny[0]
    assert "running daily experiment is not affected" in tiny[0]


def test_the_owners_budget_of_two_dollars_gets_the_busy_day_note_and_a_roomy_one_does_not():
    two = ai_lines(Settings(ai_trader="paper", anthropic_key="k", ai_daily_budget_usd=2.0))
    assert len(two) == 1 and "busy day" in two[0] and "stop for the rest of that UTC day and say so once" in two[0]
    assert "$1.50" in two[0] and "75%" in two[0]
    assert ai_lines(Settings(ai_trader="paper", anthropic_key="k", ai_daily_budget_usd=5.0)) == []
    twelve = ai_lines(Settings(ai_trader="paper", anthropic_key="k", ai_daily_budget_usd=2.0, symbols=[f"{c}USDT" for c in "ABCDEFGHIJKL"]))
    assert len(twelve) == 1 and "12 coins" in twelve[0]
    assert "$2.28" in twelve[0]


def test_the_problem_text_never_holds_a_key():
    text = "\n".join(Settings(ai_trader="paper", anthropic_key="sk-ant-very-secret", ai_daily_budget_usd=0.3).problems())
    assert "sk-ant-very-secret" not in text


# ---- the AI never sees it ----
def test_the_setting_is_not_in_what_the_ai_is_shown_or_in_the_words_the_owner_may_not_be_quoted(hw):
    desk, main, clock = hw.started(answer=ALL_HOLD)
    clock.go("2026-12-16", 14, 3)
    desk.step()
    call = main.llm.calls[-1]
    text = call["system"] + call["prompt"]
    assert "AI_TRADER" not in text and "CADENCE" not in text.upper() and "cadence" not in text
    for k in ("ai_trader_cadence", "ai_trader"):
        assert k not in text
    assert ai.AI_CADENCES == ("hourly", "daily")
