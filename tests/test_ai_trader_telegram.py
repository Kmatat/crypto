"""1.10.0, R2, R6, R8: the owner's side of the AI desk.

What the owner sees and can do: the /aitrader command (and who may use it), the messages the AI desk sends by itself, its
line in /health, its block in the daily report, its line in /aibudget, the command list, the weekly backup and what
`desk reset` does with its file.

The rules these tests pin:
  * /aitrader works for the owner's chat only (Telegram.handle drops every other chat before any handler runs);
  * the command takes exactly on, off, status, resume (and nothing, which is status); anything else changes nothing;
  * reading (status, resume, off) creates no file: only `on` makes the practice account's file;
  * the AI desk's messages wait in its journal until Telegram has taken them, in order, none lost and none repeated;
  * every older text that the AI desk could change (/health, the daily report, /aibudget, the start message, the help)
    is exactly the old text while the AI desk is off.

Everything runs offline on files under tmp_path; no test names a model."""
import inspect
import sqlite3
from pathlib import Path

import pytest

from tests import golden_default_off as golden
from tests.ai_helpers import FakeLLM
from tests.ai_wired import FIRST, ROUND, SCHEMA, build, falling, real_meter, to
from trader import __main__ as desk_main
from trader import aidesk_report as rep
from trader import aitrader as ai
from trader.config import Settings
from trader.health import ai_desk_line, ai_desk_on, health_text
from trader.journal import Journal
from trader.notify import MAX_LEN, Telegram

OWNER = "123"


def upd(n, chat, text):
    return {"update_id": n, "message": {"chat": {"id": chat}, "text": text}}


class Phone:
    """A Telegram stand-in for the main loop's send path: records every send_long, can refuse."""

    def __init__(self, enabled=True, ok=True):
        self.enabled, self.ok, self.sent, self.docs = enabled, ok, [], []

    def send_long(self, text, silent=False):
        self.sent.append((text, silent))
        return self.ok

    def send(self, text, silent=False, **kw):
        self.sent.append((text, silent))
        return self.ok

    def send_document(self, path, caption=""):
        self.docs.append((str(path), caption, Path(path).exists()))
        return self.ok


def files(tmp_path):
    return sorted(p.name for p in tmp_path.iterdir())


# ---------------------------------------------------------------- the command
@pytest.mark.parametrize("arg", ["", "status", "STATUS", "  Status  "])
def test_status_is_the_default_and_makes_no_file(tmp_path, arg):
    bot, _, _ = build(tmp_path, False)
    text = desk_main.aitrader_command(bot, arg)
    assert "never switched on" in text and "off by default" in text
    assert files(tmp_path) == ["journal.db"]


@pytest.mark.parametrize("arg", ["on please", "onn", "start", "live", "paper", "1", "true", "--help", "off!", "on off", "resume now",
                                 "status extra", "ON;", "/on"])
def test_anything_but_the_four_words_gets_the_usage_line_and_changes_nothing(tmp_path, arg):
    bot, _, _ = build(tmp_path, False)
    assert desk_main.aitrader_command(bot, arg) == rep.USAGE
    assert files(tmp_path) == ["journal.db"] and bot.ai_desk.state() == ("never", "setting")


def test_reading_and_turning_off_a_desk_that_never_ran_make_no_file(tmp_path):
    bot, _, _ = build(tmp_path, False)
    for word in ("status", "off", "resume"):
        desk_main.aitrader_command(bot, word)
    assert files(tmp_path) == ["journal.db"]


def test_on_makes_the_practice_file_and_says_what_comes_next(tmp_path):
    bot, _, _ = build(tmp_path, False, key="k")
    text = desk_main.aitrader_command(bot, "ON")
    assert "switched on" in text and "00:00 UTC" in text and "no Claude key" not in text
    assert (tmp_path / "ai_desk.db").exists() and bot.ai_desk.state() == ("on", "telegram")
    assert "already on" in desk_main.aitrader_command(bot, "on")
    assert "switched off" in desk_main.aitrader_command(bot, "off") and bot.ai_desk.state() == ("off", "telegram")
    assert "already off" in desk_main.aitrader_command(bot, "off")
    assert "switched on" in desk_main.aitrader_command(bot, "on") and bot.ai_desk.state()[0] == "on"


def test_on_without_a_claude_key_says_so_at_once(tmp_path):
    bot, _, _ = build(tmp_path, False)
    bot.llm = None
    assert "no Claude key is set" in desk_main.aitrader_command(bot, "on")


def test_a_halted_account_stays_halted_until_resume_and_resume_is_asked_once(tmp_path):
    bot, _, _ = build(tmp_path, False, key="k")
    desk_main.aitrader_command(bot, "on")
    with golden.frozen(FIRST):
        bot.run_cycle()                                       # the first step starts the book
    journal, close = bot.ai_desk.reader(write=True)
    try:
        journal.set("ai_halt", {"at": "2026-12-20T00:00:00+00:00", "equity": 4000.0, "floor": 4250.0, "n": 1})
    finally:
        close()
    assert bot.ai_desk.state() == ("halted", "halt")
    assert "halted" in desk_main.aitrader_command(bot, "on") and "/aitrader resume" in desk_main.aitrader_command(bot, "off")
    assert "Resume requested" in desk_main.aitrader_command(bot, "resume")
    assert "already requested" in desk_main.aitrader_command(bot, "resume")
    assert "HALTED" in desk_main.aitrader_command(bot, "status").upper()


def test_a_long_answer_goes_out_as_several_messages_and_the_handler_returns_nothing(tmp_path, monkeypatch):
    bot, _, _ = build(tmp_path, False)
    tg = Phone()
    monkeypatch.setattr(desk_main, "aitrader_command", lambda b, arg="": "line\n" * (MAX_LEN // 4))
    handler = desk_main.ai_handlers(bot, tg)["/aitrader"]
    assert handler("status") == "" and len(tg.sent) == 1 and len(tg.sent[0][0]) > MAX_LEN - 100
    monkeypatch.setattr(desk_main, "aitrader_command", lambda b, arg="": "short")
    assert handler("status") == "short" and len(tg.sent) == 1


def test_a_busy_file_is_said_to_be_busy_not_never_switched_on(tmp_path, monkeypatch):
    bot, _, _ = build(tmp_path, False)

    def locked(*a, **k):
        raise sqlite3.OperationalError("database is locked")
    monkeypatch.setattr(bot.ai_desk, "snapshot", locked)
    monkeypatch.setattr(bot.ai_desk, "set_switch", locked)
    monkeypatch.setattr(bot.ai_desk, "request_resume", locked)
    for word in ("status", "on", "off", "resume"):
        assert desk_main.aitrader_command(bot, word) == desk_main.AI_BUSY


def test_any_other_failure_is_said_in_words_and_never_raises_into_the_phone_thread(tmp_path, monkeypatch):
    secret = "sk-ant-secret-key-value"
    bot, _, _ = build(tmp_path, False, key=secret)

    def broken(*a, **k):
        raise RuntimeError("it broke " + "x" * 400)
    monkeypatch.setattr(bot.ai_desk, "set_switch", broken)
    text = desk_main.aitrader_command(bot, "on")
    assert "could not answer" in text and "main desk is unaffected" in text and len(text) < 500


def test_a_desk_without_an_ai_desk_answers_in_words(tmp_path):
    bot, _, _ = build(tmp_path, False)
    del bot.ai_desk
    assert "no AI desk" in desk_main.aitrader_command(bot, "on")
    assert desk_main.ai_daily_block(bot) is None and desk_main.ai_desk_on(bot) is False


def test_an_in_memory_main_journal_gives_an_in_memory_practice_account():
    s = Settings(offline=True, symbols=["BTCUSDT"], db_path=":memory:", ai_trader="off")
    from trader.orchestrator import Orchestrator
    bot = Orchestrator(s, Journal(":memory:", 10_000))
    assert bot.ai_desk.path() == ":memory:"
    assert "never switched on" in desk_main.aitrader_command(bot, "status")
    assert "switched on" in desk_main.aitrader_command(bot, "on")
    assert bot.ai_desk.state()[0] == "on" and "AI desk" in desk_main.aitrader_command(bot, "status")


# ---------------------------------------------------------------- who may use it
def test_a_chat_that_is_not_the_owners_cannot_use_aitrader(tmp_path):
    bot, _, _ = build(tmp_path, False, key="k")
    tg = Telegram("token", OWNER)
    out: list = []
    tg.send = lambda text, **kw: out.append(text) or True
    handlers = {**desk_main.ai_handlers(bot), "/help": lambda: "help"}
    stranger = [upd(1, 999, "/aitrader on"), upd(2, 999, "/aitrader@some_bot off"), upd(3, 999, "/AITRADER resume"),
                upd(4, -1001, "/aitrader on"), upd(5, 12, "/aitrader status")]
    assert tg.handle(stranger, handlers, None) == 6
    assert out == [] and files(tmp_path) == ["journal.db"] and bot.ai_desk.state() == ("never", "setting")
    tg.handle([upd(6, 123, "/aitrader on")], handlers, None)
    assert out and "switched on" in out[0] and (tmp_path / "ai_desk.db").exists()
    tg.handle([upd(7, 999, "/aitrader off")], handlers, None)          # still the stranger: no change
    assert bot.ai_desk.state() == ("on", "telegram") and len(out) == 1


def test_the_owner_may_use_it_in_capitals_and_with_the_bots_name(tmp_path):
    bot, _, _ = build(tmp_path, False, key="k")
    tg = Telegram("token", OWNER)
    out: list = []
    tg.send = lambda text, **kw: out.append(text) or True
    tg.handle([upd(1, 123, "/AITRADER@my_bot ON")], {**desk_main.ai_handlers(bot), "/help": lambda: "help"}, None)
    assert "switched on" in out[0]


def test_the_command_is_registered_with_the_other_owner_commands_in_the_running_desk():
    src = inspect.getsource(desk_main.cmd_run)
    assert "**ai_handlers(bot, tg)" in src
    assert src.count("tg.listen(") == 1 and src.index("tg.listen(") < src.index("**ai_handlers(bot, tg)")
    assert "maybe_ai_messages(bot, tg)" in src
    assert "/aitrader" in desk_main.ai_handlers(object())


def test_the_phone_setup_cannot_reach_the_ai_setting():
    from trader import remote_setup
    assert "AI_TRADER" not in remote_setup.ALLOWED


# ---------------------------------------------------------------- the messages the AI desk sends by itself
def first_message(tmp_path, via):
    """The first message of the experiment, started either from the settings file (AI_TRADER=paper) or by /aitrader on."""
    with golden.frozen(FIRST):
        bot, _, _ = build(tmp_path, via == "setting", key="k", llm=FakeLLM())
        if via == "telegram":
            desk_main.aitrader_command(bot, "on")
        bot.run_cycle()
        return bot, [m for m in bot.ai_desk.pending_messages()]


def test_the_first_message_holds_the_cost_the_pass_mark_the_stop_rule_and_the_limits(tmp_path):
    bot, msgs = first_message(tmp_path, "setting")
    assert [m["id"] for m in msgs] == ["start"] and msgs[0]["silent"] is False
    text = msgs[0]["text"]
    low, typical, busy, ceiling = ai.cost_range(bot.s.claude_model)
    assert rep.cost_text(ai.cost_range(bot.s.claude_model)) in text
    for figure in (f"${low:.2f}", f"${typical:.2f}", f"${busy:.2f}", f"${ceiling:.2f}"):
        assert figure in text
    assert rep.rules_text("trend desk") in text
    assert "12 weeks" in text and "30 closed trades" in text and "1.3" in text and "10%" in text
    assert "practice money" in text and "not touched" in text
    assert "10% of the account in one coin" in text and "3 open positions" in text and "confidence of 0.60" in text
    assert "mostly hold cash" in text
    assert "85%" in text or "stop rule" in text.lower()


def test_the_first_message_is_the_same_whether_started_from_the_settings_file_or_from_telegram(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir(), b.mkdir()
    _, from_setting = first_message(a, "setting")
    _, from_telegram = first_message(b, "telegram")
    assert [m["text"] for m in from_setting] == [m["text"] for m in from_telegram] and from_setting


def test_with_the_ai_desk_off_nothing_is_ever_queued(tmp_path):
    with golden.frozen(FIRST) as clock:
        bot, market, _ = build(tmp_path, False, key="k", llm=FakeLLM())
        bot.run_cycle()
        market.series = falling("2026-12-17")
        to(clock, ROUND)
        bot.run_cycle()
    assert bot.ai_desk.pending_messages() == [] and files(tmp_path) == sorted(
        n for n in files(tmp_path) if "ai_desk" not in n)


def test_the_outbox_sends_in_order_marks_only_what_telegram_took_and_never_repeats(tmp_path):
    bot, _, _ = build(tmp_path, False)
    desk = bot.ai_desk
    desk._volatile += [{"id": "a", "text": "A", "silent": False}, {"id": "b", "text": "B", "silent": True}]
    phone = Phone(ok=False)
    desk_main.maybe_ai_messages(bot, phone)
    assert phone.sent == [("A", False)]                       # stops at the first failure, B is not tried
    assert [m["id"] for m in desk.pending_messages()] == ["a", "b"]
    phone.ok, phone.sent = True, []
    desk_main.maybe_ai_messages(bot, phone)
    assert phone.sent == [("A", False), ("B", True)]          # the silent flag travels with the message
    assert desk.pending_messages() == []
    desk_main.maybe_ai_messages(bot, phone)
    assert len(phone.sent) == 2


def test_send_long_passes_the_silent_flag_to_every_part_and_defaults_to_a_sound():
    tg = Telegram("token", OWNER)
    calls: list = []
    tg.send = lambda text, silent=False, **kw: calls.append((len(text), silent)) or True
    long_text = ("a line of text\n" * 600)
    assert tg.send_long(long_text, silent=True) and len(calls) >= 3 and all(s is True for _, s in calls)
    calls.clear()
    assert tg.send_long(long_text) and all(s is False for _, s in calls)
    calls.clear()
    assert tg.send_long("short") and calls == [(5, False)]
    tg.send = lambda text, silent=False, **kw: False
    assert tg.send_long(long_text, silent=True) is False


def test_the_outbox_waits_while_telegram_is_off(tmp_path):
    bot, _, _ = build(tmp_path, False)
    bot.ai_desk._volatile.append({"id": "a", "text": "A", "silent": False})
    phone = Phone(enabled=False)
    desk_main.maybe_ai_messages(bot, phone)
    assert phone.sent == [] and [m["id"] for m in bot.ai_desk.pending_messages()] == ["a"]


def test_a_desk_that_never_used_the_ai_desk_sends_nothing_and_creates_nothing(tmp_path):
    bot, _, _ = build(tmp_path, False)
    phone = Phone()
    desk_main.maybe_ai_messages(bot, phone)
    assert phone.sent == [] and files(tmp_path) == ["journal.db"]
    del bot.ai_desk
    desk_main.maybe_ai_messages(bot, phone)


def test_a_message_written_before_a_restart_is_still_sent_after_it(tmp_path):
    with golden.frozen(FIRST):
        bot, _, _ = build(tmp_path, True, key="k", llm=FakeLLM())
        bot.run_cycle()
        bot.ai_desk.close()
        again, _, _ = build(tmp_path, True, key="k", llm=FakeLLM())    # a new process on the same files
        phone = Phone()
        desk_main.maybe_ai_messages(again, phone)
    assert len(phone.sent) == 1 and "AI desk switched on" in phone.sent[0][0]
    assert again.ai_desk.pending_messages() == []


# ---------------------------------------------------------------- the older texts
def with_meter(tmp_path, on, calls=0):
    bot, _, s = build(tmp_path, on, key="not-a-real-key")
    bot.llm = real_meter(bot.journal, text='{"x": "y"}')
    for _ in range(calls):
        bot.llm.ask("s", "p", SCHEMA, caller="aitrader")
    return bot, s


def health(bot):
    return health_text(bot, bot.journal, "1.10.0", "2026-12-17T00:00:00+00:00", None, None)


def test_health_has_a_line_for_the_ai_desk_only_while_it_is_in_use(tmp_path):
    off, on = tmp_path / "off", tmp_path / "on"
    off.mkdir(), on.mkdir()
    with golden.frozen(FIRST):
        bot_off, _ = with_meter(off, False)
        bot_off.run_cycle()
        bot_on, _ = with_meter(on, True)
        bot_on.run_cycle()
        text_off, text_on = health(bot_off), health(bot_on)
    assert "AI desk" not in text_off and "(trend mode: only /review uses Claude)" in text_off
    assert "🤖 AI desk: on" in text_on and "(trend mode: only /review and the AI desk use Claude)" in text_on
    assert ai_desk_line(bot_off, bot_off.journal) is None and ai_desk_line(bot_on, bot_on.journal)
    assert ai_desk_on(bot_off) is False and ai_desk_on(bot_on) is True


def test_a_failing_ai_desk_never_breaks_health(tmp_path, monkeypatch):
    bot, _ = with_meter(tmp_path, True)

    def broken(*a, **k):
        raise RuntimeError("unreadable")
    monkeypatch.setattr(bot.ai_desk, "snapshot", broken)
    monkeypatch.setattr(bot.ai_desk, "state", broken)
    assert "Health check" in health(bot) and ai_desk_on(bot) is False and ai_desk_line(bot, bot.journal) is None


def test_the_daily_report_gets_the_ai_block_only_while_the_ai_desk_is_on(tmp_path):
    off, on = tmp_path / "off", tmp_path / "on"
    off.mkdir(), on.mkdir()
    texts = {}
    with golden.frozen(FIRST):
        for name, path, flag in (("off", off, False), ("on", on, True)):
            bot, s = with_meter(path, flag)
            bot.run_cycle()
            s.daily_report_hour_utc = 0
            phone = Phone()
            desk_main.maybe_daily_report(bot, phone, s)
            texts[name] = phone.sent[0][0]
            if flag:
                block = desk_main.ai_daily_block(bot)
    assert "AI desk" not in texts["off"] and block and "AI desk (practice" in texts["on"]
    assert texts["on"].endswith(block) and texts["on"][: -len(block)].rstrip() == texts["off"].rstrip()


def test_the_daily_report_survives_a_failing_ai_desk(tmp_path, monkeypatch):
    with golden.frozen(FIRST):
        bot, s = with_meter(tmp_path, True)
        bot.run_cycle()
        monkeypatch.setattr(bot.ai_desk, "snapshot", lambda *a, **k: 1 / 0)
        s.daily_report_hour_utc = 0
        phone = Phone()
        desk_main.maybe_daily_report(bot, phone, s)
    assert phone.sent and "Daily report" in phone.sent[0][0] and "AI desk" not in phone.sent[0][0]


def test_the_start_message_and_the_budget_hit_message_change_only_while_the_ai_desk_is_on(tmp_path):
    off, on = tmp_path / "off", tmp_path / "on"
    off.mkdir(), on.mkdir()
    bot_off, s_off = with_meter(off, False)
    bot_on, s_on = with_meter(on, True)
    with golden.frozen(FIRST):
        bot_on.run_cycle()
    a, b = desk_main.start_summary(bot_off, s_off), desk_main.start_summary(bot_on, s_on)
    assert "AI desk" not in a["ai"] and b["ai"] == a["ai"] + "; the AI desk (practice money) asks Claude once a day"
    assert {k: v for k, v in a.items() if k != "ai"} == {k: v for k, v in b.items() if k != "ai"}
    loop = inspect.getsource(desk_main.cmd_run)         # the budget-hit notice sits in the main loop: its two wordings
    assert "Only /review uses Claude in trend mode; it waits until 00:00 UTC." in loop
    assert "Only /review and the AI desk use Claude in trend mode; they wait until 00:00 UTC." in loop


def test_aibudget_without_a_key_says_what_the_ai_desk_needs_only_when_it_is_on(tmp_path):
    off, on = tmp_path / "off", tmp_path / "on"
    off.mkdir(), on.mkdir()
    bot_off, _, _ = build(off, False)
    bot_on, _, _ = build(on, True)
    assert bot_off.llm is None and bot_on.llm is None
    t_off, t_on = desk_main.ai_budget(bot_off, bot_off.journal), desk_main.ai_budget(bot_on, bot_on.journal)
    assert "AI desk" not in t_off and "AI desk" in t_on


# ---------------------------------------------------------------- the command list
def test_the_command_list_has_the_new_line_and_stays_one_message():
    assert rep.HELP_LINE in desk_main.HELP_TEXT and "/aitrader" in desk_main.HELP_TEXT
    assert len(desk_main.HELP_TEXT) < 3500
    assert desk_main.help_text(Settings(offline=True)) is desk_main.HELP_TEXT
    trend_off = desk_main.help_text(Settings(strategy="trend"))
    trend_on = desk_main.help_text(Settings(strategy="trend", ai_trader="paper"))
    assert rep.HELP_LINE in trend_off and rep.HELP_LINE in trend_on and len(trend_on) < 3500
    assert "only /review uses AI with the trend rule" in trend_off and "AI desk" not in trend_off.replace(rep.HELP_LINE, "")
    assert "only /review and the AI desk use AI" in trend_on


# ---------------------------------------------------------------- the weekly backup and `desk reset`
def test_the_weekly_backup_sends_the_ai_file_only_when_there_is_one(tmp_path):
    bot, _, _ = build(tmp_path, False, key="k")
    phone = Phone()
    desk_main.send_ai_backup(bot, phone, "2026-W51")
    assert phone.docs == [] and files(tmp_path) == ["journal.db"]
    desk_main.aitrader_command(bot, "on")
    desk_main.send_ai_backup(bot, phone, "2026-W51")
    assert len(phone.docs) == 1
    path, caption, existed_when_sent = phone.docs[0]
    assert path.endswith("ai-backup-2026-W51.db") and existed_when_sent and "practice account" in caption
    assert not (tmp_path / "ai-backup-2026-W51.db").exists()               # the copy is removed afterwards
    assert (tmp_path / "ai_desk.db").exists()


def test_the_ai_backup_is_a_readable_copy_of_the_file(tmp_path):
    bot, _, _ = build(tmp_path, False, key="k")
    desk_main.aitrader_command(bot, "on")
    seen = {}

    class Keeper(Phone):
        def send_document(self, path, caption=""):
            c = sqlite3.connect(path)
            seen["tables"] = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            seen["switch"] = c.execute("SELECT value FROM state WHERE key='ai_switch'").fetchone()
            c.close()
            return True
    desk_main.send_ai_backup(bot, Keeper(), "2026-W52")
    assert "state" in seen["tables"] and seen["switch"] and "on" in seen["switch"][0]


def test_a_failed_ai_backup_never_raises_and_leaves_no_copy(tmp_path, monkeypatch):
    bot, _, _ = build(tmp_path, False, key="k")
    desk_main.aitrader_command(bot, "on")

    class Refuses(Phone):
        def send_document(self, path, caption=""):
            raise OSError("no space left")
    desk_main.send_ai_backup(bot, Refuses(), "2026-W52")
    assert not list(tmp_path.glob("ai-backup-*"))


def test_the_weekly_backup_function_calls_it_after_the_notebook():
    src = inspect.getsource(desk_main.weekly_backup)
    assert src.index("send_notebook(") < src.index("send_ai_backup(bot, tg, week)")


def test_reset_puts_the_ai_file_aside_so_the_next_start_counts_it_as_an_earlier_attempt(tmp_path):
    book = tmp_path / "ai_desk.db"
    assert desk_main.archive_ai_book(str(tmp_path / "journal.db")) is None
    book.write_bytes(b"x")
    (tmp_path / "ai_desk.lock").write_text("")
    kept = desk_main.archive_ai_book(str(tmp_path / "journal.db"))
    assert kept and kept.name.startswith("ai_desk-") and kept.suffix == ".db" and kept.read_bytes() == b"x"
    assert not book.exists() and not (tmp_path / "ai_desk.lock").exists()
    # the next AI desk on this folder counts the archived file as one earlier attempt
    bot, _, _ = build(tmp_path, True, key="k", llm=FakeLLM())
    with golden.frozen(FIRST):
        bot.run_cycle()
    j, close = bot.ai_desk.reader()
    try:
        assert j.get("ai_start")["looks"] == 2
    finally:
        close()
    assert "earlier AI books were kept aside" in bot.ai_desk.pending_messages()[0]["text"]
