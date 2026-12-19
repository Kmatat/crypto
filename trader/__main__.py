"""Command line entry point.

  python -m trader setup              # answer a few questions, saves your settings (.env)
  python -m trader check              # verify connections (Binance, news, forex, Claude, Telegram)
  python -m trader run --once         # run one trading cycle
  python -m trader run                # run forever, one cycle every CYCLE_MINUTES
  python -m trader run --offline --cycles 200 --fast   # offline simulation with synthetic prices
  python -m trader report [--offline] # performance report
  python -m trader reset              # start a fresh journal (old one kept as a backup file)
  python -m trader library            # published rules tested on years of real prices (trader/library.py)
  python -m trader postmortem         # why the last trades won or lost (trader/postmortem_report.py)
"""
from __future__ import annotations

import argparse
import dataclasses
import datetime as dt
import fcntl
import json
import logging
import math
import os
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path

from . import aidesk_report as ai_rep, aitrader as ai_logic, trend
from .config import (AI_BUDGET_CEILING_USD, AI_COST_NOTE, ENV_PATH, PUBLIC_BASE_URL, ROOT, TESTNET_BASE_URL, Settings,
                     format_problem)
from .library_report import HELP_LINE as LIBRARY_HELP
from .journal import Journal
from .notify import (Telegram, chart_daily_line, chart_text, pace_message, scout_message, trade_messages, trend_lines,
                     trend_message)
from .agents.chart import ChartEventsAgent
from .orchestrator import Orchestrator
from .report import (GOALS_TREND, goals, goals_text, performance, print_report, report_text, status_text,
                     watchlist_text)
from .lab import Lab, LabInterrupted, status_text as lab_status_text, week_report
from .agents.head import HeadTraderAgent
from .agents.research import ResearchAgent, review_text
from .calibration import study_text
from .notes import Notes, default_dir, lineage_text
from .events_report import events_line, events_text
from .postmortem_report import (lessons_text, memory_daily_line, postmortem_text, seed_coins, seed_done_text,
                                seed_refusal, seed_start_text)
from .notify import MAX_LEN, clean
from .scorecard import CandleCache, checklist_scorecard, claude_scorecard, news_scorecard, scorecard_text
from .updater import DESK_STARTED, HEARTBEAT, read_status, revision, version_string
from .ai_router import ORDERS, AIRouter, is_ai_source
from .aitrader import AI_DB_NAME
from .health import (agents_text, ai_desk_on, ai_rhythm, diagnose_text, free_ai_line, health_text, pulse_text, since_iso,
                     stuck_rule_for, trend_line, trend_state, write_json)

log = logging.getLogger("trader")

HELP_TEXT = (
    "🤖 Crypto trading desk commands\n"
    "/status - open positions and each coin's latest decision with the reason\n"
    "/chart [coin] - the chart picture: chop (going nowhere), trending or impulsive (a fast move) on the 1-hour, "
    "4-hour and daily chart, "
    "the latest crossovers and breakouts, nearest support and resistance\n"
    "/report - performance so far (profit, win rate, order success)\n"
    "/events [coin|macro] - what prices did around scheduled US releases (CPI, Fed, jobs) and headline bursts: the "
    "jump, how long it took, what it gave back, and the same hour on a normal day. Measured after the fact, not a "
    "forecast\n"
    "/postmortem [n] - why the last trades won or lost (fills, US releases, chop, failed breakouts, normal noise), "
    "each cause counted among losers and among winners; /postmortem memory - the similar-trades memory. Measured after "
    "the fact, not a forecast\n"
    "/watchlist - which coins the desk watches and why\n"
    "/strategies - the strategy in use, challengers under test, and what you can approve\n"
    "/approve <id> or /reject <id> - decide on a challenger that passed all tests\n"
    "/lab - run the weekly strategy lab now (takes a few minutes)\n"
    "/playbook - what the desk has learned, as the head trader passes it to every agent, and how it spends the AI budget\n"
    "/health - is everything working? last check, errors, settings problems, updates, and why buys were refused\n"
    "/agents [days] - how many agents are working, and which strategies were created, promoted or removed (default 7 days)\n"
    "/diagnose [days] - the desk's records versus its own rules replayed on the same prices: what stopped each buy signal\n"
    "/trendtest [days] - the daily trend rule replayed on real prices over the last days (default 365), with the desk's limits\n"
    + LIBRARY_HELP + "\n"
    "/aibudget [usd] - Claude's daily budget and where it went today; /aibudget 3 sets $3 a day, /aibudget default resets\n"
    "/ai [free-first|claude-first|default] - which AI answers first (the free AI or Claude), and the free AI's day\n"
    + ai_rep.HELP_LINE + "\n"
    "/notes - the desk's notebook as a zip: strategies, trades, diary and results in Markdown, ready to give to Claude\n"
    "/review - Claude reads the notebook and writes a plain-language review (uses a little of the AI budget)\n"
    "/version - which code version is running, and whether a newer one exists\n"
    "/setup - change the strategy, coins, risk level, budget, trading mode or timing from your phone\n"
    "/update - install the latest code now (it is tested first; the desk restarts itself)\n"
    "/help - this list\n\n"
    "You also get a message for every buy, sell or failed order, when the coin list or the check pace "
    "changes, a short pulse every few hours (PULSE_HOURS), and a daily report."
)
LIBRARY_TIMEOUT = 4 * 3600   # /library: a run still going after 4 hours is stopped
BUSY_EXIT = 3                # trader/library.py's exit code when another run holds its lock


def last_line(path: Path) -> str:
    """The last non-empty line of a log file, made safe for the phone (the library's error, for /library)."""
    try:
        lines = [x for x in path.read_text(errors="replace").splitlines() if x.strip()]
    except OSError:
        return ""
    return clean(lines[-1], 200) if lines else ""


TREND_NO_CARDS = ("Strategy cards and challengers belong to the hourly strategy; the daily trend rule runs no card. "
                  "They wait unchanged until you choose the hourly strategy again in desk setup.")


def trades_trend(bot) -> bool:
    """True when the desk trades the daily trend rule (STRATEGY=trend); a stand-in desk without settings: False."""
    return bool(getattr(getattr(bot, "base", None), "trend", False))


def help_text(s: Settings, ai_on: bool | None = None) -> str:
    """The command list. With the daily trend rule it lists only what works with it: the lab, the playbook and the
    strategy cards belong to the hourly strategy. `ai_on`: whether the AI desk is switched on RIGHT NOW (from the
    settings file or from Telegram); None reads the settings file's AI_TRADER only. It changes one line of the /aibudget
    note, so that text is true whichever way the owner switched the AI desk on."""
    if not s.trend:
        return HELP_TEXT
    g, sma = GOALS_TREND, trend.params(s)[0]
    return (
        "🤖 Crypto trading desk commands (daily trend rule)\n"
        "/status - open positions, the daily trend decisions and each coin's latest decision with the reason\n"
        f"/report - performance so far and the trend rule's goals ({g['weeks']} weeks, {g['closed_trades']} trades, "
        f"profit factor {g['profit_factor']:g} or more, worst drop at most {g['max_drawdown_pct']}%)\n"
        f"/watchlist - your coins and where each closed against its {sma}-day average\n"
        "/strategies - the rule in force and its settings\n"
        "/trendtest [days] - the rule replayed on real prices over the last days (default 365), with the desk's limits\n"
        + LIBRARY_HELP + "\n"
        "/health - is everything working? last check, the daily decisions, errors, settings problems, updates\n"
        "/agents [days] - how many agents are working and what changed (default: the last 7 days)\n"
        "/diagnose [days] - the desk's records versus the rule replayed on the same daily prices\n"
        "/postmortem [n] - why recent trades won or lost (fills and US releases; the chart causes belong to the hourly "
        "agents)\n"
        "/notes - the desk's notebook as a zip: trades, diary and results in Markdown, ready to give to Claude\n"
        "/review - Claude reads the notebook and writes a plain-language review ("
        + ("uses a little of the AI budget" if s.use_claude else "needs Claude, which desk setup adds") + ")\n"
        "/aibudget [usd] and /ai - Claude's budget and the AI settings ("
        + ("with the trend rule only /review and the AI desk use AI" if (s.ai_trader == "paper" if ai_on is None else ai_on)
           else "only /review uses AI with the trend rule") + ")\n"
        + ai_rep.HELP_LINE + "\n"
        "/version - which code version is running, and whether a newer one exists\n"
        "/setup - change the strategy, coins, risk level, budget, trading mode or timing from your phone\n"
        "/update - install the latest code now (it is tested first; the desk restarts itself)\n"
        "/help - this list\n\n"
        "You also get a message for every buy, sell or failed order, a short summary of the daily trend decisions "
        "after 00:00 UTC (silent, so it does not wake you), a short pulse every few hours (PULSE_HOURS), and a daily "
        "report."
    )


def print_cycle(n: int, summary: list[dict]) -> None:
    print(f"\n--- cycle {n} ({dt.datetime.now(dt.timezone.utc):%Y-%m-%d %H:%M} UTC) ---")
    for r in summary:
        try:
            print(cycle_line(r))
        except Exception:  # noqa: BLE001 - a console line must never stop the desk
            print(str(r)[:400])


def cycle_line(r: dict) -> str:
    """One console line per result of a check."""
    if "error" in r:
        return f"{r['symbol']:9s} ERROR {r['error']}"
    if r.get("action") == "ADOPT":   # the daily trend rule took over a position of the hourly strategy
        return (f"{r['symbol']:9s} ADOPT  now follows the daily trend rule: stop {r['old_stop']:,.6g} -> "
                f"{r['stop_loss']:,.6g}, take-profit order {r['take_profit']:,.6g}")
    if r.get("action") == "RAISE":   # the trend rule's take-profit order moved up with the price
        return (f"{r['symbol']:9s} RAISE  take-profit order -> {r['take_profit']:,.6g} (price {r['price']:,.6g}, "
                f"{r['price'] / r['entry_price'] - 1:+.0%} since the buy; stop {r['stop_loss']:,.6g})")
    if r.get("stage") == "events":   # the event study measured something this check (it trades nothing)
        return (f"{'EVENTS':9s} measured {r['settled']} event(s) with {r['requests']} requests "
                f"({r['used']}/{r['budget']} today)")
    line = f"{r['symbol']:9s} {r.get('action', ''):4s}{'*' if is_ai_source(r.get('source')) else ' '}"
    if "confidence" in r:
        px = f"{r['price']:,.2f}" if r['price'] >= 1 else f"{r['price']:.6g}"
        if r.get("source") == "trend":   # the rule has no confidence: how far the close is above its average
            score = r.get("score")
            line += (f" above avg {score:+.1%}" if score is not None else " above avg n/a") + \
                f" price={px}  risk: {r['risk']}"
        else:
            line += f" conf={r['confidence']:.2f} score={r['score']:+.2f} price={px}  risk: {r['risk']}"
    if "reason" in r:
        line += f" ({r['reason']})"
    if "protect_error" in r:
        line += f"  protection not placed: {r['protect_error']}"
    if o := r.get("order"):
        line += f"  -> {'FILLED' if o['ok'] else 'FAILED'} " + (
            f"{o['qty']:.6g} @ {o['avg_price']:,.6g}" if o["ok"] else str(o["error"]))
    if t := r.get("trade"):
        line += f"  P&L {t['pnl']:+.2f} USDT ({t['pnl_pct']:+.2f}%)"
    return line


def cmd_check(s: Settings) -> int:
    from .agents.forex import ForexAgent
    from .agents.news import NewsAgent
    from .binance_client import BinanceClient
    from .llm import ClaudeJSON

    failures = 0

    def step(name, fn):
        nonlocal failures
        try:
            print(f"[ OK ] {name}: {fn()}")
        except Exception as e:
            failures += 1
            print(f"[FAIL] {name}: {e}")

    print(f"Mode: {s.mode}")
    step("Real market prices (Binance)", lambda: f"BTCUSDT = {BinanceClient(PUBLIC_BASE_URL).price('BTCUSDT'):,.2f}")
    if s.mode == "testnet":
        c = BinanceClient(TESTNET_BASE_URL, s.api_key, s.api_secret)
        step("Binance testnet account", lambda: {k: v for k, v in c.balances().items() if k in ("USDT", "BTC", "ETH", "SOL")})

        def oco():
            missing = [sym for sym in s.symbols if not c.symbol_filters(sym)["oco_allowed"]]
            if missing:
                raise RuntimeError(f"not available for {', '.join(missing)} - the desk will watch those itself")
            if s.trend:   # the trend rule's far stop needs a stop-market order (a stop-limit that far down is refused)
                limit_only = [sym for sym in s.symbols if "STOP_LOSS" not in c.symbol_filters(sym)["order_types"]]
                if limit_only:
                    raise RuntimeError(f"no stop-market order on Binance for {', '.join(limit_only)}: the desk holds "
                                       "their emergency stop itself (it then checks every few minutes)")
            return f"supported for {', '.join(s.symbols)}"
        step("Stop-loss orders on the exchange (OCO)", oco)
    if s.trend:   # the daily trend rule reads only daily prices: no news, forex or scout to check
        print("[INFO] News / Forex / Market scout: not used by the daily trend rule")

        def daily_history():
            sma = trend.params(s)[0]
            client, need = BinanceClient(PUBLIC_BASE_URL), trend.window(sma)
            short, unreadable, lines = [], [], []
            for sym in s.symbols:
                try:
                    days = trend.fetch_daily(client, sym, trend.history_days(sma))
                except Exception as e:  # noqa: BLE001 - name the coin, check the others
                    unreadable.append(f"{sym.removesuffix('USDT')} ({e})")
                    continue
                if len(days) < need:
                    short.append(f"{sym.removesuffix('USDT')} ({len(days)} days)")
                lines.append(trend.describe(sym, trend.signal([c["close"] for c in days], sma), sma))
            detail = "".join(f"\n       {line}" for line in lines)
            if unreadable:
                raise RuntimeError(f"could not read the daily prices of {', '.join(unreadable)}: check the network or "
                                   "the coin names in SYMBOLS (the desk retries at every check)" + detail)
            if short:
                raise RuntimeError(f"fewer than {need} finished days for {', '.join(short)}: the rule keeps "
                                   f"{'it' if len(short) == 1 else 'them'} out until then{detail}")
            return (f"at least {need} finished days for "
                    + ("the coin" if len(s.symbols) == 1 else f"each of the {len(s.symbols)} coins") + detail)
        step("Daily history (trend rule)", daily_history)
    else:
        step("News feeds", lambda: f"{len(NewsAgent().fetch_headlines())} headlines")
        step("Forex (ECB rates)", lambda: ForexAgent().run()["regime"])
    if s.auto_coins and not s.trend:
        def scout():
            from .agents.scout import MarketScoutAgent
            testnet = BinanceClient(TESTNET_BASE_URL, s.api_key, s.api_secret) if s.mode == "testnet" else None
            cands = MarketScoutAgent(BinanceClient(PUBLIC_BASE_URL), testnet, None, s).candidates()
            return f"{len(cands)} liquid coins to choose from, e.g. " + ", ".join(c["symbol"][:-4] for c in cands[:8])
        step("Market scout", scout)
    only_review = " (only for /review in trend mode)" if s.trend else ""
    unused = " (not used by the daily trend rule)" if s.trend else ""
    if s.anthropic_key:
        def claude():
            ok = ClaudeJSON(s.claude_model, s.anthropic_key).ask(
                "Reply with JSON.", "Say ok.", {"type": "object", "properties": {"ok": {"type": "boolean"}},
                                                "required": ["ok"], "additionalProperties": False}, effort="low")
            if ok is None:
                raise RuntimeError("no valid answer - check the API key and account credit")
            return f"{s.claude_model} answered"
        step("Claude" + only_review, claude)
    else:
        print("[INFO] Claude: not configured" + (" (only /review would use it in trend mode)" if s.trend else ""))
    if s.use_free_ai:
        def free():
            from .free_ai import from_settings
            ai = from_settings(s)
            ok = ai.ask("Reply with JSON.", "Say ok.", {"type": "object", "properties": {"ok": {"type": "boolean"}},
                                                        "required": ["ok"], "additionalProperties": False}, effort="low")
            if ok is None:
                why = "; ".join(p["text"] for p in ai.take_problems()) or "no valid answer (busy, or the model is unknown)"
                raise RuntimeError(why)
            return f"{ai.label} answered ({', '.join(ai.models)})"
        if s.trend:   # the rule does not use it: a busy free AI is information, not a failed check
            try:
                print(f"[ OK ] Free AI{unused}: {free()}")
            except Exception as e:  # noqa: BLE001
                print(f"[INFO] Free AI{unused}: not answering ({e})")
        else:
            step("Free AI" + unused, free)
    elif s.free_ai_provider and s.trend:   # not used by the rule: an incomplete setting is no failure
        print(f"[INFO] Free AI: FREE_AI_PROVIDER={s.free_ai_provider} is incomplete{unused}")
    elif s.free_ai_provider:
        print(f"[FAIL] Free AI: FREE_AI_PROVIDER={s.free_ai_provider} is incomplete - run desk setup")
        failures += 1
    elif s.trend:
        print(f"[INFO] Free AI: not configured{unused}")
    else:
        print("[INFO] Free AI: not configured" + ("" if s.use_claude else " - agents use built-in rules"))
    if s.telegram_token and s.telegram_chat_id:
        step("Telegram", lambda: f"@{Telegram(s.telegram_token, s.telegram_chat_id).bot_username()}")
    else:
        print("[INFO] Telegram: not configured - no phone alerts")
    return failures


def live_prices(s: Settings, j: Journal) -> dict[str, float]:
    """Current real prices for open positions and benchmarks, so the report values them correctly."""
    from .binance_client import BinanceClient
    prices = {}
    if not s.offline:
        bench = (j.get("benchmark_start") or {}).get("prices", {})
        for sym in set(j.positions()) | set(bench):
            try:
                prices[sym] = BinanceClient(PUBLIC_BASE_URL).price(sym)
            except Exception:
                pass
    return prices


def with_journal(s: Settings, fn):
    """Open a separate journal connection (the Telegram listener runs in its own thread)."""
    j = Journal(s.db_path, s.starting_balance)
    try:
        return fn(j)
    finally:
        j.db.close()


def maybe_daily_report(bot: Orchestrator, tg: Telegram, s: Settings) -> None:
    now = dt.datetime.now(dt.timezone.utc)
    today = now.date().isoformat()
    if not tg.enabled or now.hour < s.daily_report_hour_utc or bot.journal.get("last_daily_report") == today:
        return
    perf = performance(bot.journal, bot.last_price)
    text = report_text(perf, title=f"☀️ Daily report {today}")
    text += "\nWatching: " + ", ".join(sym.removesuffix("USDT") for sym in bot.watchlist()["symbols"])
    if not s.trend and (chart_line := chart_daily_line(bot.journal, since_iso(24))):   # the chart reader's day
        text += "\n" + chart_line
    if not s.trend and (ev_line := events_line(bot.journal, today)):   # the event study's day (hourly agents only)
        text += "\n" + ev_line
    if not s.trend and "memory" in bot.s.mentor_checks and (line := memory_daily_line(bot.journal, since_iso(24))):
        text += "\n" + line   # the memory rule's day, only when the owner switched it on
    text += "\n\n" + goals_text(goals(bot.journal, perf, bot.last_price, trend=s.trend), perf)
    if s.trend and (block := trend_day_text(bot, bot.journal)):
        text += "\n\n" + block
    if card := scorecard_block(bot, bot.journal):
        text += "\n\n" + card
    bot.notes.refresh(bot.last_price, scorecard=card)  # the notebook's PERFORMANCE.md carries today's scorecard
    if block := ai_daily_block(bot):   # the AI desk's practice account, only while it is on, halted or holding positions
        text += "\n\n" + block
    if tg.send(text):
        bot.journal.set("last_daily_report", today)


def trend_decisions(j: Journal, day: str) -> dict[str, dict]:
    """The daily trend rule's decisions on the closes of `day` (made the day after it), the last one per coin, in the
    form of a trend report's coins (notify.trend_lines)."""
    after = dt.date.fromisoformat(day) + dt.timedelta(days=1)
    rows = j.db.execute("SELECT symbol, action, risk_approved, risk_reason, combined_score, reasoning FROM decisions "
                        "WHERE source='trend' AND ts >= ? AND ts < ? ORDER BY id",
                        (after.isoformat(), (after + dt.timedelta(days=1)).isoformat())).fetchall()
    out = {}
    for r in rows:
        reasoning = str(r["reasoning"] or "")
        young = "not enough daily history" in reasoning   # no average yet: its score is a placeholder
        out[r["symbol"]] = {"action": r["action"], "why": reasoning.split(" · ")[0], "approved": bool(r["risk_approved"]),
                            "risk": r["risk_reason"], "gap": None if young else r["combined_score"]}
    return out


def trend_day_text(bot: Orchestrator, j: Journal) -> str:
    """The daily report's look at the trend rule: where the coins stood at its last daily decisions."""
    day = j.get("trend_day")
    coins = trend_decisions(j, day) if day else {}
    if not coins:
        return ""
    positions = j.positions()
    lines = trend_lines(coins, trend.params(bot.base)[0], positions, actions=False)
    return "\n".join([f"📈 Daily trend rule, closes of {day}", *lines,
                      f"{len(positions)} of {bot.base.max_open_positions} slots used"])


def latest_trend_decision(j: Journal, sym: str):
    return j.db.execute("SELECT ts, action, reasoning, risk_reason FROM decisions WHERE symbol=? AND source='trend' "
                        "ORDER BY id DESC LIMIT 1", (sym,)).fetchone()


def trend_strategy_text(bot: Orchestrator, j: Journal) -> str:
    """/strategies with the daily trend rule: the rule and its settings, when it started, each coin's last decision.
    The hourly cards are not touched (Lab.champion() would record one)."""
    s = bot.base
    sma, vol, stop = trend.params(s)
    lines = ["📈 Strategy in force: the daily trend rule (STRATEGY=trend)",
             f"Hold a coin while its finished daily close is above its {sma}-day average; sell after a close at or below. "
             f"Emergency stop {stop:.0%} below the entry "
             + ("(checked by the desk at every market check: paper trading)" if s.mode == "simulation" else "on the exchange")
             + f", no profit target. Each coin's share is "
             f"1/{len(s.symbols)} of the account, smaller for coins swinging more than {vol:.0%} a year, at most "
             f"{s.max_position_pct:.0%}. Decisions once a day after 00:00 UTC, no AI."]
    t_sma, t_vol, t_stop = trend.TESTED
    diffs = ([f"average {sma} days (tested {t_sma})"] if sma != t_sma else []) \
        + ([f"volatility target {vol:.0%} (tested {t_vol:.0%})"] if abs(vol - t_vol) > 1e-9 else []) \
        + ([f"emergency stop {stop:.0%} (tested {t_stop:.0%})"] if abs(stop - t_stop) > 1e-9 else [])
    if (s.trend_sma_days, s.trend_vol_target, s.trend_stop_pct) != (sma, vol, stop):
        lines.append("Your TREND_ settings are outside the allowed ranges, so the tested values are used (see /health).")
    elif diffs:
        lines.append("Different from the tested settings: " + " · ".join(diffs) + ". The test results do not apply as "
                     "they are; /trendtest replays your settings.")
    else:
        lines.append("Settings: as tested.")
    coins = ", ".join(x.removesuffix("USDT") for x in s.symbols)
    lines.append(f"Coins: {coins}" + (" (the coins of the tests)" if set(s.symbols) == set(trend.TESTED_COINS) else "")
                 + f" · {s.max_open_positions} position slots"
                 + (" (fewer than the coins: the strongest are bought first, and a held coin is never swapped for a "
                    "stronger one)" if s.max_open_positions < len(s.symbols) else ""))
    start = (j.get("trend_start") or {}).get("ts")
    lines.append(f"Started: {start[:10] if start else 'not yet (at the first daily decisions)'} · last decided day: "
                 f"{j.get('trend_day') or 'none yet'}")
    lines.append("\nLatest daily decisions:")
    for sym in s.symbols:
        r = latest_trend_decision(j, sym)
        lines.append(f"• {sym.removesuffix('USDT')} {r['action']} on {r['ts'][:10]}: {clean(r['reasoning'], 300)}" if r
                     else f"• {sym.removesuffix('USDT')}: no daily decision yet")
    lines.append("\nThe hourly champion and challengers are kept for STRATEGY=hourly.")
    return "\n".join(lines)


def trend_watchlist_text(s: Settings, j: Journal) -> str:
    """/watchlist with the daily trend rule: the owner's coins and where each stood at its last daily decision."""
    lines = ["🔭 Your coins (SYMBOLS; the scout is off in trend mode)"]
    for sym in s.symbols:
        r = latest_trend_decision(j, sym)
        lines.append(f"• {sym.removesuffix('USDT')}: " + (clean(r["reasoning"], 300) if r else "no daily decision yet"))
    return "\n".join(lines)


def maybe_trend_summary(bot: Orchestrator, tg: Telegram) -> None:
    """Once a day with the daily trend rule: its decisions in one short message, sent silently (it arrives at night for
    an owner in Europe or the Gulf). The step may run on several checks when it is retried: sent once it is final."""
    rep = bot.trend_report
    if rep and (rep.get("final") or rep.get("complete")) and rep.get("day"):
        bot.journal.set("trend_summary_pending", rep)   # kept until delivered: a failed send is tried at the next check
    rep = bot.journal.get("trend_summary_pending")
    if not tg.enabled or not rep or not rep.get("day"):
        return
    day = rep["day"]
    if bot.journal.get("trend_summary_sent") == day:
        bot.journal.set("trend_summary_pending", None)
        return
    if tg.send(trend_message(rep, bot), silent=True):
        bot.journal.set("trend_summary_sent", day)
        bot.journal.set("trend_summary_pending", None)


def scorecard_block(bot: Orchestrator, j: Journal) -> str:
    """Claude-vs-rules scorecard from real later prices (empty when there is nothing to judge or no data)."""
    if trades_trend(bot):   # it judges the hourly AI's vetoes on hourly candles: nothing of the trend rule's, heavy to fetch
        return ""
    client = bot.market.client
    if client is None:
        return ""

    candles_after = CandleCache(lambda symbol, start_ms, limit: client.klines(symbol, "1h", limit=limit,
                                                                            start_ms=start_ms))
    try:
        claude = claude_scorecard(j, bot.s, candles_after)
        free = []
        if getattr(bot, "free_ai", None):
            card = claude_scorecard(j, bot.s, candles_after, source=f"ai:{bot.free_ai.provider}", name=bot.free_ai.label)
            if card["cases"]:
                free.append((bot.free_ai.label, card))
        news = news_scorecard(j, candles_after)
        # the memory rule's refusals, only while the rule is in force: after the owner switched it off, its old
        # refusals stay out of the scorecard text (which the review digest, an AI prompt, reads) and the report is
        # 1.9.0's; /postmortem memory and POSTMORTEM.md keep its last stored record
        memory_card = checklist_scorecard(j, bot.s, candles_after) if "memory" in bot.s.mentor_checks else {"cases": 0}
        if memory_card["cases"]:
            j.set("memory_scorecard", memory_card)
    except Exception as e:
        log.warning("Scorecard failed: %s", e)
        return ""
    if not claude["cases"] and not news["judged"] and not free and not memory_card["cases"]:
        return ""
    text = scorecard_text(claude, news, float(j.get("ai_spend_total") or 0), free, memory=memory_card)
    j.set("scorecard_text", text)  # reused by the notebook between daily reports
    j.set("news_scorecard", news)  # the head trader tilts thresholds on news only once this shows news predicts
    return text


def report_message(bot: Orchestrator, s: Settings, j: Journal) -> str:
    """/report: performance, goals and the AI/news scorecard, each worked out once."""
    perf = performance(j, bot.last_price)
    card = scorecard_block(bot, j)
    return (report_text(perf) + "\n\n" + goals_text(goals(j, perf, bot.last_price, trend=s.trend), perf)
            + (("\n\n" + card) if card else ""))


def status_extra(bot: Orchestrator, s: Settings, j: Journal | None = None) -> list[str]:
    lines = [f"Next check in about {bot.pace['minutes']} min: {bot.pace['reason']} ({bot.pace['source']})"]
    if s.trend:   # the daily decisions and the slots; `j` is the caller's connection (the Telegram thread has its own)
        j = j or bot.journal
        lines.append(trend_line(bot, j))
        lines.append(f"Position slots: {len(j.positions())} of {s.max_open_positions} in use")
    from .updater import read_status
    if (st := read_status()) and st.get("behind"):
        lines.append("🆕 A new code version is available - send /update" if not st.get("auto_update")
                     else "🆕 A new code version is available - it installs automatically within 30 min")
    if bot.llm and not (s.trend and bot.llm.spent_today <= 0):   # with the trend rule only /review spends
        budget = bot.llm.effective_daily_budget()
        cap = f" of ${budget:.2f} daily cap" if budget else ""
        lines.append(f"Claude spend today: about ${bot.llm.spent_today:.2f}{cap}")
    if getattr(bot, "free_ai", None) and not s.trend:   # the trend rule asks no AI
        lines.append(free_ai_line(bot.free_ai))
    return lines


def default_watchlist(s: Settings) -> dict:
    return {"symbols": list(s.symbols), "reasons": {c: "core coin (always watched)" for c in s.symbols}}


def single_instance(db_path: str):
    """Two desks on one journal would double-trade; hold a lock for the life of the process."""
    lock_path = Path(db_path).with_suffix(".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fh = open(lock_path, "w")
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        raise SystemExit("The desk is already running on this journal (on the server: `desk logs` to watch it, "
                         "`desk stop` first if you really want to run it by hand).")
    return fh


# ---------------------------------------------------------------- the AI desk (1.10.0): practice money, off by default
def ai_daily_block(bot) -> str | None:
    """The AI desk's line for the daily report: only while it is on, halted or holding positions (None otherwise, so a
    desk that never used it reports exactly as before)."""
    desk = getattr(bot, "ai_desk", None)
    if desk is None:
        return None
    try:
        return ai_rep.daily_block(desk.snapshot(main_journal=bot.journal))
    except Exception as e:  # noqa: BLE001 - the report must never fail because of the AI desk
        log.error("The AI desk's line for the daily report failed: %s", desk.describe(e))
        return None


def with_main_journal(bot, fn):
    """Run `fn` with a connection of its own to the MAIN journal: the Telegram thread never shares the trading thread's."""
    path = bot.journal.path
    if path == ":memory:":
        return fn(bot.journal)
    j = Journal(path, bot.base.starting_balance)
    try:
        return fn(j)
    finally:
        j.db.close()


def ai_failure_text(bot, exc: BaseException) -> str:
    """An exception as the AI desk's logs show it: type and message with the desk's keys taken out, no traceback. Never
    raises (a stand-in desk without an AI desk gets just the exception's type)."""
    try:
        return bot.ai_desk.describe(exc)
    except Exception:  # noqa: BLE001
        return type(exc).__name__


AI_BUSY = "🤖 The AI desk's file is busy at this moment (the desk is writing to it). Try again in a minute."


def aitrader_command(bot, arg: str = "") -> str:
    """/aitrader on|off|status|resume (status is the default). Answers from the Telegram thread: it takes no trade lock,
    makes no price download and no Claude call, and creates no file except when the owner says `on`. Anything else than
    the four words (and nothing) gets the usage line and changes nothing. The AI itself never sees any of this."""
    desk = getattr(bot, "ai_desk", None)
    if desk is None:
        return "🤖 This desk has no AI desk."
    word = (arg or "").strip().lower()
    if word not in ("", "status", "on", "off", "resume"):
        return ai_rep.USAGE
    try:
        if word in ("", "status"):
            return ai_rep.status_text(with_main_journal(bot, lambda mj: desk.snapshot(main_journal=mj)))
        if word in ("on", "off"):
            result = desk.set_switch(word)
            ctx = desk.switch_context()   # the rhythm of the running experiment (the setting only for a new one) and its cost
            return ai_rep.switch_reply(result, no_key=bot.llm is None, cost=ctx["cost"], cadence=ctx["cadence"],
                                       cost_hourly=ctx.get("cost_hourly"), coins=ctx.get("coins", 3), cap=ctx.get("cap", 0.0))
        return ai_rep.resume_reply(desk.request_resume())
    except sqlite3.Error as e:   # a busy or unreadable file is not "never switched on"
        log.warning("/aitrader %s: the AI desk's file could not be used: %s", word or "status", desk.describe(e))
        return AI_BUSY
    except Exception as e:  # noqa: BLE001 - say so; the main desk is unaffected
        text = desk.describe(e)      # the keys are taken out of what is logged AND of what the owner is told
        log.error("/aitrader failed: %s", text)
        return f"🤖 The AI desk could not answer: {text} (the main desk is unaffected)."


def ai_handlers(bot, tg=None) -> dict:
    """The Telegram handler for /aitrader. It is registered with the other owner commands, so it has the same
    authorisation: Telegram.handle ignores every chat that is not the owner's before any handler runs."""
    def aitrader_now(arg: str = "") -> str:
        text = aitrader_command(bot, arg)
        if tg is not None and len(text) > MAX_LEN - 100:   # a long status: several messages, split on line breaks
            tg.send_long(text)
            return ""
        return text
    return {"/aitrader": aitrader_now}


def maybe_ai_messages(bot, tg) -> None:
    """Send the AI desk's waiting messages (its first message, the daily round, a failed day, a halt). They wait in the AI
    journal until sent, so a restart or a failed send loses none; a send that succeeds and then crashes before the mark
    is repeated (at-least-once). Main-loop thread only: the outbox is rewritten as a whole. With Telegram off they wait
    (the newest 30 are kept)."""
    desk = getattr(bot, "ai_desk", None)
    if desk is None or not tg.enabled:
        return
    for m in desk.pending_messages():
        if not tg.send_long(m["text"], silent=bool(m.get("silent"))):
            return   # tried again at the next check, in the same order
        desk.mark_sent(m["id"])


AI_WAKE_FLOOR_SECONDS = 60.0   # an AI-only wake is never closer than this to the last one (a stuck round must not spin under the lock)


def ai_wake_in(bot, left: float) -> float | None:
    """Seconds to wait until the AI desk's OWN step, when that comes before the main desk's next check (`left` seconds away);
    None when the main check comes first or the AI desk wants no step (switched off, halted, a daily experiment, no file). An
    hourly AI desk has to be looked at inside hh:01 to hh:44 of every hour, and the main desk's checks can be further apart
    than that (its pace is up to an hour), so between two main checks the loop wakes only the AI desk. Never raises."""
    fn = getattr(getattr(bot, "ai_desk", None), "next_wake_seconds", None)
    if fn is None:
        return None
    try:
        wake = fn()
    except Exception:  # noqa: BLE001 - the main loop must never stop because of the AI desk
        return None
    if wake is None or not math.isfinite(wake):
        return None
    wait = max(AI_WAKE_FLOOR_SECONDS, float(wake))
    return wait if wait < left else None


def wait_for_next_check(stop, seconds: float, bot, run_ai_step, clock=time.monotonic) -> bool:
    """Wait for the main desk's next check, `seconds` away; True when `stop` was set meanwhile. With no hourly AI desk this is
    exactly the single `stop.wait(seconds)` the loop always made. With one, the wait is cut where the AI desk wants a step:
    it runs `run_ai_step()` (only the AI desk's step and its messages: never a main check, never a change of the main desk's
    pace or heartbeat) and then goes on waiting for the SAME main deadline, so the main desk's rhythm is what it was."""
    deadline = clock() + seconds
    first = True
    while True:
        left = seconds if first else deadline - clock()
        if left <= 0:
            return False
        pause = ai_wake_in(bot, left)
        if pause is None:
            return stop.wait(left)
        first = False
        if stop.wait(pause):
            return True
        run_ai_step()


def send_ai_backup(bot, tg, week: str) -> None:
    """The AI desk's own file goes with the weekly backup, but only when it exists: a desk that never used the AI desk
    sends exactly what it always did."""
    desk = getattr(bot, "ai_desk", None)
    if desk is None or desk.path() == ":memory:" or not desk.exists():
        return
    source = Path(desk.path())
    target = source.with_name(f"ai-backup-{week}.db")
    try:
        src = sqlite3.connect(f"{source.resolve().as_uri()}?mode=ro", uri=True)
        try:
            with sqlite3.connect(target) as dest:
                src.backup(dest)
        finally:
            src.close()
        tg.send_document(target, f"📦 Weekly backup of the AI desk's practice account ({week}): the evidence of the "
                                 "experiment. Keep it somewhere safe.")
    except (sqlite3.Error, OSError) as e:
        log.warning("AI desk backup failed: %s", desk.describe(e))
    finally:
        target.unlink(missing_ok=True)


def archive_ai_book(db_path: str) -> Path | None:
    """`desk reset` starts the main desk's record again; the AI desk's pass mark compares its account with the main desk
    over the same days, so its file is put aside too (as ai_desk-<time>.db, which the next AI desk counts as an earlier
    attempt) and the experiment starts again from zero. Returns the new name, or None when there was no AI file."""
    book = Path(db_path).with_name(AI_DB_NAME)
    if not book.exists():
        return None
    kept = book.with_name(f"ai_desk-{dt.datetime.now():%Y%m%d-%H%M%S}.db")
    book.rename(kept)
    book.with_suffix(".lock").unlink(missing_ok=True)
    return kept


def weekly_backup(bot: Orchestrator, tg: Telegram) -> None:
    """Once a week, send a copy of the journal to the owner's phone: the demo's evidence should not live
    only on one free server that may be reclaimed."""
    import sqlite3
    week = dt.datetime.now(dt.timezone.utc).strftime("%G-W%V")
    if not tg.enabled or bot.s.db_path == ":memory:" or bot.journal.get("last_backup_week") == week:
        return
    target = Path(bot.s.db_path).with_name(f"journal-backup-{week}.db")
    try:
        with sqlite3.connect(target) as dest:
            bot.journal.db.backup(dest)
        if tg.send_document(target, f"📦 Weekly backup of the trading journal ({week}). Keep it somewhere safe."):
            bot.journal.set("last_backup_week", week)
            send_notebook(bot, tg, f"📒 Weekly notebook ({week}): the same facts as Markdown, for you or for Claude. "
                                   "Start with README.md inside.")
            send_ai_backup(bot, tg, week)
    except (sqlite3.Error, OSError) as e:
        log.warning("Journal backup failed: %s", e)
    finally:
        target.unlink(missing_ok=True)


def send_notebook(bot: Orchestrator, tg: Telegram, caption: str, notes: Notes | None = None) -> bool:
    """Zip the notebook and upload it to the owner's phone."""
    notes = notes or bot.notes
    path = notes.bundle()
    if not path:
        return False
    try:
        return tg.send_document(path, caption)
    finally:
        path.unlink(missing_ok=True)


def run_lab(bot: Orchestrator, tg: Telegram, trade_lock: threading.Lock, reason: str, should_stop=None) -> str:
    """Weekly research + exam + forward tests. Holds the trade lock, so it never interleaves with a trading
    decision (positions keep their stop-loss and take-profit on the exchange meanwhile). `should_stop` is checked
    between tests: a restart stops the lab within seconds instead of being killed after ten minutes."""
    with trade_lock:
        heartbeat(bot, note="weekly strategy lab running (no market checks until it finishes)")
        lab = Lab(bot.base, bot.journal, client=bot.market.client)
        if should_stop:
            lab.should_stop = should_stop
        research = ResearchAgent(bot.ai)   # web research needs Claude; the proposals may come from the free AI
        # after a switch back from the daily trend rule, its trades teach the hourly strategy nothing
        from .notes import card_periods
        lessons = research.lessons(bot.journal, exclude=card_periods(bot.journal.get("strategy_history") or [], "trend"))
        bot.journal.set("lessons", lessons)
        if lessons.get("notes"):
            bot.journal.event("lesson", "; ".join(lessons["notes"]))
        tried = {c["card"]["id"] for c in lab.challengers()}
        study_result, study_card = None, None
        if bot.head:
            try:  # the head trader's threshold study becomes a challenger like any other proposal
                # only coins the exam trades: a threshold for a coin the exam never sees would go live unexamined
                coins = list(dict.fromkeys(list(bot.base.symbols) + list(bot.base.lab_alt_symbols)))
                study_result, study_card = bot.head.study(lab, coins, should_stop=lab.should_stop)
            except LabInterrupted:
                raise
            except Exception as e:  # noqa: BLE001 - the lab must still run without the study
                log.exception("Threshold study failed")
                bot.journal.event("error", f"Threshold study failed: {e}")
        # the proposals stay with Claude (CLAUDE_ONLY in trader/ai_router.py), so the full playbook may go in
        knowledge = lineage_text(bot.journal) + ("\n" + bot.head.playbook(private=True) if bot.head else "")
        proposals = research.propose(lab.champion(), lessons, bot.base.research_candidates, tried, lineage=knowledge)
        if study_card:
            proposals = [study_card] + proposals
        result = lab.run_week(proposals)
        text = week_report(result) + f"\n({reason})"
        if study_result:
            text += "\n" + study_text(study_result)
        if lessons.get("notes"):
            text += "\nLessons from the last 30 days: " + "; ".join(lessons["notes"])
        ideas = getattr(research, "ideas_needing_code", None)
        if ideas:
            text += "\nIdeas that would need new code (for the developer): " + "; ".join(ideas[:3])
        tg.send(text)

        # the week's page in the notebook: what was known and decided, written once and kept
        scorecard = bot.journal.get("scorecard_text") or ""
        perf = performance(bot.journal, bot.last_price)
        perf_text = report_text(perf, title="Performance") + "\n" + goals_text(goals(bot.journal, perf, bot.last_price, trend=bot.base.trend), perf)
        review = None
        if bot.llm:
            data = research.review(bot.notes.digest(bot.last_price, scorecard=scorecard), trend=bot.base.trend)
            if data:
                review = review_text(data, trend=bot.base.trend)
                bot.journal.event("review", "Claude reviewed the notebook: " + str(data.get("summary", ""))[:300])
                bot.journal.set("last_review", {"ts": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
                                                "review": data})
                tg.send_long(clean(review, 12_000))
        week = dt.datetime.now(dt.timezone.utc).strftime("%G-W%V")
        bot.notes.weekly_snapshot(week, [("Laboratory", text), ("Lessons (post-mortem of the last 30 days)",
                                          "\n".join(f"- {n}" for n in lessons.get("notes", [])) or "- nothing notable"),
                                         ("Post-mortem (losers against winners)",
                                          lessons_text(lessons.get("causes") or {})),
                                         ("Threshold study", study_text(study_result) if study_result else ""),
                                         ("Playbook", bot.head.playbook(private=True) if bot.head else ""),
                                         ("Claude's review", review or "(Claude not configured, or unavailable this week)"),
                                         ("Performance", "```\n" + perf_text + "\n```"),
                                         ("The AI versus the rules", "```\n" + scorecard + "\n```" if scorecard else "")])
        bot.notes.refresh(bot.last_price, scorecard=scorecard)
        return text


def maybe_weekly_lab(bot: Orchestrator, tg: Telegram, s: Settings, trade_lock: threading.Lock, should_stop=None) -> None:
    if not s.lab_enabled or s.offline or s.trend:   # the lab tests and promotes hourly strategy cards only
        return
    now = dt.datetime.now(dt.timezone.utc)
    week = now.strftime("%G-W%V")
    if now.weekday() != s.lab_weekday or now.hour < s.daily_report_hour_utc or bot.journal.get("lab_week") == week:
        return
    bot.journal.set("lab_week", week)
    try:
        run_lab(bot, tg, trade_lock, "scheduled weekly run", should_stop=should_stop)
    except LabInterrupted:
        bot.journal.set("lab_week", None)  # it runs again after the restart
        bot.journal.event("lab", "Weekly lab interrupted by a restart; it runs again after the restart")
    except Exception as e:
        log.exception("Weekly lab failed")
        bot.journal.event("error", f"Weekly lab failed: {e}")
        tg.send_once("lab", f"⚠️ The weekly strategy lab failed: {e}. The champion strategy keeps trading.")


def memory_seed_due(bot: Orchestrator, s: Settings, today: str) -> bool:
    """The memory needs a (new) replay seed: the rule is in the strategy in force, the desk trades the hourly agents
    online, and the seed is missing, failed or of another strategy (a seed of the same card with the memory rule
    switched the other way counts: memory.strategy_ids); at most one attempt per UTC day."""
    from .agents import memory
    if s.trend or s.offline or "memory" not in bot.s.mentor_checks or bot.market.client is None:
        return False
    seed = bot.journal.get("memory_seed") or {}
    if seed.get("tried_day") == today:
        return False
    return not seed or bool(seed.get("error")) or seed.get("card_id") not in memory.strategy_ids(bot.card)


def memory_seed_requested(bot: Orchestrator, s: Settings) -> bool:
    """A /postmortem seed that a restart stopped (state memory_seed_requested): it runs after the restart, whether the
    rule is on or off, and the result goes to the phone as the request promised."""
    if s.trend or s.offline or bot.market.client is None:
        return False
    return bool(bot.journal.get("memory_seed_requested"))


# one replay seed at a time: /postmortem seed taps and the automatic seed never queue a second full replay
SEED_RUNNING = threading.Lock()
SEED_BUSY = "🧠 A replay is already running; the result arrives here."


def run_memory_seed(bot: Orchestrator, tg: Telegram, trade_lock: threading.Lock, should_stop=None) -> dict:
    """Replay the strategy in force to fill the memory (trader/agents/memory.py run_seed). Holds the trade lock like the
    weekly lab: market checks wait meanwhile, positions keep their exchange stops. One Telegram line at the end. The
    caller holds SEED_RUNNING. A stop of the desk raises memory.SeedInterrupted: no message; it runs after the
    restart (the automatic seed is still due; a /postmortem seed is kept as memory_seed_requested)."""
    from .agents import memory
    from .strategy import StrategyCard
    with trade_lock:
        heartbeat(bot, note="filling the memory from a replay (no market checks until it finishes)")
        card = bot.card or StrategyCard.from_settings(bot.base)
        meta = memory.run_seed(bot.base, card, bot.journal, bot.market.client, seed_coins(bot.base),
                               int(time.time() * 1000), should_stop=should_stop)
    bot.journal.set("memory_seed_requested", None)   # the replay ended (filled, not needed or failed): answered
    text = seed_done_text(meta, "memory" in bot.s.mentor_checks)
    bot.journal.event("memory", text.removeprefix("🧠 ").removeprefix("⚠️ "))
    tg.send(text)
    return meta


def maybe_memory_seed(bot: Orchestrator, tg: Telegram, s: Settings, trade_lock: threading.Lock, should_stop=None) -> None:
    """Right after the weekly lab: fill the memory automatically when the memory rule is on and has no seed of the
    strategy in force (at most one attempt per UTC day; nothing at all with the rule off, or while the desk stops),
    and run a /postmortem seed that a restart stopped (memory_seed_requested), also with the rule off."""
    from .agents.memory import SeedInterrupted
    today = dt.datetime.now(dt.timezone.utc).date().isoformat()
    if should_stop and should_stop():
        return
    try:
        due = memory_seed_due(bot, s, today) or memory_seed_requested(bot, s)
        if due and SEED_RUNNING.acquire(blocking=False):   # busy: that replay covers it
            try:
                run_memory_seed(bot, tg, trade_lock, should_stop=should_stop)
            finally:
                SEED_RUNNING.release()
    except SeedInterrupted:
        bot.journal.event("memory", "Filling the memory was interrupted by a restart; it runs again after the restart")
    except Exception as e:  # noqa: BLE001 - the desk trades normally without a seed
        log.exception("Memory seed failed")
        bot.journal.event("error", f"Memory seed failed: {e}")
        if bot.journal.get("memory_seed_requested"):   # answer the owner's request once; no retry at every check
            bot.journal.set("memory_seed_requested", None)
            tg.send(f"⚠️ The memory could not be filled: {e}. The desk trades normally meanwhile.")


def ai_budget(bot: Orchestrator, j: Journal, arg: str = "") -> str:
    """/aibudget: show Claude's daily cap and today's spend per agent; '/aibudget 3' sets $3 a day (kept across restarts,
    applied at once); '/aibudget default' goes back to the settings file. Changes are logged in the diary."""
    llm = bot.llm
    free = getattr(bot, "free_ai", None)
    trend_mode = trades_trend(bot)   # the daily trend rule asks no AI about trades: only /review spends
    ai_on = ai_desk_on(bot)          # the AI desk (practice money) also asks Claude, once a day (or an hour)
    rhythm = ai_rhythm(bot) if ai_on else "once a day"
    if not llm:
        if ai_on:
            return ("Claude is not configured on this desk (no API key), so there is no AI bill. The AI desk (practice "
                    "money) is switched on and will say every day that it cannot decide without Claude; "
                    "/aitrader off switches it off.")
        if trend_mode:
            return ("Claude is not configured on this desk (no API key), so there is no AI bill. The daily trend rule "
                    "asks no AI about trades; only /review would use Claude.")
        if free:
            return ("Claude is not configured, so there is no AI bill: the free AI answers within its daily allowance.\n"
                    + free_ai_line(free))
        return "Claude is not configured on this desk (no API key), so there is no AI budget. The free rules decide."
    note = (" With the daily trend rule only /review and the AI desk (practice money) use Claude." if ai_on else
            " With the daily trend rule only /review uses Claude.") if trend_mode else ""
    arg = arg.strip().lower().lstrip("$")
    if arg in ("default", "reset"):
        j.set("ai_budget_override", None)
        llm.daily_budget = bot.base.ai_daily_budget_usd
        llm.pct_daily_budget = bot.base.starting_balance * bot.base.ai_pct_month() / 100 / 30 if bot.base.ai_pct_month() else 0.0
        llm.budget_hit = False
        j.event("owner", f"Claude's daily budget back to the settings: ${llm.effective_daily_budget():.2f}")
        return f"✅ Claude's daily budget is back to the settings file: ${llm.effective_daily_budget():.2f} a day." + note
    if arg:
        try:
            usd = float(arg)
        except ValueError:
            return "Usage: /aibudget, /aibudget 3 (dollars a day) or /aibudget default"
        if not 0 < usd <= AI_BUDGET_CEILING_USD:
            return f"Choose an amount above $0 and at most ${AI_BUDGET_CEILING_USD:g} a day."
        j.set("ai_budget_override", {"usd_per_day": usd, "set_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
                                     "by": "owner"})
        llm.daily_budget, llm.pct_daily_budget = usd, 0.0
        llm.budget_hit = llm.spent_today >= usd
        j.event("owner", f"Claude's daily budget set to ${usd:.2f} a day")
        return (f"✅ Claude may now spend up to ${usd:.2f} a day (at most ${usd * 30:,.0f} a month of real money). It applies "
                f"now and after restarts; /aibudget default goes back to the settings file.") + note
    by = llm.by_caller or {}
    cap = llm.effective_daily_budget()
    used_up = (("/review and the AI desk wait until then" if ai_on else "/review waits until then") if trend_mode else
               "the free AI, then the free rules, answer" if free else "free rules")
    lines = ["💸 Claude's budget: " + (f"${cap:.2f} a day" if cap else "no daily cap") + f" on {llm.model}; "
             f"spent today ${llm.spent_today:.2f}"
             + ((" (used up until 00:00 UTC: " + used_up + ")") if llm.budget_hit else "")]
    if trend_mode:
        lines.append("The daily trend rule asks no AI about trades: only /review uses Claude."
                     + (f" The AI desk (practice money) also asks Claude {rhythm}." if ai_on else ""))
    elif ai_on:
        lines.append(f"The AI desk (practice money) also asks Claude {rhythm}.")
    if j.get("ai_budget_override"):
        lines.append(f"Set by you with /aibudget on {j.get('ai_budget_override')['set_at'][:10]}.")
    for name, label in (("news", "News"), ("decision", "Buy/sell decisions"), ("scout", "Coin scout"),
                        ("research", "Strategy research"), ("review", "Reviews"),
                        ("aitrader", "AI desk (practice money)")):
        c = by.get(name) or {}
        if c.get("calls"):
            lines.append(f"• {label}: {c['calls']} calls, ${c['usd']:.2f}")
    now = dt.datetime.now(dt.timezone.utc)
    hours = max(1.0, now.hour + now.minute / 60)
    if free and not trend_mode:
        lines.append(free_ai_line(free))
    if not trend_mode:   # the trend rule spends only on an occasional /review: a daily pace would mislead
        lines.append(f"At today's pace about ${llm.spent_today / hours * 24 * 30:,.0f} a month.")
    lines.append(f"Change it with /aibudget 3 "
                 f"(dollars a day, at most ${AI_BUDGET_CEILING_USD:g}). A cheaper model (CLAUDE_MODEL=claude-haiku-5-5 in desk "
                 "setup) does the same work for a fraction of the cost.")
    return "\n".join(lines)


def ai_command(bot: Orchestrator, j: Journal, arg: str = "") -> str:
    """/ai: who answers the agents' questions, in which order, and the free AI's day. '/ai free-first' or
    '/ai claude-first' changes the order at once and keeps it across restarts."""
    free, claude, router = getattr(bot, "free_ai", None), bot.llm, getattr(bot, "ai", None)
    arg = arg.strip().lower()
    if trades_trend(bot):   # the daily trend rule asks no AI about trades: the order is a setting of the hourly strategy
        if arg and arg != "default" and arg not in ORDERS:
            return "Usage: /ai, /ai free-first, /ai claude-first or /ai default"
        if arg:
            return ("The AI order (free-first or claude-first) applies to the hourly strategy (STRATEGY=hourly): nothing "
                    "changed. The daily trend rule asks no AI about trades; only /review uses Claude.")
        lines = ["🤖 The desk's AIs", "The daily trend rule asks no AI about trades: the rule decides alone. Only /review "
                 "uses Claude" + (f", and the AI desk (practice money) {ai_rhythm(bot)}." if ai_desk_on(bot) else ".")]
        if claude:
            budget = claude.effective_daily_budget()
            lines.append(f"Claude ({claude.model}): ${claude.spent_today:.2f} spent today "
                         + (f"of ${budget:.2f}" if budget else "(no daily cap)") + " (/aibudget to change)")
        else:
            lines.append("Claude is not configured, so /review is not available (desk setup adds it).")
        if free:
            lines.append(f"The free AI ({free.label}) is set up but not used by the daily trend rule; it answers again "
                         "with STRATEGY=hourly.")
        return "\n".join(lines)
    if arg == "default":
        j.set("ai_order_override", None)
        if isinstance(router, AIRouter):
            router.order = bot.base.ai_order if bot.base.ai_order in ORDERS else "free-first"
        j.event("owner", "AI order back to the settings file")
        return f"✅ Back to the settings file: {bot.base.ai_order if bot.base.ai_order in ORDERS else 'free-first'}."
    if arg:
        if arg not in ORDERS:
            return "Usage: /ai, /ai free-first, /ai claude-first or /ai default"
        if not (free and claude):
            return "Both a free AI and Claude are needed to choose an order (desk setup adds the missing one)."
        router.order = arg
        # stamped with the setting it replaces: a later change of AI_ORDER in desk setup wins over this choice
        j.set("ai_order_override", {"order": arg, "settings": bot.base.ai_order,
                                    "set_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")})
        j.event("owner", f"AI order set to {arg}")
        return ("✅ The free AI answers first now; Claude only when it cannot (saves money)." if arg == "free-first" else
                "✅ Claude answers first now while its daily budget lasts; the free AI after (best judgement).")
    if not (free or claude):
        return ("No AI is configured: the built-in rules decide. A free AI costs nothing: run desk setup on the server "
                "and choose Google Gemini (see the guide, 'Add a free AI').")
    order = getattr(router, "order", "free-first") if free and claude else ""
    lines = ["🤖 The desk's AIs"]
    if free and claude:
        lines.append(("Order: the free AI first, Claude when it cannot answer, then the free rules (/ai claude-first "
                      "to change)") if order == "free-first" else
                     "Order: Claude first while its budget lasts, then the free AI, then the free rules (/ai free-first "
                     "to change)")
    if free:
        lines.append(free_ai_line(free))
        if free.preset.trains_on_free_data:
            lines.append("Note: on its free tier this provider may use what it reads to improve its models; the desk sends "
                         "it only public headlines, market numbers and its strategy rules, never balances, keys or the "
                         "notebook.")
    if claude:
        budget = claude.effective_daily_budget()
        lines.append(f"Claude ({claude.model}): ${claude.spent_today:.2f} spent today "
                     + (f"of ${budget:.2f}" if budget else "(no daily cap)") + " (/aibudget to change)")
        lines.append("Always Claude: web research (scout, weekly lab), the lab's strategy proposals and /review of the "
                     "private notebook.")
    else:
        lines.append("Claude is not configured: no web research (the scout judges from market data), the lab tests "
                     "rule-based variations of the strategy, and no /review.")
    return "\n".join(lines)


WARMUP_DAYS = 230   # history before a replayed period: the 200-day average plus a margin
TREND_NO_LAB = ("The weekly strategy lab is not used with the daily trend rule (STRATEGY=trend): it tests and "
                "promotes hourly strategies only. To measure the trend rule on more history, send /trendtest 1000.")


def rules_replay(bot: Orchestrator, symbols: list[str], period: float) -> dict | None:
    """The rule core over the same period and coins, with the strategy in force and real prices (for /diagnose).
    Uses the card's own rules, so it never changes what the live desk decides meanwhile."""
    from .agents.decision import DecisionAgent
    from .backtest import Backtest, fetch_history
    client = bot.market.client
    if client is None:
        return None
    if bot.base.trend:   # the daily trend rule on the owner's coins (its shares depend on how many there are)
        from . import trend
        now_ms = int(time.time() * 1000)
        need = trend.window(trend.params(bot.base)[0]) + 2
        hist = {sym: trend.fetch_daily(client, sym, int(period) + need, now_ms) for sym in bot.base.symbols}
        return trend.backtest(bot.base, hist, start_ms=now_ms - int(period * trend.DAY_MS))
    # the checklist's 200-day average and the indicators need history before the period: without it the replay's
    # rules are looser than the live desk's (a check without enough history is "unknown" and does not block)
    n = int(period) + WARMUP_DAYS
    hist = {sym: fetch_history(client, sym, n, bot.s.interval) for sym in symbols}
    btc = hist.get("BTCUSDT") or fetch_history(client, "BTCUSDT", n, bot.s.interval)
    return Backtest(bot.s, hist, decision=DecisionAgent.for_card(bot.card) if bot.card else None,
                    days=period, btc_history=btc).run()


def maybe_pulse(bot: Orchestrator, tg: Telegram, s: Settings) -> None:
    """Every PULSE_HOURS: what the desk did, so a silent phone always means something is wrong. And straight
    away, at most twice a day: one rule refusing every buy signal for a day (a sign of a broken setting)."""
    if (stuck := stuck_rule_for(bot, bot.journal)):   # only decisions under the strategy now in force
        window = "since the daily trend rule started (last 7 days at most)" if s.trend else "last 24 hours at most"
        tg.send_once("stuck-rule", f"🛑 '{stuck[0]}' refused every one of the {stuck[1]} buy signals made under the current "
                                   f"strategy ({window}). That usually means a setting the rule can never "
                                   "accept. Send /health.", every_hours=12)
    now = dt.datetime.now(dt.timezone.utc)
    # the daily trend decisions late or given up: said from 02:00 UTC (a retry at 00:45 is normal), every 6 hours
    state = trend_state(bot, bot.journal) if s.trend else {}
    if state.get("late") and now.hour >= 2:   # given up for the day: said once already (the day's summary and alert)
        late = state["warning"]
        tg.send_once("trend-late", f"⏰ {late[0].upper() + late[1:]}. Open positions keep their emergency stop "
                                   "meanwhile. (Repeats at most every 6 hours.)", every_hours=6)
    if not tg.enabled or not s.pulse_hours:
        return
    last = bot.journal.get("last_pulse")
    if last and (now - dt.datetime.fromisoformat(last)).total_seconds() < s.pulse_hours * 3600:
        return
    if tg.send(pulse_text(bot, bot.journal, s.pulse_hours, version_string())):
        bot.journal.set("last_pulse", now.isoformat(timespec="seconds"))


def heartbeat(bot: Orchestrator, cycle: int = 0, note: str = "", seconds: float | None = None) -> None:
    """After every check: the time, for /health, the pulse and the update job's watchdog (a separate process
    that notices when the desk has stopped checking the market). `seconds`: how long the check took, so /health can
    say whether the server keeps up (the last 96 checks are kept)."""
    beat = {"ts": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"), "cycle": cycle,
            "next_minutes": bot.pace["minutes"], "version": version_string(), "note": note}
    if seconds is not None:
        beat["seconds"] = round(seconds, 1)
        bot.journal.set("check_seconds", ((bot.journal.get("check_seconds") or []) + [round(seconds, 1)])[-96:])
    if trades_trend(bot):   # the last finished day the daily trend rule decided
        beat["trend_day"] = bot.journal.get("trend_day")
    bot.journal.set("heartbeat", beat)
    if not bot.s.offline and bot.s.db_path != ":memory:":
        write_json(HEARTBEAT, beat)


def record_errors(bot: Orchestrator, summary: list[dict], seen: dict) -> None:
    """Errors in a check go to the diary (once per agent and coin per 6 hours), so /agents can say who is failing."""
    now = dt.datetime.now(dt.timezone.utc).timestamp()
    for r in summary:
        if "error" not in r or r.get("symbol") == "TREND":   # the trend step's give-up is in the diary already
            continue
        key = (r.get("stage", ""), r["symbol"])
        text = f"{r.get('stage', 'check')} {r['symbol']}: {r['error']}"[:400]
        last = seen.get(key)
        if last and last[0] == text and now - last[1] < 6 * 3600:
            continue
        seen[key] = (text, now)
        bot.journal.event("error", text[0].upper() + text[1:])


def start_checks(bot: Orchestrator, s: Settings) -> list[str]:
    """Messages for the owner at start: a corrected old setting, a strategy replaced, settings that cannot work,
    and the version change since the last start."""
    out = []
    for m in s.migrations:
        out.append(f"🔧 Settings corrected at start: {m}. Nothing for you to do; `desk setup` saves it to the file.")
        bot.journal.event("strategy", f"Settings corrected at start: {m}")
    out += bot.apply_budget_change()
    out += bot.note_strategy_mode()
    bot.apply_champion()
    if bot.champion_note:
        out.append(f"🔧 Strategy in force updated because {bot.champion_note}.")
    for p in s.problems(ai_cost=ai_rhythm(bot) == "once an hour"):   # a running daily AI experiment has no hourly cost to warn about
        out.append(format_problem(p, ". Fix it with `desk setup` on the server."))
        if not p.startswith(AI_COST_NOTE):   # a cost note is information, not an error: no error row for it
            bot.journal.event("error", f"Settings problem: {p}")
    current = {"version": version_string(), "revision": revision()}
    prev = bot.journal.get("running_version")
    if prev and prev.get("revision") != current["revision"]:
        out.append(f"✅ Update confirmed: the desk now runs version {current['version']} (before: {prev.get('version')}).")
        bot.journal.event("update", f"Now running version {current['version']} (before: {prev.get('version')})")
    bot.journal.set("running_version", current)
    return out


def start_summary(bot: Orchestrator, s: Settings) -> dict:
    """What the start messages say: the mode, the strategy (named for the daily trend rule only), who decides, the
    pace of the checks and the coins."""
    mode = "Binance testnet demo account (fake money)" if s.mode == "testnet" and not s.offline else \
        "offline test (made-up prices)" if s.offline else "paper trading at real prices"
    if s.trend:   # the rule decides alone; the checks between the daily decisions watch prices and protection
        sma, _, stop_pct = trend.params(s)
        strategy = f"daily trend rule ({sma}-day average, {stop_pct:.0%} emergency stop)"
        ai = "none for trading (Claude only for /review)" if s.use_claude else "none (the rule decides alone)"
        watch = "the simulated stop orders" if s.mode == "simulation" or s.offline else "exchange protection"
        pace = (f"every {s.cycle_minutes} min (prices and {watch}; the trend decisions once a day after 00:00 UTC)")
    else:
        strategy = None
        ais = ([f"free AI {bot.free_ai.label} ({', '.join(bot.free_ai.models)})"] if bot.free_ai else []) \
            + ([f"Claude ({s.claude_model})"] if s.use_claude else [])
        if bot.free_ai and s.use_claude and getattr(bot.ai, "order", "") == "claude-first":
            ais.reverse()
        ai = (" first, then ".join(ais) + ", then the built-in rules") if ais else "built-in rules"
        pace = f"every {s.cycle_minutes} min" + (
            f" (the AI may adjust it between {s.min_check_minutes} and {s.max_check_minutes})" if ais else "")
    if ai_desk_on(bot):   # the AI desk (practice money) asks Claude once a day (or an hour), whatever the main strategy is
        ai += f"; the AI desk (practice money) asks Claude {ai_rhythm(bot)}"
    coins = ", ".join(s.symbols) + (f" + scout picks (up to {s.max_coins} coins)" if bot.scout else "")
    return {"mode": mode, "strategy": strategy, "ai": ai, "pace": pace, "coins": coins}


def cmd_run(s: Settings, args) -> None:
    lock = single_instance(s.db_path)  # held until exit (see the end of this function)
    bot = Orchestrator(s)
    trade_lock = threading.Lock()
    stop = threading.Event()  # a restart (update, reboot) waits for the current check to finish; the lab stops early
    tg = Telegram(s.telegram_token, s.telegram_chat_id) if not s.offline else Telegram("")
    info = start_summary(bot, s)
    mode, strategy, ai, pace, coins = info["mode"], info["strategy"], info["ai"], info["pace"], info["coins"]
    print(f"Version {version_string()}  Mode: {mode}  " + (f"Strategy: {strategy}  " if strategy else "")
          + f"AI: {ai}  checks: {pace}\nCoins: {coins}  journal: {s.db_path}")
    if s.offline and s.trend:
        print("Note: the daily trend rule decides once a day, so an offline run makes one daily decision per real day. "
              "To see the rule over years: python -m trader backtest --strategy trend (on the server: desk backtest "
              "--strategy trend), or /trendtest on Telegram.")
    bot.journal.event("start", f"Desk started: {mode}; " + (f"strategy: {strategy}; " if strategy else "")
                      + f"AI: {ai}; coins: {coins}; checks {pace}; version {bot.notes.version()}")
    started_at = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
    if not s.offline and s.db_path != ":memory:":  # the update job waits for this file to confirm a new version started
        write_json(DESK_STARTED, {"version": version_string(), "revision": revision(), "pid": os.getpid(),
                                  "started_at": started_at})
    notices = start_checks(bot, s)
    for line in notices:
        print(line)
    if bot.journal.get("last_pulse") is None:
        bot.journal.set("last_pulse", started_at)

    if tg.enabled:
        if bot.journal.get("last_daily_report") is None:  # first start: first daily report tomorrow
            bot.journal.set("last_daily_report", dt.datetime.now(dt.timezone.utc).date().isoformat())
        tg.send(f"🚀 Trading desk started (version {version_string()})\nMode: {mode}\n"
                + (f"Strategy: {strategy}\n" if strategy else "") + f"AI: {ai}\nCoins: {coins}\n"
                f"Budget: ${s.starting_balance:,.0f} · checks {pace}\n\n{help_text(s, ai_desk_on(bot))}")
        if notices:
            tg.send("\n\n".join(notices))

        def watched(j: Journal) -> list[str]:
            if s.trend:   # the owner's coins; the scout's old watchlist is not used
                return list(s.symbols)
            return (j.get("watchlist") or default_watchlist(s))["symbols"]

        def update_now() -> str:
            from .updater import request_update, updater_installed
            if not updater_installed():
                return "Automatic updates are not set up on this machine. On the server, run:  desk update"
            request_update()
            return "⏳ Checking GitHub for new code now. You'll get a message with the result within a few minutes."

        from .updater import version_text
        phone: dict = {"session": None}   # the /setup conversation in progress (the Telegram thread only)

        def setup_now():
            from dotenv import dotenv_values
            from .binance_client import BinanceError
            from .remote_setup import NAMES, PhoneSetup, describe, pending_request
            from .setup_wizard import check_binance, check_demo_prices, check_symbol
            from .updater import DATA, updater_installed
            if not updater_installed():
                return ("The phone setup needs the server's update job (installed by deploy/setup.sh). On this machine "
                        "run:  python -m trader setup")
            saved = {k: v for k, v in dotenv_values(ENV_PATH).items() if v is not None} if ENV_PATH.exists() else {}
            waiting = pending_request(DATA)   # confirmed earlier, not applied yet: shown as the settings now

            def check_keys():
                try:
                    check_binance(saved.get("BINANCE_TESTNET_API_KEY", ""), saved.get("BINANCE_TESTNET_API_SECRET", ""))
                except BinanceError as e:
                    return str(e)[:150]
                except Exception:  # noqa: BLE001 - network trouble: not the keys' fault, but not checked either
                    return "Binance could not be reached to check them; try again later"
                return None
            held = with_journal(s, lambda j: list(j.positions()))
            phone["session"] = PhoneSetup({**saved, **waiting}, check_symbol=check_symbol, demo_warnings=check_demo_prices,
                                          check_keys=check_keys, held=held)
            text, buttons = phone["session"].start()
            if waiting:
                text = ("⏳ Sent earlier and not applied yet (the update job is busy): "
                        + "; ".join(f"{NAMES.get(k, k)} → {describe(k, v)}" for k, v in waiting.items())
                        + ". They are shown below as the settings now, and are kept when you apply more changes.\n\n"
                        + text)
            return text, buttons

        def phone_answer(text: str):
            """A plain message (not a /command) while /setup is open; None otherwise (then /help answers)."""
            session = phone["session"]
            if session is None:
                return None
            if session.expired:
                phone["session"] = None
                return ("The phone setup timed out (15 minutes without an answer); nothing was changed. Send /setup "
                        "to start again.", None)
            reply = session.answer(text)
            if session.cancelled:
                phone["session"] = None
            elif session.done:
                from .remote_setup import NAMES, describe, write_request
                from .updater import DATA, request_update
                phone["session"] = None
                write_request(DATA, session.pending)
                request_update(purpose="settings")
                changed = "; ".join(f"{NAMES[k]} → {describe(k, v)}" for k, v in session.pending.items())
                with_journal(s, lambda j: j.event("owner", f"Settings change sent from the phone: {changed}"))
                return ("⏳ Sent to the server. The update job checks the settings, applies them and restarts the desk "
                        "within a few minutes (it finishes its current market check first); you'll get a message with "
                        "the result.", None)
            return reply

        def cancel_now():
            if phone["session"] is None:
                return "Nothing to cancel."
            phone["session"] = None
            return "Phone setup cancelled; nothing was changed.", None

        def lab_status() -> str:
            if s.trend:   # the rule's own status; the hourly cards stay untouched
                return with_journal(s, lambda j: trend_strategy_text(bot, j))
            return with_journal(s, lambda j: lab_status_text(Lab(bot.base, j, client=None)))

        def approve(arg: str) -> str:
            if s.trend:
                return TREND_NO_CARDS
            card_id = arg.strip().lower()
            if not card_id:
                return "Usage: /approve <id>  (ids are shown by /strategies)"
            card = with_journal(s, lambda j: Lab(bot.base, j, client=None).promote(card_id, by="owner"))
            if not card:
                return f"No challenger [{card_id}] is ready to approve. See /strategies."
            stored = "" if card.id == card_id else (     # stored with the other memory choice: the ids differ
                f" (the challenger [{card_id}] with your current choice of the memory rule: "
                f"{'on' if 'memory' in card.checks else 'off'})")
            return (f"✅ Promoted {card.name} [{card.id}]{stored}. The desk switches at its next check.\n"
                    f"{card.describe_diff(bot.card)}")

        def reject(arg: str) -> str:
            if s.trend:
                return TREND_NO_CARDS
            ok = with_journal(s, lambda j: Lab(bot.base, j, client=None).reject(arg.strip().lower()))
            return "Rejected." if ok else "No such challenger (or it is already the champion). See /strategies."

        def lab_now() -> str:
            if s.trend:
                return TREND_NO_LAB
            if not s.lab_enabled:
                return "The strategy lab is switched off (LAB_ENABLED=false)."
            def lab_thread():
                try:
                    run_lab(bot, tg, trade_lock, "requested on Telegram", should_stop=stop.is_set)
                except LabInterrupted:
                    pass  # the desk is stopping
                except Exception as e:  # noqa: BLE001
                    log.exception("Lab failed")
                    tg.send(f"⚠️ The strategy lab failed: {e}. The strategy in force keeps trading.")
            threading.Thread(target=lab_thread, daemon=True).start()
            return "🔬 Lab started: downloading history and testing challengers. Results arrive here in a few minutes."

        def playbook_now() -> str:
            if s.trend:
                return ("The head trader is not used by the daily trend rule (STRATEGY=trend): no AI decides a trade, "
                        "so there is no AI budget to pace and no threshold to tilt.")
            if not bot.head:
                return "The head trader is switched off (HEAD_TRADER=false)."
            text = with_journal(s, lambda j: HeadTraderAgent(bot.base, j, bot.ai).playbook(private=True))
            plan = bot.head.last_plan
            budget = ""
            if plan:
                budget = (f"\n\nAI budget at the last check: asked for {', '.join(plan['allowed']) or 'nobody'}"
                          + (f"; skipped {', '.join(plan['skipped'])}" if plan.get("skipped") else "") + f". {plan['why']}.")
            return "📒 Desk playbook (what every agent is told)\n" + (clean(text, 3000) or "Nothing learned yet: the first "
                                                                      "lab run and the first trades fill this in.") + budget

        def health_now() -> str:
            from .updater import installed_version
            return with_journal(s, lambda j: health_text(bot, j, version_string(), started_at, read_status(),
                                                         installed_version()))

        def agents_now(arg: str = "") -> str:
            try:
                days = max(1.0, min(90.0, float(arg))) if arg.strip() else 7.0
            except ValueError:
                days = 7.0
            return with_journal(s, lambda j: agents_text(bot, j, days))

        def chart_now(arg: str = "") -> str:
            text = with_journal(s, lambda j: chart_text(bot, j, arg))
            if len(text) > MAX_LEN - 100:   # many coins: several messages, split on line breaks (as /diagnose)
                tg.send_long(text)
                return ""
            return text

        def chart_tags() -> dict[str, str] | None:
            """The regime tag per coin for /status (a copy of the desk's dict: the trading thread writes it)."""
            return None if s.trend else {sym: ChartEventsAgent.tag(r) for sym, r in dict(bot.charts).items()}

        def diagnose_now(arg: str = "") -> str:
            try:
                days = max(0.5, min(30.0, float(arg))) if arg.strip() else 7.0
            except ValueError:
                days = 7.0

            def work() -> None:
                try:
                    tg.send_long(with_journal(s, lambda j: diagnose_text(
                        bot, j, days, lambda symbols, period: rules_replay(bot, symbols, period))))
                except Exception as e:  # noqa: BLE001 - a report must never take the desk down
                    log.exception("Diagnosis failed")
                    tg.send(f"⚠️ The diagnosis failed: {e}")
            threading.Thread(target=work, daemon=True).start()
            return (f"🔎 Reading the last {days:g} days of the desk's records and replaying its rules on the same prices. "
                    "The report arrives here in a minute or two.")

        def trendtest_now(arg: str = "") -> str:
            from . import trend
            try:
                days = int(max(30, min(1500, float(arg)))) if arg.strip() else 365
            except ValueError:
                days = 365
            if bot.market.client is None:
                return "The replay needs Binance's public prices, which offline mode does not read."
            ts = trend.preview_settings(bot.base)
            start = with_journal(s, lambda j: j.get("starting_balance"))   # this thread's own connection
            ts = dataclasses.replace(ts, starting_balance=float(start or ts.starting_balance))

            def work() -> None:
                try:
                    now_ms = int(time.time() * 1000)
                    need = trend.window(trend.params(ts)[0]) + 2
                    hist = {sym: trend.fetch_daily(bot.market.client, sym, days + need, now_ms) for sym in ts.symbols}
                    r = trend.backtest(ts, hist, start_ms=now_ms - days * trend.DAY_MS)
                    tg.send(trend.result_text(r, ts, days) + ("" if s.trend else
                            "\n\nThe desk trades the hourly strategy now. To switch: `desk setup` on the server, "
                            "strategy question: choose the daily trend rule."))
                except Exception as e:  # noqa: BLE001 - a report must never take the desk down
                    log.exception("Trend replay failed")
                    tg.send(f"⚠️ The trend replay failed: {e}")
            threading.Thread(target=work, daemon=True).start()
            return f"📈 Replaying the daily trend rule over the last {days} days. The result arrives here in a minute."

        library_job: dict = {"proc": None, "started": 0.0}       # used by the Telegram thread only

        def library_now(arg: str = "") -> str:
            """/library: the strategy library in a separate low-priority process (it cannot slow the market checks,
            and gives all its memory back when it ends); one waiter thread sends the summary. /library last: the
            latest saved result."""
            from .library_data import cache_dir
            from .library_report import (BUSY_TEXT, NO_RUN_TEXT, OFFLINE_TEXT, TIMEOUT_TEXT, failure_text,
                                         killed_text, running_text, start_text, summary_text)
            word = arg.strip().lower().replace("-", "").replace(" ", "")
            if word == "last":
                report = with_journal(s, lambda j: j.get("library_report"))
                return summary_text(report)[:MAX_LEN] if report else NO_RUN_TEXT
            if s.offline or bot.market.client is None:
                return OFFLINE_TEXT
            p = library_job["proc"]
            if p is not None and p.poll() is None:
                return running_text(library_job["started"])
            directory = cache_dir(s)
            directory.mkdir(parents=True, exist_ok=True)
            started_iso = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
            report_path, log_path = directory / "report.json", directory / "run.log"
            first = not (directory / "candles").exists()
            log_fh = open(log_path, "w")
            # Progress lines go to run.log (no --quiet), so a run the server stops still shows how far it got.
            p = subprocess.Popen([sys.executable, "-m", "trader", "library", "--save", "--low-priority", "--report",
                                  str(report_path)] + (["--no-hourly"] if word == "nohourly" else []),
                                 cwd=str(ROOT), stdin=subprocess.DEVNULL, stdout=log_fh, stderr=subprocess.STDOUT)
            try:      # lowest priority from its first instruction (importing the desk's code takes a second of CPU)
                os.setpriority(os.PRIO_PROCESS, p.pid, 19)
            except (AttributeError, OSError, TypeError):
                pass  # the child lowers its own priority too, a moment later
            library_job.update(proc=p, started=time.time())

            def wait() -> None:
                try:
                    code = p.wait(timeout=LIBRARY_TIMEOUT)
                except subprocess.TimeoutExpired:
                    p.kill()
                    p.wait()                      # reap the stopped child (no zombie)
                    tg.send(TIMEOUT_TEXT)
                    return
                finally:
                    log_fh.close()
                if code == BUSY_EXIT:             # `desk library` was already running
                    tg.send(BUSY_TEXT)
                    return
                if code < 0:                      # stopped by a signal: on this server, the kernel freeing memory
                    tg.send(killed_text(-code, last_line(log_path)))
                    return
                try:
                    report = json.loads(report_path.read_text())
                    if code != 0 or not isinstance(report, dict) or str(report.get("started_at", "")) < started_iso:
                        raise ValueError("no fresh report")
                    tg.send_long(summary_text(report))
                except Exception:  # noqa: BLE001 - as /trendtest: a run must never end without a message to the owner
                    log.exception("Strategy library result failed")
                    tg.send(failure_text(last_line(log_path)))
            threading.Thread(target=wait, daemon=True).start()
            return start_text(first)

        def postmortem_now(arg: str = "") -> str:
            """/postmortem [n | memory | seed]: the texts in this thread's own journal connection; `seed` starts the
            replay that fills the memory in a thread holding the trade lock (like /lab)."""
            if arg.strip().lower() == "seed":
                if why := seed_refusal(s):
                    return why
                from .agents.memory import SeedInterrupted, live_start, seed_span
                if not SEED_RUNNING.acquire(blocking=False):   # a second tap must not queue a second full replay
                    return SEED_BUSY

                def seed_thread():
                    try:
                        run_memory_seed(bot, tg, trade_lock, should_stop=stop.is_set)
                    except SeedInterrupted:   # the desk is stopping: the request runs after the restart
                        try:
                            bot.journal.set("memory_seed_requested", True)
                        except Exception:  # noqa: BLE001
                            log.exception("Keeping the /postmortem seed request failed")
                    except Exception as e:  # noqa: BLE001
                        log.exception("Memory seed failed")
                        tg.send(f"⚠️ The memory could not be filled: {e}. The desk trades normally meanwhile.")
                    finally:
                        SEED_RUNNING.release()
                try:
                    until, days = with_journal(s, lambda j: (live_start(j), seed_span(j, int(time.time() * 1000))[1]))
                    threading.Thread(target=seed_thread, daemon=True).start()
                except Exception:
                    SEED_RUNNING.release()
                    raise
                return seed_start_text(seed_coins(s), until, days=days)
            text = with_journal(s, lambda j: postmortem_text(j, s, arg))
            if len(text) > MAX_LEN - 100:   # many lines: several messages, split on line breaks (as /chart)
                tg.send_long(text)
                return ""
            return text

        def aibudget_now(arg: str = "") -> str:
            return with_journal(s, lambda j: ai_budget(bot, j, arg))

        def ai_now(arg: str = "") -> str:
            return with_journal(s, lambda j: ai_command(bot, j, arg))

        def notes_now() -> str:
            if not bot.notes.enabled:
                return "The notebook is switched off for this journal."

            def build(j: Journal) -> bool:
                notes = Notes(j, bot.notes.dir, bot.base)
                notes.refresh(bot.last_price, scorecard=j.get("scorecard_text") or "")
                return send_notebook(bot, tg, "📒 The desk's notebook: strategies, trades, diary and results as Markdown. "
                                              "Upload it to Claude and ask what to improve (see README.md inside).", notes)
            if with_journal(s, build):
                return ("Inside the zip: README.md (start here), STRATEGY.md, TRADES.md, DIARY.md, PERFORMANCE.md, "
                        "CHART.md, EVENTS.md, LIBRARY.md, strategies/ (one file per strategy) and weekly/ (one page per "
                        "week).")
            return "Could not upload the notebook. On the server it is in data/notes (or run: desk notes)."

        def review_now() -> str:
            if not bot.llm:
                return "Claude is not configured, so there is no AI review. The notebook itself is available with /notes."

            def work() -> None:
                def run(j: Journal) -> str:
                    notes = Notes(j, bot.notes.dir, bot.base)
                    data = ResearchAgent(bot.llm).review(notes.digest(bot.last_price, scorecard=j.get("scorecard_text") or ""),
                                                         trend=bot.base.trend)
                    if not data:
                        return ("Claude could not review the notebook right now (daily AI budget used up, or the service "
                                "is unavailable). Try again later.")
                    j.event("review", "Claude reviewed the notebook: " + str(data.get("summary", ""))[:300])
                    j.set("last_review", {"ts": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"), "review": data})
                    return review_text(data, trend=bot.base.trend)
                try:
                    tg.send_long(clean(with_journal(s, run), 12_000))
                except Exception as e:  # a review must never take the desk down
                    log.exception("Review failed")
                    tg.send(f"⚠️ The review failed: {e}")
            threading.Thread(target=work, daemon=True).start()
            return "🧠 Claude is reading the notebook. The review arrives here in a minute or two."

        tg.listen({
            "/update": update_now,
            "/setup": setup_now,
            "/cancel": cancel_now,
            "*": phone_answer,
            "/version": version_text,
            "/strategies": lab_status,
            "/approve": approve,
            "/reject": reject,
            "/lab": lab_now,
            "/notes": notes_now,
            "/playbook": playbook_now,
            "/health": health_now,
            "/agents": agents_now,
            "/chart": chart_now,
            "/events": lambda arg="": with_journal(s, lambda j: events_text(j, s, arg)),
            "/postmortem": postmortem_now,
            "/diagnose": diagnose_now,
            "/aibudget": aibudget_now,
            "/trendtest": trendtest_now,
            "/library": library_now,
            "/ai": ai_now,
            "/review": review_now,
            "/report": lambda: with_journal(s, lambda j: report_message(bot, s, j)),
            "/status": lambda: with_journal(s, lambda j: status_text(j, bot.last_price, watched(j),
                                                                     status_extra(bot, s, j), trend=s.trend,
                                                                     tags=chart_tags())),
            "/watchlist": lambda: with_journal(s, lambda j: trend_watchlist_text(s, j) if s.trend else
                                               watchlist_text(j.get("watchlist") or default_watchlist(s))),
            "/help": lambda: help_text(s, ai_desk_on(bot)),
            "/start": lambda: help_text(s, ai_desk_on(bot)),
            **ai_handlers(bot, tg),   # /aitrader: the AI desk (practice money); same owner-only handling as the rest
        })

    def run_ai_only() -> None:
        """The AI desk's own wake between two main checks (hourly experiment): its step under the trade lock, then its waiting
        messages. Nothing of the main desk runs."""
        with trade_lock:
            bot.ai_step()
        try:
            maybe_ai_messages(bot, tg)
        except Exception as e:  # noqa: BLE001 - reporting must never stop trading
            log.error("The AI desk's messages failed: %s", ai_failure_text(bot, e))

    limit = 1 if args.once else args.cycles
    n = 0
    seen_errors: dict = {}
    last_minutes = s.cycle_minutes
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    try:
        while not stop.is_set():
            n += 1
            started = time.monotonic()
            try:
                with trade_lock:
                    summary = bot.run_cycle()
                    # a card that is not running is never rolled back because of the daily trend rule's trades
                    if not s.trend and (why := Lab(bot.base, bot.journal, client=None).watch_live()):
                        tg.send(f"⏪ Strategy rolled back to the previous champion: {why}. Review /strategies.")
                    summary += bot.events_step()   # 1.8.1: the event study records and measures; it trades nothing
            except Exception as e:  # keep the desk alive; the service would restart it anyway
                log.exception("Cycle %s failed", n)
                tg.send_once("cycle", f"⚠️ A trading cycle failed: {e}\nThe desk keeps running and retries.")
                try:
                    bot.journal.event("error", f"A trading cycle failed: {e}")
                except Exception:  # noqa: BLE001 - the journal itself may be the problem
                    pass
                summary = []
            heartbeat(bot, n, seconds=time.monotonic() - started)
            try:
                record_errors(bot, summary, seen_errors)
                maybe_pulse(bot, tg, s)
            except Exception:  # noqa: BLE001 - reporting must never stop trading
                log.exception("Health reporting failed")
            if not args.quiet:
                print_cycle(n, summary)
                sys.stdout.flush()
            for key, msg in trade_messages(summary, trend=s.trend):
                tg.send_once(key, msg) if key else tg.send(msg)
            try:
                maybe_trend_summary(bot, tg)
            except Exception:  # noqa: BLE001 - reporting must never stop trading
                log.exception("Daily trend summary failed")
            try:
                maybe_ai_messages(bot, tg)   # the AI desk's waiting messages (nothing to send unless it is in use)
            except Exception as e:  # noqa: BLE001 - reporting must never stop trading
                log.error("The AI desk's messages failed: %s", ai_failure_text(bot, e))
            if bot.scout_update and (bot.scout_update["added"] or bot.scout_update["removed"]):
                tg.send(scout_message(bot.scout_update))
            if bot.pace["minutes"] != last_minutes:
                tg.send_once("pace", pace_message(bot.pace), every_hours=1)
                bot.journal.event("pace", pace_message(bot.pace).removeprefix("⏱️ "))
                last_minutes = bot.pace["minutes"]
            for r in summary:  # risk limits pausing new buys deserve one clear message
                if str(r.get("risk") or "").startswith(("daily loss limit", "overall loss limit")):
                    kept = "their emergency stop" if s.trend else "their stop-loss and take-profit"
                    tg.send_once("risk-limit", f"🛑 {r['risk'][0].upper() + r['risk'][1:]}.\nOpen positions keep "
                                               f"{kept}; no new positions are opened.",
                                 every_hours=12)
                    break
            weekly_backup(bot, tg)
            maybe_weekly_lab(bot, tg, s, trade_lock, should_stop=stop.is_set)
            maybe_memory_seed(bot, tg, s, trade_lock, should_stop=stop.is_set)
            if bot.free_ai:
                for p in bot.free_ai.take_problems():
                    tg.send_once(f"free-ai-{p['kind']}", f"🆓 Free AI: {p['text']}", every_hours=12)
            if bot.llm and bot.llm.budget_hit:
                cap = bot.llm.effective_daily_budget()
                why = (f" That cap is {s.ai_pct_month():g}% a month of your ${s.starting_balance:,.0f} starting balance."
                       if bot.llm.pct_daily_budget and cap == bot.llm.pct_daily_budget else "")
                why += " Send /aibudget to see where it went or raise it."
                after = (("Only /review and the AI desk use Claude in trend mode; they wait until 00:00 UTC."
                          if ai_desk_on(bot) else "Only /review uses Claude in trend mode; it waits until 00:00 UTC.")
                         if s.trend else
                         "The free AI answers within its daily allowance, then the built-in rules, until 00:00 UTC."
                         if bot.free_ai else "The agents use the free built-in rules until 00:00 UTC.")
                tg.send_once("ai-budget", f"💸 Claude's daily budget (${cap:.2f}) is used up. {after}{why}", every_hours=12)
            maybe_daily_report(bot, tg, s)
            if limit and n >= limit:
                break
            if not args.quiet:
                print(f"Next check in {bot.pace['minutes']} min: {bot.pace['reason']} ({bot.pace['source']})")
                sys.stdout.flush()
            if not args.fast and wait_for_next_check(stop, bot.pace["minutes"] * 60, bot, run_ai_only):
                break
    except KeyboardInterrupt:
        print("\nStopped by user.")
    if stop.is_set():
        print("Stopping after finishing the current check (restart or update).")
    print_report(performance(bot.journal, bot.last_price))
    lock.close()   # the instance lock is released only now, when the desk has finished


def main() -> None:
    ap = argparse.ArgumentParser(prog="trader")
    sub = ap.add_subparsers(dest="cmd", required=True)
    run = sub.add_parser("run")
    run.add_argument("--once", action="store_true")
    run.add_argument("--cycles", type=int, default=0, help="stop after N cycles (0 = forever)")
    run.add_argument("--offline", action="store_true", help="synthetic prices, no network")
    run.add_argument("--fast", action="store_true", help="no waiting between cycles")
    run.add_argument("--quiet", action="store_true")
    rep = sub.add_parser("report")
    rep.add_argument("--offline", action="store_true", help="report on the offline simulation journal")
    sub.add_parser("check")
    sub.add_parser("setup")
    rst = sub.add_parser("reset")
    rst.add_argument("--force", action="store_true", help="reset even with open positions")
    sub.add_parser("version")
    nts = sub.add_parser("notes", help="rebuild the Markdown notebook from the journal (data/notes)")
    nts.add_argument("--zip", action="store_true", help="also write a zip of it next to the folder")
    nts.add_argument("--offline", action="store_true", help="the offline simulation's journal")
    sub.add_parser("backtest", add_help=False)  # arguments handled by trader/backtest.py
    sub.add_parser("library", add_help=False)   # arguments handled by trader/library.py
    sub.add_parser("postmortem", add_help=False)   # arguments handled by trader/postmortem_report.py
    upd = sub.add_parser("update", help="fetch, test, install and restart (see trader/updater.py)")
    upd.add_argument("--check-only", action="store_true")
    upd.add_argument("--force", action="store_true")
    args, _ = ap.parse_known_args()
    logging.basicConfig(level=logging.WARNING, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    if args.cmd == "setup":
        from .setup_wizard import run_wizard
        run_wizard()
        return
    if args.cmd == "version":
        from .updater import version_text
        print(version_text())
        return
    if args.cmd == "backtest":
        from .backtest import main as backtest_main
        sys.exit(backtest_main(sys.argv[2:]))
    if args.cmd == "library":
        from .library import main as library_main
        sys.exit(library_main(sys.argv[2:]))
    if args.cmd == "postmortem":
        from .postmortem_report import main as pm_main
        sys.exit(pm_main(sys.argv[2:]))
    if args.cmd == "update":
        from .updater import main as update_main
        sys.exit(update_main(sys.argv[2:]))
    s = Settings.load(offline=getattr(args, "offline", False))
    if args.cmd == "check":
        sys.exit(1 if cmd_check(s) else 0)
    if args.cmd == "report":
        def show(j):
            px = live_prices(s, j)
            perf = performance(j, px)
            print_report(perf)
            print(goals_text(goals(j, perf, px, trend=s.trend), perf))
        with_journal(s, show)
        return
    if args.cmd == "notes":
        def build(j):
            notes = Notes(j, default_dir(s, j.path), s)
            written = notes.refresh(live_prices(s, j), scorecard=j.get("scorecard_text") or "")
            if written is None:
                print("The notebook could not be written (see the warning above).")
                return
            print(f"Notebook rebuilt in {notes.dir} ({len(written)} files).\nStart with README.md; STRATEGY.md, TRADES.md, "
                  f"DIARY.md and PERFORMANCE.md hold the record; strategies/ has one file per strategy card.")
            if args.zip:
                print(f"Zip: {notes.bundle()}")
        with_journal(s, build)
        return
    if args.cmd == "reset":
        from .setup_wizard import archive_journal
        if not Path(s.db_path).exists():
            print("No journal yet - nothing to reset.")
            return
        open_positions = with_journal(s, lambda j: list(j.positions()))
        if open_positions and not args.force:
            raise SystemExit(f"Still holding {', '.join(open_positions)}, possibly with live stop orders on the "
                             "exchange. Sell first (or wait for the desk to), or run:  desk reset --force")
        print(f"Old journal saved as {archive_journal(Path(s.db_path)).name}. The next run starts fresh.")
        if (kept := archive_ai_book(s.db_path)):
            print(f"The AI desk's practice account was put aside too, as {kept.name}: its pass mark compares it with the "
                  "main desk over the same days, so the AI experiment starts again from zero when it is next switched on.")
        return
    cmd_run(s, args)


if __name__ == "__main__":
    main()
