"""1.11.0, what an hourly AI desk costs and what it is told: the cost table (24 calls a day), the guards that keep a call from ever
pushing the day past the owner's Claude budget, the hourly limits on the call itself, and a prompt with facts and no pressure."""
import json
import random
import re

import pytest

from tests import ai_helpers as H
from tests.ai_hourly import ALL_HOLD, BUY_AAA, hour, hw, ids, letters, rnd, texts  # noqa: F401
from tests.test_ai_trader_logic import OWNER_WORDS, PRESSURE
from trader import aitrader as ai
from trader import aidesk_report as rep
from trader.llm import PRICES_PER_MTOK

DAY = "2026-12-16"
TWELVE = [f"{c * 3}USDT" for c in "ABCDEFGHIJKL"]
UNKNOWN = "a-model-the-table-does-not-know"          # an unknown model is priced like the dearest one


# ---- the cost table ----
def near(got, want, tol=0.005):
    return all(abs(g - w) <= tol for g, w in zip(got, want))


def test_the_cost_of_a_day_at_the_dearest_price_is_the_documented_table():
    assert near(ai.cost_range_hourly(UNKNOWN, 3), (0.329, 0.396, 1.793, 3.132))
    assert near(ai.cost_range_hourly(UNKNOWN, 12), (0.684, 0.880, 2.277, 3.314))
    eight = ai.cost_range_hourly(UNKNOWN, 8)
    assert 0.5 < eight.low < eight.typical < eight.busy < eight.ceiling < 3.3


@pytest.mark.parametrize("model", sorted(PRICES_PER_MTOK))
@pytest.mark.parametrize("coins", [1, 3, 8, 12])
def test_every_price_tier_has_ordered_figures_and_the_ceiling_is_the_cost_of_the_longest_answer(model, coins):
    r = ai.cost_range_hourly(model, coins)
    assert 0 < r.low < r.typical < r.busy < r.ceiling
    one = ai.call_range(model, coins)
    assert abs(r.ceiling - 24 * one.ceiling) < 1e-9
    assert one.ceiling >= ai.call_cost(model, ai.hourly_tokens_in(coins), ai.AI_HOURLY_MAX_TOKENS) - 1e-9


def test_a_dearer_tier_costs_more_and_the_daily_figures_are_not_changed():
    tiers = sorted(PRICES_PER_MTOK.values())
    costs = [ai.cost_range_hourly(m, 3).typical for m in sorted(PRICES_PER_MTOK, key=lambda m: PRICES_PER_MTOK[m])]
    assert costs == sorted(costs) and tiers == sorted(tiers)
    assert ai.TYPICAL_TOKENS == (3000, 700) and ai.cost_range(UNKNOWN) == ai.cost_range(UNKNOWN)


def test_the_cost_text_names_the_day_the_month_the_worst_day_and_the_owners_budget():
    cost = ai.cost_range_hourly(UNKNOWN, 3)
    text = rep.cost_text_hourly(cost, 3, 2.0)
    assert "a day for 3 coins" in text and f"${cost.typical * 30:.2f} a month" in text and f"about ${cost.ceiling:.2f}" in text
    assert "daily Claude budget of $2.00" in text
    assert "no daily Claude budget set" in rep.cost_text_hourly(cost, 1, 0.0) and "1 coin " in rep.cost_text_hourly(cost, 1, 0.0)


def test_the_first_message_says_what_it_costs_what_happens_at_the_limit_and_how_to_pay_less(hw):
    desk, main, clock = hw()
    desk.step()
    first = texts(desk)[0]
    assert "once an hour" in first or "every hour" in first
    assert "daily Claude budget of $5.00" in first and "no more decisions until 00:00 UTC" in first
    assert "AI_TRADER_CADENCE=daily" in first and "CLAUDE_MODEL" in first and "SYMBOLS" in first
    assert "24 hours" in first and "At most 8 trade messages" in first and "hourly experiment a UTC day counts as decided" in first
    assert "ai_desk.db" not in first


# ---- the guards ----
def test_a_call_that_could_push_the_day_past_the_budget_is_not_made_and_nothing_is_downloaded(hw):
    desk, main, clock = hw.started(answer=ALL_HOLD, budget=5.0)
    main.llm._spent = 4.99                                   # less than the most one call can cost is left
    desk.step()
    assert not main.llm.calls and main.market.daily_calls == 0 and main.market.hourly_calls == 0
    assert rnd(desk)["kind"] == "budget" and ids(desk).count(f"{DAY}:fail:budget") == 1


def test_the_ai_desk_cannot_use_more_than_its_share_of_the_days_budget(hw):
    desk, main, clock = hw.started(answer=ALL_HOLD, budget=5.0)
    main.llm.by_caller["aitrader"] = {"calls": 100, "usd": 5.0 * ai.AI_BUDGET_SHARE - 0.01}
    main.llm._spent = 5.0 * ai.AI_BUDGET_SHARE - 0.01       # all of it is the AI desk's: the main desk and /review keep the rest
    desk.step()
    assert not main.llm.calls and rnd(desk)["kind"] == "budget" and "share" in rnd(desk)["why"]


def test_what_others_spent_counts_against_the_budget_but_not_against_the_share(hw):
    desk, main, clock = hw.started(answer=ALL_HOLD, budget=5.0)
    main.llm._spent = 3.0                                    # the main desk and /review spent it; the AI desk spent nothing
    desk.step()
    assert len(main.llm.calls) == 1 and letters(desk)[14] == "D"


def test_with_no_daily_budget_there_is_no_guard(hw):
    desk, main, clock = hw.started(answer=ALL_HOLD, budget=0)
    main.llm._spent = 99.0
    desk.step()
    assert len(main.llm.calls) == 1


def test_the_budget_comes_back_at_midnight_and_the_desk_goes_on(hw):
    desk, main, clock = hw.started(answer=ALL_HOLD, budget=5.0)
    main.llm._spent = 4.99
    hour(desk, clock, DAY, 14, 3)
    hour(desk, clock, DAY, 23, 3)
    assert letters(desk)[14] == "F" and not main.llm.calls
    main.llm._spent = 0.0                                    # the meter's new day
    hour(desk, clock, "2026-12-17", 0, 3)
    assert len(main.llm.calls) == 1 and letters(desk, "2026-12-17")[0] == "D"


def test_the_guard_uses_the_real_prompt_length_not_just_the_model(hw):
    desk, main, clock = hw.started(answer=ALL_HOLD, budget=5.0)
    desk.step()
    call = main.llm.calls[0]
    assert ai.call_ceiling("", len(call["system"]) + len(call["prompt"])) > ai.call_range("", 3).ceiling * 0.9
    assert ai.call_ceiling("", 20000) > ai.call_ceiling("", 5000)


def test_there_is_no_fallback_when_the_call_fails_no_rule_and_no_free_ai(hw):
    desk, main, clock = hw.started(answer=ALL_HOLD)
    main.llm.failure = "status 500"
    desk.step()
    j = desk._journal
    assert letters(desk)[14] == "F" and not j.positions() and j.db.execute("SELECT COUNT(*) FROM decisions").fetchone()[0] == 0
    assert "never falls back" in texts(desk)[-1]


def test_a_daily_call_is_made_exactly_as_before_without_the_hourly_limits(hw):
    desk, main, clock = hw(cadence="daily", answer=ALL_HOLD, start="2026-12-15T22:00")
    desk.step()
    clock.go(DAY, 0, 5)
    desk.step()
    call = main.llm.calls[0]
    assert set(call) == {"system", "prompt", "schema", "caller", "effort"} and call["caller"] == "aitrader"


# ---- the prompt: facts about the account, no pressure, a size that matches the cost table ----
def hourly_rows(n=260, start=100.0, seed=0):
    rng = random.Random(seed)
    out, price, t0 = [], start, 1_766_000_000_000 // 3_600_000 * 3_600_000
    for i in range(n):
        c = price * (1 + rng.gauss(0, 0.006))
        out.append({"time": t0 + i * 3_600_000, "open": price, "high": max(price, c) * 1.003, "low": min(price, c) * 0.997, "close": c, "volume": 1.0})
        price = c
    return out


def brief_for(n_coins, positions=3, closed=20):
    names = ["BTC", "ETH", "SOL", "BNB", "XRP", "ADA", "DOGE", "LINK", "TRX", "FIL", "ENA", "WLD"][:n_coins]
    coins = {}
    for i, c in enumerate(names):
        d = dict(ai.coin_numbers(H.rows_to(DAY, H.wavy(260, 100.0 * (i + 1), 0.004, 0.02, i)), 50))
        d["hourly"] = ai.hour_numbers(hourly_rows(260, 100.0 * (i + 1), i), 5 if i == 0 else None)
        coins[c + "USDT"] = d
    held = [{"symbol": names[k] + "USDT", "entry_price": 100.0, "stop_loss": 95.0, "take_profit": 120.0, "price": 101.0, "qty": 5.0,
             "opened_at": "2026-12-17T01:00:00+00:00"} for k in range(min(positions, len(names)))]
    past = [{"symbol": names[k % len(names)] + "USDT", "opened_at": "2026-12-10T00:00:00+00:00", "closed_at": "2026-12-11T00:00:00+00:00",
             "pnl_pct": 1.5, "exit_reason": "ai decision"} for k in range(closed)]
    facts = ai.book_facts_hourly(start=5000.0, equity=5100.0, cash=4000.0, peak=5200.0, day_start=5090.0, hour_start=5095.0, positions=held,
                                 closed=past, buys_today=1, sells_today=0, hours_held=lambda a, b=None: 12)
    bitcoin = None if "BTC" in names else ai.coin_numbers(H.rows_to(DAY, H.wavy(260)), 50)
    return ai.build_brief_hourly("2026-12-17T14:00Z", DAY, coins, bitcoin, facts)


@pytest.mark.parametrize("n", [1, 3, 8, 12])
def test_the_hourly_prompt_has_facts_and_no_pressure_and_no_owner_words(n):
    system, user = ai.build_prompt_hourly(brief_for(n), 50)
    full = system + "\n" + user
    print(system), print(user)
    assert not PRESSURE.search(full), PRESSURE.search(full)
    assert not OWNER_WORDS.search(full), OWNER_WORDS.search(full)
    assert "cash" in system.lower() and "0.3 percent" in system and "HOLD is a normal answer" in system
    assert "rebuy_wait_hours" in system and "no news and no instructions" in system
    keys = set(re.findall(r'"([a-z_0-9]+)":', user))
    assert not {k for k in keys if re.search(r"limit|budget|target|goal|setting|cadence|model|key", k)}


def test_the_hourly_brief_holds_only_the_whitelisted_fields():
    brief = brief_for(3)
    assert set(brief) == {"hour", "daily_through", "coins", "positions", "account", "closed_trades"}
    assert set(brief["account"]) == {"start", "equity", "return_pct", "cash_pct", "open_positions", "drawdown_pct", "day_change_pct",
                                     "hour_change_pct", "buys_today", "sells_today"}
    assert set(brief["positions"][0]) == {"coin", "entry", "stop_price", "price_cap", "unrealised_pct", "hours_held", "share_of_book_pct"}
    assert set(brief["closed_trades"]) == {"count", "wins", "losses", "avg_pnl_pct", "recent"}
    coin = brief["coins"]["BTC"]
    assert set(coin) == {"close", "ret_1d", "ret_7d", "ret_30d", "ret_60d", "ret_90d", "gap_sma_20", "gap_sma_50", "gap_sma_100", "gap_sma_200",
                         "vol_30d_annual", "atr_pct", "dist_high_20", "dist_low_20", "dist_high_60", "dist_low_60", "slow_trend_rule", "hourly"}
    assert set(coin["hourly"]) == {"close", "ret_1h", "ret_4h", "ret_12h", "ret_24h", "ret_72h", "gap_sma_24h", "gap_sma_50h", "gap_sma_200h",
                                   "atr_pct_1h", "dist_high_24h", "dist_low_24h", "dist_high_7d", "dist_low_7d", "rebuy_wait_hours"}
    assert not re.search(r"https?://|api[_ ]?key|token|secret|\bsk-", json.dumps(brief), re.I)


def test_bitcoin_is_shown_once_as_a_coin_or_as_context_and_never_twice():
    rows = H.rows_to(DAY, H.wavy(260))
    daily = dict(ai.coin_numbers(rows, 50))
    hourly = ai.hour_numbers(hourly_rows(), None)
    facts = ai.book_facts_hourly(start=5000.0, equity=5000.0, cash=5000.0, peak=5000.0, day_start=None, hour_start=None, positions=[], closed=[],
                                 buys_today=0, sells_today=0, hours_held=lambda a, b=None: 0)
    traded = ai.build_brief_hourly("2026-12-17T14:00Z", DAY, {"BTCUSDT": {**daily, "hourly": hourly}}, None, facts)
    assert "bitcoin" not in traded and list(traded["coins"]) == ["BTC"]
    other = ai.build_brief_hourly("2026-12-17T14:00Z", DAY, {"ETHUSDT": {**daily, "hourly": hourly}}, {**daily, "hourly": hourly}, facts)
    assert list(other["coins"]) == ["ETH"] and other["bitcoin"]["hourly"]["close"] == hourly["close"]


def test_the_real_prompt_size_matches_the_cost_model_and_the_documented_range():
    for n, low, high in ((3, 6500, 8800), (12, 11500, 15000)):
        system, user = ai.build_prompt_hourly(brief_for(n), 50)
        chars = len(system) + len(user)
        assert low <= chars <= high, (n, chars)
        tokens = chars / 3.0                                   # the plain reading of this much English and JSON
        model = ai.hourly_tokens_in(n)
        assert abs(tokens - model) / model < 0.08, (n, tokens, model)
        assert ai.call_ceiling(UNKNOWN, chars) >= ai.call_cost(UNKNOWN, chars / 3.5, ai.AI_HOURLY_MAX_TOKENS)


def test_the_real_desk_sends_the_same_kind_of_prompt_and_asks_for_the_coins_it_shows(hw):
    desk, main, clock = hw.started(answer=ALL_HOLD)
    desk.step()
    call = main.llm.calls[0]
    assert not PRESSURE.search(call["system"] + call["prompt"]) and not OWNER_WORDS.search(call["system"] + call["prompt"])
    assert call["prompt"].rstrip().endswith("Answer for these coins: AAA, BBB, BTC") and call["schema"] is ai.AI_SCHEMA
    brief = json.loads(call["prompt"].split("<data>")[1].split("</data>")[0])
    assert brief["hour"] == "2026-12-16T14:00Z" and brief["daily_through"] == "2026-12-15" and "bitcoin" not in brief
