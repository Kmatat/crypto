"""1.10.0, R2 and R10: the two new settings, how they are read, and what they can never do.

AI_TRADER is off or paper; nothing else exists. A value that is anything else (live, on, true, a typo) means off with a
note, never an error and never a stop: the phone setup loads the settings to check a change, and a stop there would block
its owner. AI_TRADER_BALANCE_USD is the practice account's start. The safety envelope of the main desk (the
TRADING_MODE allow-list, no live value, the phone's list of changeable settings) is pinned here too, because the AI
desk must not widen it.

Every loader test points the settings file at an empty one under tmp_path, so an owner's real .env can never change a
result, and sets the variables with monkeypatch, which puts them back."""
import pytest

from trader import config, remote_setup, setup_wizard
from trader.config import ENV_KEYS, Settings

ALL_KEYS = ("AI_TRADER", "AI_TRADER_BALANCE_USD", "TRADING_MODE", "ANTHROPIC_API_KEY")


@pytest.fixture
def env(monkeypatch, tmp_path):
    """Settings.load() with an empty settings file and none of the variables the tests set."""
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


def test_both_names_are_in_the_settings_loaders_list():
    assert "AI_TRADER" in ENV_KEYS and "AI_TRADER_BALANCE_USD" in ENV_KEYS
    assert len(ENV_KEYS) == len(set(ENV_KEYS))


def test_nothing_set_means_off_and_five_thousand(env):
    s = env()
    assert (s.ai_trader, s.ai_trader_balance_usd) == ("off", 5000.0)
    assert s.migrations == ()
    assert Settings().ai_trader == "off" and Settings().ai_trader_balance_usd == 5000.0


@pytest.mark.parametrize("raw", ["paper", " PAPER ", "Paper", "paper\t"])
def test_paper_is_read_in_any_case_with_spaces_around_it(env, raw):
    s = env(AI_TRADER=raw)
    assert s.ai_trader == "paper" and s.migrations == ()


@pytest.mark.parametrize("raw", ["off", "OFF", "", "   "])
def test_off_and_empty_are_off_without_a_note(env, raw):
    s = env(AI_TRADER=raw)
    assert s.ai_trader == "off" and s.migrations == ()


@pytest.mark.parametrize("raw", ["live", "LIVE", "real", "on", "true", "1", "yes", "testnet", "papper", "paper,live"])
def test_anything_else_is_off_with_a_note_and_never_a_stop(env, raw):
    s = env(AI_TRADER=raw)          # no SystemExit, no exception
    assert s.ai_trader == "off"
    assert any("AI_TRADER" in m and "off is used" in m for m in s.migrations)
    assert any("practice money" in m for m in s.migrations)


@pytest.mark.parametrize("raw,want", [("2500", 2500.0), ("10000", 10000.0), ("100", 100.0), ("2500,5", 2500.5), ("", 5000.0)])
def test_the_balance_is_read_as_a_number(env, raw, want):
    s = env(AI_TRADER_BALANCE_USD=raw)
    assert s.ai_trader_balance_usd == want and s.migrations == ()


@pytest.mark.parametrize("raw", ["50", "99.99", "0", "-5", "5%"])
def test_a_balance_below_the_minimum_is_the_tested_value_with_a_note(env, raw):
    s = env(AI_TRADER_BALANCE_USD=raw)
    assert s.ai_trader_balance_usd == 5000.0 and s.migrations


@pytest.mark.parametrize("raw", ["abc", "nan", "inf", "1e400", "$5000"])
def test_a_balance_that_is_not_a_number_is_the_tested_value_with_a_note(env, raw):
    s = env(AI_TRADER_BALANCE_USD=raw)
    assert s.ai_trader_balance_usd == 5000.0
    assert any("AI_TRADER_BALANCE_USD" in m for m in s.migrations)


def test_the_problem_list_is_quiet_by_default_and_says_so_when_paper_has_no_key():
    assert [p for p in Settings().problems() if "AI_TRADER" in p] == []
    paper = Settings(ai_trader="paper")
    lines = [p for p in paper.problems() if "AI_TRADER" in p]
    assert len(lines) == 1 and "no Claude key" in lines[0] and "/aitrader off" in lines[0]
    assert [p for p in Settings(ai_trader="paper", anthropic_key="k").problems() if "AI_TRADER" in p] == []
    assert [p for p in Settings(ai_trader="paper", offline=True).problems() if "AI_TRADER" in p] == []
    assert [p for p in Settings(ai_trader="off").problems() if "AI_TRADER" in p] == []


def test_the_problem_text_never_holds_a_key():
    text = "\n".join(Settings(ai_trader="paper", anthropic_key="sk-ant-very-secret").problems())
    assert "sk-ant-very-secret" not in text


def test_the_trading_mode_allow_list_is_untouched(env):
    """AI_TRADER=paper changes nothing about the mode, and a live mode still stops the desk (R10)."""
    assert env(AI_TRADER="paper").mode == "simulation"
    for bad in ("live", "real", "paper", "mainnet"):
        with pytest.raises(SystemExit):
            env(TRADING_MODE=bad)
    assert env(AI_TRADER="paper", TRADING_MODE="testnet").mode == "testnet"


def test_no_setting_value_can_make_the_ai_desk_live():
    """The field takes one of two words and the engine has no live mode to give it."""
    import inspect

    from trader import aidesk, aitrader
    for mod in (aidesk, aitrader):
        src = inspect.getsource(mod)
        assert "mode=\"live\"" not in src and "TRADING_MODE" not in src


def test_the_example_file_lists_both_names_switched_off_and_the_wizard_keeps_them(tmp_path, monkeypatch):
    from dotenv import dotenv_values
    example = dotenv_values(config.ROOT / ".env.example")
    assert example["AI_TRADER"] == "off" and example["AI_TRADER_BALANCE_USD"] == "5000"
    env_file = tmp_path / ".env"
    setup_wizard.write_env(env_file, {"STRATEGY": "trend", "AI_TRADER": "paper", "AI_TRADER_BALANCE_USD": "2500"})
    kept = dotenv_values(env_file)
    assert kept["AI_TRADER"] == "paper" and kept["AI_TRADER_BALANCE_USD"] == "2500"
    monkeypatch.setattr(config, "ENV_PATH", env_file)
    for k in ALL_KEYS:
        monkeypatch.delenv(k, raising=False)
    s = Settings.load()
    assert (s.ai_trader, s.ai_trader_balance_usd) == ("paper", 2500.0)


def test_the_setup_wizard_leaves_the_ai_setting_alone_when_it_rewrites_the_file(tmp_path):
    from dotenv import dotenv_values
    env_file = tmp_path / ".env"
    setup_wizard.write_env(env_file, {"AI_TRADER": "paper"})
    wiz = setup_wizard.Wizard(env_file, say=lambda *a, **k: None)
    assert wiz.v.get("AI_TRADER") == "paper"
    setup_wizard.write_env(env_file, {**wiz.v, "STRATEGY": "trend"})
    assert dotenv_values(env_file)["AI_TRADER"] == "paper"


def test_the_phone_setup_list_is_unchanged_and_refuses_the_new_names():
    assert remote_setup.ALLOWED == ("STRATEGY", "SYMBOLS", "MAX_OPEN_POSITIONS", "AUTO_COINS", "TREND_VOL_TARGET",
                                    "STARTING_BALANCE_USDT", "TRADING_MODE", "CYCLE_MINUTES", "DAILY_REPORT_HOUR_UTC",
                                    "PULSE_HOURS")
    for key in ("AI_TRADER", "AI_TRADER_BALANCE_USD", "AI_TRADER_CADENCE"):   # 1.11.0 adds the rhythm: still not the phone's
        assert key not in remote_setup.ALLOWED
        assert "cannot be changed from the phone" in remote_setup.check_value(key, "paper", {})
