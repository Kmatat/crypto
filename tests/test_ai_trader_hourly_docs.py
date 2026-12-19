"""1.11.0: the owner's documents say what the hourly AI desk does, and every number in them is the code's.

The owner is not a developer, so the README section, the CHANGELOG entry and the example settings file are the contract in
plain words. These tests tie them to the code: every pre-registered constant (`ai.HOURLY_CONSTANTS`), the cost figures
(computed from the desk's own price table with `ai.cost_range_hourly`, never typed here), the re-buy wait's arithmetic,
the message limits, the call limits and the no-skill sentence must appear in the README section AND in the 1.11.0 entry.
A second group changes one number in the document text and demands that the pin then fails, so a pin that would pass
whatever the sentence said is found at once (the reviewer's mutation test, as for 1.10.0).

Also pinned: the first paragraph of both documents says what changes by default and what does not (and that the owner's
request is NOT applied to a running daily experiment), the 1.10.0 entry of the CHANGELOG is the one that was released, and
the new text names no model and no person."""
import hashlib
import re
import types
from pathlib import Path

import pytest
from dotenv import dotenv_values

import trader
from trader import aidesk as aidesk_mod
from trader import aidesk_report as rep
from trader import aitrader as ai
from trader.config import Settings

ROOT = Path(__file__).resolve().parent.parent
README = (ROOT / "README.md").read_text()
CHANGELOG = (ROOT / "CHANGELOG.md").read_text()
ENV_EXAMPLE = (ROOT / ".env.example").read_text()
HEADING = "## The AI desk: an AI that trades paper money"
FAMILIES = "|".join(["op" + "us", "son" + "net", "hai" + "ku", "fa" + "ble", "ge" + "mini"])
MODEL = re.compile("clau" + r"de-[a-z0-9.-]+|\b(?:" + FAMILIES + r")\b|\bg" + "pt-?" + r"\d", re.I)
PERSONAL = re.compile(r"[\w.+-]+@[\w-]+\.[a-z]{2,}|/home/|/root/|/tmp/|\bC:\\\\|chat[_ ]?id\s*[:=]\s*\d{4,}", re.I)
DOCS = ["readme", "changelog"]
KINDS = ("nokey", "budget", "call", "answer", "data", "internal", "gap")     # the kinds of problem the hourly desk tells once a day


def flat(text: str) -> str:
    return re.sub(r"\s+", " ", text)


def section() -> str:
    start = README.index(HEADING)
    return README[start:README.index("\n## ", start + 10)]


def entry() -> str:
    start = CHANGELOG.index("## 1.11.0 - ")
    return CHANGELOG[start:CHANGELOG.index("\n## ", start + 10)]


def doc_text(doc: str) -> str:
    return section() if doc == "readme" else entry()


def fmt(value) -> str:
    """How a constant is written in the documents: thousands with a comma, a pair as 'in / out', a fraction as it is."""
    if isinstance(value, tuple):
        return " / ".join(f"{x:,}" for x in value)
    if isinstance(value, float):
        return f"{value:g}"
    return f"{value:,}"


def env_block() -> str:
    """The AI desk's block of the example file (the rest of the file names models on purpose)."""
    start = ENV_EXAMPLE.index("# ---- The AI desk")
    return ENV_EXAMPLE[start:ENV_EXAMPLE.index("# ---- Strategy laboratory", start)]


def tiers():
    """[(label, model)] for the dearest, the middle and the cheapest tier of the desk's price table, without naming a model."""
    by_price = {}
    for model, price in ai.PRICES_PER_MTOK.items():
        by_price.setdefault(price, model)
    prices = sorted(by_price, reverse=True)
    return [("Dearest (the default)", by_price[prices[0]]), ("Middle", by_price[prices[1]]), ("Cheapest", by_price[prices[-1]])]


def cost_rows():
    out = []
    for label, model in tiers():
        for coins in (3, 12):
            c = ai.cost_range_hourly(model, coins)
            out.append(f"| {label} | {coins} | ${c.low:.2f} | ${c.typical:.2f} | ${c.busy:.2f} | ${c.ceiling:.2f} | ${c.typical * 30:.2f} |")
    return out


# ---- the first paragraph says what changes by default ----
def test_the_version_is_the_one_the_changelog_leads_with():
    assert trader.__version__ == "1.11.0"
    assert re.match(r"## 1\.11\.0 - 2026-12-18\n", entry())


def first_paragraph(doc: str) -> str:
    body = doc_text(doc).split("\n", 2)[2].lstrip()      # after the heading
    return flat(body.split("\n\n")[0])


@pytest.mark.parametrize("doc", DOCS)
def test_the_first_paragraph_says_what_changes_by_default_and_that_a_running_daily_experiment_keeps_its_rhythm(doc):
    first = first_paragraph(doc)
    if doc == "changelog":
        assert first.startswith("Nothing changes for the main desk, and nothing changes while the AI desk is off")
        assert "AI_TRADER=off" in first and "1.10.0" in first
    else:
        assert first.startswith("**What 1.11.0 changes, in one paragraph.** Nothing changes for your main desk")
        assert "off by default" in first
    for needle in ("**new**", "once an hour", "AI_TRADER_CADENCE=hourly", "once a day", "`daily` keeps the old"):
        assert needle in first, needle
    assert "already running" in first and "stays daily" in first
    assert "**not** applied to a running daily experiment" in first, "the owner must be told his request does not reach a running experiment"
    if doc == "readme":
        assert "**not** by itself a way to make more money" in first
    else:
        assert "is not, by itself, a way to make more money" in flat(entry())


@pytest.mark.parametrize("doc", DOCS)
def test_the_documents_say_how_to_start_a_new_experiment(doc):
    text = flat(doc_text(doc))
    assert "desk stop" in text and "ai_desk-old.db" in text and "voids the pass mark" in text
    assert "desk reset" in text


def test_the_readme_section_is_still_once_and_before_the_measuring_chapter():
    assert README.count(HEADING) == 1
    assert README.index(HEADING) < README.index("## Measuring the strategy before trusting it")


def test_the_1_10_0_entry_of_the_changelog_is_the_one_that_was_released():
    """The 1.10.0 entry is history: 1.11.0 added a new entry above it and did not rewrite it."""
    start = CHANGELOG.index("## 1.10.0 - ")
    old = CHANGELOG[start:CHANGELOG.index("\n## ", start + 10)]
    assert hashlib.sha256(old.encode()).hexdigest() == "5519ede957aeb5701eaca56fce4e1ae0b4d583d02a9f96a49bd06ae1c5d7f9d1"


# ---- every pre-registered constant, in the README table and in the changelog list ----
def constants_pin(text: str, doc: str) -> None:
    t = flat(text)
    for name, value in ai.HOURLY_CONSTANTS.items():
        if doc == "readme":
            assert re.search(rf"\| `{name}` \| {re.escape(fmt(value))} \|", t), f"{name} = {fmt(value)} is not in the README table"
        else:
            assert f"`{name}` = {fmt(value)}:" in t, f"{name} = {fmt(value)} is not in the CHANGELOG list"


@pytest.mark.parametrize("doc", DOCS)
def test_every_constant_of_the_hourly_rhythm_is_in_the_document_with_the_codes_value(doc):
    constants_pin(doc_text(doc), doc)


def test_the_constants_table_lists_nothing_the_code_does_not_have():
    names = set(re.findall(r"^\| `([A-Z_0-9]+)` \|", section(), re.M))
    assert names == set(ai.HOURLY_CONSTANTS)
    listed = set(re.findall(r"^\s+- `([A-Z_0-9]+)` = ", entry(), re.M))
    assert listed == set(ai.HOURLY_CONSTANTS)


@pytest.mark.parametrize("doc", DOCS)
@pytest.mark.parametrize("name", sorted(ai.HOURLY_CONSTANTS))
def test_the_constant_pins_bite_when_one_value_is_changed(doc, name):
    """Change ONE constant's value in the document text: the pin must fail (a bare number elsewhere must not satisfy it)."""
    original = flat(doc_text(doc))
    value = fmt(ai.HOURLY_CONSTANTS[name])
    if doc == "readme":
        row = re.search(rf"\| `{name}` \| {re.escape(value)} \|", original)
        assert row, name
        mutated = original[:row.start()] + f"| `{name}` | 999,999 |" + original[row.end():]
    else:
        mutated = original.replace(f"`{name}` = {value}:", f"`{name}` = 999,999:")
    assert mutated != original
    with pytest.raises(AssertionError):
        constants_pin(mutated, doc)


# ---- the no-skill sentence, verbatim ----
@pytest.mark.parametrize("doc", DOCS)
def test_the_hourly_caveat_is_the_one_the_code_prints_next_to_a_pass(doc):
    assert flat(ai.PASS_CAVEAT_HOURLY) in flat(doc_text(doc))


@pytest.mark.parametrize("doc", DOCS)
def test_the_caveat_pin_bites_when_one_word_is_changed(doc):
    original = flat(doc_text(doc))
    mutated = original.replace("one in fifty to one in twenty with about 100", "one in forty to one in twenty with about 100")
    assert mutated != original
    assert flat(ai.PASS_CAVEAT_HOURLY) not in mutated


def test_the_caveat_says_the_bill_is_typical_and_can_be_higher():
    """Review R2-F4: the sentence gave the typical day's bill as if it were the bill. It says 'typically' and that a busy day can
    cost more, up to the AI desk's share of the daily Claude budget (a setting, so no figure typed here that the owner's own
    budget could make wrong)."""
    caveat = flat(ai.PASS_CAVEAT_HOURLY)
    assert "typically about 0.7% to 1.5%" in caveat and "more on busy days" in caveat and "share of your daily Claude budget" in caveat
    assert "2.5%" not in caveat


def test_the_caveat_numbers_agree_with_the_bill_it_mentions():
    """'about 0.7% to 1.5% of the account over 12 weeks on the dearest tier' is the bill of 3 and of 12 coins."""
    model = tiers()[0][1]
    shares = [ai.cost_range_hourly(model, coins).typical * 84 / ai.AI_BALANCE_DEFAULT * 100 for coins in (3, 12)]
    assert f"{shares[0]:.1f}% to {shares[1]:.1f}%" in ai.PASS_CAVEAT_HOURLY


# ---- the cost figures ----
def cost_pin(text: str) -> None:
    t = flat(text)
    for row in cost_rows():
        assert row in t, row
    model = Settings().claude_model
    assert ai.price_for(model) == ai.price_for(tiers()[0][1]), "the default model is the dearest tier, as the documents say"
    c3, c12 = ai.cost_range_hourly(model, 3), ai.cost_range_hourly(model, 12)
    assert f"about ${c3.typical * 84:.2f} for 3 coins ({c3.typical * 84 / 50:.2f}% of a $5,000 account)" in t
    assert f"${c12.typical * 84:.2f} for 12 coins ({c12.typical * 84 / 50:.2f}%)" in t


@pytest.mark.parametrize("doc", DOCS)
def test_the_hourly_cost_tables_are_the_ones_the_code_computes(doc):
    cost_pin(doc_text(doc))


@pytest.mark.parametrize("doc", DOCS)
@pytest.mark.parametrize("what", ["typical day of the first row", "dearest day of the last row", "bill of 12 coins", "month of the middle tier"])
def test_the_cost_pins_bite_when_one_figure_is_changed(doc, what):
    original = flat(doc_text(doc))
    rows = cost_rows()
    c12 = ai.cost_range_hourly(Settings().claude_model, 12)
    if what.startswith("typical day"):
        first = rows[0].split(" | ")
        mutated = original.replace(rows[0], " | ".join(first[:3] + ["$9.99"] + first[4:]))
    elif what.startswith("dearest day"):
        parts = rows[-1].split(" | ")
        mutated = original.replace(rows[-1], " | ".join(parts[:5] + ["$9.99"] + parts[6:]))
    elif what.startswith("month"):
        parts = rows[2].split(" | ")
        mutated = original.replace(rows[2], " | ".join(parts[:6] + ["$99.99 |"]))
    else:
        mutated = original.replace(f"${c12.typical * 84:.2f} for 12 coins", "$7.77 for 12 coins")
    assert mutated != original, what
    with pytest.raises(AssertionError):
        cost_pin(mutated)


@pytest.mark.parametrize("doc", DOCS)
def test_the_daily_rhythm_keeps_its_figures_and_the_documents_name_the_levers(doc):
    text = flat(doc_text(doc))
    daily = ai.cost_range(Settings().claude_model)
    assert f"${daily.low:.2f}-${daily.busy:.2f}" in text and f"about ${daily.typical:.2f}" in text and f"about ${daily.ceiling:.2f}" in text
    for lever in ("AI_TRADER_CADENCE=daily", "CLAUDE_MODEL", "SYMBOLS"):
        assert lever in text, lever


@pytest.mark.parametrize("doc", DOCS)
def test_the_budget_example_is_arithmetic_the_code_agrees_with(doc):
    """'With a budget of $2.00 the AI desk may use $1.50, which a busy day with 3 coins ($1.79) would pass'."""
    text = flat(doc_text(doc))
    c3 = ai.cost_range_hourly(Settings().claude_model, 3)
    share = 2.0 * ai.AI_BUDGET_SHARE
    assert c3.busy > share > c3.typical, "the example only holds while a busy day passes the share and a typical one does not"
    assert f"${2.0:.2f}" in text and f"${share:.2f}" in text and f"${c3.busy:.2f}" in text
    assert f"**{ai.AI_BUDGET_SHARE:.0%}**" in text


@pytest.mark.parametrize("doc", DOCS)
def test_the_documents_say_the_ai_desk_can_never_spend_past_the_budget_by_the_desks_own_meter(doc):
    text = flat(doc_text(doc))
    assert "never spend past your daily Claude budget" in text and "by the desk's own meter" in text and "timed-out call" in text
    assert "most that call could cost still fits" in text


# ---- the re-buy wait: the arithmetic of the documents ----
@pytest.mark.parametrize("doc", DOCS)
def test_the_rebuy_wait_arithmetic_in_the_documents_is_the_codes(doc):
    text = flat(doc_text(doc))
    hours = ai.AI_REBUY_COOLDOWN_HOURS
    per_trip = ai.AI_ROUND_TRIP_COST * 0.10 * 100                    # of the account, at a cap of 10% in one coin
    trips = ai.AI_ROUNDS_PER_DAY * 3 // 2                             # every coin bought and sold in turn, with 3 coins
    cycle = hours + 1                                                 # a buy, one hour held, then the wait
    worst3 = 3 * (ai.AI_ROUNDS_PER_DAY / cycle) * per_trip
    worst12 = 12 * (ai.AI_ROUNDS_PER_DAY / cycle) * per_trip
    assert f"{per_trip:.2f}% of the account" in text
    assert f"{trips} round trips a day with 3 coins" in text
    assert f"{trips * per_trip:.1f}% of the account a day" in text
    assert f"every {cycle} hours" in text
    assert f"{worst3:.2f}% of the account a day" in text and f"{worst3 * 30:.1f}% a month" in text
    assert f"{worst12:.2f}% a day" in text
    assert f"{hours} hours" in text and "AI_REBUY_COOLDOWN_HOURS" in text


def test_the_rebuy_wait_arithmetic_pin_bites():
    text = flat(section())
    mutated = text.replace("about 36 round trips a day with 3 coins", "about 30 round trips a day with 3 coins")
    assert mutated != text and f"{ai.AI_ROUNDS_PER_DAY * 3 // 2} round trips a day with 3 coins" not in mutated


# ---- messages, decided days, timing, load ----
@pytest.mark.parametrize("doc", DOCS)
def test_the_message_limits_are_the_codes(doc):
    text = flat(doc_text(doc))
    # the trade messages, the note that they ran out (loud since the first review: R3-F3), one per kind of problem, an error, a halt
    loud = ai.AI_TRADE_MESSAGES_PER_DAY + 1 + len(KINDS) + 2
    assert f"{ai.AI_TRADE_MESSAGES_PER_DAY}** trade messages a" in text or f"{ai.AI_TRADE_MESSAGES_PER_DAY} trade messages a" in text
    assert f"{len(KINDS)} kinds" in text and f"at most {loud} in a UTC day" in text and "one internal-error message" in text
    assert f"holds at most {ai.AI_OUTBOX_HARD_MAX}" in text
    assert "one-off messages" in text and "never 24" in text
    # the outbox facts (review R3-F2): what is dropped first, what is kept, and no promise that none is ever lost
    assert f"above {ai.AI_OUTBOX_MAX} the oldest quiet summaries are dropped first" in text
    assert f"kept up to {ai.AI_OUTBOX_HARD_MAX}" in text and "one notice that says how many were not delivered" in text
    assert "so none is lost" not in text and "rather than not at all" not in text
    assert '"Trades today" in `/aitrader status`' in text and "a stop-out after it reaches you only there" in text


def test_every_kind_of_problem_the_documents_count_exists_in_the_engine():
    source = Path(aidesk_mod.__file__).read_text()
    for kind in KINDS:
        assert f'"{kind}"' in source, kind


def test_the_messages_the_engine_can_queue_are_the_ones_the_documents_count():
    """The 18 a day is a count of the engine's message ids. A new kind of message added to the engine must be added to this
    list, and so to the count in the README and the CHANGELOG, or this test fails."""
    source = Path(aidesk_mod.__file__).read_text()
    queued = sorted(set(re.findall(r"self\._queue\(j, ([^,]+),", source)))
    assert queued == sorted([
        'f"{self.decision_day()}:error"',            # an internal error: loud, once a decision day
        '"start"',                                   # the first message: once per experiment
        "mid",                                       # trade messages (capped at 8 a day), the quiet summary and the cap note
        'f"halt:{rec[\'n\']}"',                      # a halt
        'f"resume:{len(resumes)}"',                  # a resume: only on the owner's command
        'f"{rnd[\'day\']}:fail"',                    # the daily rhythm's failed day
        'f"{rnd[\'day\']}:round"',                   # the daily rhythm's round message
        '"verdict"',                                 # the verdict: once per experiment
        'f"{self.today().isoformat()}:fail:gap"',    # hours not run: once a day
        'f"{today}:trade-cap"',                      # the note (with a sound) that the cap was reached
        'f"{rnd[\'day\']}:fail:{kind}"',             # a kind of problem: once a day each
    ])


@pytest.mark.parametrize("doc", DOCS)
def test_the_decided_day_rule_and_the_earliest_verdict_are_the_codes(doc):
    text = flat(doc_text(doc))
    assert f"at least {ai.AI_DECIDED_DAY_MIN_ROUNDS} of its {ai.AI_ROUNDS_PER_DAY} rounds were decided" in text
    assert f"{ai.AI_VERDICT_MIN_DAYS + 1} days after the start date" in text
    assert f"{ai.AI_MIN_DECIDED_SHARE * 100:.0f}% of the days" in text


@pytest.mark.parametrize("doc", DOCS)
def test_the_call_limits_are_the_codes_and_the_worst_case_is_under_three_minutes(doc):
    text = flat(doc_text(doc))
    longest = ai.AI_HOURLY_GATHER_SECONDS + 3 * ai.AI_CALL_CONNECT_TIMEOUT_S + ai.AI_CALL_TIMEOUT_S
    assert longest < 180, "the documents say under about 3 minutes: the limits must add up to that"
    assert f"{ai.AI_CALL_TIMEOUT_S} seconds" in text and f"{ai.AI_CALL_CONNECT_TIMEOUT_S} seconds" in text
    assert f"{ai.AI_HOURLY_MAX_TOKENS:,} tokens" in text and f"{ai.AI_HOURLY_GATHER_SECONDS} seconds" in text
    assert f"{ai.AI_HOURLY_LAST_START_MINUTE} minutes past" in text and f"{ai.AI_HOURLY_READY_WAIT_MINUTES} minutes" in text
    assert "under about 3 minutes" in text and "about 8 minutes" in text
    # review R1-I-1 and R1-I-2 (was: "estimate of its input cost" in text, which described a booking that was too low)
    total = ai.AI_CALL_TIMEOUT_S + 3 * ai.AI_CALL_CONNECT_TIMEOUT_S
    assert f"after {total} seconds in all" in text and "a few bytes at a time" in text
    model = Settings().claude_model
    low, high = ai.call_range(model, 3).ceiling, ai.call_range(model, 12).ceiling
    assert "booked at the most it could have cost" in text and f"{ai.AI_HOURLY_MAX_TOKENS:,}-token answer limit" in text
    assert f"about ${low:.2f} to ${high:.2f} a call" in text
    calls = round(ai.AI_BUDGET_SHARE * 2.0 / low)
    assert calls == round(ai.AI_BUDGET_SHARE * 2.0 / high) and f"in about {calls} calls" in text
    assert "estimate of its input cost" not in text and "a little higher than shown" not in text


@pytest.mark.parametrize("doc", DOCS)
def test_the_documents_state_the_request_load_and_that_no_host_is_new(doc):
    text = flat(doc_text(doc))
    assert "two sets of" in text and "candles per coin an hour" in text and "about 24" in text and "downloads an hour" in text


@pytest.mark.parametrize("doc", DOCS)
def test_the_documents_say_what_the_hourly_ai_sees_and_does_not_see(doc):
    text = flat(doc_text(doc))
    assert "no news" in text.lower() and f"{ai.AI_HOURLY_MAX_COINS} coins" in text
    for number in ("1, 4, 12, 24 and 72 hours", "24-, 50- and 200-hour averages", "re-buy wait"):
        assert number in text, number
    assert "none of its own earlier words" in text


@pytest.mark.parametrize("doc", DOCS)
def test_the_documents_say_the_honest_things(doc):
    text = flat(doc_text(doc))
    assert "not a promise of profit" in text
    assert "evidence, not proof" in text
    assert "never falls back to rules" in text
    assert "no catch-up" in text or "never caught up" in text
    assert "missed" in text and "expired" in text


# ---- what the first review found missing or wrong in the words (R2-F5, R2-F6, R2-F7, R3-F4, R3-F9, R3-F11, R3-F13, R3-F14) ----
def review_pins(text: str) -> None:
    t = flat(text)
    hours = ai.AI_REBUY_COOLDOWN_HOURS
    base, per_coin = ai.HOURLY_TOKENS_IN
    assert f"about {round(ai.hourly_tokens_in(3), -2):,} tokens in for 3 coins and about {round(ai.hourly_tokens_in(12), -2):,} for 12" in t
    assert f"{base:,} plus {per_coin} per coin" in t and "2.5" in t and "3 characters a token" in t and "has not been measured on a real bill yet" in t
    assert f"{hours} hours run from the time of the stop itself, so a stop found late has less of the wait left" in t
    assert f"about {hours} to {hours + 1} hours" in t and "from the sale, not from your resume" in t
    assert "not against a main desk that spends late" in t
    assert "today's so far is in `/aitrader status`" in t and "yesterday's" in t
    assert "plain note" in t and "information sign, not a settings problem" in t
    assert "(U)" not in t, "the V/C/U labels are for reports, not for the owner's words"
    assert "about every 2 minutes" in t and "not a second Claude call" in t     # review R2-F5: the 120 second look-again of the wake-up


@pytest.mark.parametrize("doc", DOCS)
def test_the_documents_carry_what_the_review_found_missing(doc):
    review_pins(doc_text(doc))


@pytest.mark.parametrize("doc", DOCS)
@pytest.mark.parametrize("old,new", [("about 4,200 for 12", "about 9,999 for 12"), ("less of the wait left", "more of the wait left"),
                                     ("from the sale, not from your resume", "from your resume"),
                                     ("not against a main desk that spends late", "also against a main desk that spends late"),
                                     ("plain note", "warning")])
def test_the_review_pins_bite_when_a_sentence_is_changed(doc, old, new):
    original = doc_text(doc)
    assert old in flat(original), old
    with pytest.raises(AssertionError):
        review_pins(flat(original).replace(old, new))


# ---- the example settings file ----
def test_the_example_file_has_the_new_setting_and_the_codes_cost_figures():
    values = dotenv_values(ROOT / ".env.example")
    assert values["AI_TRADER"] == "off" and values["AI_TRADER_CADENCE"] == "hourly"
    assert values["AI_TRADER_CADENCE"] in ai.AI_CADENCES
    text = flat(re.sub(r"^#\s?", "", ENV_EXAMPLE, flags=re.M))
    model = Settings().claude_model
    c3, c12, daily = ai.cost_range_hourly(model, 3), ai.cost_range_hourly(model, 12), ai.cost_range(model)
    assert f"about ${c3.low:.2f} to ${c3.busy:.2f} for 3 coins and ${c12.low:.2f} to ${c12.busy:.2f} for 12 coins" in text
    assert f"typically about ${c3.typical:.2f} and ${c12.typical:.2f}" in text
    assert f"about ${c3.typical * 30:.0f} and ${c12.typical * 30:.0f} a month" in text
    assert f"about ${daily.typical:.2f} a day" in text and f"{ai.AI_BUDGET_SHARE:.0%} of it" in text
    for lever in ("AI_TRADER_CADENCE=daily", "CLAUDE_MODEL", "SYMBOLS"):
        assert lever in text, lever
    assert "NEW experiment" in text and "practice money" in text.lower() and "off" in text


def test_the_example_files_figures_pin_bites():
    model = Settings().claude_model
    c3 = ai.cost_range_hourly(model, 3)
    plain = flat(re.sub(r"^#\s?", "", ENV_EXAMPLE, flags=re.M))
    pin = f"to ${c3.busy:.2f} for 3 coins"
    assert pin in plain and pin not in plain.replace(f"${c3.busy:.2f}", "$9.99")


# ---- the words the messages use about the budget are true ----
class FakeMeter:
    def __init__(self, spent, own, cap):
        self.spent_today, self.by_caller, self._cap = spent, {ai.AI_CALLER: {"usd": own}}, cap

    def effective_daily_budget(self):
        return self._cap


def test_the_budget_message_does_not_claim_review_waits_when_only_the_ai_desks_share_is_used():
    share_why = aidesk_mod.AIDesk._budget_refusal(None, FakeMeter(1.45, 1.45, 2.0), 0.13)
    whole_why = aidesk_mod.AIDesk._budget_refusal(None, FakeMeter(2.0, 1.0, 2.0), 0.13)
    assert "share" in share_why and "share" not in whole_why
    share_text = rep.fail_message_hourly("2026-12-18T14", "budget", share_why, lost_hours=3)
    whole_text = rep.fail_message_hourly("2026-12-18T14", "budget", whole_why, lost_hours=3)
    assert "stays for the main desk and the /review report" in share_text and "/review report also waits" not in share_text
    assert "/review report also waits until then, because the whole budget is used" in whole_text
    for text in (share_text, whole_text):
        assert "until 00:00 UTC" in text and "AI_TRADER_CADENCE=daily" in text


def test_the_first_message_says_the_share_and_where_the_rest_of_the_budget_stays():
    c = ai.cost_range_hourly(Settings().claude_model, 3)
    text = rep.first_message_hourly(5000.0, c, {"max_open_positions": 3, "max_position_pct": 0.1, "min_confidence": 0.6}, 2.0)
    assert f"at most {ai.AI_BUDGET_SHARE:.0%} of the day's Claude budget" in text
    assert "the rest of the budget stays for the main desk and the /review report" in text
    assert "/review report also waits" not in text


# ---- the new text names no model and no person ----
@pytest.mark.parametrize("name", ["readme section", "changelog entry", "example file"])
def test_the_new_documents_name_no_model_and_no_person(name):
    body = {"readme section": section(), "changelog entry": entry(), "example file": env_block()}[name]
    assert not MODEL.findall(body), MODEL.findall(body)
    assert not PERSONAL.findall(body), PERSONAL.findall(body)


def test_the_new_code_and_tests_name_no_model_and_no_person():
    """The files written for 1.11.0 hold no model identifier and no personal detail. (This file and the older tests are not
    scanned: this file names the words it looks for.)"""
    paths = [ROOT / "tests" / n for n in ("ai_hourly.py", "ai_daily_golden.py")]
    paths += sorted((ROOT / "tests").glob("test_ai_trader_hourly_*.py"))
    paths = [p for p in paths if p.name != Path(__file__).name]
    paths += [ROOT / "tests" / "fixtures" / "ai_daily_golden.json", ROOT / "trader" / "aitrader.py", ROOT / "trader" / "aidesk.py",
              ROOT / "trader" / "aidesk_report.py"]
    allowed = re.compile("<MODEL>|clau" + "de_model|clau" + "de-first|test-model")
    assert len(paths) >= 17
    for p in paths:
        text = allowed.sub("", p.read_text())
        bad = MODEL.findall(text)
        assert not bad, f"{p.name}: {bad[:3]}"
        mail = re.findall(r"[\w.+-]+@[\w-]+\.[a-z]{2,}", text)
        assert not mail, f"{p.name}: {mail[:3]}"
        assert not re.findall(r"/home/|/root/|/tmp/", text), p.name
