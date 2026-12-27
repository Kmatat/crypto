"""The AI desk's engine (1.10.0): a second, separate practice account that the AI trades once a day (1.11.0: or once an hour).

Read trader/aitrader.py first for what the experiment is, what the AI sees and the pre-registered pass mark. This file
does the work with files and money.

The design in one paragraph. The AI book is a SECOND Journal file next to the main one (ai_desk.db, its own starting
balance), with its own paper broker, Risk Manager state and loss brakes. It reuses the main desk's tested money code
(AIBook subclasses Orchestrator for _buy, _sell, the protective stops, the trailing stop, the brake and the equity),
so a buy and a sell are booked exactly as the main desk books them; only the pieces that cannot fit a lean second book
are replaced (no exchange price download, a daily trailing step, no entry-price valuation). Nothing is written to the
main desk's journal except what the shared Claude meter writes on its own (the daily AI budget is shared by design).

What one step does, in this order (tests/test_ai_trader_rounds.py pins it):
  1. read the switch and the halt; a book that is off and flat does nothing at all (no network, no cost);
  2. refresh the prices of the coins the book holds (a price is accepted only if it is believable);
  3. exits: the protective stops, then the trailing stop, then the desk-side backup (always, even when switched off);
  4. log the book's equity (only when every held coin has a believable price);
  5. apply an owner's /aitrader resume, then the stop rule (equity at 85% of the start: sell everything, halt);
  6. the daily round, at most once per UTC day (the ONE Claude call), then the execution of the AI's answers;
  7. the durable outbox: messages for Telegram wait in the AI journal until the main loop has sent them.
Any exception in a step is caught by the orchestrator's hook (note_error), shown in /health and /aitrader status, and
never stops or alters the main desk.

Cost, stated here and in the README: one Claude call a day of about 3,000 tokens in and 700 out. At the desk's price
table that is about $0.03 on a typical day (see aitrader.cost_range for the numbers per model), a few cents when the
AI thinks longer, and never more than about $0.33 for one call (the client's 16,000 output-token ceiling); the real
spend is in every round message and in /aibudget.

The rhythm (1.11.0). A NEW experiment decides once an hour unless AI_TRADER_CADENCE says daily; the rhythm is written into the
experiment's start record (`ai_start["cadence"]`) and never changes afterwards. A start record without a rhythm (every
experiment of 1.10.0) is a daily one and runs exactly as before. The hourly round (`_round_hourly`) is at most one Claude call
per UTC hour, made from hh:01 to hh:44, on finished one-hour candles, with a 90 second answer limit and no retry, a 24-hour
wait before a closed coin is bought again, a guard so that the AI desk never takes the day past the owner's Claude budget, and
a bounded outbox of messages. The main loop wakes only the AI step between two main checks (`next_wake_seconds`).

Failures are loud and never replaced by rules: no key, the daily budget used, a failed call or an unusable answer mean
no new buys that day, open positions keep their stops, and the owner gets ONE message that day saying why.
"""
from __future__ import annotations

import dataclasses
import datetime as dt
import fcntl
import logging
import math
import re
import sqlite3
import time
from pathlib import Path

from . import aidesk_report as rep
from . import aitrader as ai
from . import trend
from .agents import technical
from .agents.execution import PAPER_FEE, ExecutionAgent, PaperBroker
from .agents.risk import RiskManagerAgent
from . import journal as journal_mod
from .journal import Journal
from .notify import clean
from .orchestrator import Orchestrator
from .report import performance, wilson

log = logging.getLogger("aidesk")
UTC = dt.timezone.utc
SETTLED = ("done", "failed", "cancelled", "expired", "missed")


# ---- the second book ----
class AIPaperBroker(PaperBroker):
    """The paper broker with the 0.05% slippage per side the daily-trend replay uses (trend.SLIPPAGE). The main desk's
    paper broker charges only the 0.1% fee on a market order; the AI is told a round trip costs about 0.3%, so this
    broker really charges 0.3% (0.2% fees + 0.1% slippage) and a test proves it. Stop exits keep the existing 0.2% stop
    slippage (PaperBroker.protection_status)."""

    def buy(self, symbol: str, quote_amount: float) -> dict:
        fill = super().buy(symbol, quote_amount)
        price = fill["avg_price"] * (1 + ai.AI_SLIPPAGE)
        return {**fill, "avg_price": price, "qty": quote_amount * (1 - PAPER_FEE) / price}

    def sell(self, symbol: str, qty: float) -> dict:
        return self._sell_at(qty, self.price_fn(symbol) * (1 - ai.AI_SLIPPAGE))


class ReadOnlyJournal(Journal):
    """A journal opened read-only for the Telegram thread, /health and the reports. Opening a Journal creates the file
    and its tables; a reader of the AI book must never do that (a status message must not switch the experiment on or
    leave an empty file behind), so this class skips Journal.__init__ and opens the file in sqlite's read-only mode."""

    def __init__(self, path: str):
        self.path = path
        self.db = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True, check_same_thread=False, timeout=5)
        self.db.row_factory = sqlite3.Row

    def set(self, key, value):   # pragma: no cover - a guard, never reached by the readers
        raise PermissionError("the AI journal was opened read-only")


class AIBook(Orchestrator):
    """The AI's own account: the Orchestrator's money methods on a second journal. It does NOT call Orchestrator.__init__
    (that builds notes folders, memory, the lab and news readers a lean second book must not have) and sets only what
    the reused methods read. tests/test_ai_trader_book.py parses every reused method and fails if a later release makes
    one of them read something this class does not have, so such a change fails loudly in the suite and not at 00:05 UTC.

    Reused unchanged: _buy, _sell, _protect, _sync_protection, _record_exchange_exit, _move_exits, _trail,
    _exit_event, _note_brake, portfolio, _is_protected, _book_unrecorded_sells, _booked_sells, _record_context.
    Replaced: market (the main desk's, read lazily because tests swap it), _real_price (no exchange download),
    _trail_price (daily candles) and equity (never values a position at its entry price)."""

    def __init__(self, main, journal: Journal, settings):
        self._main = main
        self.journal = journal
        self.s = self.base = settings
        self.risk = RiskManagerAgent(settings)
        self.last_price: dict[str, float] = {}      # ITS OWN prices: the main desk's dict is read, never written
        self.testnet = None
        self.protect_errors: dict[str, str] = {}
        self.stale: set[str] = set()                # held coins without a believable price at this check
        self.unpriced: set[str] = set()             # held coins equity() had no price for
        self.range_errors: dict[str, BaseException] = {}   # coins whose minute-price read failed at this check
        self.execution = ExecutionAgent(AIPaperBroker(lambda sym: self.last_price[sym], range_fn=self._range))

    @property
    def market(self):
        return self._main.market

    def _range(self, sym: str, since_ms: int):
        """The minute-price read that decides an emulated stop. A failure is REMEMBERED here and raised again: the execution
        agent turns a network error into 'unknown' (so the stop check returns normally and looks like a quiet minute),
        and without this note the desk could not tell a quiet minute from a feed that is down."""
        try:
            return self.market.range_since(sym, since_ms)
        except Exception as e:  # noqa: BLE001
            self.range_errors[sym] = e
            raise

    def _real_price(self, sym: str, fallback: float) -> float:
        return fallback   # the parent would download the exchange's price: the AI book never calls an exchange

    def _trail_price(self, position: dict, closed: list[dict]) -> float:
        """The highest finished DAILY close since the position was opened (the parent's step table has no daily key)."""
        try:
            opened = dt.datetime.fromisoformat(position["opened_at"]).timestamp() * 1000
        except (KeyError, TypeError, ValueError):
            opened = 0
        closes = [c["close"] for c in closed if c["time"] + trend.DAY_MS > opened]
        return max(closes or [position["entry_price"]])

    def equity(self) -> float:
        """Cash plus the positions at the last believable price. A coin with no price is recorded in `unpriced` (so the
        desk skips the equity log and the stop rule) and counted at its entry price only so that the number exists."""
        self.unpriced = set()
        total = self.journal.cash
        for sym, p in self.journal.positions().items():
            px = self.last_price.get(sym)
            if px is None:
                self.unpriced.add(sym)
                px = p["entry_price"]
            total += p["qty"] * px
        return total


def _iso(d: dt.datetime) -> str:
    return d.astimezone(UTC).isoformat(timespec="seconds")


def _parse(iso: str) -> dt.datetime:
    d = dt.datetime.fromisoformat(iso)
    return d if d.tzinfo else d.replace(tzinfo=UTC)


def _day_ms(day: str) -> int:
    return int(dt.datetime.fromisoformat(day).replace(tzinfo=UTC).timestamp() * 1000)


def _days_between(a: str, b: str | None = None):
    """Whole-and-tenth days between two journal timestamps (the journal's own clock, never the injectable one)."""
    try:
        end = _parse(b) if b else dt.datetime.now(UTC)
        return round(max(0.0, (end - _parse(a)).total_seconds() / 86400), 1)
    except (TypeError, ValueError):
        return None


def _max_drawdown(start: float, rows: list[float], equity: float | None) -> float:
    curve = [start] + rows + ([equity] if equity is not None else [])
    peak, worst = curve[0], 0.0
    for e in curve:
        peak = max(peak, e)
        worst = max(worst, (peak - e) / peak if peak > 0 else 0.0)
    return worst * 100      # not rounded: the pass mark compares this figure, the messages round it for display


class AIDesk:
    """The AI desk: switch, daily round, exits, stop rule, halt and resume, and the durable outbox. The constructor does no
    I/O at all (the orchestrator builds one for every desk, switched on or not). `clock` returns the current UTC time
    (a test injects its own); it decides the round's day, its expiry and the weeks, and is never compared with the
    journal's own timestamps (those use the real clock).

    Public API for the orchestrator hook, the Telegram handlers, /health and the reports:
      step()                      the whole AI step; may raise (the hook wraps it and calls note_error)
      note_error(exc)             never raises; one owner message per UTC day
      set_switch('on'|'off')      /aitrader on|off        request_resume()  /aitrader resume
      snapshot()                  everything /aitrader status, /health and the daily report print (read-only)
      pending_messages() / mark_sent(id)   the outbox drain
      setting(), path(), exists(), bill_total(), close()"""

    def __init__(self, main, clock=None):
        self.main = main
        self._clock = clock
        self._journal: Journal | None = None     # the file journal this desk writes to (opened by a step)
        self._memory: Journal | None = None      # the in-memory journal (a desk whose main journal is in memory)
        self._lock = None
        self._book_obj: AIBook | None = None
        self.blocked: str | None = None          # why the desk cannot run here (another process holds the file)
        self.last_error: dict | None = None      # the last internal error, also kept in the journal
        self._volatile: list[dict] = []          # messages that could not be written to the journal
        self._pending: dict[str, float] = {}     # a refused price: if the next check reads it again it is real
        self._rows: dict[str, list] = {}         # finished daily rows read in this step (one read per coin)
        self._soft: list[str] = []               # problems met in this step that did not stop it (a failed exit check)
        self._mono = time.monotonic              # the clock of the hourly downloads' deadline (a test swaps it)

    # ---- the clock, the setting, the file ----
    def now(self) -> dt.datetime:
        return self._clock().astimezone(UTC) if self._clock else dt.datetime.now(UTC)

    def stamp(self) -> str:
        return _iso(self.now())

    def now_ms(self) -> int:
        return int(self.now().timestamp() * 1000)

    def today(self) -> dt.date:
        return self.now().date()

    def decision_day(self) -> str:
        """The last finished UTC day: the day a round decides on."""
        return (self.today() - dt.timedelta(days=1)).isoformat()

    def setting(self) -> str:
        """AI_TRADER as the desk uses it: 'paper' or 'off' (anything else, which config reports, is off)."""
        raw = str(getattr(self.main.base, "ai_trader", "off") or "off").strip().lower()
        return "paper" if raw == "paper" else "off"

    def cadence_setting(self) -> str:
        """AI_TRADER_CADENCE as the desk reads it: 'hourly' (the default) or 'daily'; anything else is hourly. It is used only
        when a NEW experiment starts: from then on the experiment keeps the rhythm written in its start record."""
        raw = str(getattr(self.main.base, "ai_trader_cadence", "hourly") or "hourly").strip().lower()
        return raw if raw in ai.AI_CADENCES else "hourly"

    def cadence(self, j: Journal | None) -> str:
        """The rhythm of the experiment in this journal: the one frozen in its start record. A start record WITHOUT a cadence
        (an experiment started under 1.10.0), or with anything but 'hourly' or 'daily' in it, is a DAILY experiment and runs
        the 1.10.0 code path. With no start record yet, the setting decides. Every dispatch between the two paths goes through
        this one method."""
        start = j.get("ai_start") if j is not None else None
        if isinstance(start, dict):
            return "hourly" if start.get("cadence") == "hourly" else "daily"
        return self.cadence_setting()

    def balance(self) -> float:
        raw = getattr(self.main.base, "ai_trader_balance_usd", ai.AI_BALANCE_DEFAULT)
        try:
            v = float(raw)
        except (TypeError, ValueError):
            return ai.AI_BALANCE_DEFAULT
        return v if ai._finite(v) and v >= ai.AI_BALANCE_MIN else ai.AI_BALANCE_DEFAULT

    def path(self) -> str:
        """Where the AI book lives: next to the MAIN JOURNAL'S OWN file (never the settings' default path, which a test
        or an offline run does not use), or in memory when the main journal is in memory."""
        p = str(self.main.journal.path)
        return ":memory:" if p == ":memory:" else str(Path(p).with_name(ai.AI_DB_NAME))

    def exists(self) -> bool:
        if self.path() == ":memory:":
            return self._memory is not None
        return Path(self.path()).exists()

    def _take_lock(self) -> bool:
        """One AI desk per file: an flock held for the life of the process, as the main desk's single-instance lock. A
        second process (an offline run, a hand-started desk) is refused and must not touch the book."""
        if self._lock is not None:
            return True
        lock_path = Path(self.path()).with_suffix(".lock")
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        fh = open(lock_path, "w")
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            fh.close()
            self.blocked = ("another process holds the AI desk's file (ai_desk.lock): this desk leaves the AI book "
                            "alone until that one has stopped")
            return False
        self._lock = fh
        self.blocked = None
        return True

    def _open(self, create: bool) -> Journal | None:
        """The desk's own journal. A journal is created only when `create` (the switch is on); otherwise only an existing
        file is opened."""
        if self.path() == ":memory:":
            if self._memory is None and create:
                self._memory = Journal(":memory:", self.balance())
            return self._memory
        if self._journal is not None:
            return self._journal
        if not create and not Path(self.path()).exists():
            return None
        if not self._take_lock():
            return None
        self._journal = Journal(self.path(), self.balance())
        return self._journal

    def close(self) -> None:
        """Release the file and the lock (a restart test closes the first desk before it builds the second)."""
        for j in (self._journal,):
            if j is not None:
                try:
                    j.db.close()
                except sqlite3.Error:
                    pass
        self._journal = None
        self._book_obj = None
        if self._lock is not None:
            try:
                self._lock.close()
            finally:
                self._lock = None

    def reader(self, write: bool = False, create: bool = False):
        """(journal, closer) for a reader or a command handler in another thread: the shared in-memory journal, or a fresh
        connection to an existing file (read-only unless `write`), or (None, None) when there is no file. `create` makes
        the file when it is missing (only the switch-on command does). A status, a health line or a report never
        creates anything."""
        none = (None, (lambda: None))
        if self.path() == ":memory:":
            if create and self._memory is None:   # the switch-on command on a desk whose main journal is in memory
                self._memory = Journal(":memory:", self.balance())
            return self._memory, (lambda: None)
        if not Path(self.path()).exists():
            if not create:
                return none
            j = Journal(self.path(), self.balance())
            return j, j.db.close
        try:
            j = Journal(self.path(), self.balance()) if write else ReadOnlyJournal(self.path())
            j.get("starting_balance")   # an empty or half-made file has no tables: not a book
        except sqlite3.Error as e:
            if "locked" in str(e).lower():
                raise   # a busy file is not an empty one: the caller must not read it as 'never switched on'
            return none
        return j, j.db.close

    # ---- state ----
    def _state(self, j: Journal, setting: str) -> tuple[str, str]:
        """('on'|'off'|'halted', who decided: 'setting'|'telegram'|'halt'). A halt wins over everything. The owner's
        /aitrader choice counts only while AI_TRADER is what it was when the choice was made (a later change of the
        setting wins, as the owner's /ai choice does)."""
        if j.get("ai_halt"):
            return "halted", "halt"
        sw = j.get("ai_switch")
        if isinstance(sw, dict) and sw.get("setting") == setting and sw.get("state") in ("on", "off"):
            return sw["state"], "telegram"
        return ("on" if setting == "paper" else "off"), "setting"

    def state(self, journal: Journal | None = None) -> tuple[str, str]:
        """The state as the owner sees it, without creating anything: ('never', 'setting') when there is no file and the
        setting is off."""
        setting = self.setting()
        j, close = (journal, lambda: None) if journal is not None else self.reader()
        try:
            if j is None:
                return ("on", "setting") if setting == "paper" else ("never", "setting")
            return self._state(j, setting)
        finally:
            close()

    def set_switch(self, state: str, journal: Journal | None = None) -> dict:
        """/aitrader on|off. Returns {"changed", "state", "reason"}. 'on' creates the file (the first step then queues the
        long first message with the cost, the pass mark and the limits). A halted book stays halted: only
        request_resume() restarts it. 'off' with no file creates nothing. The change is stamped, so a round in flight is
        cancelled by the next step and a later 'on' never revives it."""
        if state not in ("on", "off"):
            return {"changed": False, "state": "off", "reason": "bad_state"}
        own = journal is None
        j, close = (journal, lambda: None) if not own else self.reader(write=True, create=state == "on")
        try:
            if j is None:
                return {"changed": False, "state": "never", "reason": "never_on"}
            setting = self.setting()
            current, _ = self._state(j, setting)
            if current == "halted":
                return {"changed": False, "state": "halted", "reason": "halted"}
            if current == state:
                return {"changed": False, "state": current, "reason": "already"}
            j.set("ai_switch", {"state": state, "setting": setting, "at": self.stamp()})
            return {"changed": True, "state": state, "reason": "ok"}
        finally:
            close()

    def request_resume(self, journal: Journal | None = None) -> str:
        """/aitrader resume: only after a halt. The request is written here and applied by the desk's next step (a single
        writer). Safe to repeat: the catch-up of recent commands after a restart can replay it. Returns 'requested',
        'already_requested', 'not_halted' or 'never_on'."""
        j, close = (journal, lambda: None) if journal is not None else self.reader(write=True)
        try:
            if j is None:
                return "never_on"
            if not j.get("ai_halt"):
                return "not_halted"
            if j.get("ai_resume_request"):
                return "already_requested"
            j.set("ai_resume_request", {"at": self.stamp()})
            return "requested"
        finally:
            close()

    # ---- the durable outbox (messages wait in the AI journal until the main loop has sent them) ----
    def _queue(self, j: Journal | None, mid: str, text: str, silent: bool = False) -> bool:
        """Queue a message once per id (an id is never reused, even after it was sent). Delivery is at-least-once: a send that
        succeeded and then crashed before mark_sent is repeated."""
        if j is None:
            if not any(m["id"] == mid for m in self._volatile):
                self._volatile.append({"id": mid, "text": text, "silent": silent})
            return True
        ids = j.get("ai_msg_ids") or []
        if mid in ids:
            return False
        waiting = j.get("ai_outbox") or []
        if any(m["id"] == mid for m in waiting):   # a crash between the two writes below: the message is there, its id is not
            j.set("ai_msg_ids", (ids + [mid])[-500:])
            return False
        box = waiting + [{"id": mid, "text": text, "silent": silent, "ts": self.stamp()}]
        j.set("ai_outbox", box[-ai.AI_OUTBOX_MAX:] if self.cadence(j) != "hourly" else self._trim_hourly(box))
        j.set("ai_msg_ids", (ids + [mid])[-500:])
        return True

    def pending_messages(self, journal: Journal | None = None) -> list[dict]:
        """[{"id", "text", "silent"}] waiting for Telegram, oldest first. Creates nothing."""
        j, close = (journal, lambda: None) if journal is not None else self.reader()
        try:
            return list(self._volatile) + (list(j.get("ai_outbox") or []) if j is not None else [])
        finally:
            close()

    def mark_sent(self, mid: str, journal: Journal | None = None) -> None:
        """The message was delivered: take it out of the outbox. Safe to repeat. Uses the desk's own journal when a step
        has opened it, else a short connection of its own (a restarted desk drains its outbox before its first step)."""
        self._volatile = [m for m in self._volatile if m["id"] != mid]
        j, close = (journal, lambda: None) if journal is not None else (
            (self._journal or self._memory, lambda: None) if (self._journal or self._memory) is not None
            else self.reader(write=True))
        try:
            if j is not None and not isinstance(j, ReadOnlyJournal):
                box = j.get("ai_outbox") or []
                if any(m["id"] == mid for m in box):
                    j.set("ai_outbox", [m for m in box if m["id"] != mid])
        finally:
            close()

    # ---- errors ----
    def _secrets(self) -> list:
        b = self.main.base
        return [getattr(b, k, "") for k in ("anthropic_key", "telegram_token", "api_key", "api_secret", "free_ai_key")]

    def describe(self, exc: BaseException) -> str:
        """The safe one-line text of an exception (see describe_failure) with this desk's secrets taken out."""
        return ai.describe_failure(exc, self._secrets())

    def warn(self, what: str, exc: BaseException) -> None:
        """Log a problem with the exception's safe text and no traceback (see describe_failure). Never raises."""
        try:
            log.warning("%s: %s", what, self.describe(exc))
        except Exception:  # noqa: BLE001
            log.warning("%s: %s", what, type(exc).__name__)

    def note_error(self, exc: BaseException) -> None:
        """An exception in the AI step: remembered (journal and memory), shown in /health and /aitrader status, and ONE
        owner message per UTC day. Never raises."""
        try:
            self._record_error(clean(ai.redact(f"{type(exc).__name__}: {exc}", self._secrets()), 300))
        except Exception as e:  # noqa: BLE001 - the error path must never raise into the main desk
            log.error("Could not record the AI desk's error: %s", type(e).__name__)

    def _record_error(self, text: str) -> None:
        """Keep an error text where the owner looks (status, /health) and queue the day's one error message. The error
        message has its own id ('<day>:error'): a failed round's reason ('<day>:fail') is a different message and must
        never be swallowed by an error that happened the same day."""
        self.last_error = {"at": self.stamp(), "text": text}
        j = self._journal or self._memory
        if j is None and Path(self.path()).exists() and self.path() != ":memory:":
            j = self._open(create=False)
        if j is not None:
            j.set("ai_last_error", self.last_error)
        self._queue(j, f"{self.decision_day()}:error", rep.error_message(self.decision_day(), text))

    def _soft_error(self, what: str, exc) -> None:
        """A problem that did not stop the step (one coin's exit check failed): logged safely, and reported at the end of the
        step as an error the owner sees, so that a stop that could not be checked is never silent."""
        text = self.describe(exc) if isinstance(exc, BaseException) else clean(ai.redact(exc, self._secrets()), 200)
        log.warning("AI desk: %s failed: %s", what, text)
        self._soft.append(f"{what} failed: {clean(text, 160)}")

    # ---- the book ----
    def _ai_settings(self, j: Journal):
        """The AI book's settings: the owner's limits as they were when the experiment started (a later edit of the
        owner's settings does not move them; /aitrader status says when they differ), the balance of the book itself,
        and the two loss brakes pinned (the owner can edit MAX_DAILY_LOSS_PCT and MAX_DRAWDOWN_PCT; a looser value would
        let this book fall far past its stop rule). The mode is pinned to simulation: this book never has an exchange
        client, whatever mode the main desk runs in (the AIPaperBroker fills every order locally)."""
        start = j.get("ai_start") or {}
        limits = start.get("limits") or {k: getattr(self.main.base, k) for k in ai.AI_LIMIT_FIELDS}
        fields = {k: v for k, v in limits.items() if k in ai.AI_LIMIT_FIELDS}
        return dataclasses.replace(self.main.base, **fields, starting_balance=float(j.get("starting_balance") or self.balance()),
                                   strategy="hourly", mode="simulation", max_daily_loss_pct=ai.AI_DAILY_LOSS_PCT,
                                   max_drawdown_pct=ai.AI_BRAKE_DRAWDOWN_PCT)

    def book(self, j: Journal) -> AIBook:
        if self._book_obj is None or self._book_obj.journal is not j:
            self._book_obj = AIBook(self.main, j, self._ai_settings(j))
            for sym, m in (j.get("ai_marks") or {}).items():   # the last believable prices: never an entry price
                if ai._finite(m.get("price")) and m["price"] > 0:
                    self._book_obj.last_price[sym] = float(m["price"])
        return self._book_obj

    def bill_total(self, journal: Journal | None = None) -> float:
        """What the AI desk's calls have cost so far, in dollars: the bill of record is kept in the AI journal."""
        j, close = (journal, lambda: None) if journal is not None else self.reader()
        try:
            return float(((j.get("ai_bill") or {}).get("total") or 0.0)) if j is not None else 0.0
        finally:
            close()

    # ---- the step ----
    def step(self) -> None:
        """The whole AI step (see the module docstring for the order). Returns None; raises on an unexpected error (the
        hook records it). Does nothing, and creates nothing, when AI_TRADER is off and there is no AI book, and
        never runs for an offline desk (its prices are made up). A step that runs to its end with no failed check
        clears the last error (also one a previous process recorded); a check that failed but did not stop the step
        (one coin's exit check) is kept as the last error and reported to the owner. A book that has stopped deciding (halted for good, switched off,
        failing every day) still gets its verdict of record once 26 weeks have passed."""
        self._soft = []
        self._step_body()
        j = self._journal or self._memory
        if self._soft:   # a check failed but the step went on: the owner is told, and the error stays until a clean step
            self._record_error("; ".join(dict.fromkeys(self._soft))[:300])
        else:
            self.last_error = None
            if j is not None and j.get("ai_last_error") is not None:
                j.set("ai_last_error", None)
        if j is None:
            return
        start = j.get("ai_start")
        if start and not (j.get("ai_verdict") or {}).get("final") \
                and (self.today() - _parse(start["ts"]).date()).days >= ai.AI_INACTIVE_DAYS:
            self._latch(j)

    def _step_body(self) -> None:
        main = self.main
        if getattr(main.s, "offline", False) or getattr(main.base, "offline", False):
            return
        setting = self.setting()
        if setting != "paper" and not self.exists():
            return
        j = self._open(create=setting == "paper")
        if j is None:
            return
        self._rows = {}
        if self._journal is not None and self.path() != ":memory:" and not Path(self.path()).exists():
            self.close()
            raise RuntimeError("the AI desk's file was removed while the desk was running; the next check starts a new "
                               "experiment (to restart on purpose: stop the desk, rename ai_desk.db in its folder, for example to "
                               "ai_desk-old.db, start the desk)")
        if isinstance(j.get("ai_switch"), dict) and j.get("ai_switch").get("setting") != setting:
            j.set("ai_switch", None)   # the owner changed AI_TRADER after choosing on Telegram: the setting decides again
        state, _ = self._state(j, setting)
        rnd = j.get("ai_round")
        if rnd and rnd.get("stage") == "finishing" and j.get("ai_start") is not None:
            # the process stopped while a fully carried-out round was being counted: finish it first, whatever day it is and
            # whatever the switch says, so the day is counted once and its message is sent (it is not cancelled or expired)
            self._finish(self.book(j), j, rnd)
            rnd = j.get("ai_round")
        if j.get("ai_start") is not None and self.cadence(j) == "hourly":
            self._heal_hourly(j, rnd)
        if state != "on" and rnd and rnd.get("stage") in ("new", "answered"):
            # an 'off' or a halt ends any round in progress for good; a later 'on' or 'resume' never revives it
            self._settle(j, rnd, "cancelled", "the AI desk was switched off" if state == "off" else "the AI desk was stopped")
        if j.get("ai_start") is None:
            if state != "on":
                return
            self._start(j)
        held = j.positions()
        if state == "off" and not held:
            return
        if state == "halted" and not held and not j.get("ai_resume_request"):
            return
        book = self.book(j)

        # 2. prices of the held coins
        self._prices(book, j, list(held))
        # 3. exits, always: the stops watch a position whatever the switch says
        self._queue_trades(j, self._exits(book, j))
        held = j.positions()
        trusted = not (book.stale & set(held))
        equity = book.equity() if trusted else None
        if equity is not None and book.unpriced:
            equity = None
        # 4. the equity log and the day's anchor for the daily brake
        if equity is not None:
            j.log_equity(equity)
            book.portfolio()
        # 5. resume, then the stop rule
        if equity is not None:
            self._apply_resume(j, equity)
            state, _ = self._state(j, setting)
            if state != "halted" and equity <= self._floor(j):
                self._halt(book, j, equity)
                state = "halted"
        if state == "halted":
            self._liquidate(book, j)
            return
        # 6. the daily round
        if state == "on":
            self._round(book, j, setting)

    def _start(self, j: Journal) -> None:
        """First step with the switch on: freeze the owner's limits, anchor the 85% floor to the book's own start and queue
        the long first message (the same for a Telegram 'on' and an AI_TRADER=paper in the settings file)."""
        base = self.main.base
        limits = {k: getattr(base, k) for k in ai.AI_LIMIT_FIELDS}
        siblings = [p for p in Path(self.path()).parent.glob("ai_desk*.db") if p.name != ai.AI_DB_NAME] \
            if self.path() != ":memory:" else []
        balance = float(j.get("starting_balance"))
        cadence = self.cadence_setting()
        start = {"ts": self.stamp(), "balance": balance, "limits": limits, "looks": 1 + len(siblings),
                 "avg_days": trend.params(base)[0],
                 "constants": {"stop_fraction": ai.AI_STOP_FRACTION, "min_weeks": ai.AI_VERDICT_MIN_WEEKS,
                               "min_trades": ai.AI_VERDICT_MIN_TRADES, "inactive_weeks": ai.AI_INACTIVE_WEEKS,
                               "profit_factor": ai.AI_PASS_PROFIT_FACTOR, "max_drawdown_pct": ai.AI_PASS_MAX_DRAWDOWN_PCT,
                               "daily_loss": ai.AI_DAILY_LOSS_PCT, "brake": ai.AI_BRAKE_DRAWDOWN_PCT}}
        start["cadence"] = cadence
        if cadence == "hourly":   # the hourly constants of this experiment, frozen with it
            start["constants"].update(
                cadence="hourly", rebuy_cooldown_hours=ai.AI_REBUY_COOLDOWN_HOURS, decided_day_min_rounds=ai.AI_DECIDED_DAY_MIN_ROUNDS,
                rounds_per_day=ai.AI_ROUNDS_PER_DAY, call_timeout_s=ai.AI_CALL_TIMEOUT_S, hourly_max_tokens=ai.AI_HOURLY_MAX_TOKENS,
                hourly_max_coins=ai.AI_HOURLY_MAX_COINS, budget_share=ai.AI_BUDGET_SHARE,
                trade_messages_per_day=ai.AI_TRADE_MESSAGES_PER_DAY, outbox_max=ai.AI_OUTBOX_MAX,
                outbox_hard_max=ai.AI_OUTBOX_HARD_MAX, hourly_min_rows=ai.AI_HOURLY_MIN_ROWS,
                hourly_rows_asked=ai.AI_HOURLY_ROWS_ASKED)
        # The ORDER matters. The floor comes first: the stop rule must never exist without it. The start record comes LAST:
        # every step above is repeatable (the floor is the same number, a message id is queued once), so a crash anywhere
        # in here only makes the next step start again, and never leaves a half-started book that has no floor and has
        # lost its long first message.
        j.set("ai_floor", round(ai.AI_STOP_FRACTION * balance, 2))
        if cadence == "hourly":
            coins = min(ai.AI_HOURLY_MAX_COINS, max(1, len(self._universe(j))))
            first = rep.first_message_hourly(balance, ai.cost_range_hourly(getattr(base, "claude_model", ""), coins), limits,
                                             self._daily_cap(), main_label=self._main_label(), looks=start["looks"],
                                             no_key=self.main.llm is None, coins=coins)
        else:
            first = rep.first_message(balance, ai.cost_range(getattr(base, "claude_model", "")), limits,
                                      main_label=self._main_label(), looks=start["looks"], no_key=self.main.llm is None)
        self._queue(j, "start", first)
        j.event("ai desk", f"AI desk started with ${balance:,.2f} of practice money", {"limits": limits})
        j.set("ai_start", start)

    def _floor(self, j: Journal) -> float:
        """The equity at which the stop rule fires: the stored floor, else 85% of the book's own start. The fallback means a
        book that somehow has no stored floor is still stopped (the stop rule must never be inert)."""
        try:
            v = float(j.get("ai_floor"))
            if ai._finite(v) and v > 0:
                return v
        except (TypeError, ValueError):
            pass
        return round(ai.AI_STOP_FRACTION * float(j.get("starting_balance")), 2)

    def _main_label(self) -> str:
        return "trend desk" if getattr(self.main.base, "trend", False) else "hourly desk"

    # ---- prices ----
    def _daily(self, sym: str) -> list[dict]:
        """Finished daily candles of a coin, always asked with the same limit (the market keeps one cache entry per
        coin, and a smaller ask would replace it). One read per coin per step."""
        if sym not in self._rows:
            self._rows[sym] = trend.finished(self.main.market.daily_candles(sym, ai.AI_HISTORY_CANDLES), self.now_ms())
        return self._rows[sym]

    def _reference(self, sym: str, marks: dict):
        m = marks.get(sym)
        if m and ai._finite(m.get("price")):
            try:
                if (self.now() - _parse(m["ts"])).total_seconds() <= 2 * 86400:
                    return float(m["price"])
            except (KeyError, TypeError, ValueError):
                pass
        try:
            rows = self._daily(sym)
            return float(rows[-1]["close"]) if rows else None
        except Exception as e:  # noqa: BLE001 - no reference: the price is not accepted
            self.warn(f"AI desk: no reference price for {sym}", e)
            return None

    def _live_price(self, sym: str, marks: dict) -> float | None:
        """The live price if it is believable (finite, above zero, within 30% of the last good price or the last close).
        A refused price that the next check reads again (within 2%) is accepted then: a real crash repeats, a bad tick
        does not."""
        try:
            p = float(self.main.market.price(sym))
        except Exception as e:  # noqa: BLE001
            self.warn(f"AI desk: no live price for {sym}", e)
            return None
        if ai.price_ok(p, self._reference(sym, marks)):
            self._pending.pop(sym, None)
            return p
        earlier = self._pending.get(sym)
        if ai._finite(p) and p > 0 and earlier and abs(p / earlier - 1) <= ai.AI_PRICE_CONFIRM:
            self._pending.pop(sym, None)
            return p
        if ai._finite(p) and p > 0:
            self._pending[sym] = p
        return None

    def _prices(self, book: AIBook, j: Journal, syms: list[str]) -> None:
        """Refresh the book's prices for `syms`; a coin whose price is not believable is `stale` for this check. The last
        good prices are kept in the journal (ai_marks) with their time, so a restart never values a position at its
        entry price."""
        marks = dict(j.get("ai_marks") or {})
        book.stale = set()
        changed = False
        for sym in syms:
            p = self._live_price(sym, marks)
            if p is None:
                book.stale.add(sym)
                continue
            book.last_price[sym] = p
            marks[sym] = {"price": p, "ts": self.stamp()}
            changed = True
        if changed:
            j.set("ai_marks", marks)

    # ---- exits ----
    def _exits(self, book: AIBook, j: Journal) -> list[dict]:
        """For every held coin: what the emulated stop or price cap did since the last check, the trailing stop (daily
        candles), and the desk-side backup exit against the live price. The 1-minute candles that decide a stop do not
        need today's price, so a stop still fires when the price is stale.

        Each of the three checks is guarded on its own, and a failure is never silent: it is logged safely, kept as a
        soft error (the owner gets one message, /health and /aitrader status show it) and the NEXT check still runs. In
        particular a stop check that failed does not skip the live-price backup, which then watches the position even
        though the position counts as protected (a broken price feed must not leave a position under its stop)."""
        out: list[dict] = []
        for sym, pos in list(j.positions().items()):
            coin = ai.safe_coin(sym) or "a coin"
            stop_check_failed = False
            book.range_errors.pop(sym, None)
            try:
                pos, result = book._sync_protection(sym, pos)
                if result:
                    out.append(result)
            except Exception as e:  # noqa: BLE001 - the backup below still looks at this coin
                self._soft_error(f"the stop check for {coin}", e)
                stop_check_failed = True
                pos = j.positions().get(sym)   # whatever the failed check left behind
            if (err := book.range_errors.pop(sym, None)) is not None and not stop_check_failed:
                # the minute prices could not be read (a network error comes back from the check as a quiet 'unknown')
                self._soft_error(f"the stop check for {coin}", err)
                stop_check_failed = True
            if pos is None:
                continue
            price = None if sym in book.stale else book.last_price.get(sym)
            try:
                rows = self._daily(sym) if price else []
            except Exception as e:  # noqa: BLE001 - no daily prices: no trailing this check, the stops still work
                self.warn(f"AI desk: no daily prices of {sym} for the trailing stop", e)
                rows = []
            try:
                atr = technical.atr(rows) if len(rows) >= 15 else 0.0
                if price and atr > 0:
                    pos, result = book._trail(sym, pos, book._trail_price(pos, rows), atr)
                    if result:
                        out.append(result)
            except Exception as e:  # noqa: BLE001
                self._soft_error(f"the trailing stop for {coin}", e)
                pos = j.positions().get(sym)
            if pos is None:
                continue
            try:
                if stop_check_failed or not book._is_protected(pos):
                    if price and (why := book.risk.exit_signal(pos, price)):
                        out.append(book._sell(sym, pos, why))
                        continue
                if not book._is_protected(pos) and (err := book._protect(sym, pos)):
                    out.append({"symbol": sym, "protect_error": err})
                    self._soft_error(f"placing the stop for {coin}", err)
            except Exception as e:  # noqa: BLE001
                self._soft_error(f"the backup exit check for {coin}", e)
        return out

    def _queue_trades(self, j: Journal, results: list[dict]) -> None:
        hourly = self.cadence(j) == "hourly"
        for r in results:
            t = r.get("trade") if isinstance(r, dict) else None
            if t:
                mid, text = f"exit:{t['symbol']}:{t['closed_at']}", rep.exit_message(t)
                if hourly:
                    self._trade_message(j, mid, text)
                else:
                    self._queue(j, mid, text)

    # ---- the stop rule, halt and resume ----
    def _liquidate(self, book: AIBook, j: Journal) -> None:
        """Sell every position of a halted book; tried again at every check until the book is flat (a failure on one coin
        does not stop the others, and a coin without a believable price waits for one)."""
        for sym, pos in list(j.positions().items()):
            if sym in book.stale or sym not in book.last_price:
                continue
            try:
                book._sell(sym, pos, "ai desk stop")
            except Exception as e:  # noqa: BLE001
                self._soft_error(f"selling {ai.safe_coin(sym) or 'a coin'} while halted", e)

    def _halt(self, book: AIBook, j: Journal, equity: float) -> None:
        halts = j.get("ai_halts") or []
        rec = {"at": self.stamp(), "equity": round(equity, 2), "floor": round(self._floor(j), 2), "n": len(halts) + 1}
        j.set("ai_halt", rec)
        j.set("ai_halts", halts + [rec])
        j.event("ai desk", f"AI desk halted: equity ${equity:,.2f} reached its floor ${rec['floor']:,.2f}", rec)
        rnd = j.get("ai_round")
        if rnd and rnd.get("stage") in ("new", "answered"):
            self._settle(j, rnd, "cancelled", "the AI desk was stopped (its account fell to 85% of its start)", message=False)
        self._queue(j, f"halt:{rec['n']}", rep.halt_message(equity, float(j.get("starting_balance")),
                                                            lockout_hours=ai.AI_REBUY_COOLDOWN_HOURS if self.cadence(j) == "hourly" else None))
        self._latch(j)

    def _apply_resume(self, j: Journal, equity: float) -> None:
        req = j.get("ai_resume_request")
        if not req:
            return
        halt = j.get("ai_halt")
        j.set("ai_resume_request", None)
        if not halt:
            return
        floor = round(ai.AI_STOP_FRACTION * equity, 2)
        resumes = (j.get("ai_resumes") or []) + [{"at": self.stamp(), "equity": round(equity, 2), "floor": floor}]
        j.set("ai_resumes", resumes)
        j.set("ai_floor", floor)
        j.set("ai_halt", None)
        j.set("ai_switch", {"state": "on", "setting": self.setting(), "at": self.stamp()})
        j.event("ai desk", f"AI desk resumed from ${equity:,.2f}; new floor ${floor:,.2f}")
        pause = ((j.get("ai_start") or {}).get("limits") or {}).get("brake_pause_days")
        self._queue(j, f"resume:{len(resumes)}", rep.resumed_message(equity, floor, float(j.get("starting_balance")), pause))

    # ---- the daily round ----
    def _settle(self, j: Journal, rnd: dict, stage: str, why: str, message: bool = True) -> None:
        """End a round: record why, count the day, and (one per day) tell the owner."""
        if self.cadence(j) == "hourly":
            return self._settle_hourly(j, rnd, stage, why, message=message)
        rnd["stage"], rnd["why"] = stage, why
        j.set("ai_round", rnd)
        days = (j.get("ai_days") or []) + [{"day": rnd["day"], "outcome": stage, "why": why}]
        j.set("ai_days", days[-ai.AI_DAYS_MAX:])
        if message:
            done = [(s, d) for s, d in (rnd.get("done") or {}).items()]
            self._queue(j, f"{rnd['day']}:fail", rep.fail_message(rnd["day"], why, stage, done))
        self._latch(j)

    def _changed_since(self, j: Journal, rnd: dict) -> str | None:
        """Did the owner switch the desk (or a halt or a resume happen) after the round began? A round started before such a
        change is cancelled, and a later 'on' or 'resume' never revives it."""
        first = _parse(rnd["first_ts"])
        for key, label in (("ai_switch", "the owner changed the switch"), ("ai_halt", "the AI desk was halted"),
                           ("ai_resume_request", "the owner asked for a resume")):
            v = j.get(key)
            if isinstance(v, dict) and v.get("at") and _parse(v["at"]) > first:
                return label
        return None

    def _still_valid(self, j: Journal, rnd: dict) -> str | None:
        """None when the round may go on, else why not: the switch or the halt changed, the AI desk is no longer on, or the
        UTC day moved past the day after the one the round decides on."""
        if why := self._changed_since(j, rnd):
            return why
        if self._state(j, self.setting())[0] != "on":
            return "the AI desk is no longer switched on"
        if self.cadence(j) == "hourly":
            return "the hour ended before the round was finished" if ai.hour_key(self.now()) != rnd.get("key") else None
        if self.decision_day() != rnd["day"]:
            return "the UTC day ended before the round was finished"
        return None

    def _round(self, book: AIBook, j: Journal, setting: str) -> None:
        if self.cadence(j) == "hourly":
            return self._round_hourly(book, j, setting)
        now = self.now()
        day = self.decision_day()
        rnd = j.get("ai_round")
        if rnd and rnd.get("stage") in ("new", "answered") and rnd.get("day") != day:
            self._settle(j, rnd, "expired", f"the round for {rnd['day']} was not finished before its day ended; no catch-up")
            rnd = j.get("ai_round")
        if rnd and rnd.get("day") == day:
            if rnd.get("stage") in SETTLED:
                return   # a day is decided at most once, whatever restarts or retries
        else:
            midnight = dt.datetime.combine(now.date(), dt.time(0), tzinfo=UTC)
            window_end = midnight + dt.timedelta(hours=ai.AI_ROUND_WINDOW_HOURS)
            if _parse(j.get("ai_start")["ts"]) > midnight:
                return   # switched on today: the first round is the first check after the NEXT 00:00 UTC
            if now > window_end:
                rnd = {"day": day, "stage": "missed", "first_ts": self.stamp(), "done": {}, "tries": 0}
                self._settle(j, rnd, "missed", f"a round is only due in the first {ai.AI_ROUND_WINDOW_HOURS} hours of the UTC day, "
                                               "and the AI desk was not running then (stopped, halted, switched off or restarting)")
                return
            rnd = {"day": day, "stage": "new", "tries": 0, "first_ts": self.stamp(), "answers": None, "asked_coins": [],
                   "intent": {}, "done": {}, "why": None, "numbers": {}}
            j.set("ai_round", rnd)
        if why := self._still_valid(j, rnd):
            self._settle(j, rnd, "cancelled", why)
            return
        if rnd["stage"] == "new" and not self._ask(book, j, rnd, setting):
            return
        rnd = j.get("ai_round")
        if rnd["stage"] == "answered":
            self._execute(book, j, rnd)

    def _fail(self, j: Journal, rnd: dict, why: str) -> bool:
        self._settle(j, rnd, "failed", why)
        return False

    def _universe(self, j: Journal) -> list[str]:
        """The coins the AI is asked about: the owner's SYMBOLS (valid pairs) plus any coin the AI book holds."""
        coins = [s for s in getattr(self.main.base, "symbols", []) if ai.COIN_RE.fullmatch(str(s))]
        return list(dict.fromkeys(coins + list(j.positions())))

    def _spend_mark(self, llm) -> dict:
        try:
            _ = llm.spent_today   # rolls the day, so the per-caller figures belong to today
        except Exception:  # noqa: BLE001
            pass
        c = (getattr(llm, "by_caller", None) or {}).get(ai.AI_CALLER) or {}
        return {"day": str(getattr(llm, "_day", None) or self.today()), "usd": float(c.get("usd", 0.0) or 0.0)}

    def _record_bill(self, j: Journal, llm, before: dict) -> float:
        """Add what the call cost to the AI journal's own bill (the bill of record). A call that crosses midnight rolls the
        meter to zero first, so the new figure is then the call's whole cost."""
        after = self._spend_mark(llm)
        delta = after["usd"] - before["usd"] if after["day"] == before["day"] else after["usd"]
        delta = max(0.0, delta)
        if delta > 0:
            bill = j.get("ai_bill") or {"total": 0.0, "by_day": {}}
            today = self.today().isoformat()
            by_day = dict(bill.get("by_day") or {})
            by_day[today] = round(by_day.get(today, 0.0) + delta, 6)
            j.set("ai_bill", {"total": round(float(bill.get("total", 0.0)) + delta, 6),
                              "by_day": dict(list(by_day.items())[-ai.AI_DAYS_MAX:])})
        return delta

    def _hold_marks(self, j: Journal, day: str, known: dict) -> None:
        """Remember the finished closes of Bitcoin and the 8 tested coins for the scoreboard's 'just holding' lines: the
        first round day is the start, each later round the latest. Once a day, from cached daily candles."""
        closes = {}
        for sym in dict.fromkeys(("BTCUSDT",) + trend.TESTED_COINS):
            try:
                rows = known.get(sym) or self._daily(sym)
            except Exception as e:  # noqa: BLE001
                self.warn(f"AI desk: no daily prices of {sym} for the scoreboard", e)
                continue
            if rows and rows[-1]["time"] == _day_ms(day) and rows[-1]["close"] > 0:
                closes[sym] = float(rows[-1]["close"])
        if not closes:
            return
        hold = j.get("ai_hold") or {}
        hold["last"] = {"day": day, "closes": closes}
        if not hold.get("start"):
            hold["start"] = {"day": day, "closes": closes, "ts": self.stamp(), "main_equity": self._main_equity(),
                             "main_marker": self._marker(self.main.journal)}
        j.set("ai_hold", hold)

    def _main_equity(self):
        try:
            return float(self.main.equity())
        except Exception:  # noqa: BLE001
            return None

    @staticmethod
    def _marker(main_journal):
        """What identifies the main desk's record: its first equity row. If it changes, the record was replaced (a desk
        reset) and the comparison with the main desk is no longer shown."""
        try:
            row = main_journal.db.execute("SELECT ts, equity FROM equity ORDER BY rowid LIMIT 1").fetchone()
            return f"{row[0]}|{row[1]:.2f}" if row else None
        except Exception:  # noqa: BLE001
            return None

    def _ask(self, book: AIBook, j: Journal, rnd: dict, setting: str) -> bool:
        """Stage 'new': get the day's data ready, make the ONE call, and keep the validated answer. Returns True when the
        round now holds an answer. A data that is not ready yet is retried at the next check without spending the call;
        a call that was started and lost to a restart is never repeated."""
        now, day = self.now(), rnd["day"]
        midnight = dt.datetime.combine(now.date(), dt.time(0), tzinfo=UTC)
        watched = self._universe(j)
        rows: dict[str, list] = {}
        waiting, out = [], []
        for sym in dict.fromkeys(watched + ["BTCUSDT"]):
            try:
                r = self._daily(sym)
            except Exception as e:  # noqa: BLE001
                waiting.append(sym)
                self.warn(f"AI desk: daily prices of {sym} unavailable", e)
                continue
            if not r or r[-1]["time"] != _day_ms(day):
                waiting.append(sym)
            elif len(r) < ai.AI_MIN_DAYS:
                out.append(sym)
            else:
                rows[sym] = r
        ask_coins = [s for s in watched if s in rows and s not in book.stale]
        waited = (now - midnight).total_seconds() / 60
        if [s for s in watched if s in waiting] and waited < ai.AI_READY_WAIT_MINUTES:
            return False   # wait for every coin's finished candle
        if not ask_coins:
            if now < midnight + dt.timedelta(hours=ai.AI_ROUND_WINDOW_HOURS):
                return False
            return self._fail(j, rnd, f"the finished prices for {day} were not available")
        self._hold_marks(j, day, rows)
        llm = self.main.llm
        if llm is None:
            return self._fail(j, rnd, "no Claude key is set")
        if rnd["tries"] >= ai.AI_MAX_TRIES:
            return self._fail(j, rnd, "the call for this day was interrupted by a restart; there is no second call today")
        before = self._spend_mark(llm)
        try:
            avg_days = trend.params(self.main.base)[0]
            numbers, bad = {}, []
            for sym in ask_coins:   # one coin with a bad older candle is left out; the others are still asked about
                try:
                    n = ai.coin_numbers(rows[sym], avg_days)
                except Exception as e:  # noqa: BLE001
                    self.warn(f"AI desk: the price numbers of {sym} could not be worked out", e)
                    n = None
                if n:
                    numbers[sym] = n
                else:
                    bad.append(sym)
            ask_coins = [s for s in ask_coins if s in numbers]
            if not ask_coins:
                return self._fail(j, rnd, "no coin had usable finished daily prices (too few days, or a price that is "
                                          "missing or not a number)")
            try:
                bitcoin = ai.coin_numbers(rows["BTCUSDT"], avg_days) if "BTCUSDT" in rows else None
            except Exception as e:  # noqa: BLE001 - Bitcoin's picture is context, not a reason to skip the day
                self.warn("AI desk: Bitcoin's numbers could not be worked out", e)
                bitcoin = None
            brief = ai.build_brief(day, {s: numbers[s] for s in ask_coins}, bitcoin, self._facts(book, j, exclude_day=day))
            system, user = ai.build_prompt(brief, avg_days)
            rnd.update(tries=rnd["tries"] + 1, asked_at=self.stamp(), asked_coins=ask_coins,
                       numbers={s: numbers[s] for s in ask_coins}, left_out=out, bad_data=bad)
            j.set("ai_round", rnd)   # saved BEFORE the call: a restart in the middle never makes a second call
            try:
                llm.last_failure = None
            except Exception:  # noqa: BLE001
                pass
            err = None
            try:
                answer = llm.ask(system, user, ai.AI_SCHEMA, effort="medium", caller=ai.AI_CALLER)
            except Exception as e:  # noqa: BLE001 - the real reason, not a guess
                answer, err = None, clean(ai.redact(f"{type(e).__name__}: {e}", self._secrets()), 200)
            charged = self._record_bill(j, llm, before)
        except Exception as e:  # noqa: BLE001
            self.warn("AI desk: the round could not be prepared", e)
            return self._fail(j, rnd, "an internal error stopped the round: "
                              + clean(ai.redact(f"{type(e).__name__}: {e}", self._secrets()), 200))
        if why := self._still_valid(j, rnd):   # the answer came back after the owner switched it off, a halt or midnight
            self._settle(j, rnd, "cancelled", why)
            return False
        if answer is None:
            return self._fail(j, rnd, self._why_none(llm, before, charged, err))
        v = ai.validate_answer(answer, ask_coins)
        if not v["ok"]:
            return self._fail(j, rnd, f"the AI's answer was not usable: {v['why']}")
        rnd.update(answers=v["decisions"], dropped=v["dropped"], stage="answered")
        j.set("ai_round", rnd)
        return True

    def _why_none(self, llm, before: dict, charged: float, err: str | None) -> str:
        if err:
            return f"the call failed ({err})"
        code = getattr(llm, "last_failure", None)
        budget, spent = llm.effective_daily_budget(), llm.spent_today
        if code == "budget" or (not code and budget and spent >= budget):
            return f"the daily AI budget is used up (${spent:,.2f} of ${budget:,.2f})"
        if code:
            return rep.failure_reason(code)
        if charged > 0:
            return "the AI answered but the answer was cut off, declined or unreadable"
        return "Claude could not be reached or returned an error"

    # ---- facts about the book ----
    def _facts(self, book: AIBook, j: Journal, exclude_day: str | None = None) -> dict:
        """The book's own numbers for the AI's brief and for the round message. The 'day change' is the change since the
        PREVIOUS round (the equity logged then), not since today's anchor: the round runs minutes after midnight, so an
        anchor set at the start of the same step would always read about 0 and say nothing about the day just decided.
        `exclude_day`: the round being worked on, which must not count as its own predecessor. The first round has none
        (the figure is then None and the message leaves it out)."""
        eq = book.equity()
        positions = []
        for sym, p in j.positions().items():
            positions.append({**p, "price": book.last_price.get(sym, p["entry_price"])})
        closed = [dict(r) for r in j.db.execute("SELECT symbol, opened_at, closed_at, pnl_pct, exit_reason FROM closed_trades "
                                                "ORDER BY id")]
        curve = [r[0] for r in j.db.execute("SELECT equity FROM equity ORDER BY rowid")]
        start = float(j.get("starting_balance"))
        previous = next((d["equity"] for d in reversed(j.get("ai_days") or [])
                         if d.get("outcome") == "decided" and d.get("day") != exclude_day and ai._finite(d.get("equity"))
                         and d["equity"] > 0), None)
        return ai.book_facts(start=start, equity=eq, cash=j.cash, peak=max([start, eq] + curve), day_start=previous,
                             positions=positions, closed=closed, days_held=_days_between)

    # ---- execution ----
    def _execute(self, book: AIBook, j: Journal, rnd: dict) -> None:
        """Stage 'answered': carry out the validated decisions, sells first, then buys strongest confidence first, one coin
        at a time, saving each outcome. Resumable: a coin with an outcome is skipped, and a coin whose intent was saved but
        whose outcome was not is first checked against the book itself (never against a clock) so a buy is never doubled."""
        answers = rnd["answers"]
        order = sorted(answers, key=lambda s: ({"SELL": 0, "BUY": 1, "HOLD": 2}[answers[s]["action"]],
                                               -answers[s]["confidence"], s))
        for sym in order:
            if sym in rnd["done"]:
                continue
            if why := self._still_valid(j, rnd):
                self._settle(j, rnd, "cancelled", why)
                return
            if sym in rnd["intent"] and (found := self._reconcile(j, sym, rnd["intent"][sym])):
                rnd["done"][sym] = {"status": "executed", "text": found}
            else:
                try:
                    rnd["done"][sym] = self._act(book, j, rnd, sym, answers[sym])
                except Exception as e:  # noqa: BLE001 - one coin's failure never blocks the rest
                    self.warn(f"AI desk: acting on {sym} failed", e)
                    rnd["done"][sym] = {"status": "failed", "text": "an internal error stopped this coin: "
                                        + clean(ai.redact(f"{type(e).__name__}: {e}", self._secrets()), 120)}
            j.set("ai_round", rnd)
        for sym in rnd["asked_coins"]:
            if sym not in rnd["done"]:
                rnd["done"][sym] = {"status": "skipped", "text": "the AI gave no answer for this coin"}
        rnd["stage"] = "finishing"   # every coin is dealt with: a restart from here only finishes (counts the day, sends the message)
        j.set("ai_round", rnd)
        self._finish(book, j, rnd)

    def _reconcile(self, j: Journal, sym: str, intent: dict) -> str | None:
        """A coin whose action was started before a restart: did it happen? Decided from the AI journal only: a BUY happened
        if the coin is held now and was not before the intent, or a trade in it closed since; a SELL happened if the coin
        is no longer held. If not, the action is tried again (a fill that was never recorded cannot exist outside the
        journal)."""
        held = sym in j.positions()
        closed = j.db.execute("SELECT COUNT(*) FROM closed_trades WHERE symbol=?", (sym,)).fetchone()[0]
        if intent["action"] == "BUY":
            if (held and not intent["held_before"]) or closed > intent["closed_before"]:
                return "bought before the restart"
        elif intent["action"] == "SELL" and not held:
            return "sold before the restart"
        return None

    def _act(self, book: AIBook, j: Journal, rnd: dict, sym: str, d: dict) -> dict:
        action, conf = d["action"], d["confidence"]
        decision = {"action": action, "confidence": conf, "source": ai.AI_SOURCE, "combined_score": conf,
                    "reasoning": d["reason"] or "(no reason given)", "rules_action": None}
        reports = {"day": rnd["day"], "numbers": (rnd.get("numbers") or {}).get(sym)}
        pos = j.positions().get(sym)
        hourly = self.cadence(j) == "hourly"
        if action == "HOLD":
            if not hourly:   # an hourly round writes no row per coin per hour: the HOLDs live in /aitrader status
                j.log_decision(sym, decision, book.risk.review(decision, sym, 0.0, 0.0, {}), reports)
            return {"status": "held", "text": "no trade"}
        marks = j.get("ai_marks") or {}
        if action == "SELL":
            if pos is None:
                return {"status": "noop", "text": "nothing held, so nothing to sell"}
            if sym in book.stale or sym not in book.last_price:
                return {"status": "skipped", "text": "no believable price this check, so the position was not sold"}
            verdict = book.risk.review(decision, sym, book.last_price[sym], 0.0, {})
            j.log_decision(sym, decision, verdict, reports)
            rnd["intent"][sym] = {"action": "SELL", "at": self.stamp(), "held_before": True,
                                  "closed_before": self._closed_count(j, sym)}
            j.set("ai_round", rnd)
            out = book._sell(sym, pos, "ai decision")
            if out.get("trade"):
                t = out["trade"]
                return {"status": "sold", "text": f"sold at {t['exit_price']:,.6g}, {t['pnl_pct']:+.1f}% on the trade"}
            return {"status": "failed", "text": "the sale did not go through: " + str((out.get("order") or {}).get("error"))}
        # BUY
        if pos is not None:
            return {"status": "noop", "text": "already held, so a buy is ignored"}
        if hourly and (lock := self._lock_info(j, sym))[0] > 0:
            # the re-buy wait, enforced HERE, in the one place that can buy: after a close the coin cannot be bought back for
            # AI_REBUY_COOLDOWN_HOURS, whatever the AI answers. A SELL is never blocked by it.
            left, since, closed_at = lock
            text = (f"bought back too soon: this coin was closed {since} hour{'s' if since != 1 else ''} ago and may not be "
                    f"bought again for {left} more hour{'s' if left != 1 else ''}")
            logged = dict(j.get("ai_lock_logged") or {})
            if logged.get(sym) != closed_at:   # one decision row per coin per wait, not one per hour
                logged[sym] = closed_at
                j.log_decision(sym, decision, {"approved": False, "reason": text}, reports)
                j.set("ai_lock_logged", logged)
            return {"status": "locked", "left": left, "since": since, "text": text}
        price = self._live_price(sym, marks)
        if price is None:
            return {"status": "skipped", "text": "no believable live price this check, so no buy"}
        book.last_price[sym] = price
        rows = self._daily(sym)
        atr = technical.atr(rows) if len(rows) >= 15 else 0.0
        if not atr > 0:
            verdict = {"approved": False, "reason": "no volatility reading for this coin, so no stop could be set"}
        else:
            verdict = book.risk.review(decision, sym, price, atr, book.portfolio())
        book._note_brake(verdict)
        j.log_decision(sym, decision, verdict, reports)
        if not verdict["approved"]:
            return {"status": "refused", "text": verdict["reason"]}
        marks[sym] = {"price": price, "ts": self.stamp()}
        j.set("ai_marks", marks)
        rnd["intent"][sym] = {"action": "BUY", "at": self.stamp(), "held_before": False,
                              "closed_before": self._closed_count(j, sym)}
        j.set("ai_round", rnd)
        note = self._size_note(book, verdict, price)
        out = book._buy(sym, decision, verdict)
        if not (out.get("order") or {}).get("ok"):
            return {"status": "failed", "text": "the buy did not go through: " + str((out.get("order") or {}).get("error"))}
        stop = verdict["stop_loss"]
        paid = float((j.positions().get(sym) or {}).get("entry_price") or price)   # the fill, slippage included
        return {"status": "bought", "quote": verdict["quote_amount"], "stop": stop, "price": paid,
                "text": f"bought ${verdict['quote_amount']:,.0f} at {paid:,.6g}, stop {stop:,.6g} "
                        f"({(1 - stop / paid) * 100:.1f}% below)" + (f"; {note}" if note else "")}

    @staticmethod
    def _closed_count(j: Journal, sym: str) -> int:
        return j.db.execute("SELECT COUNT(*) FROM closed_trades WHERE symbol=?", (sym,)).fetchone()[0]

    @staticmethod
    def _size_note(book: AIBook, verdict: dict, price: float) -> str:
        """Why the Risk Manager's size is smaller than the position cap, in a few words (it never changes the size)."""
        s, folio = book.s, book.portfolio()
        eq, cash = folio["equity"], folio["cash"]
        factor = 0.5 if "half size" in verdict["reason"] else 1.0
        cap = eq * s.max_position_pct * factor
        risk_cap = eq * s.risk_per_trade_pct / ((price - verdict["stop_loss"]) / price) if s.risk_per_trade_pct else cap
        first = min(cap, risk_cap)
        if verdict["quote_amount"] < first - 0.5 and cash * 0.98 < first:
            return f"${verdict['quote_amount']:,.0f} instead of the ${first:,.0f} first sized: only ${cash:,.0f} of free cash"
        if risk_cap < cap - 0.5:
            return f"sized to ${verdict['quote_amount']:,.0f} by the {s.risk_per_trade_pct:.0%} risk rule (a wide stop makes it smaller)"
        if factor < 1:
            return "half size while the account recovers from its loss brake"
        return ""

    def _finish(self, book: AIBook, j: Journal, rnd: dict) -> None:
        """End a round whose coins have all been dealt with (stage 'finishing'). Safe to run twice: the day is counted once,
        the message has an id that is queued once, and the round is marked 'done' LAST. A restart anywhere in here finishes
        the job at the next step (see _step_body): the stage 'finishing' is not one the switch-off, halt and expiry checks
        cancel, so a round that really ran is never also recorded as cancelled or expired."""
        if self.cadence(j) == "hourly":
            return self._finish_hourly(book, j, rnd)
        eq = book.equity()
        days = j.get("ai_days") or []
        if not any(d.get("day") == rnd["day"] and d.get("outcome") == "decided" for d in days):
            days = days + [{"day": rnd["day"], "outcome": "decided", "equity": round(eq, 2),
                            "bought": sum(1 for d in rnd["done"].values() if d["status"] == "bought"),
                            "sold": sum(1 for d in rnd["done"].values() if d["status"] == "sold")}]
            j.set("ai_days", days[-ai.AI_DAYS_MAX:])
        j.set("ai_last_day", rnd["day"])
        facts = self._facts(book, j, exclude_day=rnd["day"])
        today = self.today().isoformat()
        bill = j.get("ai_bill") or {}
        self._queue(j, f"{rnd['day']}:round", rep.round_message(
            rnd["day"], rnd.get("asked_coins") or [], rnd.get("answers") or {}, rnd.get("done") or {}, facts["account"],
            float((bill.get("by_day") or {}).get(today, 0.0)), float(bill.get("total") or 0.0),
            left_out=rnd.get("left_out") or [], dropped=rnd.get("dropped") or 0, bad=rnd.get("bad_data") or []),
            silent=True)
        self._latch(j)
        rnd["stage"] = "done"
        j.set("ai_round", rnd)

    def _latch(self, j: Journal) -> None:
        """The verdict of record: stored the first time it is final, once, with its inputs; the owner gets one message."""
        stats = self._stats(j, self.main.journal)
        record, new = ai.latch_verdict(j.get("ai_verdict"), stats["verdict_inputs"], self.stamp())
        if new:
            j.set("ai_verdict", record)
            self._queue(j, "verdict", rep.verdict_message(record))

    # ====================================================================================================================
    # The hourly rhythm (1.11.0). Everything below runs ONLY for an experiment whose start record says 'hourly'
    # (cadence(j)); an experiment without that word runs the 1.10.0 methods above, untouched. An hourly round belongs to its
    # UTC hour: it starts at the first check at or after hh:01 on the candles that finished at hh:00, is one Claude call, one
    # try, and is settled (decided, failed, cancelled, expired or missed) before the hour is over. A 24-letter ledger per UTC
    # day (ai_days[i]["hours"]) records every hour exactly once, so a restart, a retry or a clock that steps back can never
    # decide an hour twice, and an hour that nobody decided is 'M' (missed) and is never caught up.
    # ====================================================================================================================
    def _wall_now(self) -> dt.datetime:
        """The time the journals stamp their rows with (trader.journal.now): the lockout, the age of a position and the day's
        anchor are measured with it, as the rows themselves are. A test moves it together with the desk's own clock."""
        return _parse(journal_mod.now())

    @staticmethod
    def _hours_between(a: str, b: str | None = None):
        try:
            end = _parse(b) if b else _parse(journal_mod.now())
            return int(max(0.0, (end - _parse(a)).total_seconds()) // 3600)
        except (TypeError, ValueError):
            return None

    def _daily_cap(self) -> float:
        """The owner's daily Claude budget in dollars (0 = no cap)."""
        llm = self.main.llm
        try:
            if llm is not None:
                return float(llm.effective_daily_budget() or 0.0)
        except Exception:  # noqa: BLE001
            pass
        return float(getattr(self.main.base, "ai_daily_budget_usd", 0.0) or 0.0)

    # ---- the hour ledger ----
    @staticmethod
    def _blank_day(day: str) -> dict:
        return {"day": day, "outcome": "not decided", "hours": "-" * ai.AI_ROUNDS_PER_DAY, "t": {}, "bought": 0, "sold": 0,
                "blocked": 0, "equity": None}

    @staticmethod
    def _settled_letters(entry: dict) -> str:
        return entry.get("hours") or "-" * ai.AI_ROUNDS_PER_DAY

    def _letter(self, j: Journal, key: str) -> str:
        day, hh = key[:10], int(key[11:13])
        for d in reversed(j.get("ai_days") or []):
            if isinstance(d, dict) and d.get("day") == day:
                return self._settled_letters(d)[hh]
        return "-"

    def _mark(self, j: Journal, entries: list) -> int:
        """Write hour letters: entries are (key, letter, tally or None, equity or None). A letter is set only where the hour is
        still '-' (a settled hour is never rewritten), and everything goes in ONE write of ai_days, so the letter, the
        hour's tally and the day's totals can never disagree after a crash. The day's totals are the sums of its per-hour
        tallies (set, not added: a replay changes nothing). Days more than two days old drop their per-hour tallies and keep
        only the totals, so the stored value stays small whatever the number of rounds. Returns how many letters were set."""
        days = [dict(d) for d in (j.get("ai_days") or []) if isinstance(d, dict)]
        by = {d.get("day"): d for d in days}
        changed, touched = 0, set()
        for key, code, tally, equity in entries:
            day, hh = key[:10], int(key[11:13])
            e = by.get(day)
            if e is None:
                e = by[day] = self._blank_day(day)
                days.append(e)
            letters = self._settled_letters(e)
            if letters[hh] != "-":
                continue
            e["hours"] = letters[:hh] + code + letters[hh + 1:]
            if tally and any(tally):
                e.setdefault("t", {})[f"{hh:02d}"] = list(tally)
            if equity is not None:
                e["equity"] = round(float(equity), 2)
            touched.add(day)
            changed += 1
        if not changed:
            return 0
        horizon = (self.today() - dt.timedelta(days=2)).isoformat()
        for e in days:
            if e["day"] in touched or "t" in e:
                t = e.get("t") or {}
                if t:
                    e["bought"], e["sold"], e["blocked"] = (sum(v[i] for v in t.values()) for i in range(3))
                if e["day"] < horizon:
                    e.pop("t", None)
                e["outcome"] = "decided" if self._settled_letters(e).count("D") >= ai.AI_DECIDED_DAY_MIN_ROUNDS else "not decided"
        days.sort(key=lambda d: d["day"])
        j.set("ai_days", days[-ai.AI_DAYS_MAX:])
        return changed

    def _record_hour(self, j: Journal, rnd: dict, code: str, tally: tuple, equity=None) -> None:
        """Record a settled hour: its per-hour entry for /aitrader status (deduplicated by key, the last AI_HOURS_KEEP kept),
        then its letter and tally in the day record. Safe to repeat."""
        key = rnd["key"]
        hours = [h for h in (j.get("ai_hours") or []) if h.get("key") != key]
        hours.append({"key": key, "day": rnd.get("day"), "outcome": code, "why": clean(str(rnd.get("why") or ""), 120),
                      "bought": tally[0], "sold": tally[1], "blocked": tally[2], "equity": None if equity is None else round(float(equity), 2),
                      "kind": rnd.get("kind")})
        hours.sort(key=lambda h: h["key"])
        j.set("ai_hours", hours[-ai.AI_HOURS_KEEP:])
        self._mark(j, [(key, code, tally, equity)])

    def _first_hour(self, j: Journal) -> dt.datetime:
        """The first hour that may hold a round: the hour after the one the experiment started in."""
        return ai.hour_floor(_parse(j.get("ai_start")["ts"])) + dt.timedelta(hours=1)

    def _fill_gaps(self, j: Journal, first: dt.datetime, hour0: dt.datetime) -> int:
        """Every hour from the first possible one up to (not including) the current hour whose letter is still '-' is an hour
        in which nobody decided (the desk was down, switched off, halted or its check came too late): it becomes 'M', once.
        Nothing is caught up. Returns how many hours were filled; the once-a-day 'gap' message is queued here."""
        days = j.get("ai_days") or []
        last = None
        for d in reversed(days):
            letters = self._settled_letters(d)
            idx = max((i for i, c in enumerate(letters) if c != "-"), default=None)
            if idx is not None:
                last = ai.key_hour(f"{d['day']}T{idx:02d}")
                break
        cursor = first if last is None else max(first, last + dt.timedelta(hours=1))
        cursor = max(cursor, hour0 - dt.timedelta(days=ai.AI_DAYS_MAX))
        entries = []
        while cursor < hour0:
            entries.append((ai.hour_key(cursor), "M", None, None))
            cursor += dt.timedelta(hours=1)
        n = self._mark(j, entries) if entries else 0
        if n:
            self._queue(j, f"{self.today().isoformat()}:fail:gap", rep.gap_message(n, ai.hour_key(self.now())[11:13]))
        return n

    def _heal_hourly(self, j: Journal, rnd: dict | None) -> None:
        """A round that was settled but whose hour has no letter yet (the process died between the two writes): finish its
        bookkeeping (message, per-hour entry, letter). Everything it does is idempotent."""
        if rnd and rnd.get("key") and rnd.get("stage") in ("failed", "cancelled", "expired", "missed") \
                and self._letter(j, rnd["key"]) == "-":
            self._after_settle_hourly(j, rnd)

    # ---- the outbox at an hourly rhythm ----
    @staticmethod
    def _tier(mid: str) -> int:
        """How important a queued message is, from its id: 1 = never dropped while there is room (the first message, a halt, a
        resume, the verdict, a problem, a stop-out, a round in which the AI bought or sold, the note that the day's trade
        messages ran out, an error, the notice about lost messages), 3 = the silent morning summary, which is dropped first
        (every figure in it is also in /aitrader status). A round message exists only when the AI bought or sold, so it is
        never 'routine': it is the owner's record of a trade."""
        return 3 if mid.endswith(":summary") else 1

    def _trim_hourly(self, box: list) -> list:
        """Keep the outbox bounded without losing what matters: over AI_OUTBOX_MAX the oldest quiet summaries go first (each is
        only a recap of days that /aitrader status and the journal hold); every other message stays up to AI_OUTBOX_HARD_MAX,
        and beyond that the oldest are dropped. Whatever is dropped is counted in ONE notice that says how many were not
        delivered (a dropped summary is counted too: the owner is never left to find out by the gap). A daily experiment keeps
        its plain 'newest 30'."""
        box = list(box)
        dropped = 0
        noticed = any(m["id"].startswith("lost:") for m in box)
        while len(box) + (1 if dropped and not noticed else 0) > ai.AI_OUTBOX_MAX:   # (the first drop adds the notice)
            idx = next((i for i, m in enumerate(box) if self._tier(m["id"]) == 3), None)
            if idx is None:
                break
            del box[idx]
            dropped += 1
        if len(box) > ai.AI_OUTBOX_HARD_MAX:
            drop = len(box) - ai.AI_OUTBOX_HARD_MAX + 1
            lost = box[:drop]
            box = box[drop:]
            dropped += sum(self._lost_count(m) for m in lost)
        return self._with_lost_notice(box, dropped) if dropped else box

    @staticmethod
    def _lost_count(m: dict) -> int:
        """How many messages a queued message stands for: a notice about lost messages stands for the number it names, any
        other message for itself."""
        found = re.search(r"(\d+) older message", m["text"]) if m["id"].startswith("lost:") else None
        return int(found.group(1)) if found else 1

    def _with_lost_notice(self, box: list, n: int) -> list:
        """Add `n` to the notice about lost messages that is already waiting, or put a new one first."""
        for m in box:
            if m["id"].startswith("lost:"):
                m["text"] = rep.lost_message(self._lost_count(m) + n)
                return box
        return [{"id": f"lost:{self.stamp()}", "text": rep.lost_message(n), "silent": False, "ts": self.stamp()}] + box

    @staticmethod
    def _is_trade_id(mid: str, day: str) -> bool:
        if mid.endswith(":round") and mid.startswith(day + "T"):
            return True
        if mid.startswith("exit:"):
            parts = mid.split(":", 2)
            return len(parts) == 3 and parts[2].startswith(day)
        return False

    def _trade_message(self, j: Journal, mid: str, text: str) -> bool:
        """An INDIVIDUAL trade message (a round in which the AI book bought or sold, or a stop-out): at most
        AI_TRADE_MESSAGES_PER_DAY a UTC day, so that a busy day cannot flood the owner's phone. Beyond that the trade is not
        lost: it stays in the journal, in /aitrader status ('Trades today') and in the next daily summary; one LOUD note says so
        (it names the stop-outs too, which count against the same number). A message held back is remembered by its id, so a
        replay after a crash decides the same way."""
        ids = j.get("ai_msg_ids") or []
        if mid in ids:
            return False
        today = self.today().isoformat()
        used = sum(1 for i in ids if self._is_trade_id(i, today))
        if used >= ai.AI_TRADE_MESSAGES_PER_DAY:
            j.set("ai_msg_ids", (ids + [mid])[-500:])
            self._queue(j, f"{today}:trade-cap", rep.trade_cap_message(ai.AI_TRADE_MESSAGES_PER_DAY))
            return False
        return self._queue(j, mid, text)

    # ---- the re-buy wait ----
    def _cooldown_hours(self, j: Journal) -> float:
        c = ((j.get("ai_start") or {}).get("constants") or {}).get("rebuy_cooldown_hours")
        return float(c) if ai._finite(c) and c > 0 else float(ai.AI_REBUY_COOLDOWN_HOURS)

    def _lock_info(self, j: Journal, sym: str) -> tuple[int, int, str | None]:
        """(hours left, hours since the close, the close's time) for the coin's re-buy wait. The source of truth is the latest
        close of the coin in the AI journal's own closed_trades, so every way a position ends (the AI's SELL, a stop, a
        trailing stop, the desk's backup exit, the halt's sale) starts the wait. A close that was found late (a stop
        that fired while the desk was down) counts from the time of the stop itself, as the journal stamps it."""
        row = j.db.execute("SELECT MAX(closed_at) FROM closed_trades WHERE symbol=?", (sym,)).fetchone()
        if not row or not row[0]:
            return 0, 0, None
        try:
            since = (self._wall_now() - _parse(row[0])).total_seconds() / 3600
        except (TypeError, ValueError):
            return 0, 0, None
        cooldown = self._cooldown_hours(j)
        left = min(int(math.ceil(cooldown)), max(0, int(math.ceil(cooldown - since - 1e-9))))
        return left, max(0, int(since)), row[0]

    def _lock_hours_left(self, j: Journal, sym: str) -> int:
        return self._lock_info(j, sym)[0]

    # ---- one hourly round ----
    def _universe_hourly(self, j: Journal) -> list[str]:
        held = list(j.positions())
        coins = [s for s in getattr(self.main.base, "symbols", []) if ai.COIN_RE.fullmatch(str(s))]
        return list(dict.fromkeys(held + coins))[:ai.AI_HOURLY_MAX_COINS]

    def _round_hourly(self, book: AIBook, j: Journal, setting: str) -> None:
        self._round_hourly_body(book, j, setting)
        self._summary_hourly(j)     # after the round: the day's first round has then refreshed the 'holding' closes it prints

    def _round_hourly_body(self, book: AIBook, j: Journal, setting: str) -> None:
        now = self.now()
        key = ai.hour_key(now)
        hour0 = ai.hour_floor(now)
        first = self._first_hour(j)
        rnd = j.get("ai_round")
        self._heal_hourly(j, rnd)
        if rnd and rnd.get("stage") in ("new", "answered") and str(rnd.get("key") or "") < key:
            # (only a round of an EARLIER hour ends here: a round of a later hour, left open when the clock stepped back, is
            # resumed when the clock returns. The hours before it already hold their letters, see _fill_gaps, so nothing
            # here can start a second round for it.)
            self._settle_hourly(j, rnd, "expired", "the hour ended before the round was finished", kind="gap")
            rnd = j.get("ai_round")
        if hour0 < first:
            return   # the experiment started in this hour: the first round is the first check of the NEXT hour
        self._fill_gaps(j, first, hour0)
        if rnd and rnd.get("key") == key:
            if rnd.get("stage") in SETTLED:
                return   # an hour is decided at most once, whatever restarts or retries
        else:
            if self._letter(j, key) != "-":
                return   # this hour was already dealt with (a clock that stepped back must not decide it twice)
            if (now - hour0).total_seconds() < ai.AI_HOURLY_SETTLE_SECONDS:
                return   # the exchange's candle of the hour that just closed is final a minute after the full hour
            if now.minute >= ai.AI_HOURLY_LAST_START_MINUTE:
                rnd = {"key": key, "day": self.today().isoformat(), "stage": "missed", "first_ts": self.stamp(), "done": {},
                       "tries": 0, "intent": {}}
                self._settle_hourly(j, rnd, "missed", f"the first check of this hour came after {ai.AI_HOURLY_LAST_START_MINUTE} "
                                                      "minutes past, too late to start a call that must finish inside the hour", kind="gap")
                return
            rnd = {"key": key, "day": self.today().isoformat(), "stage": "new", "tries": 0, "first_ts": self.stamp(),
                   "answers": None, "asked_coins": [], "intent": {}, "done": {}, "why": None, "numbers": {}, "kind": None}
            j.set("ai_round", rnd)
        if why := self._still_valid(j, rnd):
            self._settle(j, rnd, "cancelled", why)
            return
        if rnd["stage"] == "new" and not self._ask_hourly(book, j, rnd, setting):
            return
        rnd = j.get("ai_round")
        if rnd["stage"] == "answered":
            self._execute(book, j, rnd)

    def _fail_hourly(self, j: Journal, rnd: dict, why: str, kind: str) -> bool:
        self._settle_hourly(j, rnd, "failed", why, kind=kind)
        return False

    def _wait_or_fail(self, j: Journal, rnd: dict, now: dt.datetime, why: str) -> bool:
        """The numbers are not ready: look again at the next check, until hh:45 (a call must finish inside its hour)."""
        if now.minute >= ai.AI_HOURLY_LAST_START_MINUTE:
            return self._fail_hourly(j, rnd, f"the numbers were not ready in time: {why}", "data")
        if rnd.get("wait") != why:
            rnd["wait"] = why
            j.set("ai_round", rnd)
        return False

    @staticmethod
    def _contiguous(rows: list[dict], n: int) -> bool:
        tail = rows[-n:]
        return len(tail) == n and all(tail[i]["time"] - tail[i - 1]["time"] == ai.HOUR_MS for i in range(1, len(tail)))

    def _gather_hourly(self, universe: list[str], now: dt.datetime) -> dict:
        """The finished candles of this hourly round: daily rows (the market keeps them an hour) and hourly rows of every coin,
        plus Bitcoin when it is not one of the coins. A coin is ready when its newest finished daily candle is yesterday's and
        its newest finished hourly candle opened at the start of the PREVIOUS hour, with at least AI_MIN_DAYS days and
        AI_HOURLY_MIN_ROWS hours behind it and no gap in the last 200 hours. Returns {"error", "waiting", "daily", "hourly",
        "left_out"}: 'waiting' coins lack only their newest candle (they may still arrive), 'left_out' ones can not be used
        this round (the reason is kept). The first failing download stops the gathering (a dead exchange costs one request,
        not a dozen), and the whole gathering gives up after AI_HOURLY_GATHER_SECONDS (checked between requests)."""
        out = {"error": None, "waiting": [], "daily": {}, "hourly": {}, "left_out": {}}
        hour0 = ai.hour_floor(now)
        expected = int((hour0 - dt.timedelta(hours=1)).timestamp() * 1000)
        yesterday = _day_ms(self.decision_day())
        now_ms = self.now_ms()
        deadline = self._mono() + ai.AI_HOURLY_GATHER_SECONDS
        for sym in dict.fromkeys(universe + ["BTCUSDT"]):
            coin = ai.safe_coin(sym) or "a coin"
            context = sym not in universe     # Bitcoin shown only as context
            if self._mono() > deadline:
                out["error"] = f"the downloads took longer than {ai.AI_HOURLY_GATHER_SECONDS} seconds"
                return out
            try:
                d = self._daily(sym)
                h = [r for r in self.main.market.hourly_rows(sym, ai.AI_HOURLY_ROWS_ASKED) if r["time"] + ai.HOUR_MS <= now_ms]
            except Exception as e:  # noqa: BLE001
                self.warn(f"AI desk: prices of {sym} unavailable", e)
                if context:
                    continue
                out["error"] = f"the prices of {coin} could not be read ({type(e).__name__})"
                return out
            if not d or d[-1]["time"] < yesterday or not h or h[-1]["time"] < expected:
                if not context:
                    out["waiting"].append(sym)
                    out["left_out"][sym] = "its newest finished candle was not there yet"
                continue
            if d[-1]["time"] != yesterday or h[-1]["time"] != expected:
                out["left_out"][sym] = "its candles were not up to date"
            elif len(d) < ai.AI_MIN_DAYS:
                out["left_out"][sym] = "too few finished days of price history"
            elif len(h) < ai.AI_HOURLY_MIN_ROWS or not self._contiguous(h, ai.AI_HOURLY_MIN_ROWS - 1):
                out["left_out"][sym] = "too few finished hours of price history, or a gap in them"
            else:
                out["daily"][sym], out["hourly"][sym] = d, h
        return out

    def _budget_refusal(self, llm, ceiling: float) -> str | None:
        """Why this call may not be made, or None. The most one call can cost (`ceiling`) must still fit in what is left of the
        owner's daily Claude budget, and the AI desk's own spend may not pass its share of it (AI_BUDGET_SHARE): the rest is
        kept for the main desk and /review. A budget of 0 means no cap and no guard. So a metered call can never push the
        day past the owner's budget."""
        try:
            spent = float(llm.spent_today)         # reading it rolls the meter's day, so by_caller below is today's
            cap = float(llm.effective_daily_budget() or 0.0)
            own = float(((getattr(llm, "by_caller", None) or {}).get(ai.AI_CALLER) or {}).get("usd", 0.0) or 0.0)
        except Exception:  # noqa: BLE001
            return None
        if cap <= 0:
            return None
        if spent >= cap:
            return f"today's Claude budget ({rep.usd(cap)}) is used up"
        if spent + ceiling > cap:
            return f"not enough of today's Claude budget ({rep.usd(cap)}) is left for one more call (${spent:,.2f} spent)"
        if own + ceiling > ai.AI_BUDGET_SHARE * cap:
            return (f"the AI desk's share of today's Claude budget ({rep.usd(ai.AI_BUDGET_SHARE * cap)} of {rep.usd(cap)}) is used; "
                    "the rest is kept for the main desk and /review")
        return None

    @staticmethod
    def _call_hourly(llm, system: str, user: str):
        """The ONE hourly call: a 90 second answer limit (and 10 seconds to connect), no retry, an answer of at most 6,000
        tokens. Part of the call, so a client that does not know these options fails loudly instead of waiting for minutes
        while the main desk's trade lock is held."""
        return llm.ask(system, user, ai.AI_SCHEMA, effort="medium", caller=ai.AI_CALLER, timeout=ai.AI_CALL_TIMEOUT_S,
                       connect_timeout=ai.AI_CALL_CONNECT_TIMEOUT_S, retries=0, max_tokens=ai.AI_HOURLY_MAX_TOKENS)

    def _hold_marks_once(self, j: Journal, daily_through: str, rows: dict) -> None:
        """The scoreboard's 'just holding' marks and the main desk's starting equity, once per UTC day (and on the first
        round, which makes them the start of the comparison). Without them the pass mark 'beat the main desk' could never
        be worked out."""
        if ((j.get("ai_hold") or {}).get("last") or {}).get("day") != daily_through:
            self._hold_marks(j, daily_through, rows)

    def _ask_hourly(self, book: AIBook, j: Journal, rnd: dict, setting: str) -> bool:
        """Stage 'new' of an hourly round: the early checks (a key, the budget), the finished candles, the hold marks, the
        brief and the ONE call. Returns True when the round now holds a validated answer. Numbers that are not ready are
        looked at again at the next check until hh:45 without spending the call; a call that was started and lost to a
        restart is never repeated."""
        now = self.now()
        hour0 = ai.hour_floor(now)
        llm = self.main.llm
        model = getattr(self.main.base, "claude_model", "")
        if llm is None:
            return self._fail_hourly(j, rnd, "no Claude key is set", "nokey")
        if rnd["tries"] >= ai.AI_MAX_TRIES:
            return self._fail_hourly(j, rnd, "the call for this hour was interrupted by a restart; there is no second call "
                                             "this hour", "call")
        universe = self._universe_hourly(j)
        if why := self._budget_refusal(llm, ai.call_range(model, len(universe)).ceiling):
            return self._fail_hourly(j, rnd, why, "budget")
        g = self._gather_hourly(universe, now)
        if g["error"]:
            return self._wait_or_fail(j, rnd, now, g["error"])
        waited = (now - hour0).total_seconds() / 60
        if g["waiting"] and waited < ai.AI_HOURLY_READY_WAIT_MINUTES:
            return False   # wait for every coin's finished candle
        ask_coins = [s for s in universe if s in g["daily"] and s not in book.stale]
        if not ask_coins:
            if g["waiting"]:
                return self._wait_or_fail(j, rnd, now, "no coin had its finished candle yet")
            return self._fail_hourly(j, rnd, "no coin had usable finished prices (too little history, a gap, or a price that is "
                                             "missing or not a number)", "data")
        self._hold_marks_once(j, self.decision_day(), g["daily"])
        try:
            avg_days = trend.params(self.main.base)[0]
            numbers, bad = {}, []
            for sym in ask_coins:   # one coin with a bad older candle is left out; the others are still asked about
                try:
                    d = ai.coin_numbers(g["daily"][sym], avg_days)
                    h = ai.hour_numbers(g["hourly"][sym], self._lock_hours_left(j, sym))
                except Exception as e:  # noqa: BLE001
                    self.warn(f"AI desk: the price numbers of {sym} could not be worked out", e)
                    d = h = None
                if d and h:
                    numbers[sym] = {**d, "hourly": h}
                else:
                    bad.append(sym)
            ask_coins = [s for s in ask_coins if s in numbers]
            if not ask_coins:
                return self._fail_hourly(j, rnd, "no coin had usable finished prices (a price that is missing or not a number)",
                                         "data")
            bitcoin = None
            if "BTCUSDT" in g["daily"] and "BTCUSDT" not in ask_coins:
                try:
                    bd, bh = ai.coin_numbers(g["daily"]["BTCUSDT"], avg_days), ai.hour_numbers(g["hourly"]["BTCUSDT"])
                    bitcoin = {**bd, "hourly": bh} if bd and bh else None
                except Exception as e:  # noqa: BLE001 - Bitcoin's picture is context, not a reason to skip the hour
                    self.warn("AI desk: Bitcoin's numbers could not be worked out", e)
            brief = ai.build_brief_hourly(hour0.strftime("%Y-%m-%dT%H:00Z"), self.decision_day(),
                                          {s: numbers[s] for s in ask_coins}, bitcoin, self._facts_hourly(book, j, rnd["key"]))
            system, user = ai.build_prompt_hourly(brief, avg_days)
            if why := self._budget_refusal(llm, ai.call_ceiling(model, len(system) + len(user))):
                return self._fail_hourly(j, rnd, why, "budget")
            before = self._spend_mark(llm)
            rnd.update(tries=rnd["tries"] + 1, asked_at=self.stamp(), asked_coins=ask_coins,
                       numbers={s: numbers[s] for s in ask_coins}, left_out=list(g["left_out"]),
                       left_out_why={k: str(v)[:80] for k, v in g["left_out"].items()}, bad_data=bad, wait=None)
            j.set("ai_round", rnd)   # saved BEFORE the call: a restart in the middle never makes a second call
            try:
                llm.last_failure = None
            except Exception:  # noqa: BLE001
                pass
            err = None
            try:
                answer = self._call_hourly(llm, system, user)
            except Exception as e:  # noqa: BLE001 - the real reason, not a guess
                answer, err = None, clean(ai.redact(f"{type(e).__name__}: {e}", self._secrets()), 200)
            charged = self._record_bill(j, llm, before)
        except Exception as e:  # noqa: BLE001
            self.warn("AI desk: the round could not be prepared", e)
            return self._fail_hourly(j, rnd, "an internal error stopped the round: "
                                     + clean(ai.redact(f"{type(e).__name__}: {e}", self._secrets()), 200), "internal")
        if why := self._still_valid(j, rnd):   # the answer came back after the owner switched it off, a halt or the hour's end
            self._settle(j, rnd, "cancelled", why)
            return False
        if answer is None:
            why, kind = self._why_none_hourly(llm, charged, err)
            return self._fail_hourly(j, rnd, why, kind)
        v = ai.validate_answer(answer, ask_coins)
        if not v["ok"]:
            return self._fail_hourly(j, rnd, f"the AI's answer was not usable: {v['why']}", "answer")
        rnd.update(answers=v["decisions"], dropped=v["dropped"], stage="answered")
        j.set("ai_round", rnd)
        return True

    def _why_none_hourly(self, llm, charged: float, err: str | None) -> tuple[str, str]:
        """(the plain reason, the failure kind) of a call that gave no answer."""
        if err:
            return f"the call failed ({err})", "call"
        code = getattr(llm, "last_failure", None)
        try:
            budget, spent = llm.effective_daily_budget(), llm.spent_today
        except Exception:  # noqa: BLE001
            budget, spent = 0.0, 0.0
        if code == "budget" or (not code and budget and spent >= budget):
            return f"today's Claude budget is used up (${spent:,.2f} of ${budget:,.2f})", "budget"
        if code:
            return rep.failure_reason(code, hourly=True), ("answer" if str(code) in ("bad json", "unreadable") else "call")
        if charged > 0:
            return "the AI answered but the answer was cut off, declined or unreadable", "answer"
        return "Claude could not be reached or returned an error", "call"

    # ---- settling an hour ----
    @staticmethod
    def _tally(rnd: dict) -> tuple[int, int, int]:
        """(bought, sold, blocked) of a round, from what was really done. A coin whose action was carried out before a restart
        ('executed') counts by the action it had started."""
        b = s = k = 0
        for sym, d in (rnd.get("done") or {}).items():
            st = d.get("status")
            if st == "executed":
                st = {"BUY": "bought", "SELL": "sold"}.get(((rnd.get("intent") or {}).get(sym) or {}).get("action"))
            if st == "bought":
                b += 1
            elif st == "sold":
                s += 1
            elif st == "locked":
                k += 1
        return b, s, k

    def _settle_hourly(self, j: Journal, rnd: dict, stage: str, why: str, kind: str | None = None, message: bool = True) -> None:
        """End an hourly round that did not finish normally. The STAGE is written first (so the hour can never be started
        again), then the message and the hour's letter, which a crash in between repeats (see _heal_hourly)."""
        for sym, intent in list((rnd.get("intent") or {}).items()):
            # a coin whose order was started but whose outcome was never saved (the process died in between): did it happen?
            # If so the owner is told about it, whatever ended the round
            if sym not in (rnd.get("done") or {}) and (found := self._reconcile(j, sym, intent)):
                rnd.setdefault("done", {})[sym] = {"status": "executed", "text": found}
        rnd["stage"], rnd["why"] = stage, why
        rnd["kind"] = kind or ("call" if stage == "failed" else "gap")
        rnd["no_message"] = not message
        j.set("ai_round", rnd)
        self._after_settle_hourly(j, rnd)
        self._latch(j)

    def _after_settle_hourly(self, j: Journal, rnd: dict) -> None:
        stage, key = rnd["stage"], rnd["key"]
        tally = self._tally(rnd)
        book = self.book(j)
        if tally[0] + tally[1] > 0:
            # an order was carried out before the round stopped: the owner is told, whatever the final stage
            self._trade_message(j, f"{key}:round", self._round_text(j, rnd, book, stopped=rnd.get("why")))
        elif not rnd.get("no_message"):
            kind = rnd.get("kind") or "gap"
            self._queue(j, f"{rnd['day']}:fail:{kind}", rep.fail_message_hourly(key, kind, rnd.get("why") or "", stage,
                                                                                 lost_hours=24 - int(key[11:13])))
        self._set_last_round(j, rnd, tally)
        self._record_hour(j, rnd, {"failed": "F", "cancelled": "C", "expired": "E", "missed": "M"}.get(stage, "F"), tally)

    def _set_last_round(self, j: Journal, rnd: dict, tally: tuple, stage: str | None = None) -> None:
        coins = {}
        answers, done = rnd.get("answers") or {}, rnd.get("done") or {}
        for sym in rnd.get("asked_coins") or []:
            a = answers.get(sym) or {}
            coins[ai.safe_coin(sym) or "OTHER"] = {"action": a.get("action"), "confidence": a.get("confidence"),
                                                   "reason": a.get("reason") or "", "result": (done.get(sym) or {}).get("text"),
                                                   "status": (done.get(sym) or {}).get("status")}
        j.set("ai_last_round", {"key": rnd["key"], "stage": stage or rnd.get("stage"), "why": rnd.get("why"), "kind": rnd.get("kind"),
                                "at": self.stamp(), "bought": tally[0], "sold": tally[1], "blocked": tally[2], "coins": coins})

    def _round_text(self, j: Journal, rnd: dict, book: AIBook, stopped: str | None = None) -> str:
        facts = self._facts_hourly(book, j, rnd["key"])
        bill = j.get("ai_bill") or {}
        return rep.round_message_hourly(
            rnd["key"], rnd.get("asked_coins") or [], rnd.get("answers") or {}, rnd.get("done") or {}, facts["account"],
            float((bill.get("by_day") or {}).get(self.today().isoformat(), 0.0)), stopped=stopped,
            left_out=rnd.get("left_out") or [], dropped=rnd.get("dropped") or 0, bad=rnd.get("bad_data") or [],
            left_out_why=rnd.get("left_out_why") or None)

    def _finish_hourly(self, book: AIBook, j: Journal, rnd: dict) -> None:
        """End an hourly round whose coins have all been dealt with (stage 'finishing'). Safe to run twice: the message has an
        id that is queued once, the hour's entry and letter are written once, and the round is marked 'done' LAST."""
        eq = book.equity()
        tally = self._tally(rnd)
        if tally[0] + tally[1] > 0:
            self._trade_message(j, f"{rnd['key']}:round", self._round_text(j, rnd, book))
        self._set_last_round(j, rnd, tally, stage="done")
        self._record_hour(j, rnd, "D", tally, equity=eq)
        self._latch(j)
        rnd["stage"] = "done"
        j.set("ai_round", rnd)

    # ---- facts and the daily summary ----
    @staticmethod
    def _trades_on(j: Journal, day: str) -> list[dict]:
        """The trades of one UTC day as the book really holds them: a buy is a position (or a closed trade) that was opened
        that day, a sell is a closed trade that was closed that day, oldest first. They are read from positions and
        closed trades, not from the order log: a process that died between logging a buy and opening its position leaves an
        'ok' order row that is no trade, and it must not be counted or shown (nor the buy it was repeated as)."""
        out = []
        for r in j.db.execute("SELECT opened_at AS ts, symbol, entry_price AS price FROM positions WHERE opened_at LIKE ? "
                              "UNION ALL SELECT opened_at, symbol, entry_price FROM closed_trades WHERE opened_at LIKE ?",
                              (day + "%", day + "%")):
            out.append({"ts": r["ts"], "symbol": r["symbol"], "side": "BUY", "avg_price": r["price"]})
        for r in j.db.execute("SELECT closed_at AS ts, symbol, exit_price AS price FROM closed_trades WHERE closed_at LIKE ?",
                              (day + "%",)):
            out.append({"ts": r["ts"], "symbol": r["symbol"], "side": "SELL", "avg_price": r["price"]})
        out.sort(key=lambda t: (t["ts"] or "", t["side"] != "BUY"))
        return out

    def _facts_hourly(self, book: AIBook, j: Journal, key: str | None = None) -> dict:
        """The book's own numbers for an hourly brief and for the round message: the daily ones in hours, the change since the
        previous decided round and since the day's anchor of the loss brake, and the buys and sells done since 00:00 UTC."""
        eq = book.equity()
        positions = [{**p, "price": book.last_price.get(sym, p["entry_price"])} for sym, p in j.positions().items()]
        closed = [dict(r) for r in j.db.execute("SELECT symbol, opened_at, closed_at, pnl_pct, exit_reason FROM closed_trades "
                                                "ORDER BY id")]
        curve = [r[0] for r in j.db.execute("SELECT equity FROM equity ORDER BY rowid")]
        start = float(j.get("starting_balance"))
        wall_day = self._wall_now().date().isoformat()
        anchor = j.get("day_start")
        day_start = float(anchor["equity"]) if isinstance(anchor, dict) and anchor.get("date") == wall_day and ai._finite(anchor.get("equity")) \
            and anchor["equity"] > 0 else None
        previous = next((h["equity"] for h in reversed(j.get("ai_hours") or [])
                         if h.get("outcome") == "D" and h.get("key") != key and ai._finite(h.get("equity")) and h["equity"] > 0), None)
        trades = self._trades_on(j, wall_day)
        counts = {"BUY": sum(1 for t in trades if t["side"] == "BUY"), "SELL": sum(1 for t in trades if t["side"] == "SELL")}
        return ai.book_facts_hourly(start=start, equity=eq, cash=j.cash, peak=max([start, eq] + curve), day_start=day_start,
                                    hour_start=previous, positions=positions, closed=closed, buys_today=counts.get("BUY", 0),
                                    sells_today=counts.get("SELL", 0), hours_held=self._hours_between)

    def _refresh_hold_marks(self, j: Journal) -> bool:
        """Bring the scoreboard's 'just holding' closes up to the latest finished day, from the cached daily candles, and say
        whether they are now that day's. It never starts the comparison (that is the first asked round's moment, see
        _hold_marks_once): with no start yet there is nothing to refresh."""
        day = self.decision_day()
        hold = j.get("ai_hold") or {}
        if (hold.get("last") or {}).get("day") == day:
            return True
        if not hold.get("start"):
            return False
        try:
            self._hold_marks(j, day, {})
        except Exception as e:  # noqa: BLE001 - a summary without fresh holds is still a summary
            self.warn("AI desk: the holding figures could not be refreshed", e)
        return ((j.get("ai_hold") or {}).get("last") or {}).get("day") == day

    def _summary_hourly(self, j: Journal) -> None:
        """The silent daily summary of YESTERDAY, queued once at the first step of each UTC day on which the AI desk is on
        (even if that day's first round then fails) and after that step's round, so that the 'holding' closes it prints are
        the day's, as /aitrader status prints them (a summary was once queued before the round refreshed them and showed
        yesterday's Bitcoin figure). It waits a minute after the full hour (the candles are final then), and, while the
        closing prices are not in, for the day's first round to settle or for minute 45, whichever comes first; a figure it
        cannot stand behind is printed as n/a. Skipped when yesterday has no recorded hour."""
        today = self.today()
        mid = f"{today.isoformat()}:summary"
        if mid in (j.get("ai_msg_ids") or []):
            return
        now = self.now()
        if (now - ai.hour_floor(now)).total_seconds() < ai.AI_HOURLY_SETTLE_SECONDS:
            return
        yday = (today - dt.timedelta(days=1)).isoformat()
        days = j.get("ai_days") or []
        entry = next((d for d in days if d.get("day") == yday), None)
        if not entry or set(self._settled_letters(entry)) <= {"-"}:
            return
        fresh = self._refresh_hold_marks(j)
        if not fresh and self._letter(j, ai.hour_key(now)) == "-" and now.minute < ai.AI_HOURLY_LAST_START_MINUTE:
            return   # the closing prices are not in yet: look again at the next check
        before = next((d.get("equity") for d in reversed(days) if d.get("day") < yday and ai._finite(d.get("equity"))), None)
        start = float(j.get("starting_balance") or self.balance())
        bill = float(((j.get("ai_bill") or {}).get("by_day") or {}).get(yday, 0.0))
        trades = self._trades_on(j, yday)
        ids = j.get("ai_msg_ids") or []
        capped = sum(1 for i in ids if self._is_trade_id(i, yday)) >= ai.AI_TRADE_MESSAGES_PER_DAY
        try:
            stats = self._stats(j, self.main.journal)
            holds = stats["holds"]
            board = {"ai": stats["verdict_inputs"]["return_after_bill_pct"], "bitcoin": holds.get("bitcoin") if fresh else None,
                     "main": stats["main_return_pct"], "main_label": self._main_label()}
        except Exception as e:  # noqa: BLE001 - a summary without the scoreboard line is still a summary
            self.warn("AI desk: the summary's scoreboard line could not be worked out", e)
            board = None
        self._queue(j, mid, rep.summary_message(yday, self._settled_letters(entry), entry, before, start, bill, self._daily_cap(),
                                                trades if capped else [], len(trades), board), silent=True)

    # ---- the numbers at an hourly rhythm ----
    def _hourly_inputs(self, j: Journal, out: dict) -> None:
        """What the verdict reads, for an hourly experiment: elapsed days are the COMPLETE UTC days after the start day (today
        and the start day are not counted), a decided day is a complete day after the start day with at least
        AI_DECIDED_DAY_MIN_ROUNDS decided rounds, and the round counts are shown beside them."""
        inputs = out["verdict_inputs"]
        start_rec = j.get("ai_start") or {}
        today = self.today()
        elapsed = decided = rounds_decided = rounds_due = 0
        if start_rec.get("ts"):
            start_date = _parse(start_rec["ts"]).date()
            elapsed = max(0, (today - start_date).days - 1)
            for d in j.get("ai_days") or []:
                letters = self._settled_letters(d)
                n = letters.count("D")
                rounds_decided += n
                rounds_due += sum(1 for c in letters if c != "-")
                try:
                    day = dt.date.fromisoformat(d["day"])
                except (KeyError, ValueError):
                    continue
                if start_date < day < today and n >= ai.AI_DECIDED_DAY_MIN_ROUNDS:
                    decided += 1
        inputs.update(elapsed_days=elapsed, decided_days=decided, cadence="hourly", decided_rounds=rounds_decided,
                      rounds_due=rounds_due)

    def next_wake_seconds(self) -> float | None:
        """How long until the AI desk next wants a step (the main loop wakes it with this between two main checks, so that a
        slow main pace cannot make hours missed), or None when it does not: the setting is off, there is no book, the book is
        off or halted, or it runs the daily rhythm. Read-only; creates nothing."""
        if self.setting() != "paper" and not self.exists():
            return None
        try:
            j, close = self.reader()
        except sqlite3.Error:
            return None
        try:
            if j is None or j.get("ai_start") is None or self.cadence(j) != "hourly":
                return None
            if self._state(j, self.setting())[0] != "on":
                return None
            now = self.now()
            key = ai.hour_key(now)
            rnd = j.get("ai_round")
            open_ = self._letter(j, key) == "-" and not (rnd and rnd.get("key") == key and rnd.get("stage") in SETTLED) \
                and ai.hour_floor(now) >= self._first_hour(j)
            return ai.next_step_seconds(now, open_)
        finally:
            close()

    # ---- the numbers for the scoreboard, the verdict, /aitrader status ----
    def _marks(self, j: Journal) -> dict[str, float]:
        return {s: float(m["price"]) for s, m in (j.get("ai_marks") or {}).items() if ai._finite(m.get("price"))}

    def _stats(self, j: Journal, main_journal) -> dict:
        out = self._stats_body(j, main_journal)
        if self.cadence(j) == "hourly":
            self._hourly_inputs(j, out)
        return out

    def _stats_body(self, j: Journal, main_journal) -> dict:
        """Everything the verdict and the scoreboard need, from the AI journal, its stored prices and read-only SELECTs on the
        main journal. Equity is cash plus positions at the last believable prices; a position without one makes the
        equity unknown (the last logged equity is used and labelled), never an entry-price figure."""
        start_rec = j.get("ai_start") or {}
        start = float(j.get("starting_balance") or start_rec.get("balance") or self.balance())
        marks = self._marks(j)
        positions = j.positions()
        unpriced = [s for s in positions if s not in marks]
        last_row = j.db.execute("SELECT ts, equity FROM equity ORDER BY rowid DESC LIMIT 1").fetchone()
        if unpriced:
            equity = float(last_row["equity"]) if last_row else None
        else:
            equity = j.cash + sum(p["qty"] * marks[s] for s, p in positions.items())
        perf = performance(j, marks) if j.get("starting_balance") is not None else {}
        bill = float((j.get("ai_bill") or {}).get("total") or 0.0)
        elapsed = 0
        if start_rec.get("ts"):
            elapsed = max(0, (self.today() - _parse(start_rec["ts"]).date()).days)
        days = j.get("ai_days") or []
        decided = sum(1 for d in days if d.get("outcome") == "decided")
        ret_bill = ((equity - bill) / start - 1) * 100 if equity is not None else None   # unrounded: the pass mark reads it
        hold = j.get("ai_hold") or {}
        main_ret, main_note = self._main_return(main_journal, hold.get("start"))
        holds = ai.hold_returns((hold.get("start") or {}).get("closes", {}), (hold.get("last") or {}).get("closes", {})) \
            if hold.get("start") and hold.get("last") else {"bitcoin": None, "basket": None, "basket_n": 0,
                                                            "basket_of": len(trend.TESTED_COINS), "cash": 0.0}
        rows = [r[0] for r in j.db.execute("SELECT equity FROM equity ORDER BY rowid")]
        pnls = [r[0] for r in j.db.execute("SELECT pnl FROM closed_trades ORDER BY id")]
        wins = sum(1 for p in pnls if p > 0)
        gross_loss = -sum(p for p in pnls if p <= 0)
        profit_factor = sum(p for p in pnls if p > 0) / gross_loss if gross_loss else None   # report.performance's definition, unrounded
        closed = perf.get("closed_trades", 0)
        inputs = {"elapsed_days": elapsed, "decided_days": decided, "closed": closed, "wins": wins,
                  "return_after_bill_pct": ret_bill, "main_return_pct": main_ret, "main_label": self._main_label(),
                  "profit_factor": profit_factor, "max_drawdown_pct": _max_drawdown(start, rows, equity),
                  "ever_halted": bool(j.get("ai_halts"))}
        return {"verdict_inputs": inputs, "equity": equity, "start": start, "bill": bill, "cash": j.cash,
                "return_pct": (equity / start - 1) * 100 if equity is not None else None,
                "main_return_pct": main_ret, "main_note": main_note, "holds": holds, "wins": wins, "closed": closed,
                "win_range": wilson(wins, closed), "profit_factor": profit_factor,
                "max_drawdown_pct": inputs["max_drawdown_pct"], "unpriced": unpriced,
                "beat_bitcoin": None if holds["bitcoin"] is None or ret_bill is None else ret_bill > holds["bitcoin"],
                "beat_basket": None if holds["basket"] is None or ret_bill is None else ret_bill > holds["basket"]}

    def _main_return(self, main_journal, hold_start):
        """The main desk's return over the same days: from the first round on, read-only, with the main desk's own budget
        changes taken out (report.performance). Not shown when the main record was replaced since (a desk reset)."""
        if not hold_start:
            return None, "the comparison starts at the first round"
        if hold_start.get("main_equity") in (None, 0):
            return None, "the main desk's equity was not known at the start"
        marker = hold_start.get("main_marker")
        if marker is not None and self._marker(main_journal) != marker:
            return None, "the main desk's record was replaced since the start (a desk reset), so the comparison is not shown"
        try:
            perf = performance(main_journal, dict(getattr(self.main, "last_price", {}) or {}), since=hold_start["ts"],
                               start_equity=hold_start["main_equity"])
            return perf["return_pct"], None
        except Exception as e:  # noqa: BLE001
            return None, f"the main desk's return could not be read ({type(e).__name__})"

    def _hourly_snapshot(self, j: Journal) -> dict:
        """What /aitrader status, /health and the summary print for an hourly experiment, beside the daily keys."""
        now = self.now()
        hour0 = ai.hour_floor(now)
        today = self.today().isoformat()
        entry = next((d for d in reversed(j.get("ai_days") or []) if d.get("day") == today), None)
        letters = self._settled_letters(entry) if entry else "-" * ai.AI_ROUNDS_PER_DAY
        first = self._first_hour(j)
        due = 0
        for h in range(ai.AI_ROUNDS_PER_DAY):
            start = ai.key_hour(f"{today}T{h:02d}")
            if start < first or start > hour0:
                continue
            if start < hour0 or letters[h] != "-" or (now - hour0).total_seconds() >= ai.AI_HOURLY_SETTLE_SECONDS:
                due += 1
        hours = j.get("ai_hours") or []
        locks = {}
        for sym in self._universe_hourly(j):
            left = self._lock_hours_left(j, sym)
            if left:
                locks[ai.safe_coin(sym) or "OTHER"] = left
        recent_failure = next((h for h in reversed(hours) if h.get("outcome") in ("F", "C", "E", "M")), None)
        if recent_failure:
            try:
                age = (hour0 - ai.key_hour(recent_failure["key"])).total_seconds() / 3600
            except (KeyError, ValueError):
                age = 99
            recent_failure = recent_failure if age < 2 else None
        bill = j.get("ai_bill") or {}
        trades = self._trades_on(j, self._wall_now().date().isoformat())
        ids = j.get("ai_msg_ids") or []
        try:
            claude_today = float(self.main.llm.spent_today) if self.main.llm is not None else None
        except Exception:  # noqa: BLE001
            claude_today = None
        return {"letters": letters, "decided": letters.count("D"), "claude_today": claude_today, "failed": letters.count("F"),
                "missed": letters.count("M") + letters.count("E") + letters.count("C"), "due": due,
                "last": j.get("ai_last_round"), "recent": hours[-6:], "locks": locks, "recent_failure": recent_failure,
                "cost_today": float((bill.get("by_day") or {}).get(today, 0.0)), "cap": self._daily_cap(),
                "now_key": ai.hour_key(now), "first_hour": ai.hour_key(first),
                "trades_today": [{"time": str(t["ts"])[11:16], "side": t["side"], "coin": ai.safe_coin(t["symbol"]) or "a coin",
                                  "price": t["avg_price"]} for t in trades[-ai.AI_TRADES_SHOWN:]],
                "trades_today_n": len(trades),
                "messages_capped": sum(1 for i in ids if self._is_trade_id(i, today)) >= ai.AI_TRADE_MESSAGES_PER_DAY}

    def _hourly_cost_context(self, j: Journal | None, model: str) -> dict:
        """The cost figures of an HOURLY experiment for the texts: the day's range for the coins it asks about, the number of
        coins and the owner's daily Claude budget."""
        coins = min(ai.AI_HOURLY_MAX_COINS, max(1, len(self._universe_hourly(j)) if j is not None
                                                else len([s for s in getattr(self.main.base, "symbols", []) if s])))
        return {"cost_hourly": ai.cost_range_hourly(model, coins), "coins": coins, "cap": self._daily_cap()}

    def rhythm(self) -> str:
        """'hourly' or 'daily': how often the AI decides, as the owner's texts should say it. The rhythm frozen in the running
        experiment's start record, else (no file yet, or an empty one) the setting. Read-only, creates nothing, never raises
        (a text must not fail because of the AI desk: an unreadable file reads as the setting)."""
        try:
            j, close = self.reader()
        except Exception:  # noqa: BLE001
            return self.cadence_setting()
        try:
            return self.cadence(j)
        except Exception:  # noqa: BLE001
            return self.cadence_setting()
        finally:
            close()

    def switch_context(self) -> dict:
        """What the answer to /aitrader on|off needs beyond the switch itself: the daily cost range, and for an HOURLY
        experiment its range, coins and the owner's budget. Uses the rhythm of the running experiment (a daily experiment
        started under 1.10.0 gets the 1.10.0 words); with no experiment yet, the setting. Creates nothing."""
        model = getattr(self.main.base, "claude_model", "")
        try:
            j, close = self.reader()
        except sqlite3.Error:   # a file that is busy for a moment: the switch itself was written, the words use the setting
            j, close = None, (lambda: None)
        try:
            out = {"cadence": self.cadence(j), "cost": ai.cost_range(model)}
            if out["cadence"] == "hourly":
                out.update(self._hourly_cost_context(j, model))
            return out
        finally:
            close()

    def snapshot(self, journal: Journal | None = None, main_journal=None) -> dict:
        """Everything /aitrader status, /health, the daily report and the scoreboard print, in one dict. Read-only: it
        creates no file and opens nothing for writing. With no AI book it says so ('never switched on')."""
        setting = self.setting()
        main_journal = main_journal or self.main.journal
        j, close = (journal, lambda: None) if journal is not None else self.reader()
        model = getattr(self.main.base, "claude_model", "")
        snap = {"setting": setting, "exists": j is not None, "blocked": self.blocked, "last_error": self.last_error,
                "model": model, "cost": ai.cost_range(model)}
        try:
            snap.update(cadence=self.cadence(j), cadence_setting=self.cadence_setting())
            if snap["cadence"] == "hourly":
                snap.update(self._hourly_cost_context(j, model))
            if j is None or j.get("starting_balance") is None:
                snap.update(state="on" if setting == "paper" else "never", source="setting", started=None, positions=[],
                            outbox=len(self._volatile))
                return snap
            if snap["cadence"] == "hourly" and j.get("ai_start") is None:
                # the file exists (e.g. right after /aitrader on) but the desk's first check has not started the experiment
                state, source = self._state(j, setting)
                snap.update(state="on" if state == "on" else "never", source=source, started=None, positions=[],
                            outbox=len(self._volatile))
                return snap
            state, source = self._state(j, setting)
            start = j.get("ai_start") or {}
            stats = self._stats(j, main_journal)
            inputs = stats["verdict_inputs"]
            latched = j.get("ai_verdict")
            live = ai.verdict(inputs)
            marks = j.get("ai_marks") or {}
            positions = []
            for sym, p in j.positions().items():
                m = marks.get(sym) or {}
                price = m.get("price")
                positions.append({"coin": ai.safe_coin(sym) or "OTHER", "entry": p["entry_price"], "stop": p["stop_loss"],
                                  "price": price, "unrealised_pct": ai._r1(ai._pct(price, p["entry_price"])) if price else None,
                                  "since": m.get("ts")})
            ages = []
            for m in marks.values():
                try:
                    ages.append((self.now() - _parse(m["ts"])).total_seconds() / 60)
                except (KeyError, TypeError, ValueError):
                    pass
            last_eq = j.db.execute("SELECT ts, equity FROM equity ORDER BY rowid DESC LIMIT 1").fetchone()
            days = j.get("ai_days") or []
            changed = []
            live_limits = {k: getattr(self.main.base, k, None) for k in ai.AI_LIMIT_FIELDS}
            for k, v in (start.get("limits") or {}).items():
                if live_limits.get(k) is not None and live_limits[k] != v:
                    changed.append(f"{k.upper()} is now {live_limits[k]:g} in your settings; the AI desk keeps {v:g}")
            snap.update(
                state=state, source=source, started=start.get("ts"), looks=start.get("looks"), today_decided=self.decision_day(),
                elapsed_days=inputs["elapsed_days"], decided_days=inputs["decided_days"], stats=stats,
                verdict=latched if latched and latched.get("final") else live, latched=bool(latched and latched.get("final")),
                positions=positions, floor=self._floor(j), halt=j.get("ai_halt"),
                halts=len(j.get("ai_halts") or []), resumes=len(j.get("ai_resumes") or []), limits=start.get("limits") or {}, limits_changed=changed,
                last_round=j.get("ai_round"), last_day=j.get("ai_last_day"), last_days=days[-5:],
                last_logged_equity=dict(last_eq) if last_eq else None,
                price_age_min=round(max(ages)) if ages else None, bill_today=float(
                    ((j.get("ai_bill") or {}).get("by_day") or {}).get(self.today().isoformat(), 0.0)),
                outbox=len(j.get("ai_outbox") or []) + len(self._volatile),
                last_error=self.last_error or j.get("ai_last_error"), main_label=self._main_label(),
                resume_pending=bool(j.get("ai_resume_request")))
            if snap["cadence"] == "hourly":
                snap["hourly"] = self._hourly_snapshot(j)
            return snap
        finally:
            close()
