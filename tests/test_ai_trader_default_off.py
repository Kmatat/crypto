"""1.10.0, R2: with the default settings the AI desk changes nothing.

The promise to the owner is that, with AI_TRADER unset (off), the main desk writes the same journal rows, sends the same
messages and places the same orders as version 1.9.1. The proof is a replay, not a comparison with the new code: the
record in tests/fixtures/default_off_golden.json was made on a pristine copy of the 1.9.1 tree (see
tests/golden_default_off.py for what it holds and how it was made), and these tests run the same scenario on the code as
it is now and demand the same record, down to the last journal column. A change to the cycle's hook, the Claude meter,
the settings loader, the reports or the Telegram texts that alters what the main desk does by default fails here, with
the path of the first difference.

(The command list and the daily-trend help gain one line about /aitrader. They are not part of a cycle's output and are
pinned in tests/test_ai_trader_telegram.py.)"""
import json

import pytest

from tests import golden_default_off as golden
from trader.config import Settings
from trader.journal import Journal
from trader.orchestrator import Orchestrator


def first_difference(want, got, path="") -> str | None:
    """The path of the first place two records differ, with both values (cut), or None."""
    if type(want) is not type(got):
        return f"{path or '/'}: {type(want).__name__} {str(want)[:120]!r} became {type(got).__name__} {str(got)[:120]!r}"
    if isinstance(want, dict):
        for k in sorted(set(want) | set(got)):
            if k not in want or k not in got:
                return f"{path}/{k}: {'added' if k in got else 'missing'}"
            if (d := first_difference(want[k], got[k], f"{path}/{k}")):
                return d
        return None
    if isinstance(want, list):
        if len(want) != len(got):
            return f"{path}: {len(want)} entries became {len(got)}"
        for i, (a, b) in enumerate(zip(want, got)):
            if (d := first_difference(a, b, f"{path}[{i}]")):
                return d
        return None
    return None if want == got else f"{path}: {str(want)[:200]!r} became {str(got)[:200]!r}"


@pytest.fixture(scope="module")
def recorded():
    return json.loads(golden.FIXTURE.read_text())


@pytest.fixture(scope="module")
def replayed():
    return json.loads(json.dumps(golden.scenario()))


@pytest.mark.parametrize("part", ["trend_offline", "trend_online_no_key", "hourly_offline", "network_attempts"])
def test_the_desk_with_default_settings_does_what_version_1_9_1_did(recorded, replayed, part):
    assert first_difference(recorded[part], replayed[part], part) is None


def test_the_recording_covers_buys_a_stop_out_a_sale_and_the_owner_texts(recorded):
    """A recording that holds nothing would pass for any code: it must contain the things the promise is about."""
    steps = recorded["trend_offline"]["steps"]
    orders = steps[-1]["journal"]["orders"]
    assert [o["side"] for o in orders] == ["BUY", "BUY", "SELL", "SELL"]
    assert "stop-loss" in orders[2]["reason"] and "average" in orders[3]["reason"]
    assert steps[0]["messages"] and steps[2]["messages"] and steps[3]["messages"]
    texts = recorded["trend_offline"]["texts"]
    assert texts["daily_report"] and "Daily report" in texts["daily_report"][0][1]
    assert "Health check" in texts["health"] and "Claude" in texts["aibudget"]
    assert recorded["network_attempts"] == []
    assert all(k in recorded["hourly_offline"]["steps"][-1] for k in ("orders", "rows", "cash"))
    assert recorded["hourly_offline"]["steps"][-1]["orders"], "the hourly desk made no order: the record would prove little"


def test_the_replay_notices_a_change(recorded):
    """The comparison itself must be able to fail: a record with one number moved differs, with the path named."""
    other = json.loads(json.dumps(recorded))
    other["trend_offline"]["steps"][0]["journal"]["state"]["cash"] += 1
    assert first_difference(recorded, other).startswith("/trend_offline/steps[0]/journal/state/cash")
    other = json.loads(json.dumps(recorded))
    other["trend_offline"]["texts"]["health"] += "!"
    assert "texts/health" in first_difference(recorded, other)


def test_with_default_settings_no_ai_file_is_made_and_nothing_is_read_or_written_for_it(tmp_path, monkeypatch):
    """A desk with a real journal file and the default settings runs several checks and leaves exactly the files the
    1.9.1 desk left: no ai_desk.db, no ai_desk.lock."""
    monkeypatch.chdir(tmp_path)
    s = Settings(offline=True, symbols=["AAAUSDT"], strategy="trend", max_open_positions=1,
                 db_path=str(tmp_path / "data" / "journal.db"))
    assert s.ai_trader == "off"
    j = Journal(s.db_path, 10_000)
    bot = Orchestrator(s, j)
    before = sorted(p.name for p in (tmp_path / "data").iterdir())
    for _ in range(3):
        bot.run_cycle()
    names = sorted(p.name for p in (tmp_path / "data").iterdir())
    assert not any("ai_desk" in n for n in names)
    assert set(names) - set(before) <= {n for n in names if n.startswith("notes")}   # the notebook is the old desk's own
    assert bot.ai_desk.exists() is False and bot.ai_desk.last_error is None


def test_the_loader_defaults_are_off_and_five_thousand(monkeypatch, tmp_path):
    """With nothing set the loader gives off and 5000. (An empty settings file stands in for the owner's, and the two
    variables are cleared, so a real file on the machine running the tests cannot change the result.)"""
    from trader import config
    empty = tmp_path / ".env"
    empty.write_text("")
    monkeypatch.setattr(config, "ENV_PATH", empty)
    for key in ("AI_TRADER", "AI_TRADER_BALANCE_USD"):
        monkeypatch.delenv(key, raising=False)
    s = Settings.load()
    assert s.ai_trader == "off" and s.ai_trader_balance_usd == 5000.0 and s.migrations == ()
    assert [p for p in s.problems() if "AI_TRADER" in p] == []
    assert [p for p in Settings(anthropic_key="k").problems() if "AI" in p and "TRADER" in p] == []
