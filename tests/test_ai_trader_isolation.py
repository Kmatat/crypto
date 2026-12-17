"""1.10.0, the AI desk stays out of everything else: no file unless it is switched on, nothing written to the main
journal, no second process on the same book, no secret in anything it writes, and a failure never leaks into the main
desk. Every file-backed test lives under tmp_path; the real data folder is only checked to be unchanged."""
import logging
import sqlite3

import pytest

from trader.aidesk import AIDesk, ReadOnlyJournal
from trader.config import ROOT, Settings
from trader.journal import Journal

from tests.ai_helpers import (FakeLLM, FakeMain, FakeMarket, advance_day, answer_for, build, make_series, make_settings, mk,  # noqa: F401
                              start_book)

AAA_BUY = answer_for(("AAAUSDT", "BUY", 0.8))
REAL_DB = ROOT / "data" / "ai_desk.db"


@pytest.fixture(autouse=True)
def real_data_folder_is_untouched():
    """Whatever the real data folder holds before a test (nothing on a fresh checkout, the owner's book on the server),
    it holds the same after it."""
    def snap():
        return (REAL_DB.stat().st_mtime_ns, REAL_DB.stat().st_size) if REAL_DB.exists() else None
    before = snap()
    yield
    assert snap() == before


def files(tmp_path):
    return sorted(p.name for p in tmp_path.iterdir())


# ---- off by default ----
def test_the_setting_is_off_unless_it_says_paper():
    main = FakeMain(Settings(offline=True), Journal(":memory:", 10_000), FakeMarket({}), None)
    d = AIDesk(main)
    assert d.setting() == "off"                                       # Settings without the field (before part B): off
    for raw, want in (("paper", "paper"), (" PAPER ", "paper"), ("off", "off"), ("live", "off"), ("on", "off"), ("", "off"),
                      (None, "off"), (True, "off"), ("paper-live", "off")):
        main.base.ai_trader = raw
        assert d.setting() == want, raw


def test_switched_off_with_no_book_nothing_happens_and_nothing_is_created(mk, tmp_path):
    desk, main, clock = mk(answer=AAA_BUY, setting="off")
    for _ in range(3):
        desk.step()
    assert files(tmp_path) == ["journal.db"] and not desk.exists()
    assert main.market.daily_calls == 0 and main.llm.calls == []
    snap = desk.snapshot()
    assert snap["state"] == "never" and not snap["exists"] and snap["started"] is None
    assert desk.state() == ("never", "setting") and desk.pending_messages() == [] and desk.bill_total() == 0.0
    assert desk.request_resume() == "never_on" and desk.set_switch("off")["reason"] == "never_on"
    desk.mark_sent("x")
    assert desk.reader()[0] is None
    assert files(tmp_path) == ["journal.db"]                          # readers and commands created nothing


def test_the_setting_paper_creates_the_book_at_the_first_step_only(mk, tmp_path):
    desk, main, clock = mk(answer=AAA_BUY, setting="paper")
    assert desk.snapshot()["state"] == "on" and not desk.exists() and files(tmp_path) == ["journal.db"]
    desk.step()
    assert desk.exists() and "ai_desk.db" in files(tmp_path)
    assert "start" in [m["id"] for m in desk.pending_messages()]


def test_the_owner_can_switch_on_and_off_from_telegram_and_the_setting_wins_when_it_changes(mk, tmp_path):
    desk, main, clock = mk(answer=AAA_BUY, setting="off")
    assert desk.set_switch("on") == {"changed": True, "state": "on", "reason": "ok"}
    assert desk.state() == ("on", "telegram") and desk.set_switch("on")["reason"] == "already"
    desk.step()
    assert desk.exists() and desk._journal.get("ai_start") is not None
    assert desk.set_switch("off")["changed"] and desk.state() == ("off", "telegram")
    main.base.ai_trader = "paper"                                     # the owner edits the settings file
    desk.step()
    assert desk.state() == ("on", "setting") and desk._journal.get("ai_switch") is None
    assert desk.set_switch("sideways")["reason"] == "bad_state"


def test_an_offline_desk_never_runs_the_ai_desk(mk, tmp_path):
    desk, main, clock = mk(answer=AAA_BUY, offline=True)
    desk.step()
    assert files(tmp_path) == ["journal.db"] and main.llm.calls == []


# ---- the main journal is never written ----
def test_nothing_with_an_ai_name_is_written_to_the_main_journal(mk):
    desk, main, clock = mk.started(answer=AAA_BUY)
    desk.step()
    advance_day(desk, main, clock, "2026-12-17")
    desk.step()
    desk.note_error(RuntimeError("x"))
    keys = [r[0] for r in main.journal.db.execute("SELECT key FROM state")]
    assert not [k for k in keys if k.startswith("ai_")], keys
    assert main.journal.db.execute("SELECT COUNT(*) FROM decisions").fetchone()[0] == 0
    assert main.last_price == {} and main.journal.cash == 10_000.0


def test_the_main_markets_cache_is_asked_with_one_limit_only(mk):
    calls = []
    desk, main, clock = mk.started(answer=AAA_BUY)
    real = main.market.daily_candles

    def spy(sym, limit=130):
        calls.append(limit)
        return real(sym, limit)
    main.market.daily_candles = spy
    desk.step()
    assert calls and set(calls) == {260}


# ---- the file belongs to one process ----
def test_a_second_desk_on_the_same_file_leaves_the_book_alone(mk, tmp_path):
    desk, main, clock = mk.started(answer=AAA_BUY)
    desk.step()
    before = [tuple(r) for r in desk._journal.db.execute("SELECT * FROM state ORDER BY key")]
    other = AIDesk(main, clock=clock)
    mk.made.append(other)
    other.step()
    assert other.blocked and "ai_desk.lock" in other.blocked and other._journal is None
    assert [tuple(r) for r in desk._journal.db.execute("SELECT * FROM state ORDER BY key")] == before
    assert other.snapshot()["blocked"]                                # shown to the owner, never silent
    assert other.snapshot()["state"] == "on"                          # status still reads the book


def test_a_closed_desk_releases_the_file(mk):
    desk, main, clock = mk.started(answer=AAA_BUY)
    desk.step()
    other = AIDesk(main, clock=clock)
    mk.made.append(other)
    desk.close()
    other.step()
    assert other.blocked is None and other._journal is not None


def test_a_read_only_journal_cannot_write(mk):
    desk, main, clock = mk.started(answer=AAA_BUY)
    desk.step()
    j, close = desk.reader()
    try:
        assert isinstance(j, ReadOnlyJournal) and j.get("ai_start") is not None
        with pytest.raises(PermissionError):
            j.set("x", 1)
        with pytest.raises(sqlite3.OperationalError):
            j.db.execute("INSERT INTO state VALUES ('x', '1')")
    finally:
        close()


def test_status_works_from_another_thread_while_the_desk_runs(mk):
    import threading
    desk, main, clock = mk.started(answer=AAA_BUY)
    desk.step()
    out = {}

    def read():
        out["snap"] = desk.snapshot()
        out["msgs"] = desk.pending_messages()
    t = threading.Thread(target=read)
    t.start()
    t.join(10)
    assert out["snap"]["state"] == "on" and out["snap"]["positions"] and out["msgs"]


# ---- in memory ----
def test_a_desk_whose_main_journal_is_in_memory_keeps_its_book_in_memory(tmp_path):
    desk, main, clock = build(None, answer=AAA_BUY)
    assert desk.path() == ":memory:"
    start_book(desk, clock)
    desk.step()
    j = desk._memory
    assert j is not None and list(j.positions()) == ["AAAUSDT"] and desk.exists()
    assert desk.snapshot()["state"] == "on" and desk.snapshot()["positions"]
    assert [m["id"] for m in desk.pending_messages()][:1] == ["start"]
    desk.mark_sent("start")
    assert "start" not in [m["id"] for m in desk.pending_messages()]
    assert not (tmp_path / "ai_desk.db").exists()


def test_in_memory_with_the_switch_off_creates_nothing():
    desk, main, clock = build(None, answer=AAA_BUY, setting="off")
    desk.step()
    assert desk._memory is None and not desk.exists() and desk.snapshot()["state"] == "never"


# ---- secrets ----
def test_no_secret_reaches_the_journal_the_messages_or_the_logs(mk, caplog):
    secrets = {"anthropic_key": "sk-ant-SECRETKEY-98765", "telegram_token": "123456:TELEGRAMTOKEN-abcdef",
               "api_key": "BINANCEKEY-ABCDEF123", "api_secret": "BINANCESECRET-ABCDEF123"}
    desk, main, clock = mk.started(answer=AAA_BUY, **secrets)
    caplog.set_level(logging.DEBUG)
    main.llm.raises = RuntimeError("401 for " + " ".join(secrets.values()))
    desk.step()
    desk.note_error(ValueError("again " + secrets["anthropic_key"]))
    advance_day(desk, main, clock, "2026-12-17")
    main.llm.raises = None
    desk.step()
    dump = "\n".join(desk._journal.db.iterdump()) + "\n" + repr(desk.pending_messages()) + "\n" + repr(desk.snapshot()) \
        + "\n" + caplog.text + "\n" + repr(desk.last_error)
    for name, value in secrets.items():
        assert value not in dump, name
    assert "SECRETKEY" not in dump and "TELEGRAMTOKEN" not in dump


def test_settings_never_print_their_keys():
    s = make_settings(anthropic_key="sk-ant-SECRETKEY-98765", telegram_token="123456:TELEGRAMTOKEN-abcdef")
    assert "SECRETKEY" not in repr(s) and "TELEGRAMTOKEN" not in repr(s)


# ---- a failure never leaks ----
def test_an_error_in_the_step_does_not_touch_the_main_desk(mk):
    desk, main, clock = mk.started(answer=AAA_BUY)
    main.market.series["AAAUSDT"] = RuntimeError("feed exploded")      # daily candles raise for one coin
    desk.step()                                                        # handled: the coin simply waits
    assert desk._journal.get("ai_round")["stage"] == "new" and main.llm.calls == []     # it waits, within the first hour
    assert main.journal.cash == 10_000.0


def test_the_new_files_carry_no_model_identifiers():
    import pathlib
    import re
    here = pathlib.Path(__file__).resolve().parent
    root = here.parent
    needle = re.compile("clau" + r"de-[a-z0-9]", re.I)
    for path in [root / "trader" / "aitrader.py", root / "trader" / "aidesk.py", root / "trader" / "aidesk_report.py",
                 here / "ai_helpers.py", *sorted(here.glob("test_ai_trader_*.py"))]:
        assert not needle.search(path.read_text()), path.name
