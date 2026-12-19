"""Thin wrapper around Claude for agents that need judgement (news, scouting, final decision).

Every call returns its answer, or None on any failure so the caller can fall
back to its rule-based logic. A trading loop must never crash because an AI
call failed. Spending is estimated from each response and capped per day.

When a call returns None, `last_failure` says why in one short code ('budget', 'unreachable', 'status 401', 'refusal',
'cut off', 'bad json', and 'timeout' for the AI desk's hourly call only); it is None after a call that produced an
answer. The AI desk (trader/aidesk.py) reads it so the owner is told the real reason a round had no decision, never a
guess. No other caller needs it.

The AI desk's HOURLY round (1.11.0) is the only caller that passes the optional `timeout`, `connect_timeout`, `retries` and
`max_tokens` to ask(): it makes its call while the main desk's trade lock is held, so that one call gives up after a short
stated time and is never re-sent. Every other caller, and the AI desk's DAILY round, call ask() without them and get
exactly the behaviour of 1.10.0 (the client's 120 seconds and 3 retries, 16,000 tokens, the code 'unreachable').

That hourly call is also bounded as a whole: the client's limits are per phase (and a per-read limit restarts every time a byte
arrives, so a connection that trickles an answer one byte at a time is never cut off by it), so the request runs in a helper
thread and the caller gives up after `timeout + 3 * connect_timeout` seconds in total (120 with the AI desk's limits).
A call that gives up, by either limit, is booked at the most it could have cost (the prompt plus the whole answer limit):
what the provider bills for a request that was dropped cannot be read, and the helper thread may still finish it.
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import threading

import anthropic

log = logging.getLogger(__name__)

# Models that accept server-side refusal fallbacks ("fallbacks": "default").
FALLBACK_MODELS = {"claude-fable-5-1", "claude-opus-5-5", "claude-opus-5", "claude-sonnet-5-5"}
# Models that take the newer web search tool (dynamic filtering); others use the basic version.
DYNAMIC_SEARCH_MODELS = {"claude-fable-5-1", "claude-fable-5", "claude-opus-5-5", "claude-opus-5", "claude-opus-4-8",
                         "claude-opus-4-7", "claude-opus-4-6", "claude-sonnet-5-5", "claude-sonnet-5", "claude-sonnet-4-6"}
# USD per million tokens (input, output), used only to estimate spend for the daily cap.
PRICES_PER_MTOK = {"claude-opus-5-5": (4.0, 20.0), "claude-sonnet-5-5": (2.0, 10.0), "claude-haiku-5-5": (0.10, 0.50)}
WEB_SEARCH_USD = 0.01  # $10 per 1,000 searches

# Choices offered by the setup wizard: (model id, label, rough monthly cost with 15-min checks and up to 8 coins)
MODEL_CHOICES = [
    ("claude-opus-5-5", "Claude Opus 5.5 - best judgement", "typically $100-200/month"),
    ("claude-sonnet-5-5", "Claude Sonnet 5.5 - balanced", "typically $50-100/month"),
    ("claude-haiku-5-5", "Claude Haiku 5.5 - fastest, cheapest", "typically $5-15/month"),
]

API_ERRORS = (anthropic.RateLimitError, anthropic.APIStatusError, anthropic.APIConnectionError)


class _CallDeadline(Exception):
    """The hourly call's total time ran out (see ClaudeJSON._create_bounded)."""


class ClaudeJSON:
    def __init__(self, model: str, api_key: str, daily_budget_usd: float = 0, store=None):
        """`store` (the journal) keeps today's spend across restarts, so a restart never resets the cap."""
        self.model = model
        self.client = anthropic.Anthropic(api_key=api_key, max_retries=3, timeout=120)
        self.daily_budget = daily_budget_usd
        self.pct_daily_budget = 0.0   # set by the orchestrator from the account size (AI_BUDGET_PCT_MONTH)
        self.budget_hit = False
        self.store = store
        self._day: dt.date | None = None
        self._spent = 0.0
        self.calls = 0            # calls made in this process, and their total cost: the running average
        self.cost_sum = 0.0       # tells the head trader how many calls today's remaining budget buys
        self.by_caller: dict[str, dict] = {}   # "news" / "decision" / "scout" / ... -> {"calls", "usd"} (today)
        self.last_failure: str | None = None   # why the last ask() returned None (see the module docstring)
        saved = store.get("ai_spend") if store else None
        if saved and saved.get("date") == dt.datetime.now(dt.timezone.utc).date().isoformat():
            self._day, self._spent = dt.date.fromisoformat(saved["date"]), float(saved["usd"])
            self.by_caller = {k: dict(v) for k, v in (saved.get("by_caller") or {}).items()}

    # ---- spending ----
    def _roll_day(self) -> None:
        today = dt.datetime.now(dt.timezone.utc).date()
        if self._day != today:
            self._day, self._spent, self.budget_hit = today, 0.0, False
            self.by_caller = {k: {"calls": 0, "usd": 0.0, "avg": v.get("usd", 0) / v["calls"] if v.get("calls") else v.get("avg")}
                              for k, v in self.by_caller.items()}  # today's counts restart; yesterday's average is kept

    def _save(self) -> None:
        if self.store:
            self.store.set("ai_spend", {"date": self._day.isoformat(), "usd": round(self._spent, 6),
                                        "by_caller": self.by_caller})

    @property
    def spent_today(self) -> float:
        self._roll_day()
        return self._spent

    # (input, output) tokens of a typical call, used until the day's own averages exist; measured on 2026-10-25 from
    # real prompts (a buy/sell question is about 1,300 tokens in and 150 out). "aitrader" is the AI desk's call: 1.10.0
    # made one a day (about 2,000 tokens of numbers in for 8 coins, budgeted at 3,000, and 700 out), 1.11.0 lets a NEW
    # experiment make one every hour, so the entry is the hourly figure: 3,400 tokens in (8 coins, with the hourly numbers
    # and the open positions) and 700 out (a short reason per coin). At the desk's default price table ($4 in / $20 out per
    # million tokens) one call is about $0.03; 24 a day are about $0.4 to $0.9 a day for 3 to 12 coins (README, "The AI
    # desk"); the hourly answer is capped at 6,000 tokens, so one call costs at most about $0.14. An estimate: the real
    # figure is in /aitrader status and /aibudget. (tests/test_ai_trader_hourly_costs.py checks this pair against
    # aitrader.TYPICAL_TOKENS_HOURLY and the daily figure TYPICAL_TOKENS = (3000, 700) against the size of the real
    # prompts.)
    TYPICAL_TOKENS = {"news": (2000, 400), "decision": (1500, 300), "scout": (25000, 2000), "research": (25000, 3000),
                      "review": (15000, 2000), "aitrader": (3400, 700)}

    def avg_call_cost(self, caller: str | None = None) -> float:
        """Average cost of one call: for one caller (today, else its last known average, else a price-table estimate
        from its typical size), or over every call this process made."""
        price_in, price_out = PRICES_PER_MTOK.get(self.model, PRICES_PER_MTOK["claude-opus-5-5"])
        if caller is None:
            if self.calls:
                return self.cost_sum / self.calls
            return 6000 / 1e6 * price_in + 400 / 1e6 * price_out
        c = self.by_caller.get(caller) or {}
        if c.get("calls"):
            return c["usd"] / c["calls"]
        if c.get("avg"):
            return c["avg"]
        tin, tout = self.TYPICAL_TOKENS.get(caller, (6000, 400))
        return tin / 1e6 * price_in + tout / 1e6 * price_out

    def effective_daily_budget(self) -> float:
        """The flat daily cap, or the percentage-of-account cap, whichever is lower."""
        caps = [c for c in (self.daily_budget, self.pct_daily_budget) if c]
        return min(caps) if caps else 0.0

    def _allowed(self) -> bool:
        self._roll_day()
        budget = self.effective_daily_budget()
        if budget and self._spent >= budget:
            if not self.budget_hit:
                log.warning("Claude daily budget $%.2f reached - using rule-based logic until tomorrow (UTC)", budget)
            self.budget_hit = True
            return False
        return True

    def _track(self, resp, caller: str = "other") -> None:
        price_in, price_out = PRICES_PER_MTOK.get(self.model, PRICES_PER_MTOK["claude-opus-5-5"])
        u = resp.usage
        tokens_in = ((u.input_tokens or 0) + 1.25 * (getattr(u, "cache_creation_input_tokens", 0) or 0)
                     + 0.1 * (getattr(u, "cache_read_input_tokens", 0) or 0))
        stu = getattr(u, "server_tool_use", None)
        searches = (stu.get("web_search_requests") if isinstance(stu, dict)
                    else getattr(stu, "web_search_requests", 0)) or 0
        self._roll_day()
        cost = tokens_in / 1e6 * price_in + (u.output_tokens or 0) / 1e6 * price_out + searches * WEB_SEARCH_USD
        self.calls += 1
        self.cost_sum += cost
        c = self.by_caller.setdefault(caller, {"calls": 0, "usd": 0.0})
        c["calls"] = c.get("calls", 0) + 1
        c["usd"] = round(c.get("usd", 0.0) + cost, 6)
        self._spent += cost
        self._save()
        # "ai_spend_total" is what Claude cost the MAIN desk (the goals, the notebook and the scorecard weigh it against
        # the main desk's profit). The AI desk's calls count in the daily meter above (they share the daily budget and
        # show in /aibudget) but not in that total: the AI desk keeps its own bill in its own journal and sets it
        # against its own account.
        if self.store and caller != "aitrader":
            self.store.set("ai_spend_total", round((self.store.get("ai_spend_total") or 0) + cost, 6))

    def _create(self, timeout: float | None = None, max_retries: int | None = None, **params):
        # `timeout` and `max_retries` change the client only when they are given: `research` passes a timeout, the AI desk's
        # hourly call passes both, every other call passes neither and uses the client as it was made.
        opts = {}
        if timeout:
            opts["timeout"] = timeout
        if max_retries is not None:
            opts["max_retries"] = max_retries
        client = self.client.with_options(**opts) if opts else self.client
        if self.model in FALLBACK_MODELS:
            # If a safety classifier declines, re-run on Anthropic's recommended fallback model.
            return client.beta.messages.create(**params, betas=["server-side-fallback-2026-07-01"], fallbacks="default")
        return client.messages.create(**params)

    @staticmethod
    def _failure_code(e: Exception) -> str:
        """The short reason for a failed call: the HTTP status (a revoked or unfunded key is 401/402/403, a busy service
        429 or 5xx) or 'unreachable'."""
        status = getattr(e, "status_code", None)
        return f"status {status}" if isinstance(e, anthropic.APIStatusError) and status else "unreachable"

    @staticmethod
    def _log_error(e: Exception) -> None:
        if isinstance(e, anthropic.RateLimitError):
            log.warning("Claude rate limited - using rule-based fallback")
        elif isinstance(e, anthropic.APIStatusError):
            log.warning("Claude API error %s: %s", e.status_code, e.message)
        else:
            log.warning("Claude unreachable - using rule-based fallback")

    # ---- calls ----
    def _book_ceiling(self, system: str, prompt: str, caller: str, max_tokens: int) -> float:
        """A call that gave up returns no usage, so nothing was metered, yet the request may have been read and an answer
        written and billed (a dropped request is not known to be free, and the helper thread may still finish it). Book the
        MOST it could have cost, which is what the AI desk's guard assumed before it started the call: the prompt at 2.5
        characters a token (a pessimistic reading, aitrader.call_ceiling's) at the input price, plus the whole answer limit at
        the output price. A run of timeouts therefore cannot hide spend: the daily budget's meter and the guard stay on the
        safe side. Not part of `ai_spend_total`, like every AI desk call. Returns the amount booked."""
        price_in, price_out = PRICES_PER_MTOK.get(self.model) or max(PRICES_PER_MTOK.values())   # the dearest row for an unknown model
        cost = (int((len(system) + len(prompt)) / 2.5) + 1) / 1e6 * price_in + max_tokens / 1e6 * price_out
        self._roll_day()
        self.calls += 1
        self.cost_sum += cost
        c = self.by_caller.setdefault(caller, {"calls": 0, "usd": 0.0})
        c["calls"] = c.get("calls", 0) + 1
        c["usd"] = round(c.get("usd", 0.0) + cost, 6)
        self._spent += cost
        self._save()
        return cost

    def _create_bounded(self, deadline: float, **kw):
        """`_create` in a helper thread, waited for at most `deadline` seconds in TOTAL. The helper only makes the request and
        keeps what came back; it touches no meter, no store and no field of this object, so an answer that arrives after the
        caller gave up is simply dropped. Raises what the request raised, or _CallDeadline when the time is up (the helper
        is a daemon thread and ends by itself when its connection does)."""
        box: dict = {}

        def run() -> None:
            try:
                box["resp"] = self._create(**kw)
            except BaseException as e:  # noqa: BLE001 - handed to the caller below, never raised inside the thread
                box["err"] = e

        worker = threading.Thread(target=run, name="hourly-ai-call", daemon=True)
        worker.start()
        worker.join(deadline)
        if worker.is_alive():
            log.warning("Claude hourly call gave up after %.0f seconds in total", deadline)
            raise _CallDeadline(f"no answer within {deadline:g} seconds")
        if "err" in box:
            raise box["err"]
        return box["resp"]

    def ask(self, system: str, prompt: str, schema: dict, effort: str = "medium", caller: str = "other",
            timeout: float | None = None, connect_timeout: float | None = None, retries: int | None = None,
            max_tokens: int | None = None) -> dict | None:
        """One question, answered as JSON matching `schema`. None when there is no answer; `last_failure` says why.

        `timeout`, `connect_timeout`, `retries` and `max_tokens` are for the AI desk's hourly call only (see the module
        docstring). With `timeout` the call waits at most that many seconds for the answer (and `connect_timeout` seconds to
        connect, send and get a connection), with `retries` 0 it is never re-sent, with `max_tokens` the answer is cut at that
        size; the whole call is also given up after `timeout + 3 * connect_timeout` seconds, however the answer arrives. A call
        that runs out of time, by either limit, is the failure 'timeout' and is booked at the most it could have cost (see
        _book_ceiling). Without them every line below behaves exactly as in 1.10.0."""
        self.last_failure = None
        if not self._allowed():
            self.last_failure = "budget"
            return None
        hourly = timeout is not None
        limits = {}
        if hourly:
            limits["timeout"] = (anthropic.Timeout(timeout, connect=connect_timeout, write=connect_timeout, pool=connect_timeout)
                                 if connect_timeout else timeout)
        if retries is not None:
            limits["max_retries"] = retries
        size = max_tokens if max_tokens is not None else 16000
        request = dict(**limits, model=self.model, max_tokens=size, system=system,
                       messages=[{"role": "user", "content": prompt}],
                       output_config={"effort": effort, "format": {"type": "json_schema", "schema": schema}})
        try:
            resp = self._create_bounded(timeout + 3 * (connect_timeout or 0), **request) if hourly else self._create(**request)
        except _CallDeadline:
            self.last_failure = "timeout"
            self._book_ceiling(system, prompt, caller, size)
            return None
        except API_ERRORS as e:
            self._log_error(e)
            self.last_failure = self._failure_code(e)
            if hourly and isinstance(e, anthropic.APITimeoutError):
                self.last_failure = "timeout"
                self._book_ceiling(system, prompt, caller, size)
            return None
        self._track(resp, caller)
        if resp.stop_reason in ("refusal", "max_tokens"):
            log.warning("Claude stopped with %s - using rule-based fallback", resp.stop_reason)
            self.last_failure = "refusal" if resp.stop_reason == "refusal" else "cut off"
            return None
        text = next((b.text for b in resp.content if b.type == "text"), None)
        try:
            answer = json.loads(text) if text else None
        except json.JSONDecodeError:
            answer = None
        if answer is None:
            self.last_failure = "bad json"
        return answer

    def research(self, system: str, prompt: str, max_searches: int = 5, effort: str = "medium",
                 caller: str = "research") -> dict | None:
        """Let Claude search the web; returns {"text": notes, "sources": [urls]}."""
        if not self._allowed():
            return None
        tool_type = "web_search_20260209" if self.model in DYNAMIC_SEARCH_MODELS else "web_search_20250305"
        tools = [{"type": tool_type, "name": "web_search", "max_uses": max_searches}]
        messages: list = [{"role": "user", "content": prompt}]
        assistant: list = []
        texts, sources = [], []
        resp = None
        for _ in range(4):  # first request + up to 3 continuations of a long search turn
            if not self._allowed():
                break
            try:
                resp = self._create(timeout=300, model=self.model, max_tokens=16000, system=system,
                                    messages=messages, tools=tools, output_config={"effort": effort})
            except API_ERRORS as e:
                self._log_error(e)
                break
            self._track(resp, caller)
            for b in resp.content:
                if b.type == "text":
                    texts.append(b.text)
                    for c in getattr(b, "citations", None) or []:
                        url = getattr(c, "url", None)
                        if url and url not in sources:
                            sources.append(url)
            if resp.stop_reason != "pause_turn":
                break
            # The server paused a long search loop: send the turn back and it resumes where it stopped.
            assistant += list(resp.content)
            messages = [{"role": "user", "content": prompt}, {"role": "assistant", "content": assistant}]
        if resp is not None and resp.stop_reason == "refusal":
            log.warning("Claude declined the research request - using market data only")
            return None
        text = "".join(texts).strip()
        return {"text": text, "sources": sources[:5]} if text else None
