"""1.11.0: with the AI desk off, the new rhythm setting changes nothing, whatever it says.

The recording in tests/fixtures/default_off_golden.json was made on an untouched 1.9.1 tree and is replayed unchanged by
tests/test_ai_trader_default_off.py (with the new setting at its default, 'hourly'). Here the same replay runs with the
setting at 'daily' and at a value that is neither (a Settings object built in code is not normalised by the loader), and
the record must be the same down to the last journal column: AI_TRADER_CADENCE is read only by the AI desk, and the AI
desk reads nothing while it is off. The AI desk's wake-ups between two main checks must not exist either."""
import json
import types

import pytest

from tests import golden_default_off as golden
from tests.test_ai_trader_default_off import first_difference
from trader import __main__ as desk_main
from trader.aidesk import AIDesk
from trader.config import Settings


@pytest.fixture(scope="module")
def recorded():
    return json.loads(golden.FIXTURE.read_text())


@pytest.mark.parametrize("cadence", ["daily", "hourly", "sideways", ""])
def test_the_rhythm_setting_changes_nothing_while_the_ai_desk_is_off(recorded, monkeypatch, cadence):
    monkeypatch.setattr(golden, "Settings", lambda **kw: Settings(ai_trader_cadence=cadence, **kw))
    replayed = json.loads(json.dumps(golden.scenario()))
    for part in ("trend_offline", "trend_online_no_key", "hourly_offline", "network_attempts"):
        assert first_difference(recorded[part], replayed[part], part) is None, (cadence, part)


@pytest.mark.parametrize("cadence", ["daily", "hourly"])
def test_a_switched_off_desk_asks_for_no_wake_up_and_the_main_loop_waits_as_before(tmp_path, cadence):
    s = Settings(offline=True, db_path=str(tmp_path / "journal.db"), ai_trader="off", ai_trader_cadence=cadence)
    main = types.SimpleNamespace(base=s, journal=types.SimpleNamespace(path=str(tmp_path / "journal.db")), llm=None)
    bot = types.SimpleNamespace(base=s, ai_desk=AIDesk(main))
    assert bot.ai_desk.next_wake_seconds() is None
    assert desk_main.ai_wake_in(bot, 900.0) is None
    waited: list = []

    class Stop:
        def wait(self, seconds):
            waited.append(seconds)
            return False

    assert desk_main.wait_for_next_check(Stop(), 900.0, bot, lambda: waited.append("AI STEP")) is False
    assert waited == [900.0]
    assert not (tmp_path / "ai_desk.db").exists()
