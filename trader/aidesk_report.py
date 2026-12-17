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
date."""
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


def failure_reason(code) -> str:
    """The plain reason for a failed call from the short code the Claude client records (ClaudeJSON.last_failure)."""
    c = str(code or "").strip().lower()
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


def halt_message(equity: float, start: float) -> str:
    return (f"🛑 AI desk stopped: its practice account fell to {money(equity)}, which is {equity / start:.0%} of its "
            f"{money(start)} start (the stop rule is {ai.AI_STOP_FRACTION:.0%}). The desk is selling everything in that "
            "account (a sale that cannot go through is tried again at every check) and will not buy again until you send "
            "/aitrader resume. Your main desk is unaffected. A halted book can no longer PASS.")


def resumed_message(equity: float, floor: float, start: float, pause_days=None) -> str:
    pause = f"{pause_days} days" if pause_days else "some days"
    return (f"▶️ AI desk resumed from {money(equity)}. It will be stopped again if it falls to {money(floor)} "
            f"({ai.AI_STOP_FRACTION:.0%} of that). Its overall-loss brake still counts from the original {money(start)} "
            f"start, so buys stay refused until the brake's own rules allow them (a pause of {pause} after it trips, "
            "then half size until half the loss is back). The experiment can no longer PASS, because a pass needs "
            "'never halted'.")


def verdict_message(record: dict) -> str:
    v = record.get("verdict")
    lines = [f"🏁 AI desk verdict of record: {v}", "The desk worked this out once, from the numbers below, and will not change it."]
    if record.get("failed"):
        lines.append("Marks not met: " + "; ".join(record["failed"]) + ".")
    if record.get("note"):
        lines.append(record["note"][:1].upper() + record["note"][1:] + ".")
    if v == "PASS":
        lines.append(ai.PASS_CAVEAT)
    inp = record.get("inputs") or {}
    lines.append(f"After the AI's bill: {pct(inp.get('return_after_bill_pct'))} · {inp.get('main_label', 'main desk')}: "
                 f"{pct(inp.get('main_return_pct'))} · {inp.get('closed', 0)} closed trades in {inp.get('decided_days', 0)} "
                 f"decided days.")
    return "\n".join(lines)


# ---- replies to /aitrader ----
def switch_reply(result: dict, no_key: bool = False, cost: ai.CostRange | None = None) -> str:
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
    if state == "on":
        text = ("🤖 AI desk switched on. The first round runs at the first check after the next 00:00 UTC. Cost: "
                + (cost_text(cost) if cost else "a few cents a day") + ". The pass mark, the limits and what to expect "
                "follow in the next message.")
        return text + (" Note: no Claude key is set, so every round will fail with a message saying so." if no_key else "")
    return ("🤖 AI desk switched off. No new rounds and no new buys. Open practice positions are NOT sold: their stops keep "
            "watching them and they close on their own rules; the AI is not asked about them. /aitrader on starts the "
            "daily rounds again.")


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
    head = (f"AI desk scoreboard - day {inp['elapsed_days']} (week {weeks}), decided {inp['decided_days']} of "
            f"{inp['elapsed_days']} days, {inp['closed']} of {ai.AI_VERDICT_MIN_TRADES} closed trades - verdict: "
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
                     "(for information; not part of the pass mark). The holds are measured to the latest round's close and "
                     "charged the buying cost only, as the AI's open positions are.")
    if snap.get("latched"):
        lines.append(f"Verdict of record, set once on {str(v.get('at', ''))[:10]}: {v['verdict']}"
                     + (f". Marks not met: {'; '.join(v['failed'])}" if v.get("failed") else "")
                     + ". The numbers above are since then, for information; the verdict does not change.")
        if v["verdict"] == "PASS":
            lines.append(ai.PASS_CAVEAT)
    lines.append(rules_text(label))
    return "\n".join(lines)


def _state_line(snap: dict) -> str:
    state, source = snap.get("state"), snap.get("source")
    how = {"setting": "from the AI_TRADER setting", "telegram": "switched from Telegram",
           "halt": "the stop rule fired"}.get(source, "")
    word = {"on": "ON", "off": "OFF", "halted": "HALTED", "never": "never switched on"}.get(state, str(state))
    return f"State: {word}" + (f" ({how})" if how and state != "never" else "")


def status_text(snap: dict) -> str:
    """/aitrader status: works with the AI desk off, and with no file at all (it then creates nothing)."""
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
    st = snap["stats"]
    cash_pct = f" · cash {st['cash'] / st['equity'] * 100:.0f}%" if st.get("equity") else ""
    last = f" · last round {nice_day(next_day(snap['last_day']))}" if snap.get("last_day") else ""
    return (f"🤖 AI desk (practice, {snap['state']}): {money(st['equity'])} ({pct(st['return_pct'], 2)}){cash_pct} · "
            f"{len(snap['positions'])} open{last} · verdict {snap['verdict']['verdict']}")
