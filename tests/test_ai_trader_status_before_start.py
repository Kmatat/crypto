"""/aitrader status between /aitrader on and the desk's first check used to crash (TypeError in _first_hour)."""
import pytest

from tests.ai_hourly import hw  # noqa: F401  (pytest fixture)
from trader import aidesk_report as rep


@pytest.mark.parametrize("setting", ["off", "paper"])
def test_status_right_after_on_answers_before_the_experiment_has_started(hw, setting):
    desk, _main, _clock = hw(setting=setting)
    desk.set_switch("on")
    text = rep.status_text(desk.snapshot())
    assert "has not run yet" in text
    desk.step()
    assert desk._journal.get("ai_start") is not None
    assert "status" in rep.status_text(desk.snapshot()).splitlines()[0]


def test_status_after_on_then_off_before_the_first_check_does_not_crash(hw):
    desk, _main, _clock = hw(setting="off")
    desk.set_switch("on")
    desk.set_switch("off")
    assert "never switched on" in rep.status_text(desk.snapshot())


