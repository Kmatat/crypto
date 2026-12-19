"""1.11.0: the limits on the AI desk's HOURLY Claude call, and the proof that no other call changed.

The hourly call is made while the main desk's trade lock is held, so it gives up after a short stated time (90 seconds to
wait for the answer, 10 to connect, send and get a connection), is never re-sent, and may use at most 6,000 tokens. Only
that call passes the new keywords to ClaudeJSON.ask: every other caller, and the DAILY AI desk, still get the client's
120 seconds and 3 retries, 16,000 tokens and the old failure codes. These tests drive the REAL ClaudeJSON with a recording
stand-in for the service behind it and compare the exact keywords it sends."""
import inspect
import json
import re
from types import SimpleNamespace

import anthropic
import pytest

from tests import ai_helpers as H
from tests.ai_hourly import ALL_HOLD, BUY_AAA, hw, ids, letters, rnd, texts  # noqa: F401
from trader import aidesk, aitrader as ai
from trader import aidesk_report as rep
from trader.llm import FALLBACK_MODELS, PRICES_PER_MTOK, ClaudeJSON

DEAREST = max(PRICES_PER_MTOK, key=PRICES_PER_MTOK.get)       # a model of the dearest price tier, without naming one

SCHEMA = {"type": "object", "properties": {"x": {"type": "string"}}}
PLAIN = "test-model"                       # not in the price table, not a fallback model: the plain messages call
FALLBACK = sorted(FALLBACK_MODELS)[0]      # a model whose calls go through the beta call


def status_error(code):
    e = anthropic.APIStatusError.__new__(anthropic.APIStatusError)
    e.status_code, e.message = code, "refused"
    return e


def connection_error():
    e = anthropic.APIConnectionError.__new__(anthropic.APIConnectionError)
    e.message = "Connection error."
    return e


def timeout_error():
    e = anthropic.APITimeoutError.__new__(anthropic.APITimeoutError)
    e.message = "Request timed out."
    return e


class Store:
    def __init__(self):
        self.d = {}

    def get(self, key):
        return self.d.get(key)

    def set(self, key, value):
        self.d[key] = json.loads(json.dumps(value))


class Recorder:
    """The surface of the Claude client that ClaudeJSON uses, recording what it is asked: every with_options, every create."""

    def __init__(self, text='{"x": "y"}', stop="end_turn", raises=None, log=None, opts=None):
        self.text, self.stop, self.raises = text, stop, raises
        self.log = log if log is not None else []
        self.opts = opts or {}
        self.messages = SimpleNamespace(create=lambda **kw: self._create("messages", kw))
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=lambda **kw: self._create("beta", kw)))

    def with_options(self, **kw):
        self.log.append(("with_options", kw))
        return Recorder(self.text, self.stop, self.raises, self.log, kw)

    def _create(self, kind, kw):
        self.log.append((kind, dict(kw), dict(self.opts)))
        if self.raises:
            raise self.raises
        return SimpleNamespace(content=[SimpleNamespace(type="text", text=self.text, citations=[])], stop_reason=self.stop,
                               usage=SimpleNamespace(input_tokens=1600, output_tokens=300))

    @property
    def creates(self):
        return [e for e in self.log if e[0] != "with_options"]

    @property
    def withs(self):
        return [e[1] for e in self.log if e[0] == "with_options"]


def meter(model=PLAIN, budget=5.0, **client):
    store = Store()
    c = ClaudeJSON(model, "not-a-real-key", budget, store=store)
    c.client = Recorder(**client)
    return c, store


HOURLY = dict(timeout=ai.AI_CALL_TIMEOUT_S, connect_timeout=ai.AI_CALL_CONNECT_TIMEOUT_S, retries=0,
              max_tokens=ai.AI_HOURLY_MAX_TOKENS)


# ---- every other call is the 1.10.0 call ----
@pytest.mark.parametrize("model", [PLAIN, FALLBACK])
@pytest.mark.parametrize("caller", ["other", "news", "decision", "aitrader"])
def test_a_call_without_the_new_keywords_sends_exactly_the_1_10_0_request(model, caller):
    c, _ = meter(model)
    assert c.ask("sys", "prompt", SCHEMA, caller=caller) == {"x": "y"}
    (kind, sent, opts), = c.client.creates
    assert c.client.withs == [] and opts == {}                      # the client is used as it was made: no with_options at all
    assert kind == ("beta" if model in FALLBACK_MODELS else "messages")
    want = {"model": model, "max_tokens": 16000, "system": "sys", "messages": [{"role": "user", "content": "prompt"}],
            "output_config": {"effort": "medium", "format": {"type": "json_schema", "schema": SCHEMA}}}
    if model in FALLBACK_MODELS:
        want.update(betas=["server-side-fallback-2026-07-01"], fallbacks="default")
    assert sent == want


def test_research_still_waits_up_to_300_seconds_and_changes_nothing_else():
    c, _ = meter()
    out = c.research("sys", "find", caller="research")
    assert out == {"text": '{"x": "y"}', "sources": []}             # the answer is what the client sent back, with no sources
    assert c.client.withs == [{"timeout": 300}]
    assert c.client.creates[0][1]["max_tokens"] == 16000


@pytest.mark.parametrize("raises,code", [(timeout_error(), "unreachable"), (connection_error(), "unreachable"),
                                         (status_error(401), "status 401"), (status_error(529), "status 529")])
def test_a_failed_call_without_the_new_keywords_keeps_its_old_code_and_books_nothing(raises, code):
    c, store = meter(raises=raises)
    assert c.ask("sys", "prompt", SCHEMA, caller="aitrader") is None
    assert c.last_failure == code                 # a DAILY round that times out still says 'unreachable'
    assert c.calls == 0 and c._spent == 0.0 and c.by_caller == {} and "ai_spend" not in store.d


@pytest.mark.parametrize("text,stop,code", [("nope", "end_turn", "bad json"), ('{"x": "y', "max_tokens", "cut off"),
                                            ('{"x": "y"}', "refusal", "refusal")])
def test_the_other_failure_codes_are_unchanged(text, stop, code):
    c, _ = meter(text=text, stop=stop)
    assert c.ask("sys", "prompt", SCHEMA, caller="aitrader") is None and c.last_failure == code


def test_no_other_caller_in_the_desk_passes_the_new_keywords():
    import trader
    from pathlib import Path
    root = Path(trader.__file__).parent
    hits = []
    for path in root.rglob("*.py"):
        text = path.read_text()
        if re.search(r"\.ask\([^)]*\b(?:connect_timeout|retries)=", text, re.S) or "max_tokens=ai.AI_HOURLY" in text \
                or re.search(r"\bretries=0", text):
            hits.append(path.name)
    assert hits == ["aidesk.py"]
    assert inspect.getsource(aidesk.AIDesk._call_hourly).count("llm.ask(") == 1
    assert "timeout=" not in inspect.getsource(aidesk.AIDesk._ask)           # the DAILY round's call is unchanged


# ---- the hourly call ----
@pytest.mark.parametrize("model", [PLAIN, FALLBACK])
def test_the_hourly_call_waits_90_seconds_connects_in_10_never_retries_and_asks_for_at_most_6000_tokens(model):
    c, _ = meter(model)
    assert c.ask("sys", "prompt", SCHEMA, caller="aitrader", **HOURLY) == {"x": "y"}
    assert len(c.client.withs) == 1
    opts = c.client.withs[0]
    assert opts["max_retries"] == 0                              # 0 is a value, not 'unset'
    t = opts["timeout"]
    assert isinstance(t, anthropic.Timeout) and (t.read, t.connect, t.write, t.pool) == (90, 10, 10, 10)
    (_, sent, used), = c.client.creates
    assert sent["max_tokens"] == 6000 and used == opts


def test_a_plain_timeout_number_is_passed_as_it_is_and_retries_alone_changes_only_retries():
    c, _ = meter()
    c.ask("sys", "prompt", SCHEMA, timeout=45)
    assert c.client.withs == [{"timeout": 45}]
    c2, _ = meter()
    c2.ask("sys", "prompt", SCHEMA, retries=2)
    assert c2.client.withs == [{"max_retries": 2}] and c2.client.creates[0][1]["max_tokens"] == 16000


def test_the_real_client_accepts_what_the_hourly_call_hands_it():
    c = ClaudeJSON(PLAIN, "not-a-real-key", 5.0)
    d = c.client.with_options(timeout=anthropic.Timeout(90, connect=10, write=10, pool=10), max_retries=0)
    assert d.max_retries == 0 and d.timeout.read == 90 and d.timeout.connect == 10
    assert c.client.max_retries == 3 and c.client.timeout == 120      # the shared client is not touched


def test_a_hourly_call_that_runs_out_of_time_is_a_timeout_and_books_the_most_it_could_have_cost():
    """OLD assertion (1.11.0 first build): the booking was the prompt at 3 characters a token at the INPUT price only
    (want = 9000 / 3.0 / 1e6 * input price). NEW: a call that gave up may still have written (and been billed for) an answer
    of up to the whole answer limit, so it is booked at the most it could have cost, which is exactly the ceiling the AI
    desk's guard assumed before it made the call (ai.call_ceiling): the daily meter and the guard stay on the safe side."""
    c, store = meter(DEAREST, raises=timeout_error())
    system, prompt = "s" * 3000, "p" * 6000
    assert c.ask(system, prompt, SCHEMA, caller="aitrader", **HOURLY) is None
    assert c.last_failure == "timeout"
    want = ai.call_ceiling(DEAREST, len(system) + len(prompt))
    old_estimate = 9000 / 3.0 / 1e6 * PRICES_PER_MTOK[DEAREST][0]
    assert want > 5 * old_estimate                                    # the answer limit is the bigger part of the ceiling
    assert c.calls == 1 and abs(c._spent - want) < 1e-5 and abs(c.by_caller["aitrader"]["usd"] - want) < 1e-5
    assert c.by_caller["aitrader"]["calls"] == 1 and store.d["ai_spend"]["by_caller"]["aitrader"]["calls"] == 1
    assert "ai_spend_total" not in store.d              # the AI desk's calls are never part of the main desk's AI cost


def test_a_timed_out_call_never_books_more_than_the_guards_ceiling_so_the_budget_check_stays_true():
    """The guard refuses a call unless spent + ceiling <= the day's budget. If a timeout booked more than that ceiling the
    meter could pass the budget while the guard believed there was room; booking exactly the ceiling (never more) keeps it true."""
    for model in (DEAREST, PLAIN, "an-unknown-model"):
        for chars in (200, 9000, 40000):
            c, _ = meter(model, raises=timeout_error())
            assert c.ask("s" * (chars // 3), "p" * (2 * chars // 3), SCHEMA, caller="aitrader", **HOURLY) is None
            assert c._spent <= ai.call_ceiling(model, chars) + 1e-6, (model, chars)


class Blocking(Recorder):
    """A client whose request does not come back until the test lets it (the slow, trickling server of the review)."""

    def __init__(self, gate, *a, **kw):
        super().__init__(*a, **kw)
        self.gate = gate
        self.messages = SimpleNamespace(create=lambda **k: self._block("messages", k))
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=lambda **k: self._block("beta", k)))

    def with_options(self, **kw):
        self.log.append(("with_options", kw))
        other = Blocking(self.gate, self.text, self.stop, self.raises, self.log, kw)
        return other

    def _block(self, kind, kw):
        self.gate.wait(30)
        return self._create(kind, kw)


def helper_threads():
    import threading
    return [t for t in threading.enumerate() if t.name == "hourly-ai-call"]


def test_the_hourly_call_is_given_up_after_a_total_time_not_only_a_time_per_read():
    """Review finding R1-I-1: the client's limits restart whenever a byte arrives, so a connection that trickles its answer
    is never cut off by them and held the main desk's trade lock for minutes. The whole call now has a total limit of
    timeout + 3 * connect_timeout; the caller gets 'timeout', the late answer is dropped and nothing more is booked."""
    import threading
    import time
    gate = threading.Event()
    c, store = meter(DEAREST)
    c.client = Blocking(gate)
    started = time.monotonic()
    out = c.ask("sys", "prompt", SCHEMA, caller="aitrader", timeout=0.3, connect_timeout=0.05, retries=0, max_tokens=6000)
    waited = time.monotonic() - started
    assert out is None and c.last_failure == "timeout"
    assert 0.3 <= waited < 0.3 + 3 * 0.05 + 1.0          # about timeout + 3 * connect_timeout, not 'until the server is done'
    booked, calls = c._spent, c.calls
    assert calls == 1 and abs(booked - ai.call_ceiling(DEAREST, len("sys") + len("prompt"))) < 1e-5
    assert len(helper_threads()) == 1                      # the abandoned request is still waiting for its server ...
    gate.set()                                             # ... and now it gets its answer, which must change nothing
    for t in helper_threads():
        t.join(5)
    assert helper_threads() == []
    assert c._spent == booked and c.calls == calls and store.d["ai_spend"]["by_caller"]["aitrader"]["calls"] == 1
    assert c.last_failure == "timeout"


def test_a_plain_timeout_alone_is_also_a_total_limit_and_a_fast_answer_is_not_delayed():
    import time
    c, _ = meter(DEAREST)
    started = time.monotonic()
    assert c.ask("sys", "prompt", SCHEMA, caller="aitrader", **HOURLY) == {"x": "y"}
    assert time.monotonic() - started < 2 and helper_threads() == []


def test_the_daily_call_and_every_other_caller_never_use_the_helper_thread(monkeypatch):
    c, _ = meter(DEAREST)

    def refuse(*a, **k):
        raise AssertionError("the helper thread belongs to the hourly call only")
    monkeypatch.setattr(c, "_create_bounded", refuse)
    assert c.ask("sys", "prompt", SCHEMA, caller="aitrader") == {"x": "y"}
    assert c.ask("sys", "prompt", SCHEMA, caller="news") == {"x": "y"}


def test_a_trickling_server_is_cut_off_by_the_real_client_at_the_total_limit():
    """The reviewer's reproduction with the REAL anthropic client against a server on this machine's loopback interface (no
    outside network): a 200-byte answer sent a byte every 40 ms is never silent for the 0.5 s read limit, so the client's own
    limits never fire (before the fix this call lasted the whole 8 seconds); with the total limit (0.5 + 3 * 0.2 = 1.1 s) it
    is cut off."""
    import threading
    import time
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    body = json.dumps({"id": "m", "type": "message", "role": "assistant", "model": "x", "stop_reason": "end_turn",
                       "content": [{"type": "text", "text": "{}"}], "usage": {"input_tokens": 1, "output_tokens": 1}}).encode()
    stop, hits = threading.Event(), []

    class Slow(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def do_POST(self):
            self.rfile.read(int(self.headers.get("content-length", 0)))
            hits.append(1)
            self.send_response(200)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            try:
                for i in range(len(body)):
                    if stop.is_set():
                        return
                    self.wfile.write(body[i:i + 1])
                    self.wfile.flush()
                    time.sleep(0.04)
            except OSError:
                pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Slow)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        c = ClaudeJSON(PLAIN, "not-a-real-key", 5.0)
        c.client = anthropic.Anthropic(api_key="not-a-real-key", base_url=f"http://127.0.0.1:{server.server_address[1]}",
                                       max_retries=3, timeout=120)
        started = time.monotonic()
        out = c.ask("sys", "prompt", SCHEMA, caller="aitrader", timeout=0.5, connect_timeout=0.2, retries=0, max_tokens=6000)
        waited = time.monotonic() - started
        assert out is None and c.last_failure == "timeout" and len(hits) == 1      # one request: never re-sent
        assert waited < 3.0, waited                                                  # the answer needed about 8 seconds
        assert c.calls == 1 and c._spent > 0.1                                       # booked at the ceiling of the call
    finally:
        stop.set()
        for t in helper_threads():
            t.join(5)
        server.shutdown()
        server.server_close()


def test_every_other_failure_of_an_hourly_call_keeps_its_code_and_books_nothing():
    for raises, code in ((connection_error(), "unreachable"), (status_error(401), "status 401"), (status_error(529), "status 529")):
        c, _ = meter(raises=raises)
        assert c.ask("sys", "prompt", SCHEMA, caller="aitrader", **HOURLY) is None
        assert c.last_failure == code and c.calls == 0 and c._spent == 0.0


def test_an_answer_longer_than_the_hourly_ceiling_is_cut_off_and_still_billed():
    c, _ = meter(text='{"x": "y', stop="max_tokens")
    assert c.ask("sys", "prompt", SCHEMA, caller="aitrader", **HOURLY) is None
    assert c.last_failure == "cut off" and c.calls == 1 and c._spent > 0


def test_the_timeout_reason_and_the_cut_off_reason_are_in_the_owners_words():
    assert rep.failure_reason("timeout", hourly=True) == "Claude did not answer within 90 seconds, so this hour was skipped"
    assert rep.failure_reason("cut off", hourly=True) == "Claude's answer was cut off; this hour was skipped"
    assert rep.failure_reason("timeout") != rep.failure_reason("timeout", hourly=True)
    assert rep.failure_reason("unreachable") == "Claude could not be reached"       # the 1.10.0 words, unchanged


def test_the_pair_the_meter_budgets_for_this_caller_is_the_hourly_figure_and_the_other_pairs_are_unchanged():
    assert ClaudeJSON.TYPICAL_TOKENS["aitrader"] == ai.TYPICAL_TOKENS_HOURLY == (3400, 700)
    assert ai.TYPICAL_TOKENS == (3000, 700)
    assert {k: v for k, v in ClaudeJSON.TYPICAL_TOKENS.items() if k != "aitrader"} == {
        "news": (2000, 400), "decision": (1500, 300), "scout": (25000, 2000), "research": (25000, 3000), "review": (15000, 2000)}
    c, _ = meter(DEAREST)
    tin, tout = ClaudeJSON.TYPICAL_TOKENS["aitrader"]
    price_in, price_out = PRICES_PER_MTOK[DEAREST]
    assert abs(c.avg_call_cost("aitrader") - (tin / 1e6 * price_in + tout / 1e6 * price_out)) < 1e-12


# ---- the round that makes the call ----
def real_meter_for(main, **client):
    main.llm = ClaudeJSON(PLAIN, "not-a-real-key", 5.0, store=main.journal)
    main.llm.client = Recorder(**client)
    return main.llm


def test_a_whole_hourly_round_asks_with_the_limits_and_a_good_answer_is_decided(hw):
    desk, main, clock = hw.started()
    llm = real_meter_for(main, text=json.dumps(ALL_HOLD))
    clock.go("2026-12-16", 14, 3)
    desk.step()
    assert rnd(desk)["stage"] == "done" and letters(desk)[14] == "D"
    assert llm.client.withs and llm.client.withs[0]["max_retries"] == 0 and llm.client.withs[0]["timeout"].read == 90
    assert llm.client.creates[0][1]["max_tokens"] == 6000
    assert ids(desk) == ["start"] or all("fail" not in i for i in ids(desk))


def test_an_hourly_call_that_times_out_fails_the_round_loudly_once_a_day_books_the_estimate_and_never_retries(hw):
    desk, main, clock = hw.started()
    llm = real_meter_for(main, raises=timeout_error())
    clock.go("2026-12-16", 14, 3)
    desk.step()
    desk.step()
    desk.step()                                              # more checks in the same hour: still one call, no second try
    assert len(llm.client.creates) == 1 and llm.last_failure == "timeout"
    r = rnd(desk)
    assert r["stage"] == "failed" and r["kind"] == "call" and "did not answer within 90 seconds" in r["why"]
    assert letters(desk)[14] == "F"
    fails = [t for i, t in zip(ids(desk), texts(desk)) if ":fail:" in i]
    assert len(fails) == 1 and "did not answer within 90 seconds" in fails[0] and "No new buys" in fails[0]
    bill = desk._journal.get("ai_bill")
    assert bill["total"] > 0 and abs(bill["total"] - llm.by_caller["aitrader"]["usd"]) < 1e-5     # the estimate is in the AI desk's own bill
    # the next hour the call is tried again and fails again: journal only, no second message that day
    clock.go("2026-12-16", 15, 3)
    desk.step()
    assert len(llm.client.creates) == 2 and letters(desk)[15] == "F"
    assert len([i for i in ids(desk) if ":fail:" in i]) == 1
    # nothing but the shared meter reached the main journal
    keys = [r[0] for r in main.journal.db.execute("SELECT key FROM state")]
    assert not [k for k in keys if k.startswith("ai_") and k != "ai_spend"], keys
    assert "ai_spend_total" not in keys


def test_a_timeout_never_falls_back_to_rules_or_a_free_ai(hw):
    desk, main, clock = hw.started()
    real_meter_for(main, raises=timeout_error())
    free = []
    main.free_ai = SimpleNamespace(ask=lambda *a, **k: free.append(1))
    clock.go("2026-12-16", 14, 3)
    desk.step()
    assert free == [] and desk._journal.positions() == {}
    assert desk._journal.db.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 0


def test_a_run_of_timeouts_cannot_hide_spend_and_ends_at_the_ais_share_of_the_budget(hw):
    """OLD (first build): daily_budget 0.2, a timeout booked only its prompt, so 2 to 4 calls fitted in the share. NEW: a
    timeout is booked at the most it could have cost (about $0.13 at the dearest tier), so the same run is given a budget of
    $1.00 (share $0.75) and ends after about five calls: the guard stops the AI desk long before the owner's budget is passed."""
    desk, main, clock = hw.started()
    llm = real_meter_for(main, raises=timeout_error())
    llm.daily_budget = 1.0                                   # the AI desk's share is 75% of it: room for a few calls' worst case
    for hh in range(14, 22):
        clock.go("2026-12-16", hh, 3)
        desk.step()
    made = len(llm.client.creates)
    assert 4 <= made <= 6                                    # each timeout books its worst case, so the guard soon refuses the next call
    own = llm.by_caller["aitrader"]["usd"]
    assert 0 < own <= ai.AI_BUDGET_SHARE * 1.0 and own + ai.call_ceiling(PLAIN, 1000) > ai.AI_BUDGET_SHARE * 1.0 - 0.02 and llm.spent_today <= 1.0
    hours = desk._journal.get("ai_hours") or []
    assert hours[-1].get("kind") == "budget" and sum(h.get("kind") == "call" for h in hours) == made
    assert len([i for i in ids(desk) if i.endswith(":fail:budget")]) == 1        # told once that day
    assert len([i for i in ids(desk) if i.endswith(":fail:call")]) == 1
