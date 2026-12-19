"""Every message the AI desk sends or answers (1.10.0), in plain language for an owner who is not a developer: the first
message with the cost and the pass mark, the daily round, a failed day, a halt, a resume, /aitrader status, the line in
/health and in the daily report. Pure functions of plain data (trader/aidesk.py supplies it), so the words can be tested
without a desk.

Two rules for the words. First, whatever the AI said is always quoted and marked as the AI's words ('AI says: "..."');
the desk's own lines (what the Risk Manager did and why, a note that the AI listed a coin twice) are never mixed into a
quote, and the AI's text cannot close the quotation marks (aitrader.clean_reason turns every double quote into an
apostrophe, and this module does it again as a second guard). Second, the numbers that set expectations are printed
every time: the cost, how much of the account can be in coins at most, what that means for a good run, and that a PASS
would not be proof.

Dates: a round is named by the day it RUNS (the first check after 00:00 UTC), with the day whose close it decided on in
brackets, so a failure message, /aitrader status, /health and the daily report all call the same round by the same
date.

Hourly experiments (1.11.0) have their own functions (the names end in _hourly, plus the summary and the notices): an hourly
round is named by its UTC hour ('14:00 UTC'), and a hook that takes a new keyword gets a default that reproduces the 1.10.0
text exactly, so a daily experiment's messages do not change by one character."""
from __future__ import annotations

import datetime as dt

from . import aitrader as ai

HELP_LINE = "/aitrader on|off|status|resume - the AI practice desk (paper money, off by default)"
USAGE = "Usage: /aitrader on | off | status | resume   (status is the default)"

EXPECTATION = ("the AI can only buy (no shorting), so while every coin is below its average it will mostly hold cash, on "
               "many days all of it. That is allowed, and a long stretch in cash is not a failure.")
CONTEST = ("A public contest in 2025 (reported: 17 days, real money, leveraged crypto futures) saw 4 of 6 AI models lose "
           "31-63%. That is not comparable, because this account cannot borrow or short, but it is a reminder that an AI "
           "is no safe bet.")
STOPS_NOTE = ("the real protections are the cap per coin, the limit on open positions, a stop on every position, the "
              "overall loss brake on new buys and the stop rule. The daily 3% brake is on too, but the AI decides right "
              "after midnight, so it can rarely act.")
CAVEAT_MORE = "The AI's own answers decide which coins it buys; the Risk Manager still sizes and stops every buy."
STOPS_NOTE_HOURLY = ("the real protections are the cap per coin, the limit on open positions, a stop on every position, the "
                     "overall loss brake and the daily 3% loss brake on new buys (both are live every hour), the "
                     f"{ai.AI_REBUY_COOLDOWN_HOURS}-hour wait before a closed coin can be bought again, and the stop rule. Stops are sized "
                     "on the coin's daily price range, so they sit well below the price: most exits will be the AI's own SELL "
                     "or a stop that is a few percent away, not a tight hourly stop.")


def ai_rhythm_text(cadence: str) -> str:
    """'once an hour' or 'once a day': the words every text uses for how often the AI decides."""
    return "once an hour" if cadence == "hourly" else "once a day"


def money(v) -> str:
    return "n/a" if v is None else f"${v:,.2f}"


def usd(v: float) -> str:
    """A small dollar amount: cents, or three decimals below a cent (a true zero is $0.00)."""
    return f"${v:,.3f}" if 0 < v < 0.01 else f"${v:,.2f}"


def pct(v, digits: int = 1, sign: bool = True) -> str:
    """A percent figure. A value that rounds to zero prints as zero, never as -0.0%."""
    if v is None:
        return "n/a"
    v = 0.0 if round(v, digits) == 0 else v
    return f"{v:+.{digits}f}%" if sign else f"{v:.{digits}f}%"


def nice_day(iso: str) -> str:
    """'2026-12-17' -> '17 Dec'."""
    try:
        d = dt.date.fromisoformat(str(iso)[:10])
        return f"{d.day} {d:%b}"
    except ValueError:
        return str(iso)


def next_day(iso: str) -> str:
    try:
        return (dt.date.fromisoformat(str(iso)[:10]) + dt.timedelta(days=1)).isoformat()
    except ValueError:
        return str(iso)


def round_name(day: str) -> str:
    """How every message names a round: the day it ran, with the close it decided on ('18 Dec (17 Dec close)')."""
    return f"{nice_day(next_day(day))} ({nice_day(day)} close)"


def failure_reason(code, hourly: bool = False) -> str:
    """The plain reason for a failed call from the short code the Claude client records (ClaudeJSON.last_failure). An hourly
    call has its own two wordings (a 90-second answer limit, and an answer cut off at its 6,000-token ceiling); 'timeout' is
    a code only an hourly call can produce."""
    c = str(code or "").strip().lower()
    if hourly and c == "timeout":
        return f"Claude did not answer within {ai.AI_CALL_TIMEOUT_S} seconds, so this hour was skipped"
    if hourly and c in ("cut off", "max_tokens"):
        return "Claude's answer was cut off; this hour was skipped"
    if c == "budget":
        return "the daily AI budget is used up"
    if c == "unreachable":
        return "Claude could not be reached"
    if c.startswith("status 401") or c.startswith("status 403"):
        return f"Claude did not accept the key ({c}): the key may be wrong, expired or out of credit"
    if c.startswith("status"):
        return f"Claude's service returned an error ({c})"
    if c == "refusal":
        return "Claude declined to answer"
    if c in ("cut off", "max_tokens"):
        return "the AI's answer was cut off"
    if c in ("bad json", "unreadable"):
        return "the AI's answer could not be read"
    return f"Claude returned an error ({ai.clean_reason(c, 60) or 'unknown'})"


def cost_text(cost: ai.CostRange) -> str:
    return (f"about {usd(cost.low)}-{usd(cost.busy)} a day for the AI's answers (typically about {usd(cost.typical)}; at "
            f"most about {usd(cost.ceiling)} on a day it thinks very long). An estimate from the desk's price table: the "
            "real figure is in every round message and in /aibudget")


def scale_text(limits: dict, balance: float) -> str:
    """What the limits mean for the size of a good run and a bad one, from the limits in force. The most of the account
    that is ever in coins is the number of open positions times the cap per position: a few percent of the account is
    a good run only when that share is small (30% at 3 positions of 10%); at 80% (the owner's trend setup of 8
    positions) the account can swing by tens of percent, and the text says so."""
    slots, cap = limits.get("max_open_positions"), limits.get("max_position_pct")
    if not slots or not cap:
        return "The limits in force are in /aitrader status."
    share = min(1.0, slots * cap)
    if share <= 0.35:
        return (f"With the limits below at most about {share:.0%} of the account is ever in coins, so a good run is a few "
                f"percent of {money(balance)}, not a fortune.")
    return (f"With the limits below up to {share:.0%} of the account can be in coins at once, so in a few weeks it can "
            f"gain or lose tens of percent of {money(balance)}; the stop rule ends the experiment at a loss of "
            f"{1 - ai.AI_STOP_FRACTION:.0%}.")


def rules_text(main_label: str = "trend desk") -> str:
    return (f"Pass mark, fixed in advance: after {ai.AI_VERDICT_MIN_WEEKS} weeks ({ai.AI_VERDICT_MIN_DAYS} days with a "
            f"decision) and {ai.AI_VERDICT_MIN_TRADES} closed trades it passes only if it ends above its start after "
            f"paying the AI's bill, beats your {main_label} over the same days, has a profit factor (money won divided by "
            f"money lost) of at least {ai.AI_PASS_PROFIT_FACTOR:g} after fees, a worst drop of at most {ai.AI_PASS_MAX_DRAWDOWN_PCT:g}%, and was "
            f"never halted. After {ai.AI_INACTIVE_WEEKS} weeks with fewer than {ai.AI_VERDICT_MIN_TRADES} closed trades "
            "it is INACTIVE (it traded too little to judge). The desk works the verdict out, once, and never changes it. "
            "A pass would not prove skill.")


def first_message(balance: float, cost: ai.CostRange, limits: dict, main_label: str = "trend desk", looks: int = 1,
                  no_key: bool = False) -> str:
    """The long message the first step sends once, whether the owner switched the desk on from Telegram or in the
    settings file: what it is, what it costs, what to expect, how it is stopped and what counts as a pass. With no
    Claude key it says at the top that the AI cannot decide yet."""
    slots = limits.get("max_open_positions")
    cap = limits.get("max_position_pct")
    lines = ["🤖 AI desk switched on (practice money only)"]
    if no_key:
        lines.append("⚠️ No Claude key is set, so the AI cannot decide: every round will fail with a message saying so, and "
                     "nothing is bought, until a key is added.")
    lines += [
        f"The AI now trades its own practice account of {money(balance)}. Your main desk is not touched: its money, trades "
        "and rules stay exactly as they are.",
        "How it works: once a day, a few minutes after 00:00 UTC, the AI reads numbers the desk computes from finished daily "
        "prices and answers BUY, SELL or HOLD for each coin with a short reason. The Risk Manager checks every buy and sets "
        "its size and stop-loss. The AI cannot change any limit or setting. " + ai.FIRST_ROUND_NOTE,
        "Cost: " + cost_text(cost) + ".",
        f"What to expect: {EXPECTATION} {scale_text(limits, balance)} {CONTEST} This is a test, not a promise.",
        f"Protection: {STOPS_NOTE} If the account falls to {ai.AI_STOP_FRACTION:.0%} of its start the desk sells everything "
        "and stops the AI until you send /aitrader resume.",
        rules_text(main_label),
        (f"Limits in force (copied now, so a later edit of your settings does not move them): up to "
         f"{cap:.0%} of the account in one coin, up to {slots} open positions, a buy needs a confidence of "
         f"{limits.get('min_confidence', 0):.2f} or more (1.00 = sure).") if slots and cap else "Limits in force: see /aitrader status.",
    ]
    if looks > 1:
        lines.append(f"This is attempt {looks} of the experiment: earlier AI books were kept aside. A restart voids the "
                     "pass mark of the earlier one.")
    lines.append("/aitrader status · /aitrader off")
    return "\n".join(lines)


def cost_text_hourly(cost: ai.CostRange, coins: int, cap: float) -> str:
    """The honest cost of 24 calls a day, per UTC day, against the owner's daily Claude budget."""
    against = f", against your daily Claude budget of {usd(cap)}" if cap else ", with no daily Claude budget set"
    return (f"about {usd(cost.low)} to {usd(cost.busy)} a day for {coins} coin{'s' if coins != 1 else ''} (typically about "
            f"{usd(cost.typical)}, about {usd(cost.typical * 30)} a month; at most about {usd(cost.ceiling)} on a day it thinks "
            f"very long){against}. An estimate from the desk's price table: the real figure is in /aitrader status and /aibudget")


LEVERS = ("To cost less: use the daily rhythm (AI_TRADER_CADENCE=daily, which only a NEW experiment takes), choose a cheaper "
          "Claude model (CLAUDE_MODEL), or list fewer coins (SYMBOLS).")


def rules_text_hourly(main_label: str = "trend desk") -> str:
    return (rules_text(main_label) + f" In this hourly experiment a UTC day counts as decided when at least "
            f"{ai.AI_DECIDED_DAY_MIN_ROUNDS} of its {ai.AI_ROUNDS_PER_DAY} rounds were decided. The AI's own bill is taken off "
            "its result, and every extra trade costs about 0.3%, so more frequent decisions do not by themselves mean more profit.")


def budget_text_hourly(cap: float) -> str:
    """What the owner's daily Claude budget does to the hourly AI desk, in words that are true for his setting (no budget set
    means no guard at all, and the text says that instead of describing a guard that does not exist)."""
    if not cap or cap <= 0:
        return ("You have set no daily Claude budget (AI_DAILY_BUDGET_USD), so nothing limits what the AI desk spends: the "
                "figures above are the whole bill, and a busy day can reach the 'at most' figure.")
    return (f"The AI desk may use at most {ai.AI_BUDGET_SHARE:.0%} of the day's Claude budget and never starts a call that could "
            "take the day past the whole budget; when it has used its share it makes no more decisions until 00:00 UTC and tells "
            "you once, and the rest of the budget stays for the main desk and the /review report. The main desk keeps trading.")


def first_message_hourly(balance: float, cost: ai.CostRange, limits: dict, cap: float, main_label: str = "trend desk",
                         looks: int = 1, no_key: bool = False, coins: int = 3) -> str:
    """The long message the first step of an HOURLY experiment sends once: what it is, what it costs against the owner's own
    daily budget, what happens when that is used up, the re-buy wait, what messages to expect, how it is stopped and what
    counts as a pass."""
    slots = limits.get("max_open_positions")
    capp = limits.get("max_position_pct")
    lines = ["🤖 AI desk switched on (practice money only)"]
    if no_key:
        lines.append("⚠️ No Claude key is set, so the AI cannot decide: every round will fail with a message saying so, and "
                     "nothing is bought, until a key is added.")
    lines += [
        f"The AI now trades its own practice account of {money(balance)}. Your main desk is not touched: its money, trades "
        "and rules stay exactly as they are.",
        f"How it works: {ai_rhythm_text('hourly')}, a few minutes after the full hour, the AI reads numbers the desk computes from "
        "finished one-hour and daily candles of up to "
        f"{ai.AI_HOURLY_MAX_COINS} coins and answers BUY, SELL or HOLD for each coin with a short reason. HOLD is a normal answer. "
        f"The Risk Manager checks every buy and sets its size and stop-loss. After any sale or stop-out the same coin cannot be "
        f"bought again for {ai.AI_REBUY_COOLDOWN_HOURS} hours. The AI cannot change any limit or setting. The first round runs in the "
        "first full hour after this one.",
        "Cost: " + cost_text_hourly(cost, coins, cap) + ". " + budget_text_hourly(cap) + " " + LEVERS,
        f"What to expect: {EXPECTATION} {scale_text(limits, balance)} Every buy and every sell costs about "
        f"{ai.AI_ROUND_TRIP_COST * 100:.1f}% of the position, so deciding every hour is not by itself a way to make more: it "
        f"gives the AI more chances to be right and more chances to pay costs on noise. {CONTEST} This is a test, not a promise.",
        f"Protection: {STOPS_NOTE_HOURLY} If the account falls to {ai.AI_STOP_FRACTION:.0%} of its start the desk sells everything "
        "and stops the AI until you send /aitrader resume.",
        rules_text_hourly(main_label),
        (f"Limits in force (copied now, so a later edit of your settings does not move them): up to "
         f"{capp:.0%} of the account in one coin, up to {slots} open positions, a buy needs a confidence of "
         f"{limits.get('min_confidence', 0):.2f} or more (1.00 = sure).") if slots and capp else "Limits in force: see /aitrader status.",
        "Messages: you will hear from me when the AI desk buys or sells, is stopped out, has a problem (once a day for each kind "
        f"of problem), or is halted, and in one quiet summary each morning. At most {ai.AI_TRADE_MESSAGES_PER_DAY} trade messages a "
        "day (a stop-out counts as one): after that one note says so, and the day's other trades, stop-outs included, are listed "
        "under 'Trades today' in /aitrader status and in the next morning's summary. Rounds with no trade are silent.",
    ]
    if looks > 1:
        lines.append(f"This is attempt {looks} of the experiment: earlier AI books were kept aside. A restart voids the "
                     "pass mark of the earlier one.")
    lines.append("/aitrader status · /aitrader off")
    return "\n".join(lines)


def hour_name(key: str) -> str:
    """'2026-12-18T14' -> '14:00 UTC, 18 Dec'."""
    return f"{key[11:13]}:00 UTC, {nice_day(key[:10])}"


def _tell_lines(left_out, dropped, bad, why: dict | None = None) -> list[str]:
    """The notes under an hourly round message. With the per-coin reasons the desk kept (a candle that was late, a gap, too few
    days) each reason is printed beside its coins instead of one reason for all."""
    if not why:
        return _tells({}, left_out or [], dropped, bad)
    groups: dict[str, list[str]] = {}
    for sym in left_out or []:
        groups.setdefault(str(why.get(sym) or "too little price history"), []).append(str(sym).removesuffix("USDT"))
    return [f"Not asked ({reason}): " + ", ".join(names) for reason, names in groups.items()] + _tells({}, [], dropped, bad)


def round_message_hourly(key: str, coins: list[str], answers: dict, done: dict, account: dict, spend_today: float,
                         stopped: str | None = None, left_out: list | None = None, dropped: int = 0,
                         bad: list | None = None, left_out_why: dict | None = None) -> str:
    """The message of an hourly round in which the AI book bought or sold (or carried out part of a round that was then
    stopped). Per coin the AI acted on: what it answered and the AI's words (marked as the AI's, in quotes), then what the
    Risk Manager or the desk did; a refused or locked buy is named; the coins it held are one line."""
    def build(reason_chars: int) -> str:
        lines = [f"🤖 AI desk, {hour_name(key)} round"]
        held = []
        for sym in coins:
            d = answers.get(sym)
            name = sym.removesuffix("USDT")
            out = done.get(sym) or {}
            status, text = out.get("status"), out.get("text") or ""
            if not d:
                continue
            if d["action"] == "HOLD" and status in (None, "held", "noop"):
                held.append(name)
                continue
            words = str(d.get("reason") or "").replace('"', "'")[:reason_chars]
            note = f" - desk: {d['desk_note']}" if d.get("desk_note") else ""
            head = f"{d['action']} {name} (confidence {d['confidence']:.0%})"
            if status in ("bought", "sold", "executed"):
                lines.append(f"{head}: {text}.")
            elif status == "locked":
                lines.append(f"{head} was refused: {text}.")
            elif status == "refused":
                lines.append(f"{head} was refused by the Risk Manager: {text}.")
            else:
                lines.append(f"{head}: {text or 'no trade'}.")
            if words and reason_chars:
                lines.append(f'   AI\'s words: "{words}"{note}')
            elif note:
                lines.append(f"  {note.strip(' -')}")
        if held:
            lines.append("Other coins: HOLD (" + ", ".join(held) + ").")
        lines += _tell_lines(left_out, dropped, bad, left_out_why)
        if stopped:
            lines.append(f"The round was stopped before it was finished: {stopped}. Nothing more was bought or sold this hour.")
        since = (f" · since the last round {pct(account.get('hour_change_pct'), 2)}" if account.get("hour_change_pct") is not None else "")
        today = (f" · today {pct(account.get('day_change_pct'), 2)}" if account.get("day_change_pct") is not None else "")
        lines.append(f"Book: {money(account['equity'])} ({pct(account['return_pct'], 2)} since start){since}{today} · cash "
                     f"{account['cash_pct']:.0f}% · {account['open_positions']} open")
        lines.append(f"AI cost today: {usd(spend_today)}")
        return "\n".join(lines)
    text = build(ai.AI_REASON_CHARS)
    for chars in (120, 60, 0):
        if len(text) <= 3800:
            break
        text = build(chars)
    return text


def fail_message_hourly(key: str, kind: str, why: str, stage: str = "failed", lost_hours: int = 0) -> str:
    """ONE message for a failing KIND of problem on a UTC day (the second failure of the same kind that day is only in the
    journal and in /aitrader status). What happened and why, what is still safe, and that there is no fallback to rules."""
    when = hour_name(key)
    safe = "No new buys; open positions keep their stops."
    if kind == "nokey":
        return ("⚠️ AI desk: no Claude key is set, so the AI desk cannot make decisions. " + safe + " Add the key in the settings "
                "and it continues by itself at the next full hour. Told once a day.")
    if kind == "budget":
        review = ("The rest of today's budget stays for the main desk and the /review report." if "share" in why else
                  "The /review report also waits until then, because the whole budget is used." if "used up" in why else
                  "Only a little is left of today's budget, which the main desk and the /review report may use.")
        return (f"⚠️ AI desk: {why}, so the AI desk makes no more decisions until 00:00 UTC ({lost_hours} round"
                f"{'s' if lost_hours != 1 else ''} lost today). Open positions keep their stops. {review} "
                f"The main desk keeps trading. {LEVERS}")
    if kind == "answer":
        return (f"⚠️ AI desk, {when}: Claude's answer could not be used ({why}), so nothing was bought or sold this hour. "
                "Open positions keep their stops. Told once a day for this kind of problem; later hours try again.")
    if kind == "data":
        return (f"⚠️ AI desk, {when}: {why}. Nothing was bought or sold this hour. " + safe + " Told once a day for this kind of "
                "problem; later hours try again.")
    if kind == "gap" or stage in ("cancelled", "expired", "missed"):
        lead = {"cancelled": "was cancelled", "expired": "was dropped", "missed": "did not run"}.get(stage, "did not run")
        return (f"⚠️ AI desk, {when}: this hour's round {lead}: {why}. Nothing was caught up; open positions keep their stops. "
                "Told once a day for this kind of problem; later hours try again.")
    return (f"⚠️ AI desk, {when}: this hour's round did not run because {why}. " + safe.replace("No new buys;", "No new buys this hour;")
            + " I will not tell you again today about this kind of problem; later hours try again. /aitrader status shows the "
            "latest reason. The AI desk never falls back to rules.")


def gap_message(hours: int, hh: str) -> str:
    return (f"⚠️ AI desk: it did not decide in {hours} hour{'s' if hours != 1 else ''} before {hh}:00 UTC (the desk was not "
            "running, was switched off or halted, or a check came too late). Nothing was caught up and open positions kept "
            "their stops. Told once a day for this kind of problem.")


def lost_message(n: int) -> str:
    return (f"⚠️ AI desk: {n} older message{'s' if n != 1 else ''} could not be delivered and {'were' if n != 1 else 'was'} dropped "
            "(Telegram was not reachable for a long time, and the waiting list was full). The oldest were dropped first; "
            "/aitrader status shows the account, the positions, the last round and today's trades.")


def trade_cap_message(cap: int) -> str:
    return (f"⚠️ AI desk: {cap} trade messages have been sent today, so from now on today's trades are not messaged one by one, "
            "and that includes stop-outs: a stop-out after this reaches you only in /aitrader status (under 'Trades today') and "
            "in tomorrow morning's quiet summary. Open positions keep their stops.")


def _letters_text(letters: str) -> str:
    decided, failed = letters.count("D"), letters.count("F")
    not_run = sum(letters.count(c) for c in "MEC")
    due = sum(1 for c in letters if c != "-")
    out = f"{decided} of {due} rounds decided"
    if failed:
        out += f", {failed} failed"
    if not_run:
        out += f", {not_run} not run"
    return out


def summary_message(day: str, letters: str, entry: dict, before: float | None, start: float, bill: float, cap: float,
                    trades: list[dict], n_trades: int, board: dict | None) -> str:
    """The quiet morning summary of the UTC day that just ended: rounds decided, failed and not run, buys and sells (and
    buys the re-buy wait blocked), the book, what the AI cost against the daily budget, and the scoreboard line. When the
    day had more trades than the individual messages allow, every trade is listed here, so none is missing."""
    lines = [f"🤖 AI desk, yesterday ({day} UTC): {_letters_text(letters)}."]
    blocked = entry.get("blocked") or 0
    lines.append(f"Bought {entry.get('bought', 0)}, sold {entry.get('sold', 0)}"
                 + (f", {blocked} buy{'s' if blocked != 1 else ''} blocked by the {ai.AI_REBUY_COOLDOWN_HOURS}-hour wait" if blocked else "") + ".")
    if trades:
        lines.append(f"More than {ai.AI_TRADE_MESSAGES_PER_DAY} trade messages would have been needed, so "
                     + ("every trade is listed:" if n_trades <= 20 else "the first 20 trades are listed and the rest are counted:"))
        for t in trades[:20]:
            lines.append(f"  {str(t.get('ts', ''))[11:16]} {t.get('side')} {ai.safe_coin(t.get('symbol')) or 'a coin'} at "
                         f"{float(t.get('avg_price') or 0):,.6g}")
        if n_trades > 20:
            lines.append(f"  and {n_trades - 20} more")
    eq = entry.get("equity")
    if eq is not None:
        day_change = pct(((eq / before - 1) * 100) if before else ((eq / start - 1) * 100))
        lines.append(f"Equity {money(eq)} ({day_change} on the day, {pct((eq / start - 1) * 100)} since the start).")
    lines.append(f"Claude cost yesterday {usd(bill)} for the AI desk's own calls" + (f" (your daily Claude budget is {usd(cap)}, shared with the main desk)." if cap else "."))
    if board:
        lines.append(f"Scoreboard (after the AI's bill): AI desk {pct(board.get('ai'))} vs holding Bitcoin "
                     f"{pct(board.get('bitcoin'))} vs {board.get('main_label') or 'main desk'} {pct(board.get('main'))}.")
    return "\n".join(lines)


def _tells(done: dict, left_out: list, dropped: int, bad: list | None = None) -> list[str]:
    out = []
    if left_out:
        out.append("Not asked (too little price history): " + ", ".join(s.removesuffix("USDT") for s in left_out))
    if bad:
        out.append("Not asked (a price figure was missing or not a number): " + ", ".join(s.removesuffix("USDT") for s in bad))
    if dropped:
        out.append(f"{dropped} item(s) of the AI's answer were ignored (an unknown coin or an unusable entry).")
    return out


def round_message(day: str, coins: list[str], answers: dict, done: dict, account: dict, spend_today: float,
                  spend_total: float, left_out: list | None = None, dropped: int = 0, bad: list | None = None) -> str:
    """The one message of a round day. Per coin: what the AI did and its reason, marked as the AI's words; then what the
    Risk Manager did and why (a refusal or a smaller size says so). Short enough for one Telegram message: the reasons are
    shortened step by step when eight coins make it long."""
    def build(reason_chars: int) -> str:
        lines = [f"🤖 AI desk, round of {round_name(day)}"]
        for sym in coins:
            d = answers.get(sym)
            name = sym.removesuffix("USDT")
            out = done.get(sym) or {}
            if not d:
                lines.append(f"{name}: no answer from the AI")
                continue
            words = str(d.get("reason") or "").replace('"', "'")[:reason_chars]   # a second guard: no quote can close the quote
            says = f' - AI says: "{words}"' if words and reason_chars else ""
            note = f" - desk: {d['desk_note']}" if d.get("desk_note") else ""
            lines.append(f"{name}: {d['action']} ({d['confidence']:.2f}){says}{note}")
            status, text = out.get("status"), out.get("text") or ""
            if status == "bought":
                lines.append(f"   Risk Manager: {text}.")
            elif status == "refused":
                lines.append(f"   Risk Manager: refused - {text}.")
            elif status == "sold":
                lines.append(f"   Desk: {text}.")
            elif status in ("skipped", "failed", "noop", "executed"):
                lines.append(f"   Desk: {text}.")
        lines += _tells(done, left_out or [], dropped, bad)
        since = (f" · since the last round {pct(account.get('day_change_pct'), 2)}"
                 if account.get("day_change_pct") is not None else "")
        lines.append(f"Book: {money(account['equity'])} ({pct(account['return_pct'], 2)} since start){since} · cash "
                     f"{account['cash_pct']:.0f}% · {account['open_positions']} open")
        lines.append(f"AI cost today: {usd(spend_today)} (total {usd(spend_total)})")
        return "\n".join(lines)
    text = build(ai.AI_REASON_CHARS)
    for chars in (120, 60, 0):
        if len(text) <= 3800:
            break
        text = build(chars)
    return text


def fail_message(day: str, why: str, stage: str = "failed", done: list | None = None) -> str:
    """ONE message for a day the AI could not decide (or whose round stopped): what happened and why, and what is still
    safe. There is never a fallback to rules."""
    today = round_name(day)
    did = [f"{s.removesuffix('USDT')}: {d.get('text')}" for s, d in (done or []) if d.get("status") in ("bought", "sold")]
    head = {"failed": f"⚠️ AI desk: no decisions in the round of {today}.",
            "cancelled": f"⚠️ AI desk: the round of {today} was cancelled.",
            "expired": f"⚠️ AI desk: the unfinished round of {today} was dropped.",
            "missed": f"⚠️ AI desk: no round on {today}."}.get(stage, f"⚠️ AI desk: no decisions in the round of {today}.")
    lines = [head, f"Reason: {why}."]
    if did:
        lines.append("Already done before it stopped: " + "; ".join(did) + ".")
    lines.append({
        "failed": "No new buys today; open positions keep their stops. It tries again at the first check after 00:00 UTC "
                  "tomorrow. The AI desk never falls back to rules.",
        "cancelled": "Nothing more is bought or sold by the AI for that day; open positions keep their stops. A switch-off, a "
                     "halt or a change of day ends a round for good: switching on or resuming later does not revive it. "
                     "The next round is the first check after 00:00 UTC while the AI desk is on.",
        "expired": "Nothing was caught up; open positions keep their stops. The next round is the first check after "
                   "00:00 UTC while the AI desk is on.",
        "missed": "No new buys that day; open positions keep their stops. The next round is the first check after "
                  "00:00 UTC while the AI desk is on.",
    }.get(stage, "No new buys; open positions keep their stops."))
    return "\n".join(lines)


def error_message(day: str, text: str) -> str:
    return (f"❌ AI desk: an internal error in today's step ({nice_day(next_day(day))}): {text}\n"
            "Your main desk is unaffected and keeps trading. If a check of an open practice position failed, that "
            "position was not checked this time and is checked again at the next check. /aitrader status shows the "
            "error. This message comes at most once a day.")


def exit_message(trade: dict) -> str:
    reason = str(trade.get("exit_reason") or "")
    why = ("its stop-loss was hit" if reason.startswith("stop-loss") else
           "its price cap was reached" if reason.startswith("take-profit") else
           "the AI decided to sell" if reason.startswith("ai decision") else reason or "the position closed")
    coin = ai.safe_coin(trade.get("symbol")) or "a coin"
    return (f"🤖 AI desk sold {coin}: {why}. {pct(trade['pnl_pct'])} on the trade ({trade['pnl']:+,.2f} practice dollars, "
            f"in at {trade['entry_price']:,.6g}, out at {trade['exit_price']:,.6g}).")


def halt_message(equity: float, start: float, lockout_hours=None) -> str:
    text = (f"🛑 AI desk stopped: its practice account fell to {money(equity)}, which is {equity / start:.0%} of its "
            f"{money(start)} start (the stop rule is {ai.AI_STOP_FRACTION:.0%}). The desk is selling everything in that "
            "account (a sale that cannot go through is tried again at every check) and will not buy again until you send "
            "/aitrader resume. Your main desk is unaffected. A halted book can no longer PASS.")
    if lockout_hours:
        text += (f" The wait of {lockout_hours} hours before a sold coin can be bought again is counted from the sale, not from "
                 "your resume: if you resume more than that later, no wait is left (the overall-loss brake still refuses new "
                 "buys until its own rules allow them).")
    return text


def resumed_message(equity: float, floor: float, start: float, pause_days=None) -> str:
    pause = f"{pause_days} days" if pause_days else "some days"
    return (f"▶️ AI desk resumed from {money(equity)}. It will be stopped again if it falls to {money(floor)} "
            f"({ai.AI_STOP_FRACTION:.0%} of that). Its overall-loss brake still counts from the original {money(start)} "
            f"start, so buys stay refused until the brake's own rules allow them (a pause of {pause} after it trips, "
            "then half size until half the loss is back). The experiment can no longer PASS, because a pass needs "
            "'never halted'.")


def verdict_message(record: dict) -> str:
    """The one-off verdict of record. An HOURLY experiment's record says so (cadence), and its PASS then carries the hourly
    no-skill sentence (luck passes less often with that many trades) and the decided rounds beside the decided days; a daily
    record, and one written by 1.10.0 (no cadence), reads exactly as it always did."""
    v = record.get("verdict")
    inp = record.get("inputs") or {}
    hourly = (record.get("cadence") or inp.get("cadence")) == "hourly"
    lines = [f"🏁 AI desk verdict of record: {v}", "The desk worked this out once, from the numbers below, and will not change it."]
    if record.get("failed"):
        lines.append("Marks not met: " + "; ".join(record["failed"]) + ".")
    if record.get("note"):
        lines.append(record["note"][:1].upper() + record["note"][1:] + ".")
    if v == "PASS":
        lines.append(ai.PASS_CAVEAT_HOURLY if hourly else ai.PASS_CAVEAT)
    rounds = (f" (decided rounds {inp.get('decided_rounds', 0)} of {inp.get('rounds_due', 0)})" if hourly else "")
    lines.append(f"After the AI's bill: {pct(inp.get('return_after_bill_pct'))} · {inp.get('main_label', 'main desk')}: "
                 f"{pct(inp.get('main_return_pct'))} · {inp.get('closed', 0)} closed trades in {inp.get('decided_days', 0)} "
                 f"decided days{rounds}.")
    return "\n".join(lines)


# ---- replies to /aitrader ----
def switch_reply(result: dict, no_key: bool = False, cost: ai.CostRange | None = None, cadence: str = "daily",
                 cost_hourly: ai.CostRange | None = None, coins: int = 3, cap: float = 0.0) -> str:
    """The answer to /aitrader on|off from the result of AIDesk.set_switch. The reply to 'on' is the first message after
    switching on, so it carries the expected cost per day (the long message with the pass mark follows at the next
    check)."""
    r, state = result.get("reason"), result.get("state")
    if r == "halted":
        return "🛑 The AI desk is halted (its account fell to the stop rule). Send /aitrader resume to restart it."
    if r == "never_on":
        return "🤖 The AI desk is off and has never been switched on; nothing to turn off."
    if r == "already":
        return f"🤖 The AI desk is already {state}."
    if state == "on" and cadence == "hourly":
        text = ("🤖 AI desk switched on. It decides once an hour; the first round runs in the first full hour after this one. "
                f"After any sale or stop-out the same coin cannot be bought again for {ai.AI_REBUY_COOLDOWN_HOURS} hours. "
                "Cost: " + (cost_text_hourly(cost_hourly, coins, cap) if cost_hourly else "about a dollar a day") + ". "
                + LEVERS + " The pass mark, the limits and what to expect follow in the next message.")
        return text + (" Note: no Claude key is set, so every round will fail with a message saying so." if no_key else "")
    if state == "on":
        text = ("🤖 AI desk switched on. The first round runs at the first check after the next 00:00 UTC. Cost: "
                + (cost_text(cost) if cost else "a few cents a day") + ". The pass mark, the limits and what to expect "
                "follow in the next message.")
        return text + (" Note: no Claude key is set, so every round will fail with a message saying so." if no_key else "")
    return ("🤖 AI desk switched off. No new rounds and no new buys. Open practice positions are NOT sold: their stops keep "
            "watching them and they close on their own rules; the AI is not asked about them. /aitrader on starts the "
            + ("hourly" if cadence == "hourly" else "daily") + " rounds again.")


def resume_reply(code: str) -> str:
    return {
        "requested": "▶️ Resume requested. The desk applies it at its next check and then sends the new floor. Its overall-"
                     "loss brake still counts from the original start, and the experiment can no longer PASS.",
        "already_requested": "▶️ A resume is already requested; the desk applies it at its next check.",
        "not_halted": "🤖 The AI desk is not halted; there is nothing to resume.",
        "never_on": "🤖 The AI desk has never been switched on; there is nothing to resume.",
    }.get(code, USAGE)


# ---- the scoreboard and /aitrader status ----
def scoreboard_text(snap: dict) -> str:
    st = snap["stats"]
    inp = st["verdict_inputs"]
    v = snap["verdict"]
    label = inp.get("main_label") or "main desk"
    name = label[0].upper() + label[1:]
    weeks = inp["elapsed_days"] // 7 + 1
    hourly = inp.get("cadence") == "hourly"
    rounds = (f" (decided rounds {inp.get('decided_rounds', 0)} of {inp.get('rounds_due', 0)})" if hourly else "")
    head = (f"AI desk scoreboard - day {inp['elapsed_days']} (week {weeks}), decided {inp['decided_days']} of "
            f"{inp['elapsed_days']} days{rounds}, {inp['closed']} of {ai.AI_VERDICT_MIN_TRADES} closed trades - verdict: "
            f"{v['verdict']}" + (f" ({v['note']})" if v.get("note") and v["verdict"] == "TOO EARLY" else ""))
    holds = st["holds"]
    basket = pct(holds["basket"]) + (f" ({holds['basket_n']} of {holds['basket_of']} coins)" if holds["basket_n"] != holds["basket_of"]
                                    and holds["basket"] is not None else "")
    lines = [head, "Same days (from the first round), after fees and the AI's bill:",
             f"  AI desk        {pct(inp['return_after_bill_pct']):>8}  (account {money(st['equity'])})",
             f"  {name:<14} {pct(inp['main_return_pct']):>8}" + (f"  ({st['main_note']})" if st.get("main_note") else ""),
             f"  Bitcoin hold   {pct(holds['bitcoin']):>8}",
             f"  8-coin hold    {basket:>8}",
             "  Cash               0.0%"]
    lo, hi = st["win_range"]
    pf = st["profit_factor"]
    lines.append(f"AI bill so far {usd(st['bill'])}. Wins {st['wins']} of {st['closed']} (likely true win rate {lo:g}-{hi:g}%). "
                 f"Profit factor {f'{pf:.2f}' if pf is not None else 'n/a'}. Worst drop {st['max_drawdown_pct']:.2f}%. "
                 f"Never halted: {'no' if inp['ever_halted'] else 'yes'}.")
    if st.get("beat_bitcoin") is not None or st.get("beat_basket") is not None:
        yn = lambda b: "n/a" if b is None else ("yes" if b else "no")
        lines.append(f"Beat Bitcoin hold: {yn(st.get('beat_bitcoin'))} · beat 8-coin hold: {yn(st.get('beat_basket'))} "
                     "(for information; not part of the pass mark)." + ("" if hourly else
                     " The holds are measured to the latest round's close and charged the buying cost only, as the AI's open "
                     "positions are."))
    if snap.get("latched"):
        lines.append(f"Verdict of record, set once on {str(v.get('at', ''))[:10]}: {v['verdict']}"
                     + (f". Marks not met: {'; '.join(v['failed'])}" if v.get("failed") else "")
                     + ". The numbers above are since then, for information; the verdict does not change.")
        if v["verdict"] == "PASS":
            lines.append(ai.PASS_CAVEAT_HOURLY if hourly else ai.PASS_CAVEAT)
    if hourly:
        lines.append("The holds are measured to the latest finished daily close (up to 24 hours old) and charged the buying cost "
                     "only, as the AI's open positions are; the AI desk and the main desk are measured to now.")
    lines.append(rules_text_hourly(label) if hourly else rules_text(label))
    return "\n".join(lines)


def _state_line(snap: dict) -> str:
    state, source = snap.get("state"), snap.get("source")
    how = {"setting": "from the AI_TRADER setting", "telegram": "switched from Telegram",
           "halt": "the stop rule fired"}.get(source, "")
    word = {"on": "ON", "off": "OFF", "halted": "HALTED", "never": "never switched on"}.get(state, str(state))
    return f"State: {word}" + (f" ({how})" if how and state != "never" else "")


def _rhythm_line(snap: dict) -> str:
    c, setting = snap.get("cadence"), snap.get("cadence_setting")
    if c == "hourly":
        return f"Rhythm: hourly (this experiment started that way; the setting is {setting})"
    return f"Rhythm: daily (this experiment started that way; the setting is {setting})"


def _mismatch_line(snap: dict) -> str | None:
    """Said when the setting AI_TRADER_CADENCE differs from the rhythm this experiment was started with (the rhythm is frozen
    at the start). The steps are the ones the owner can follow on his server; the README section 'Restarting the experiment'
    has them with the reasons."""
    c, setting = snap.get("cadence"), snap.get("cadence_setting")
    if c in ("hourly", "daily") and setting in ("hourly", "daily") and c != setting:
        return (f"⚠️ The setting is {setting} but this experiment was started as {c} and keeps {c}; to switch, start a new "
                "experiment: stop the desk (desk stop), rename ai_desk.db to ai_desk-old.db in the same folder and start the desk "
                "again. That voids the pass mark of this one, so only do it if you accept that.")
    return None


def status_text(snap: dict) -> str:
    """/aitrader status: works with the AI desk off, and with no file at all (it then creates nothing)."""
    if snap.get("cadence") == "hourly":
        return status_text_hourly(snap)
    text = _status_text_daily(snap)
    line = _mismatch_line(snap)
    return text + ("\n" + line if line and snap.get("started") else "")


def _status_text_daily(snap: dict) -> str:
    if snap.get("state") == "never" or not snap.get("started"):
        waiting = snap.get("state") == "on"       # switched on (settings or /aitrader on) but no check has run yet
        lines = ["🤖 AI desk (practice money): " + ("switched on but has not run yet; its first check comes within minutes "
                                                  "and sends the whole picture (cost, pass mark, limits)." if waiting
                                                  else "never switched on. It is off by default.")]
        if not waiting:
            cost = snap.get("cost")
            lines.append("/aitrader on starts a practice account of its own ($5,000 by default) that the AI trades once a day; "
                         "your main desk is not touched. Cost: " + (cost_text(cost) if cost else "a few cents a day")
                         + ". /aitrader on then sends the whole picture.")
        if snap.get("blocked"):
            lines.append("⚠️ " + snap["blocked"])
        return "\n".join(lines)
    st = snap["stats"]
    lines = ["🤖 AI desk (practice money) - status", _state_line(snap)]
    if snap.get("state") == "off":
        lines.append("Off means: no new rounds and no new buys. Open practice positions are not sold: their stops keep "
                     "watching them.")
    if snap.get("state") == "halted":
        h = snap.get("halt") or {}
        lines.append(f"Halted at {money(h.get('equity'))} (floor {money(h.get('floor'))}). Send /aitrader resume to restart"
                     + (" (a resume is already requested)." if snap.get("resume_pending") else "."))
    rnd = snap.get("last_round") or {}
    last = "no round yet"
    if rnd:
        last = f"{round_name(rnd['day'])}: {rnd.get('stage')}" + (f" ({rnd['why']})" if rnd.get("why") else "")
    lines.append(f"Started {str(snap['started'])[:10]} · day {snap['elapsed_days']} · decided {snap['decided_days']} of "
                 f"{snap['elapsed_days']} days · last round {last}")
    eq = st["equity"]
    if eq is None and snap.get("last_logged_equity"):
        lines.append(f"Account: {money(snap['last_logged_equity']['equity'])} at {snap['last_logged_equity']['ts'][:16]} "
                     "(the latest believable prices are missing for a held coin)")
    else:
        age = snap.get("price_age_min")
        lines.append(f"Account: {money(eq)} ({pct(st['return_pct'], 2)} since start) · cash {money(st['cash'])}"
                     + (f" · prices up to {age} min old" if age is not None and snap["positions"] else ""))
    if snap["positions"]:
        for p in snap["positions"]:
            now = f"now {p['price']:,.6g} ({pct(p['unrealised_pct'])})" if p.get("price") else "price unknown right now"
            lines.append(f"• {p['coin']}: bought {p['entry']:,.6g}, {now}, stop {p['stop']:,.6g}")
    else:
        lines.append("No open positions.")
    lines.append("")
    lines.append(scoreboard_text(snap))
    lim = snap.get("limits") or {}
    if lim:
        floor = snap.get("floor")
        resumed = snap.get("resumes") or 0
        stop = (f"stop rule at {money(floor)} ({ai.AI_STOP_FRACTION:.0%} of the account when it was last resumed)"
                if resumed and floor is not None else
                f"stop rule at {money(floor)} ({ai.AI_STOP_FRACTION:.0%} of the start)" if floor is not None else
                f"stop rule at {ai.AI_STOP_FRACTION:.0%} of the start")
        share = (lim.get("max_open_positions") or 0) * (lim.get("max_position_pct") or 0)
        lines.append(f"Limits in force: up to {lim.get('max_position_pct', 0):.0%} of the account in one coin, up to "
                     f"{lim.get('max_open_positions')} open positions (at most about {min(1.0, share):.0%} of the account in "
                     f"coins at once), a buy needs a confidence of {lim.get('min_confidence', 0):.2f}; loss brakes "
                     f"{ai.AI_DAILY_LOSS_PCT:.0%} a day and {ai.AI_BRAKE_DRAWDOWN_PCT:.0%} overall, {stop}.")
    for c in snap.get("limits_changed") or []:
        lines.append(f"⚠️ {c}.")
    if rnd.get("stage") in ("failed", "cancelled", "expired", "missed"):
        lines.append(f"Last failure: round of {round_name(rnd['day'])}: {rnd.get('why')}")
    err = snap.get("last_error")
    if err:
        lines.append(f"❌ Last internal error ({str(err.get('at', ''))[:16]}): {err.get('text')} (the main desk is unaffected)")
    if snap.get("blocked"):
        lines.append("⚠️ " + snap["blocked"])
    cost = snap.get("cost")
    if cost:
        lines.append(f"Expected AI cost: {cost_text(cost)}. Spent today: {usd(snap.get('bill_today') or 0.0)}.")
    if (snap.get("looks") or 1) > 1:
        lines.append(f"This is attempt {snap['looks']} of the experiment (earlier AI books were kept aside).")
    if not snap.get("last_round"):
        lines.append(ai.FIRST_ROUND_NOTE)
    return "\n".join(lines)


def health_line(snap: dict) -> str | None:
    """One line for /health, only when the AI desk has something to show: on, halted, holding positions, or an error."""
    err = snap.get("last_error")
    if snap.get("blocked"):
        return f"⚠️ AI desk: {snap['blocked']} (the main desk is unaffected)"
    if err:
        return f"❌ AI desk step error: {str(err.get('text'))[:160]} (the main desk is unaffected)"
    if snap.get("state") in (None, "never") or not snap.get("started"):
        return None
    if snap.get("cadence") == "hourly":
        return health_line_hourly(snap)
    rnd = snap.get("last_round") or {}
    if rnd.get("stage") in ("failed", "cancelled", "expired", "missed") and rnd.get("day") == snap.get("today_decided"):
        return f"⚠️ AI desk: the last round failed ({rnd.get('why')})"
    if snap["state"] == "halted":
        return "🛑 AI desk: halted (the account fell to the stop rule); send /aitrader resume"
    if snap["state"] == "off" and not snap["positions"]:
        return None
    eq = snap["stats"]["equity"]
    last = nice_day(next_day(snap["last_day"])) + " decided" if snap.get("last_day") else "no round yet"
    return (f"🤖 AI desk: {snap['state']} · last round {last} · book {money(eq)} ({pct(snap['stats']['return_pct'], 2)})"
            + (f" · {len(snap['positions'])} open" if snap["positions"] else ""))


def daily_block(snap: dict) -> str | None:
    """The line in the daily report, only when the AI desk is on, halted or holds positions."""
    if snap.get("state") in (None, "never") or not snap.get("started"):
        return None
    if snap["state"] == "off" and not snap["positions"]:
        return None
    if snap.get("cadence") == "hourly":
        return daily_block_hourly(snap)
    st = snap["stats"]
    cash_pct = f" · cash {st['cash'] / st['equity'] * 100:.0f}%" if st.get("equity") else ""
    last = f" · last round {nice_day(next_day(snap['last_day']))}" if snap.get("last_day") else ""
    return (f"🤖 AI desk (practice, {snap['state']}): {money(st['equity'])} ({pct(st['return_pct'], 2)}){cash_pct} · "
            f"{len(snap['positions'])} open{last} · verdict {snap['verdict']['verdict']}")



# ---- the hourly experiment's status, /health line and daily-report line ----
def _coin_lines(snap: dict) -> list[str]:
    h = snap.get("hourly") or {}
    last = h.get("last") or {}
    locks = h.get("locks") or {}
    key = last.get("key")
    out = []
    names = list(dict.fromkeys(list((last.get("coins") or {}).keys()) + list(locks)))
    for coin in names:
        c = (last.get("coins") or {}).get(coin) or {}
        bits = []
        if c.get("action"):
            when = f" {key[11:13]}:00 UTC" if key else ""
            words = str(c.get("reason") or "").replace('"', "'")
            bits.append(f"{c['action']}{when}" + (f" (AI's words: \"{words}\")" if words else ""))
            if c.get("status") in ("locked", "refused", "failed", "skipped"):
                bits.append(f"desk: {c.get('result')}")
        if locks.get(coin):
            bits.append(f"re-buy wait {locks[coin]} h")
        if bits:
            out.append(f"  {coin}: " + "; ".join(bits))
    return out


def status_text_hourly(snap: dict) -> str:
    """/aitrader status for an hourly experiment (or the same screen before any file exists, in the hourly words)."""
    if snap.get("state") == "never" or not snap.get("started"):
        waiting = snap.get("state") == "on"
        lines = ["🤖 AI desk (practice money): " + ("switched on but has not run yet; its first check comes within minutes "
                                                  "and sends the whole picture (cost, pass mark, limits)." if waiting
                                                  else "never switched on. It is off by default.")]
        if not waiting:
            cost = snap.get("cost_hourly")
            lines.append("/aitrader on starts a practice account of its own ($5,000 by default) that the AI trades once an hour; "
                         "your main desk is not touched. Cost: "
                         + (cost_text_hourly(cost, snap.get("coins") or 3, snap.get("cap") or 0.0) if cost else "about a dollar a day")
                         + ". " + LEVERS + " /aitrader on then sends the whole picture.")
        if snap.get("blocked"):
            lines.append("⚠️ " + snap["blocked"])
        return "\n".join(lines)
    st, h = snap["stats"], snap.get("hourly") or {}
    lines = ["🤖 AI desk (practice money) - status", _state_line(snap), _rhythm_line(snap)]
    if line := _mismatch_line(snap):
        lines.append(line)
    if snap.get("state") == "off":
        lines.append("Off means: no new rounds and no new buys. Open practice positions are not sold: their stops keep "
                     "watching them.")
    if snap.get("state") == "halted":
        hh = snap.get("halt") or {}
        lines.append(f"Halted at {money(hh.get('equity'))} (floor {money(hh.get('floor'))}). Send /aitrader resume to restart"
                     + (" (a resume is already requested)." if snap.get("resume_pending") else "."))
    last = h.get("last") or {}
    if last:
        stage = {"done": "decided", "failed": "failed", "cancelled": "cancelled", "expired": "dropped", "missed": "not run"}.get(
            last.get("stage"), str(last.get("stage")))
        trades = [f"{last[k]} {w}" for k, w in (("bought", "buy" if last.get("bought") == 1 else "buys"),
                                                 ("sold", "sell" if last.get("sold") == 1 else "sells")) if last.get(k)]
        lines.append(f"Last round: {hour_name(last['key'])}, {stage}" + (f", {', '.join(trades)}" if trades else "")
                     + (f" ({last['why']})" if last.get("why") and stage != "decided" else ""))
    else:
        lines.append("Last round: none yet (the first one runs in the first full hour after the start)")
    other = max(0, h.get("due", 0) - h.get("decided", 0) - h.get("failed", 0) - h.get("missed", 0))
    extra = (f", {other} {'while halted' if snap.get('state') == 'halted' else 'while switched off' if snap.get('state') == 'off' else 'still open'}"
             if other else "")
    lines.append(f"Started {str(snap['started'])[:10]} · complete days {snap['elapsed_days']} · decided days {snap['decided_days']} · "
                 f"rounds today: {h.get('decided', 0)} decided, {h.get('failed', 0)} failed, {h.get('missed', 0)} not run{extra} "
                 f"of {h.get('due', 0)} due")
    cap = h.get("cap") or 0.0
    claude = h.get("claude_today") if h.get("claude_today") is not None else h.get("cost_today", 0.0)
    lines.append(f"Claude cost today: {usd(claude)}"
                 + (f" of {usd(cap)}" if cap else "") + f" (AI desk {usd(h.get('cost_today', 0.0))})")
    eq = st["equity"]
    if eq is None and snap.get("last_logged_equity"):
        lines.append(f"Account: {money(snap['last_logged_equity']['equity'])} at {snap['last_logged_equity']['ts'][:16]} "
                     "(the latest believable prices are missing for a held coin)")
    else:
        age = snap.get("price_age_min")
        lines.append(f"Account: {money(eq)} ({pct(st['return_pct'], 2)} since start) · cash {money(st['cash'])}"
                     + (f" · prices up to {age} min old" if age is not None and snap["positions"] else ""))
    if snap["positions"]:
        for p in snap["positions"]:
            now = f"now {p['price']:,.6g} ({pct(p['unrealised_pct'])})" if p.get("price") else "price unknown right now"
            lines.append(f"• {p['coin']}: bought {p['entry']:,.6g}, {now}, stop {p['stop']:,.6g}")
    else:
        lines.append("No open positions.")
    trades = h.get("trades_today") or []
    if trades:
        n = h.get("trades_today_n") or len(trades)
        lines.append(f"Trades today (UTC, {n} in all" + (f"; trade messages stopped after the {ai.AI_TRADE_MESSAGES_PER_DAY}th, "
                                                         "stop-outs included" if h.get("messages_capped") else "") + "):")
        if n > len(trades):
            lines.append(f"  ({n - len(trades)} earlier ones are in the journal)")
        for t in trades:
            lines.append(f"  {t['time']} {t['side']} {t['coin']} at {float(t.get('price') or 0):,.6g}")
    coin_lines = _coin_lines(snap)
    if coin_lines:
        lines.append("What the AI answered in the last round (its words are marked as the AI's):")
        lines += coin_lines
    rf = h.get("recent_failure")
    if rf:
        lines.append(f"⚠️ Recent problem: {hour_name(rf['key'])}: {rf.get('why')}")
    lines.append("")
    lines.append(scoreboard_text(snap))
    lim = snap.get("limits") or {}
    if lim:
        floor = snap.get("floor")
        resumed = snap.get("resumes") or 0
        stop = (f"stop rule at {money(floor)} ({ai.AI_STOP_FRACTION:.0%} of the account when it was last resumed)"
                if resumed and floor is not None else
                f"stop rule at {money(floor)} ({ai.AI_STOP_FRACTION:.0%} of the start)" if floor is not None else
                f"stop rule at {ai.AI_STOP_FRACTION:.0%} of the start")
        share = (lim.get("max_open_positions") or 0) * (lim.get("max_position_pct") or 0)
        lines.append(f"Limits in force: up to {lim.get('max_position_pct', 0):.0%} of the account in one coin, up to "
                     f"{lim.get('max_open_positions')} open positions (at most about {min(1.0, share):.0%} of the account in "
                     f"coins at once), a buy needs a confidence of {lim.get('min_confidence', 0):.2f}; loss brakes "
                     f"{ai.AI_DAILY_LOSS_PCT:.0%} a day and {ai.AI_BRAKE_DRAWDOWN_PCT:.0%} overall (both live every hour), {stop}; "
                     f"a closed coin cannot be bought again for {ai.AI_REBUY_COOLDOWN_HOURS} hours.")
    for c in snap.get("limits_changed") or []:
        lines.append(f"⚠️ {c}.")
    err = snap.get("last_error")
    if err:
        lines.append(f"❌ Last internal error ({str(err.get('at', ''))[:16]}): {err.get('text')} (the main desk is unaffected)")
    if snap.get("blocked"):
        lines.append("⚠️ " + snap["blocked"])
    cost = snap.get("cost_hourly")
    if cost:
        lines.append(f"Expected AI cost: {cost_text_hourly(cost, snap.get('coins') or 3, cap)}.")
    if (snap.get("looks") or 1) > 1:
        lines.append(f"This is attempt {snap['looks']} of the experiment (earlier AI books were kept aside).")
    return "\n".join(lines)


def health_line_hourly(snap: dict) -> str | None:
    h = snap.get("hourly") or {}
    last = h.get("last") or {}
    if snap["state"] == "halted":
        return "🛑 AI desk: halted (the account fell to the stop rule); send /aitrader resume"
    if snap["state"] == "off" and not snap["positions"]:
        return None
    rf = h.get("recent_failure")
    rounds = f"{h.get('decided', 0)} of {h.get('due', 0)} rounds decided today"
    if rf and last.get("stage") in ("failed", "cancelled", "expired", "missed"):
        return f"⚠️ AI desk: {snap['state']}, hourly; the last round failed ({rf.get('why')}); {rounds}"
    eq = snap["stats"]["equity"]
    when = f"last round {hour_name(last['key'])[:9]} {'decided' if last.get('stage') == 'done' else last.get('stage')}" \
        if last else "no round yet"
    return (f"🤖 AI desk: {snap['state']}, hourly, {when}; {rounds} · book {money(eq)} ({pct(snap['stats']['return_pct'], 2)})"
            + (f" · {len(snap['positions'])} open" if snap["positions"] else ""))


def daily_block_hourly(snap: dict) -> str | None:
    h = snap.get("hourly") or {}
    st = snap["stats"]
    cash_pct = f" · cash {st['cash'] / st['equity'] * 100:.0f}%" if st.get("equity") else ""
    return (f"🤖 AI desk (practice, {snap['state']}, hourly): {money(st['equity'])} ({pct(st['return_pct'], 2)}){cash_pct} · "
            f"{len(snap['positions'])} open · {h.get('decided', 0)} of {h.get('due', 0)} rounds decided today · "
            f"AI cost today {usd(h.get('cost_today', 0.0))} · verdict {snap['verdict']['verdict']}")
