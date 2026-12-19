"""1.10.0, R7 and R12: the owner's documents say what the code does.

The owner is not a developer, so the README section and the CHANGELOG entry are the contract in plain words. These tests
keep them tied to the code: the pass mark and the stop rule are read from trader/aitrader.py and must appear in both
documents, the cost range is computed from the desk's own price table (no number is typed here), the honest
expectations are present, the first line of the entry says that nothing changes by default, and nothing in the new text
names a model or a person.

The model-name check covers the NEW text only (the new README section and the 1.10.0 entry): older lines of the README
name models on purpose."""
import re
from pathlib import Path

import pytest
from dotenv import dotenv_values

import trader
from trader import aidesk_report as rep
from trader import aitrader as ai
from trader.config import Settings

ROOT = Path(__file__).resolve().parent.parent
README = (ROOT / "README.md").read_text()
CHANGELOG = (ROOT / "CHANGELOG.md").read_text()
HEADING = "## The AI desk: an AI that trades paper money"
# (the family prefix is written in two pieces so that this file does not itself contain what the scan looks for)
FAMILIES = "|".join(["op" + "us", "son" + "net", "hai" + "ku", "fa" + "ble", "ge" + "mini"])
MODEL = re.compile("clau" + r"de-[a-z0-9.-]+|\b(?:" + FAMILIES + r")\b|\bg" + "pt-?" + r"\d", re.I)
PERSONAL = re.compile(r"[\w.+-]+@[\w-]+\.[a-z]{2,}|/home/|/root/|/tmp/|\bC:\\\\|chat[_ ]?id\s*[:=]\s*\d{4,}", re.I)


def section() -> str:
    """The README's AI desk section: from its heading to the next top-level heading."""
    start = README.index(HEADING)
    end = README.index("\n## ", start + 10)
    return README[start:end]


def entry() -> str:
    """The CHANGELOG's 1.10.0 entry: from its heading to the next entry."""
    start = CHANGELOG.index("## 1.10.0 - ")
    end = CHANGELOG.index("\n## ", start + 10)
    return CHANGELOG[start:end]


def flat(text: str) -> str:
    return re.sub(r"\s+", " ", text)


def test_the_version_is_1_11_0_the_changelog_leads_with_it_and_keeps_the_1_10_0_entry():
    """1.11.0 changed this test (it asserted 1.10.0): the number and the leading heading moved on, and the 1.10.0 entry must
    still be there with its date and its first line, so the earlier release's text was not rewritten."""
    assert trader.__version__ == "1.11.0"
    first = re.search(r"^## (\d+\.\d+\.\d+) - ", CHANGELOG, re.M)
    assert first and first.group(1) == trader.__version__
    assert re.search(r"^## 1\.11\.0 - 2026-12-18$", CHANGELOG, re.M)
    assert re.search(r"^## 1\.10\.0 - 2026-12-17$", CHANGELOG, re.M)
    assert CHANGELOG.index("## 1.11.0 - ") < CHANGELOG.index("## 1.10.0 - ")


def test_the_first_line_of_the_entry_says_nothing_changes_by_default():
    body = entry().split("\n", 2)[2].lstrip()
    assert body.startswith("Nothing changes by default")
    first = flat(body.split("\n\n")[0])
    assert "AI_TRADER=off" in first and "1.9.1" in first and "/aitrader" in first


def test_the_readme_has_the_section_once_and_before_the_measuring_chapter():
    assert README.count(HEADING) == 1
    assert README.index(HEADING) < README.index("## Measuring the strategy before trusting it")


def test_the_project_layout_lists_the_three_new_files():
    for name in ("aitrader.py", "aidesk.py", "aidesk_report.py"):
        assert re.search(rf"`?{re.escape(name)}`?", README), name
        assert (ROOT / "trader" / name).exists()


def pass_mark_pins(raw: str) -> None:
    """Every number is pinned in the sentence that states it (a bare '30' or '10%' appears elsewhere and would pass
    whatever the sentence said): the closed-trade count next to the words 'closed trades', the worst drop next to
    'worst drop of at most', the profit factor next to its words and the stop next to 'start'."""
    text = flat(raw)
    assert re.search(rf"{ai.AI_STOP_FRACTION * 100:.0f}%\*{{0,2}} of (?:its|the AI book's) start", text), "the stop rule"
    assert f"{ai.AI_VERDICT_MIN_WEEKS} weeks" in text and f"{ai.AI_INACTIVE_WEEKS} weeks" in text
    assert re.search(rf"and {{0,1}}\*{{0,2}}{ai.AI_VERDICT_MIN_TRADES} closed trades", text), "the evidence needs this many trades"
    assert f"fewer than {ai.AI_VERDICT_MIN_TRADES} closed trades" in text, "the INACTIVE rule"
    factor = re.escape(f"{ai.AI_PASS_PROFIT_FACTOR:g}")
    stars = r"\*{0,2}"
    in_the_table = r"profit factor[^|]*\|\s*" + stars + factor + stars + " or more"
    in_the_prose = r"profit factor[^.]*?at least " + stars + factor + stars
    assert re.search(in_the_table, text, re.I) or re.search(in_the_prose, text, re.I), "the profit factor"
    drop = re.escape(f"{ai.AI_PASS_MAX_DRAWDOWN_PCT:g}%")
    assert re.search(r"worst drop[^|.]*?(?:\|\s*)?at most " + stars + drop, text, re.I), "the worst drop"
    assert f"{ai.AI_MIN_DECIDED_SHARE * 100:.0f}% of the days" in text, "the share of days decided"
    for word in ("PASS", "NOT PROVEN", "INACTIVE", "TOO EARLY", "NOT ENOUGH DAYS DECIDED"):
        assert word in text, word
    assert "never halted" in text.lower()


@pytest.mark.parametrize("doc", ["readme", "changelog"])
def test_the_pass_mark_and_the_stop_rule_in_the_documents_are_the_codes(doc):
    pass_mark_pins(section() if doc == "readme" else entry())


@pytest.mark.parametrize("doc", ["readme", "changelog"])
@pytest.mark.parametrize("name,change", [
    ("closed trades 30 -> 40 everywhere", lambda t: t.replace(f"{ai.AI_VERDICT_MIN_TRADES} closed trades", "40 closed trades")),
    ("closed trades 30 -> 40 in the evidence sentence only",
     lambda t: re.sub(rf"(and \*{{0,2}}){ai.AI_VERDICT_MIN_TRADES}( closed trades)", r"\g<1>40\g<2>", t, count=1)),
    ("closed trades 30 -> 40 in the INACTIVE sentence only",
     lambda t: t.replace(f"fewer than {ai.AI_VERDICT_MIN_TRADES} closed trades", "fewer than 40 closed trades", 1)),
    ("worst drop 10% -> 25%", lambda t: re.sub(r"at most (\*{0,2})10%", r"at most \g<1>25%", t)),
    ("profit factor 1.3 -> 1.5", lambda t: t.replace("1.3", "1.5")),
    ("stop rule 85% -> 75%", lambda t: t.replace("85%", "75%"))])
def test_the_document_pins_bite_when_one_number_is_changed(doc, name, change):
    """The reviewer's mutation test, kept: change one number in the document and the pins must fail (they did not before:
    a bare '30' or '10%' elsewhere in the text satisfied them)."""
    original = flat(section() if doc == "readme" else entry())     # one line, so a wrapped sentence is changed too
    mutated = change(original)
    assert mutated != original, f"{name}: the change touched nothing, so the pin was not tested"
    with pytest.raises(AssertionError):
        pass_mark_pins(mutated)


def test_the_loss_brakes_in_the_readme_are_the_pinned_ones():
    text = flat(section())
    assert f"({ai.AI_DAILY_LOSS_PCT * 100:.0f}%)" in text and f"{ai.AI_BRAKE_DRAWDOWN_PCT * 100:.0f}% below the AI book's own start" in text


def test_the_round_trip_cost_in_the_readme_is_the_brokers():
    text = flat(section())
    assert f"about {ai.AI_ROUND_TRIP_COST * 100:.1f}%" in text
    assert f"{ai.AI_FEE * 100:.1f}% fee each side" in text and f"{ai.AI_SLIPPAGE * 100:.2f}% slippage each side" in text


@pytest.mark.parametrize("doc", ["readme", "changelog"])
def test_the_cost_range_in_the_documents_is_the_one_the_code_computes(doc):
    cost = ai.cost_range(Settings().claude_model)
    text = flat(section() if doc == "readme" else entry())
    assert f"${cost.low:.2f}-${cost.busy:.2f} a day" in text
    assert f"about ${cost.typical:.2f}" in text and f"about ${cost.ceiling:.2f}" in text
    assert rep.cost_text(cost).split(" (")[0].replace("about ", "").startswith(f"${cost.low:.2f}")


@pytest.mark.parametrize("doc", ["readme", "changelog"])
def test_the_documents_name_both_settings_the_command_and_the_file(doc):
    text = section() if doc == "readme" else entry()
    for needle in ("AI_TRADER", "AI_TRADER_BALANCE_USD", "/aitrader", "ai_desk.db", "off by default" if doc == "readme" else "AI_TRADER=off"):
        assert needle in text, needle


def test_the_readme_is_honest_about_what_to_expect():
    text = flat(section())
    for needle in ("mostly hold cash", "not a fortune", "evidence, not proof", "not comparable", "INACTIVE",
                   "controlled experiment", "not a promise of profit", "no real order", "There is no live setting"):
        assert needle in text, needle
    assert "roughly one time in five" in text or "one time in five" in text


def test_the_changelog_is_honest_about_what_to_expect():
    text = flat(entry())
    for needle in ("controlled paper experiment", "not a promise of profit", "mostly hold cash", "INACTIVE",
                   "evidence, not proof of skill", "not comparable", "no live trading"):
        assert needle in text, needle


def test_the_changelog_says_what_the_two_desks_share_and_what_they_do_not():
    text = flat(entry())
    assert "ai_spend" in text and "ai_spend_total" in text and "daily AI budget" in text
    assert "writes nothing to the main journal's tables" in text


@pytest.mark.parametrize("name", ["readme section", "changelog entry"])
def test_the_new_text_names_no_model_and_no_person(name):
    body = section() if name.startswith("readme") else entry()
    assert not MODEL.findall(body), MODEL.findall(body)
    assert not PERSONAL.findall(body), PERSONAL.findall(body)


def test_the_new_files_and_tests_name_no_model_and_no_person():
    """The code, the tests and the fixture written for 1.10.0 hold no model identifier and no personal detail. (This file
    and the older tests are not scanned: this file names the words it looks for.)"""
    names = ["aitrader.py", "aidesk.py", "aidesk_report.py"]
    paths = [ROOT / "trader" / n for n in names]
    paths += [ROOT / "tests" / n for n in ("ai_helpers.py", "ai_wired.py", "golden_default_off.py",
                                            "test_ai_trader_logic.py", "test_ai_trader_book.py", "test_ai_trader_rounds.py",
                                            "test_ai_trader_isolation.py", "test_ai_trader_report.py",
                                            "test_ai_trader_default_off.py", "test_ai_trader_settings.py",
                                            "test_ai_trader_wiring.py", "test_ai_trader_telegram.py",
                                            "test_ai_trader_review_fixes.py")]
    paths.append(ROOT / "tests" / "fixtures" / "default_off_golden.json")
    allowed = re.compile("<MODEL>|clau" + "de_model|clau" + "de-first|test-model")
    for p in paths:
        text = allowed.sub("", p.read_text())
        bad = [m for m in MODEL.findall(text)]
        assert not bad, f"{p.name}: {bad[:3]}"
        mail = re.findall(r"[\w.+-]+@[\w-]+\.[a-z]{2,}", text)
        assert not mail, f"{p.name}: {mail[:3]}"


def test_the_example_file_explains_and_switches_it_off():
    values = dotenv_values(ROOT / ".env.example")
    assert values["AI_TRADER"] == "off" and values["AI_TRADER_BALANCE_USD"] == "5000"
    raw = (ROOT / ".env.example").read_text()
    assert "practice money" in raw.lower() and "off" in raw


# ---- the second review round: what the documents now say (G3, G6/M10, F3, F14, M5, M7) ----
@pytest.mark.parametrize("doc", ["readme", "changelog"])
def test_the_documents_say_how_big_the_swings_can_be_with_the_owners_own_setup(doc):
    """M5: 'a few percent' is true at 30% in coins, not at the 80% the trend setup allows."""
    text = flat(section() if doc == "readme" else entry())
    assert "30%" in text and "80%" in text and "tens of percent" in text
    assert "8 slots of 10%" in text and "3 slots of 10%" in text
    assert "loss of 15%" in text


@pytest.mark.parametrize("doc", ["readme", "changelog"])
def test_the_documents_say_which_days_are_lost_and_not_made_up(doc):
    """F3: the 6 hour window, missed, expired, no catch-up, and that these days count against the 80% rule."""
    text = flat(section() if doc == "readme" else entry())
    assert f"{ai.AI_ROUND_WINDOW_HOURS} hours" in text
    for word in ("missed", "expired", "no catch-up"):
        assert word in text, word
    assert "not decided" in text and "80%" in text


@pytest.mark.parametrize("doc", ["readme", "changelog"])
def test_the_documents_name_not_enough_days_decided_as_an_addition_and_state_the_rule(doc):
    """M7: it is not one of the first marks; it is final only at 26 weeks; INACTIVE wins when there are fewer than 30 trades."""
    text = flat(section() if doc == "readme" else entry())
    assert re.search(r"NOT ENOUGH DAYS DECIDED\*{0,2} is an addition", text)
    assert "whatever the number of decided days" in text
    assert re.search(r"before 26 weeks[^.]*TOO EARLY|Until 26 weeks have passed[^.]*TOO EARLY", text)


@pytest.mark.parametrize("doc", ["readme", "changelog"])
def test_the_documents_give_the_token_figures_the_desk_budgets(doc):
    """F14: about 2,000 tokens in is what the real prompt is; the desk budgets TYPICAL_TOKENS; 300 to 700 out."""
    text = flat(section() if doc == "readme" else entry())
    assert "about 2,000 tokens" in text
    assert f"budgets {ai.TYPICAL_TOKENS[0]:,}" in text
    assert "300 to 700 out" in text
    assert "1,600" not in text


@pytest.mark.parametrize("doc", ["readme", "changelog"])
def test_the_documents_say_what_is_removed_from_the_ais_words(doc):
    """G3: the cleaning is described in the owner's words."""
    text = flat(section() if doc == "readme" else entry())
    for needle in ("[removed]", "hyphen", "plain apostrophe", f"{ai.AI_REASON_CHARS} characters", "web address"):
        assert needle in text, needle


@pytest.mark.parametrize("doc", ["readme", "changelog"])
def test_the_documents_say_the_claude_call_can_delay_the_main_check_but_miss_no_stop(doc):
    """G6/M10: stated plainly, once a day, with the size of the delay."""
    text = flat(section() if doc == "readme" else entry())
    assert "inside the main desk's" in text and "delay" in text
    assert "8 minutes" in text and "No stop is missed" in text


def test_the_readme_caveat_is_the_one_the_code_shows():
    """F13: the 'one time in ten to one time in five' wording is in the verdict message and in the README."""
    assert "one time in ten to one time in five" in flat(ai.PASS_CAVEAT)
    assert "one time in ten to one time in five" in flat(section())
    assert "one time in ten to one time in five" in flat(entry())
