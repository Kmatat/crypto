"""The AI desk's engine (1.10.0): a second, separate practice account that the AI trades once a day.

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

Failures are loud and never replaced by rules: no key, the daily budget used, a failed call or an unusable answer mean
no new buys that day, open positions keep their stops, and the owner gets ONE message that day saying why.
"""
from __future__ import annotations

import dataclasses
import datetime as dt
import fcntl
import logging
import sqlite3
from pathlib import Path

from . import aidesk_report as rep
from . import aitrader as ai
from . import trend
from .agents import technical
from .agents.execution import PAPER_FEE, ExecutionAgent, PaperBroker
from .agents.risk import RiskManagerAgent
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
        j.set("ai_outbox", box[-ai.AI_OUTBOX_MAX:])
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
        start = {"ts": self.stamp(), "balance": balance, "limits": limits, "looks": 1 + len(siblings),
                 "avg_days": trend.params(base)[0],
                 "constants": {"stop_fraction": ai.AI_STOP_FRACTION, "min_weeks": ai.AI_VERDICT_MIN_WEEKS,
                               "min_trades": ai.AI_VERDICT_MIN_TRADES, "inactive_weeks": ai.AI_INACTIVE_WEEKS,
                               "profit_factor": ai.AI_PASS_PROFIT_FACTOR, "max_drawdown_pct": ai.AI_PASS_MAX_DRAWDOWN_PCT,
                               "daily_loss": ai.AI_DAILY_LOSS_PCT, "brake": ai.AI_BRAKE_DRAWDOWN_PCT}}
        # The ORDER matters. The floor comes first: the stop rule must never exist without it. The start record comes LAST:
        # every step above is repeatable (the floor is the same number, a message id is queued once), so a crash anywhere
        # in here only makes the next step start again, and never leaves a half-started book that has no floor and has
        # lost its long first message.
        j.set("ai_floor", round(ai.AI_STOP_FRACTION * balance, 2))
        self._queue(j, "start", rep.first_message(balance, ai.cost_range(getattr(base, "claude_model", "")), limits,
                                                  main_label=self._main_label(), looks=start["looks"],
                                                  no_key=self.main.llm is None))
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
        for r in results:
            t = r.get("trade") if isinstance(r, dict) else None
            if t:
                self._queue(j, f"exit:{t['symbol']}:{t['closed_at']}", rep.exit_message(t))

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
        self._queue(j, f"halt:{rec['n']}", rep.halt_message(equity, float(j.get("starting_balance"))))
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
        if self.decision_day() != rnd["day"]:
            return "the UTC day ended before the round was finished"
        return None

    def _round(self, book: AIBook, j: Journal, setting: str) -> None:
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
        if action == "HOLD":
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

    # ---- the numbers for the scoreboard, the verdict, /aitrader status ----
    def _marks(self, j: Journal) -> dict[str, float]:
        return {s: float(m["price"]) for s, m in (j.get("ai_marks") or {}).items() if ai._finite(m.get("price"))}

    def _stats(self, j: Journal, main_journal) -> dict:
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
            if j is None or j.get("starting_balance") is None:
                snap.update(state="on" if setting == "paper" else "never", source="setting", started=None, positions=[],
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
            return snap
        finally:
            close()
