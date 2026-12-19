# Changelog

Release numbers follow `major.minor.patch`: a new **minor** number for new abilities, a new **patch** number for
fixes only, and a new **major** number only if the owner has to do something by hand (such as re-running the setup).
The number lives in `trader/__init__.py`; `/version` on Telegram and `desk version` on the server show it next to
the exact code revision, and every update message names the version it installed. The release calendar in
`trader/macro_calendar.json` is refreshed from the official pages whenever its last date is within 90 days.

## 1.11.0 - 2026-12-18

Nothing changes for the main desk, and nothing changes while the AI desk is off (`AI_TRADER=off`, the default): with that
setting the main desk writes the same journal rows, places the same orders and sends the same cycle messages as 1.10.0.
What changes is the rhythm of a **new** AI desk experiment: at the owner's request it now decides **once an hour**
(`AI_TRADER_CADENCE=hourly`, the new default) instead of once a day, and `daily` keeps the old rhythm. An AI desk
experiment that is **already running stays daily** until a new one is started: the rhythm is written into the experiment's
start record when it starts, because a running test must not change behind the owner's back, so the request is **not**
applied to a running daily experiment. To get hourly, stop the desk (`desk stop`), rename `ai_desk.db` to
`ai_desk-old.db` in the same folder and start the desk again (`desk reset` also sets it aside); that voids the pass mark
of the earlier attempt, and the first message says so. A test replays scripted daily runs (including a start record
without a rhythm, as 1.10.0 wrote it) against a recording made from an untouched 1.10.0 and demands the same journal,
orders and messages, and the recording of the main desk with the AI desk off passes unchanged.

**Deciding every hour is not, by itself, a way to make more money.** Every buy and every sell costs about 0.3% of the
position, a coin often moves less than that in an hour, and the hourly rhythm costs far more than the daily one (the table
below). It is an experiment with a fair, bounded design and the same pass mark, not a promise of profit.

- **The hourly round.** One round per UTC hour, a minute after the full hour (hh:01), on finished one-hour and daily
  candles only, and never in the hour in which the experiment started. A coin whose candle is not there yet is waited for
  up to 10 minutes; no Claude call is started at or after 45 minutes past the hour. One Claude call an hour, no retry,
  saved before it is made, so a restart never makes a second call and never buys twice. An hour that cannot be decided
  (no key, budget, a failed or timed-out call, an unusable answer, missing prices) has no new buys, keeps every stop, and
  never falls back to rules or to the free AI. An hour in which the desk was not running is **missed** and never caught up.
  A round the hour ended on is **expired**. Between two main checks the desk wakes only the AI step, so a slow main pace
  cannot make hours missed.
- **What the AI sees** (only numbers the desk computed, no news, no outside text, none of its own earlier words, no profit
  target, and nothing about its settings or budget): the daily numbers of 1.10.0 plus, per coin, an hourly block (the close,
  the change over 1, 4, 12, 24 and 72 hours, the distance from the 24-, 50- and 200-hour averages, the average hourly
  range, the distance from the 24-hour and 7-day high and low, and the hours left of the re-buy wait), and for its account
  the change since the previous round and since 00:00 UTC, buys and sells today, and the hours each position has been
  held. At most 12 coins, held ones first.
- **Cost.** 24 calls a day at the desk's price table (an estimate; the typical answer length is an assumption until real
  days are seen; the real spend is in `/aitrader status` and `/aibudget`). A call is about 2,300 tokens in for 3 coins and
  about 4,200 for 12 (1,700 plus 210 per coin); the tables count about 3 characters a token and the check before every call
  a cautious 2.5, a guess that has not been measured on a real bill yet: compare the first real day with the table. The default model is the dearest tier. The daily
  rhythm stays at about $0.01-$0.07 (typically about $0.03, at most about $0.33) a day:

  | Claude price tier | Coins | Quiet day | Typical day | Busy day | Dearest possible day | Typical month |
  |---|---|---|---|---|---|---|
  | Dearest (the default) | 3 | $0.33 | $0.40 | $1.79 | $3.13 | $11.89 |
  | Dearest (the default) | 12 | $0.68 | $0.88 | $2.28 | $3.31 | $26.41 |
  | Middle | 3 | $0.16 | $0.20 | $0.90 | $1.57 | $5.95 |
  | Middle | 12 | $0.34 | $0.44 | $1.14 | $1.66 | $13.20 |
  | Cheapest | 3 | $0.01 | $0.01 | $0.04 | $0.08 | $0.30 |
  | Cheapest | 12 | $0.02 | $0.02 | $0.06 | $0.08 | $0.66 |

  A typical 12-week (84 days) hourly bill at the dearest tier is about $33.30 for 3 coins (0.67% of a $5,000
  account) and $73.95 for 12 coins (1.48%); the pass mark subtracts it. **The AI desk can never spend past your
  daily Claude budget** (by the desk's own meter; see the timed-out call below): it may use at most **75%** of `AI_DAILY_BUDGET_USD`, and before every call it checks that the
  most that call could cost still fits. With a budget of $2.00 the AI desk may use $1.50, which a busy day with 3 coins
  ($1.79) would pass: it then stops for the rest of that UTC day and says so once; `/review` waits only if the whole
  budget was used. The 25% that is left guards the main desk only against the AI desk's own share, not against a main desk
  that spends late. The morning summary shows yesterday's Claude cost; today's so far is in `/aitrader status` and every round message. The first Telegram message prints these numbers and the ways to pay less: `AI_TRADER_CADENCE=daily` for
  a new experiment, a cheaper `CLAUDE_MODEL`, or fewer `SYMBOLS`. A budget too small for the hourly rhythm is also a
  plain note (an information sign, not a settings problem) in the start message and `/health` (for a new or an hourly
  experiment, never while a daily one is running).
- **A 24-hour wait before a closed coin is bought again** (`AI_REBUY_COOLDOWN_HOURS`), in code and shown to the AI as the
  hours left: after a SELL, a stop, a trailing stop or the stop rule, that coin cannot be bought back for 24 hours.
  The 24 hours run from the time of the stop itself, so a stop found late has less of the wait left (and after a halt they
  run from the sale, not from your resume); in practice the wait lasts about 24 to 25 hours, because the desk looks again
  at the next full hour. The 0.3% a round trip costs is the figure to hold against the `atr_pct_1h` the AI is shown for each
  coin; no typical value of it is quoted because none was measured over real hourly prices. A round trip costs 0.3% of the position, which at a cap of 10% of the account is 0.03%
  of the account; without the wait about 36 round trips a day with 3 coins would cost about 1.1% of the account a day. With
  the wait a coin is bought at most about once every 25 hours, so with 3 coins costs cannot pass about 0.09% of the account
  a day (about 2.6% a month) in the very worst case, and about 0.35% a day with 12 coins (an upper bound that ignores the
  limit on open positions). The price of the wait: after a stop-out the AI cannot buy back a coin that rebounds the same
  afternoon.
- **Messages.** Quiet unless something happened: one message for a round that buys or sells and one for each stop-out
  (at most **8** trade messages a UTC day; the rest are listed under "Trades today" in `/aitrader status` and in the next summary,
  with one note that has a sound and says that a stop-out after it reaches you only there),
  the first problem of each kind each UTC day, a halt, a budget stop once, and one quiet summary each morning (rounds
  decided, failed and not run, buys and sells, equity, what the AI desk's own Claude calls cost against your daily budget, the scoreboard). A
  round in which the AI only held sends nothing. Counting every kind of message that makes a sound (8 trade messages, the note that they ran out, one for each
  of the 7 kinds of problem, one internal-error message and a halt) the AI desk sends at most 18 in a UTC day, never 24, plus
  the one-off messages that come once per experiment or from your own command (the first message, a resume, the verdict, a
  notice that old messages were dropped). The waiting list for
  Telegram holds at most 60: above 30 the oldest quiet summaries are dropped first, trade, problem and halt messages are
  kept up to 60, and whatever is dropped (a summary, or beyond 60 the oldest messages) is counted in one notice that says how
  many were not delivered. A message can arrive twice.
- **The pass mark is the same** (85% stop rule, 12 weeks and 30 closed trades, profit factor 1.3, worst drop 10%, never
  halted, at least 80% of the days decided, INACTIVE, NOT ENOUGH DAYS DECIDED). At the hourly rhythm **a UTC day counts as
  decided when at least 12 of its 24 rounds were decided**; the days counted are the complete UTC days after the start day,
  so the earliest verdict is possible 85 days after the start date. The 3% daily loss brake and the 10% overall brake
  refuse new buys only, hourly and daily alike.
- **A PASS is still evidence, not proof of skill, and luck passes it less often the more trades there are.** The
  sentence the desk prints next to an hourly PASS (a fixed simulation at 30, 60 and 100 trades): A trader who flips coins passes this test roughly one time in ten to one time in five with about 30 trades, one in twenty to one in ten with about 60, one in fifty to one in twenty with about 100, and rarely beyond, because costs add up with every trade. This simulation ignores the AI bill (typically about 0.7% to 1.5% of the account over 12 weeks on the dearest model tier, and more on busy days, up to the AI desk's share of your daily Claude budget), which the real test subtracts. It is not a test of the AI; a pass does not prove skill.
- **A slow Claude call.** The hourly call waits at most 90 seconds for an answer (10 seconds to connect, to send and to
  get a connection), the desk gives up on the whole call after 120 seconds in all, even when a slow connection keeps
  sending a few bytes at a time (a limit on each read alone would never cut that off), it is never repeated, and an answer is
  limited to 6,000 tokens; the price downloads of a round give up after
  30 seconds. The longest a round can hold the main desk's trade lock is under about 3 minutes, once an hour (the daily
  call keeps the connection library's own limits, up to about 8 minutes once a day). No stop is missed because of it. A
  timed-out call is booked at the most it could have cost (its input plus the whole 6,000-token answer limit at the output
  price, about $0.13 to $0.14 a call at the dearest tier), because what was billed for an answer that never arrived cannot
  be read; a run of timeouts therefore uses up the AI desk's 75% share of a $2.00 budget in about 11 calls instead of
  hiding the spend.
- **Price downloads.** Up to two sets of candles per coin an hour from the same public price service as before: about 24
  downloads an hour at 12 coins. No new host, key or dependency. While an hour's prices are not ready yet the desk looks at
  that hour again about every 2 minutes (a wake-up of the AI step alone, never closer than 60 seconds to the last one) until the
  45th minute; that is a look at the same hour, not a second Claude call.
- **Settings.** One new setting, `AI_TRADER_CADENCE` (`hourly`, the default, or `daily`; anything else means hourly, with a
  note), in the settings loader's list and in `.env.example`. It is read once, when a new experiment starts, and frozen into
  its start record; a running experiment ignores later edits and `/aitrader status` says which rhythm it really runs. The
  phone `/setup` list is unchanged, and `/aitrader on|off|status|resume` stay owner-only.
- **The numbers fixed in advance** (constants in `trader/aitrader.py`, pinned against this entry and the README by tests):
  - `AI_ROUNDS_PER_DAY` = 24: rounds in a UTC day (one every hour)
  - `AI_DECIDED_DAY_MIN_ROUNDS` = 12: decided rounds a UTC day needs to count as a decided day
  - `AI_REBUY_COOLDOWN_HOURS` = 24: hours a coin cannot be bought again after the AI book closed it
  - `AI_CALL_TIMEOUT_S` = 90: seconds the hourly call waits for Claude's answer (no retry)
  - `AI_CALL_CONNECT_TIMEOUT_S` = 10: seconds the hourly call may take to connect, to send and to get a connection
  - `AI_HOURLY_MAX_TOKENS` = 6,000: most tokens one hourly answer may use
  - `AI_HOURLY_MAX_COINS` = 12: most coins an hourly round lists (held coins first)
  - `AI_HOURLY_SETTLE_SECONDS` = 60: seconds after the full hour before a round starts (the candle is final)
  - `AI_HOURLY_READY_WAIT_MINUTES` = 10: minutes a round waits for every coin's finished candle
  - `AI_HOURLY_LAST_START_MINUTE` = 45: minute of the hour at and after which no Claude call is started
  - `AI_HOURLY_GATHER_SECONDS` = 30: seconds one round's price downloads may take
  - `AI_HOURS_KEEP` = 48: hours kept for `/aitrader status` and the summary
  - `AI_BUDGET_SHARE` = 0.75: share of your daily Claude budget the AI desk may use (0.75 = 75%)
  - `AI_TRADE_MESSAGES_PER_DAY` = 8: trade messages a UTC day (the rest are in the summary)
  - `AI_OUTBOX_MAX` = 30: waiting messages above which the oldest quiet summaries are dropped first
  - `AI_OUTBOX_HARD_MAX` = 60: messages the waiting list for Telegram may hold
  - `AI_HOURLY_MIN_ROWS` = 201: finished hourly candles a coin needs in a round (a 200-hour average and its last close)
  - `AI_HOURLY_ROWS_ASKED` = 260: hourly candles asked per coin
  - `TYPICAL_TOKENS_HOURLY` = 3,400 / 700: tokens in / out of one typical hourly call, which the desk budgets

Other changes in this release:

- `ClaudeJSON.ask` can take a per-call answer limit, a shorter connection timeout, a retry count and a smaller answer
  size; only the hourly AI desk call uses them, every other caller (and the daily AI desk call) sends the very same
  request as 1.10.0 (a test compares them one by one). A timed-out hourly call now reports why (`last_failure` is
  `timeout`). The registered typical call size for the AI desk is now the hourly one; it is only used for display.
- `/aitrader on`, `/aitrader status`, `/health`, `/aibudget` and the start message say "once an hour" or "once a day"
  for the experiment that is really running. For an hourly experiment `/aitrader status` also lists the day's trades under
  "Trades today", counts the hours that passed while the desk was halted or switched off, and, when your setting and the
  running experiment's rhythm differ, prints the steps to switch (`desk stop`, rename `ai_desk.db` to `ai_desk-old.db`,
  start the desk) and says that this voids the pass mark. A daily experiment started under 1.10.0 therefore sees one extra
  line in the reply to `/aitrader status` while the setting is the new default `hourly`; every message the desk sends by
  itself, its journal and its waiting list are unchanged.
- After a first review of this release: the hourly call is cut off at a total of 120 seconds, a timed-out call is booked
  at its ceiling, the summary prints the same holding figures as the status, a trade message is never dropped before a quiet
  summary, a clock that steps back no longer expires an hour that is still to come, an hourly PASS carries the hourly
  caveat, and a budget that is too small for the hourly rhythm is a plain note.
- The README section "The AI desk: an AI that trades paper money" is rewritten for both rhythms.
- New tests: the hourly engine (rounds, restarts, missed hours, the window), the data and the prompt, cost figures
  measured from the real prompt, the re-buy wait, messages, the verdict, the request sent to Claude, wake-ups, commands,
  settings, the daily replay against 1.10.0, and tests that fail when this entry, the README and the code disagree.

## 1.10.0 - 2026-12-17

Nothing changes by default: the AI desk ships switched off (`AI_TRADER=off`), and with that setting the main desk writes
the same journal rows, places the same orders and sends the same cycle messages as 1.9.1. The only visible differences
are one new line in the command list (`/aitrader`), in both help texts, and a few sentences in `/aibudget`, `/health`
and the start message that change only once the AI desk is switched on. A test replays three scripted runs of the desk
(trend rule offline, trend rule with the offline switch off, hourly agents) against a recording made on an untouched
1.9.1 and demands the same journal, orders and messages.

**The AI desk: an AI that trades paper money.** The owner's order: the desk had run for a long time without a winning
trade, so let the AI trade. It is a **controlled paper experiment with a pass mark fixed in advance**, not a promise of
profit. README section "The AI desk: an AI that trades paper money" has the whole story; in short:

- **A second practice account**, default $5,000 (`AI_TRADER_BALANCE_USD`), in its own file `ai_desk.db` next to the
  main journal, with its own simulated broker, Risk Manager state and loss brakes measured from its own start. It
  writes nothing to the main journal's tables or settings keys. No change to the main database, no exchange order, no
  new network host, key or dependency. Practice money only: there is no live setting.
- **Once a day** (the first check after 00:00 UTC, and only in the first 6 hours of the UTC day; finished daily candles
  only) Claude answers BUY, SELL or HOLD for each
  coin you watch, with a confidence and a short reason. Long only, no shorting, no leverage. The Risk Manager approves,
  sizes and stops every buy; stops and trailing stops are checked by the desk at every check. The AI sees only numbers
  the desk computes from prices (no news, no outside text, none of its own earlier words), cannot change any limit,
  setting, budget, mode or coin, and its answer is checked by code. The practice broker charges 0.05% slippage each
  side on top of the 0.1% fee, so a round trip costs the 0.3% the AI is told about.
- **Fails loudly, never by rules.** No Claude key, the daily AI budget used up, a failed call or an unusable answer mean
  no new buys that day, open positions keep their stops, and one clear Telegram message that day says why.
- **Days that are lost are not made up.** A day the desk was not running in those 6 hours is **missed**, a round that
  was not finished when its day ended is **expired**; neither is caught up (no catch-up), and both count as days not decided
  against the 80% rule below. A round that was carried out but interrupted by a crash is finished and counted once when the desk
  comes back. An error in the AI step and a failed round are two separate messages.
- **What the desk does with the AI's words:** the reason is shown as text only, cleaned first: a slash becomes a
  hyphen, any word with an `@` or a `#`, any web address or link start is replaced by `[removed]`, every kind of quotation
  mark becomes a plain apostrophe, control and invisible characters are dropped, and it is cut to 200 characters. A coin
  the AI lists twice is treated as HOLD, and the message says so.
- **Cost:** one call a day of about 2,000 tokens in (the desk budgets 3,000) and 300 to 700 out, about $0.01-$0.07 a day
  at the default model's price (typically about $0.03, about $1 a month), at most about $0.33 on a day the AI thinks
  very long. It counts in the daily AI budget and in `/aibudget`.
- **Pass mark and stop rule, fixed before the first AI trade** (constants in `trader/aitrader.py`): the account is sold
  out and halted at **85%** of its start (only `/aitrader resume` restarts it, and it can then never pass). The verdict,
  worked out by code, every figure compared unrounded, and kept once as the verdict of record: TOO EARLY until **12 weeks
  and 30 closed trades** (and at least 80% of the days decided); INACTIVE if **26 weeks** pass with fewer than 30 closed
  trades, whatever the number of decided days; PASS only if it ended above its start after paying the AI's bill, beat the
  main desk over the same days, had a profit factor (money won divided by money lost) of at least **1.3** after fees, a
  worst drop of at most **10%** and was never halted; otherwise NOT PROVEN, naming each failed test. **NOT ENOUGH DAYS
  DECIDED is an addition to that mark:** after 26 weeks with 30 or more closed trades but fewer than 80% of the days
  decided, the verdict says so and is final; before 26 weeks a low share only keeps the verdict at TOO EARLY. A PASS is
  evidence, not proof of skill: a trader with no skill passes marks like these roughly one time in ten to one time in five.
- **What it will do:** long only, so while every coin is below its average it will mostly hold cash; 30 closed trades in
  26 weeks are reachable only if it trades actively (INACTIVE is a likely answer). The scale depends on your limits:
  with the default limits (3 slots of 10%) at most 30% of the account is ever in coins, so a good run is a few percent;
  with the trend setup (8 slots of 10%) up to 80% can be in coins and the account can gain or lose tens of percent, with
  the stop rule at a loss of 15%. The first message and `/aitrader status` print the figure for the limits in force. A
  reported 2025 contest (17 days, leveraged crypto futures, real money) had 4 of 6 AI models lose 31-63%; not
  comparable, but a warning.
- **A slow Claude call** runs inside the main desk's trade step and can delay its next check (at most about 8 minutes,
  once a day). The desk never asks Claude a second time; only the connection library may re-send that one request (up to
  120 seconds each, 4 times in all), and it stays one answer. No stop is missed because of it, because emulated stops
  are worked out from 1-minute prices since the position was opened. If a stop check cannot be read, the desk says so
  and sells at once any position whose live price is already under its stop.
- **On Telegram:** `/aitrader on|off|status|resume` (your chat only), a message on each day the round runs, a line in
  `/health` and in the daily report only while it is on, halted or holding positions, and a line in `/aibudget`.
  `/aitrader off` stops new rounds and buys but does not sell open practice positions: their stops keep watching them.
- **Two new settings:** `AI_TRADER` (off or paper; anything else means off, with a note) and `AI_TRADER_BALANCE_USD`
  (at least 100; the default 5000), both in the settings loader's list and in `.env.example`. The phone `/setup` list is
  unchanged: the AI desk cannot be switched on from there.
- **What it does not do:** no backtest of the AI (the model has seen the past; a forward paper trial is the only fair
  test), no live trading, no change to the main desk's cycle, its journal schema or its reports.

Other changes in this release:

- **The one thing the two desks share** is the daily AI budget: the existing daily Claude meter (`ai_spend` in the main
  journal) also counts the AI desk's call, which is how it shows in `/aibudget`. The AI desk's cost is **not** added to
  the main desk's lifetime Claude total (`ai_spend_total`), so the main desk's "AI cost" lines stay as they were; the
  AI desk keeps its own bill in `ai_desk.db`.
- `ClaudeJSON.ask` now records why it returned nothing (`last_failure`: budget, unreachable, an HTTP status, refusal,
  cut off, bad json). Nothing else uses it yet but the AI desk's failure message.
- `desk reset` puts `ai_desk.db` aside too (as `ai_desk-<time>.db`) when it exists, because the AI desk's pass mark
  compares it with the main desk over the same days; the weekly backup also sends it, only when it exists.
- `Telegram.send_long` can send silently (the AI desk's daily round message arrives without a sound; its first
  message, a failed day, a sale and a halt do not).
- New tests: the recording of the main desk (`tests/golden_default_off.py` and its fixture), the settings pins, the
  hook, command authorisation, isolation of failures, accounting through the existing journal, restarts, the stop rule,
  the verdict, prompt hygiene and a fuzz of the answer checking.

## 1.9.1 - 2026-10-31

Phase 3b of the multi-agent plan: **post-mortem and memory** (`trader/agents/memory.py`). Apart from one fix (the
`btc` rule: alt buys while the desk holds Bitcoin, and at a check where Bitcoin's daily prices could not be
downloaded; the first point below), nothing changes how the desk trades unless you add `memory` to MENTOR_CHECKS.

- **Fix: the `btc` rule while the desk holds Bitcoin.** Since 1.8.0 the btc rule let alt buys through unchecked while
  the desk held Bitcoin; it now reads Bitcoin's history again, as 1.7 did. This changes trading on hourly desks that
  hold Bitcoin with the checklist on (the `btc` rule is in the default checklist): while Bitcoin is below its 200-day
  average, alt buys are refused again, as the replays always assumed. Bitcoin's daily prices are then downloaded at
  most once an hour, only while the `btc` rule is on and only at checks where the desk judges a coin it does not hold.
- **Side effect on a held Bitcoin's chart picture** (which the AI reads): it has its daily frame at most checks while
  the desk also judges a coin it does not hold. At the normal 15-minute pace it is missing only at the check after the
  hour-old copy expires; the slower the checks, the less often it is there (every other check at 30 minutes, never at
  60), and never while the desk holds every coin it watches. When it is missing, Bitcoin's line now reads "daily: not
  refreshed at this check (while the btc rule is on, the desk reads Bitcoin's daily prices at most once an hour, at
  checks where it judges a coin it does not hold)" instead of "the desk downloads no extra prices for it", which is no
  longer true for Bitcoin.
- **When that download fails** the btc rule reads "?" at that check and is not tried again before the next check.
  This also changes trading on desks that only watch Bitcoin, at such a check: 1.9.0 tried again for every alt and,
  when that failed too, also skipped the alt's own 200-day checks; now only the btc rule reads "?" and the alt's own
  rules are still judged. So for that one check an alt buy can go through that 1.9.0 refused (Bitcoin below its
  average), or be refused where 1.9.0 let it through (the alt below its own average).

- **What the desk knew at each buy** is recorded in a new journal table (`trade_context`): the chart regimes and
  latest chart event, the score and its parts, RSI, volatility, Bitcoin against its 200-day average, the news score,
  the minutes to and since a listed US release, the time, and the planned and filled prices. Trades bought before this
  release (closed, or still open at the upgrade) get a row rebuilt once from their stored entry decision.
- **Why each trade won or lost**: every closed trade, winners too, is tagged with the causes the record supports -
  execution (fill or stop exit worse than the replay assumes, partial fills), a US release or a measured news jump
  during the trade, bought in chop, a failed breakout, a stop inside the coin's normal 2-hour dip - and each cause is
  counted among losers and among winners with a plain chance figure. `/postmortem [n]`, `POSTMORTEM.md`, the lab's
  lessons and the weekly page.
- **The memory rule** (`memory`, off by default): refuses a buy only when at least 10 similar past trades lost so much
  more often than the desk's trades usually do (about two in three, by design) that chance would rarely do it (an
  exact binomial test; the 5% limit is split over the groups judged). Filled from a replay of the strategy in force on
  real past prices (labelled replay) and the desk's own trades, the last 365 days. Measured with
  `desk backtest --checks ...,memory`; its refusals are judged on later prices in `/report`. The first plan's literal
  rule ("more than 60% lost") is measurable in the replay only (`--memory-rule owner60`). The rule always follows
  MENTOR_CHECKS, also behind a strategy the lab or `/approve` put in force (adding or removing `memory` takes effect at
  the next start; the card keeps its other checks, and the lab's rollback still returns to the strategy it replaced;
  the lineage shows the switch as a "settings" change, not as a promotion). The lab examines, forward-tests, promotes
  and rolls back every strategy with your current choice of the rule, also a challenger stored before you switched it,
  and its texts do not count that old choice as a change of the challenger. After such a switch the "one rule refused
  every buy signal" alarm judges only the decisions made since the switch, and the notebook's live record under the
  champion still counts from its promotion, as `/strategies` and the rollback watch do. `/report` judges the rule's
  refusals only while the rule is on.
- **Measured before release** (replays on real Binance prices ending 31 Oct 2026, default checklist; the memory starts
  empty and fills with the replay's own trades closed before each decision): the memory rule refused nothing in three
  of four runs (365 days BTC/ETH/SOL 96 trades +2.01%, 730 days 8 coins 847 trades -11.56%, 365 days 8 coins 172 trades
  +1.43%: identical to the runs without it) and 8 buy signals of one group in one week in the fourth (730 days
  BTC/ETH/SOL: 415 trades, -9.41% -> -9.39%; 3 of the 8 replayed anyway: 2 losers and 1 winner (-0.97%, -2.00%,
  +2.13%), -0.28% per trade on average against -0.22% for the trades made, replayed the same way). The first plan's 60%
  rule: 96 -> 87 trades and +2.01% -> +2.33%; 415 -> 223 and -9.41% -> -3.67%; 172 -> 135 and +1.43% -> +4.11%; 847 ->
  324 and -11.56% -> +5.06% - partly "trade less of a strategy that loses" (refusing at random also helped both losing
  runs, but the 60% rule beat random refusals of a similar number of buys in 14 of 15 runs), in-sample on two
  overlapping years, so these years are spent for it and it stays replay-only. The cause mix of the replays' trades: a
  failed breakout is clearly more common among losers on 730 days, 8 coins (27% of 584 losers against 16% of 263
  winners, chance about 1 in 2,700; losers 79% with it, 66% without), chop on 365 days, 8 coins (86% against 65%, about
  1 in 530); everything else within chance or as common among winners (the four runs overlap: not four
  confirmations). Cost on the build machine:
  a 730-day replay with memory 9.3 s CPU and 147 MB on 3 coins (9.0 s and 141 MB without), 23.9 s and 243 MB on 8 coins
  (23.6 s, 227 MB); the seed (365 days, 6 coins, 84 public price pages) 8.8 s CPU, 145 MB, 25 s with its download.
- Release times from November 2024 (`trader/macro_history.json`, 55 dates) so the replay knows the past releases.
- No new setting. Requests: besides the btc fix's above, an alt's entry record (and, with the rule on, its memory
  group) needs Bitcoin's side of its 200-day average: it reuses the checklist's read, and when the checklist read none
  (MENTOR_CHECKS=none, or `btc` off while the desk holds Bitcoin) it downloads Bitcoin's daily prices itself, at most
  once an hour, into a copy nothing else reads (an entry record after the buy's exchange orders; the memory rule when
  it judges a buy). With the rule off this changes no trade and nothing an AI reads. The replay that fills the memory
  runs once (and again when the strategy changes, but not when only the memory rule is switched: the replay never
  applies that rule), about 2-4 minutes on the server with its download (market checks wait meanwhile; positions keep
  their exchange stops), only when the rule is on or you ask (`/postmortem seed`, `python -m trader postmortem
  --seed`). It covers only the part of the last 365 days before the desk's own record starts, so its download stays
  365 days long and it is not needed at all once the desk's own trades cover a year. A restart during its download
  postpones it until after the restart (no failure is recorded; a `/postmortem seed` request is kept, also with the
  rule off, and its result still arrives on the phone), and a second `/postmortem seed` while one runs is
  answered "already running" instead of queuing a second replay.
- With the rule off, every AI prompt gets exactly 1.9.0's input except where the btc fix above changes it (the
  checklist's btc line for alts while the desk holds Bitcoin, the held Bitcoin's daily chart frame and its line when
  that frame is missing, and an alt's checklist lines at a check where Bitcoin's daily prices could not be
  downloaded): the lessons' new cause mix reaches the lab's proposal prompt and the review digest only with the rule
  on, the research agent can neither propose nor drop the rule, and `--checks all` keeps meaning the seven price rules.
  `desk postmortem` on new installs; `/health` has one more row.

## 1.9.0 - 2026-10-31

Phase 3a of the multi-agent plan: the **strategy library** (`trader/library.py`), a measurement that trades nothing.

- **What it is.** Seven published, long-only rule families, each written in-house from its source (cited in
  LIBRARY.md with links; nothing scraped, no downloaded code run): the Turtles' Donchian breakout (Faith 2003),
  time-series momentum (Moskowitz, Ooi, Pedersen 2012), moving-average crossovers (Brock, Lakonishok, LeBaron 1992),
  Connors' RSI(2) (2008), Bollinger-band mean reversion (2001), MACD on 4-hour bars (Appel) and Larry Williams'
  volatility breakout (1999); plus the desk's own hourly and daily rules as references, against holding the same 8
  coins, Bitcoin alone and cash. 23 settings in all, each family's grid taken from its source, headline setting first.
- **The protocol** (fixed in `trader/library_stats.py` before any library rule was run on real prices; protocol 1,
  25 variants): settings chosen on the first 70% of the period only (the best worse half, at least 5 rule trades a
  year), judged once on the last 30%; a rolling walk-forward (2 years to choose, the next 6 months to test, 13
  segments stitched into one out-of-sample record); one simulator for every rule (next-open orders, 0.1% fee, 0.05%
  slippage, 0.2% on stops, one slot per coin, at most 10% per buy, long only); the deflated Sharpe ratio (Bailey &
  Lopez de Prado 2014) counting all 25 variants; nine PASS conditions (enough trades, beats cash and holding on the
  Sharpe ratio in the judged period and the walk-forward, no deeper drop than holding, luck 5 in 100 or fewer).
- **What the full run found** (2026-10-31, prices from 2018-03-15 to 2026-10-30, a 4-core laptop, Python
  3.13: CPU 42 s, peak memory 301 MB; run twice on the same prices, same numbers): **no published rule passed.**
  Holding the 8 coins: judged period -16.6% (Sharpe 0.20, worst drop 66%), walk-forward (re-split every 6 months, the
  verdicts' bar) Sharpe 1.14, bought once +1,966% (Sharpe 0.96, for information); Bitcoin alone +9.0% (0.30, 53%);
  cash 0%.
  Donchian (20/10): judged +38.3% (Sharpe 0.61), walk-forward 1.32, 244 trades, luck about 12 in 100: FAIL on luck.
  Time-series momentum (14 days): +48.9% (0.68), walk-forward 1.46, 921 trades, luck about 7 in 100: FAIL on luck.
  Moving averages (1/50): +39.3% (0.55), walk-forward 1.32, 493 trades, luck about 10 in 100: FAIL on luck.
  RSI(2) (below 5): +13.2% (0.64), walk-forward 0.53: FAIL, below holding. Bollinger (10/1.9): +9.5% (0.30),
  walk-forward 0.71: FAIL, below holding. MACD 4-hour (12/26/9 above zero): +9.2% (0.26), walk-forward 0.93: FAIL,
  below holding. Williams (k 1.0): -13.5% (-0.34): FAIL, lost against cash. References: the daily trend rule +45.1%
  in the judged period (Sharpe 0.62), +5,495% over the whole period (1.25), luck about 8 in 100 counting its 20
  research variants; the hourly rules -15.1% in the judged period (-1.44), -18.8% over their last 3 years. The full
  table is in README "The strategy library".
- **Sources checked before the run.** Liu & Tsyvinski (NBER w24877): the current week's return predicts the next 1 to
  4 weeks' returns, so 1-4 weeks are prediction horizons and the paper's own look-back is one week; the 14- and
  28-day look-backs stay as the library's declared translation (no grid change). Williams' book could not be read:
  the k values 0.5/0.75/1.0 stay from secondary descriptions, as declared.
- **Where you see it.** `/library` (runs in a separate, lowest-priority process; the summary arrives as one
  message), `/library last`, `/library nohourly`, `desk library` on new installs (a background service at the lowest
  CPU weight that survives a dropped connection), `python -m trader library` on any computer (`--no-hourly`,
  `--refresh`, `--save`), `LIBRARY.md` in the notebook, one diary line per saved run (kept out of the review digest).
- **Review fixes before release.** The walk-forward's holding yardstick is named for what it is (the coins re-split
  every 6 months, as pre-declared) and shown next to the coins bought once; an intraday rule's exposure reads
  "intraday" instead of 0%; a run the server stops (memory) says so instead of "no message"; a busy journal at the
  end no longer throws away a finished run (the files are written first); the /library child is at the lowest
  priority from its first instruction; the caveat now names the two crypto studies behind the momentum and
  moving-average families.
- **Cost.** The first run downloads about 434 public price pages (about 50 MB of JSON); later runs only the candles
  finished since (at most about 24 requests); cached in data/library (about 8 MB, outside the journal). On the 1/8-OCPU
  server, about 10-20 times slower than the laptop: about 7-14 min of CPU, 20-40 min at the lowest priority; about
  300 MB of memory at the peak (115 MB without the hourly reference, which is skipped with a message when less than
  400 MB is free at its turn). Measured on the laptop only: this machine has no systemd, so no CPU-limited run.
- **Nothing in this release changes a decision, an order, the pace, the risk rules, the lab or an AI prompt.** No
  trading module imports the library (a test reads every one), no setting is added, the replays' new `keep_curve`
  option is off by default (their results are unchanged, tested), and two offline desks with and without library
  records in their journal trade identically over 40 checks (tested).
- Later protocol versions count this version's 25 variants in their luck adjustment (`TRIALS_BEFORE`).

## 1.8.1 - 2026-10-31

Phase 2 of the multi-agent plan: **event synthesis** (`trader/agents/events.py`), a measurement that trades nothing.
It runs with the hourly agents only; the daily trend rule never runs it.

- **What it records.** Every headline the news agent reads, with its publication time, source, keyword tone and
  category (hack-security, regulation, etf-flows, macro, tech-upgrade, exchange-listing, adoption-corporate,
  price-talk, other), once per coin it names; headlines about a coin within 30 minutes of the first form one burst,
  with its "news velocity" (headlines in the hour against the coin's usual rate). And every scheduled US release:
  CPI, the FOMC statement and the jobs report, from `trader/macro_calendar.json` (45 dates from August 2026 to
  December 2027 plus the US market holidays, typed from the BLS and Fed pages and checked on 31 Oct 2026; the owner
  can add or remove dates in `data/macro_calendar.json`; a missing or broken calendar never stops the desk).
- **What it measures**, once an event is 4 hours old, per coin: the largest move within 2 hours and whether it is a
  jump, its direction (from the price, not the tone), the minutes until the jump registered and until the extreme,
  the first 38% give-back within 4 hours, volume falling back to its pre-event level, the first 15 minutes' volume
  against the normal days', and whether the price had already jumped in the hour before (publication times trail the
  triggers: the record then says "price moved first"). Every event is paired with the same New York clock time on the
  nearest normal day before it (no weekend for a weekday event, no US market holiday, no Thursday for an 08:30 event,
  no other release; for a headline burst no other event of the coin), and every summary shows the event rate next
  to that normal-day rate with both counts. No verdict under 30 events per class.
- **The jump rule is time-of-day aware** (the macro study's finding: a baseline from the preceding hours called 45% of
  normal 08:30 New York mornings jumps, because the quiet night sets it while the stock-market open falls inside the
  window). The baseline is the median largest 2-hour move at the same New York clock time over the last up to 10
  normal days of the same kind; a jump is more than 3.0 times that on weekdays (4.5 at weekends) and at least 0.3%;
  the normal day is judged against its own preceding normal days. On real prices it calls 9.5% of the study's 189
  normal weekday windows at the release hours a jump, 7.5% of all weekday hours and 8.4% of all weekend hours of 62
  days, and 21% of the 189 release windows; release days moved a typical 1.92% within 2 hours against 1.37% on the
  matched normal days.
- **Where you see it.** `/events` (the latest measured events in plain words, each class with the normal-day
  comparison and the verdict, the request budget and the calendar), `/events macro`, `/events btc`, one line in the
  daily report, `EVENTS.md` in the notebook, one diary line per measured release, and the event study in `/agents`
  (16 agents).
- **Cost.** Three public downloads per measured coin-event (600 one-minute candles, 1,000 fifteen-minute candles for
  the baseline, 600 one-minute candles for the normal day), at most 2 coin-events per check, under a daily budget
  `EVENTS_DAILY_REQUESTS` (60; `0` = off); expected about 30 a day. Two coin-events take about 15 ms of CPU and 2 MB
  of memory while they run; the candles are never stored. Headlines are kept 180 days, measured events 400 days,
  headline events the budget never reached are dropped after 7 days and counted.
- **Nothing in this release changes a decision, an order, the pace or the risk rules**: the study runs after the
  trading cycle, reads only what the news agent already fetched and the public price API, and writes only its own
  tables (`headlines`, `macro_calendar`, `news_events`). A test runs the desk 40 checks with the study on and off and
  compares every trading table and the pace; the news agent reads exactly the same titles as before, also when a feed
  carries a publication date that cannot be read (such as the year 9999: that item simply has no time). The study's
  diary lines stay out of the notebook digest Claude's weekly review reads, because that review's summary reaches the
  decision prompt.
- **Checked by two reviews before release**, and fixed:
  - A coin name Binance does not know (a typo in `SYMBOLS`) no longer blocks the study: its event is recorded as not
    measured after one request ("check the coin names in SYMBOLS") and the next event is measured at once; an event
    whose download keeps failing for a whole day is recorded as not measured too.
  - The matched normal day is never a day the same download cannot judge (it needs 3 normal days before it): the next
    free day is used instead, without spending a request on the unusable one. A matched day that still cannot be
    measured is said so, never shown as "+0.00%, no jump".
  - Headline bursts in the 4 hours before a listed release ("Bitcoin steady ahead of CPI") are kept out of the headline
    classes like those after it: the release's move sits in their own window.
  - "Price moved first", the give-back and "volume dried up" now stand next to the matched normal days' share, with
    counts (for "moved first", until a class has its own, next to the calibration's 1 normal hour in 10); the FOMC
    volume line says that a 14:00 New York release has the US session close inside its window.
  - The per-event text no longer calls the rule's yardstick (read from 15-minute closes, lower than 1-minute moves)
    "what a normal day moves": it says what a jump at that hour needed, e.g. "1.80% (3 x 0.60%)".
  - The daily report line and the release diary give the release's date (releases back-filled after an install are
    measured days later), and the daily line says how many releases its coin-events come from; a release class line
    says the same ("32 coin-events from 4 releases").
  - `/events` tells events still inside their 4-hour window from complete ones queued for measurement, and says when
    downloads are paused after a failure.
  - `EVENTS_DAILY_REQUESTS` of 1 or 2 (less than one measured event) is reported by the settings check and keeps the
    study off instead of promising "measured tomorrow" every day.
  - Smaller: a headline 29.5 minutes after the first joins its burst whatever the seconds; the hour before an event
    in the first UTC hour of a Monday or Saturday is compared with the same kind of day as the event; on a machine
    without a time-zone database the jobless-claims Thursday is also skipped in winter.

## 1.8.0 - 2026-10-31

The first step of the multi-agent plan: a **chart reader** (`trader/agents/chart.py`) that describes the market
picture of every watched coin, from the finished hourly candles the desk already downloads. Nothing it says changes
what the desk trades unless you switch its rule on.

- **What it reads.** Three timeframes per coin: the hourly chart, the 4-hour bars built from the same candles (aligned
  to 00:00, 04:00, ... UTC, a bar used only once its four hours are finished) and the daily closes the checklist already
  downloads. Each gets a regime - **chop** (going nowhere), **trending** (a steady direction) or **impulsive** (a fast
  move), measured as the straightness of the last 20 bars - the structural events of the newest finished bars (12/26
  average crossovers, 50/200-day golden and death crosses, a breakout above the 2-day high or a breakdown below the
  2-day low on the hourly chart and 5-day on the 4-hour chart, a candle over 2.5x the usual range, a new high with weaker
  momentum or on thinner volume), the nearest support and resistance, and one plain-language line.
- **Where you see it.** `/chart` shows every coin's picture (`/chart eth` one coin with its recent events and levels);
  each `/status` line gets a short regime tag; the daily report gets one line with the last 24 hours' event counts; the
  notebook gets `CHART.md`; the diary records the 4-hour and daily crossovers, breakouts and breakdowns (the hourly
  chart's events stay in the journal and `/chart`: on pure noise it fires about once every seven hours per coin, which
  would bury the trades). No Telegram alert per event. The Portfolio Manager sees the picture as one more analyst
  report; the rules' weighted score is unchanged. `/health` and `/agents` list the chart reader (15 agents).
- **A new checklist rule, off by default: `regime`.** No new buy while the hourly or the 4-hour chart is in chop, or
  right after a breakdown. Switch it on with `MENTOR_CHECKS=trend200,btc,cooldown,reward,regime` (or `/setup`), but
  measure it first: `python -m trader backtest --days 365 --checks trend200,btc,cooldown,reward,regime` runs exactly the
  agent and the candles the live desk uses, and `Checklist vetoes {'regime': n}` says how many buy signals it refused
  (`--checks all` includes it, as it includes every rule).
  The replay with the rule takes a little longer; without it nothing new is computed there.
- **What did not change.** The weighted score and thresholds, the daily trend rule (which does not use the chart
  reader), the risk limits, and the number of requests per check: none were added. The daily prices come from the
  download the checklist already makes for coins the desk does not hold, so a coin you hold keeps its daily line for an
  hour after the buy and then reads "daily: not refreshed while the coin is held" until the position closes; with the
  checklist off there is no daily line. The desk's own candles give the picture; the agent itself never calls the
  network and costs well under a millisecond per coin.
- **Journal.** A `chart_events` table (one row per coin, timeframe, kind and bar, never duplicated across checks),
  pruned after 90 days; older journals get it at the next start. The `TRADES.md` trade blocks gain a "Chart at entry"
  line.

## 1.7.8 - 2026-10-28

- From the review of 1.7.7: when Binance does not answer, `/report` still tried again for every item it judges, and
  each try can wait 10 seconds, so during an outage it could still hold up the other Telegram commands for many
  minutes. Now a coin that fails twice is skipped for that report, and after three failures in a row the rest is
  skipped (judged at the next report). A one-off failure still recovers. (Hourly agents only: with the daily trend rule
  this scorecard is not shown.)

## 1.7.7 - 2026-10-28

Two defects found in the review of the live desk's results:
- **A stock token got through the coin scout.** MUB is Micron's share as a Binance token, not a crypto coin. The name
  rule catches Binance's stock tokens only when the name has 4 or more letters (TSLAB, NVDAB), and the AI labelled MUB
  "crypto". The scout now also reads Binance's own price rules for each new candidate: the exchange holds stock, ETF,
  gold and fiat tokens to a much tighter price band than crypto coins (sell orders up to 1.2x the recent price against
  2x), and that band separates the two exactly on today's list (about 100 stock tokens out, every real coin whose
  name ends in B, such as BNB, CKB or DGB, kept). A coin whose rules cannot be read is left out until the next scan.
  (The scout runs only with the hourly agents; the daily trend rule trades your own coin list.)
- **`/report` was slow and held up the other commands.** It worked out the AI and news scorecard twice and asked
  Binance for prices once per judged item (hundreds of requests, 30 seconds or more, while every other Telegram
  command waited). It now does it once, with one download per coin. The daily report uses the same faster path. (With
  the daily trend rule the scorecard is not shown at all.)
- Phone setup wording: the confirm screen says "ZEC HYPE NEAR, which are not in the list: the trend rule sells them"
  (it said "is ... it"), and a risk level never set is shown as Normal, the value the desk uses (it said "not set").

## 1.7.6 - 2026-10-27

- The last finding of the phone-setup review: a request file holding data nested thousands of levels deep (valid,
  but more than the reader can unpack) stopped the update job before it could report anything, at every run. Such a
  file is now treated like any unreadable request: refused, removed and reported.

## 1.7.5 - 2026-10-27

Fixes from a security and conversation review of the phone setup (`/setup`), each one reproduced first:
- **The update job no longer trusts what the desk writes.** It accepted values such as `15.0`, `1e1`, `$15` or
  `50,000` and wrote them as typed, but the desk cannot start with them, and the update job itself then stopped too
  (only a terminal session could fix it). Now only the exact form the desk's settings loader reads is accepted, coin
  lists cannot carry a hidden line break, and after writing the file the job checks in a fresh process that the desk
  can start with it; if not, it puts the previous file back and says so. If the settings file ever does not load
  (for example after a hand edit), the update job keeps working (so a fixed version can still be installed) and
  tells you once on Telegram.
- The copy of the previous settings (`data/.env.previous`, which holds the keys) and the update job's status and
  restart files are now replaced, never written through a link someone placed in the data folder, so nothing in that
  folder can make the job copy the keys into, or overwrite, another file. A request that is not a plain file is
  refused at once instead of making the job wait.
- Settings sent from the phone are applied only after an interrupted update is finished or undone, so a restart for
  new settings never starts code whose tests did not finish.
- `/update` and `/setup` sent close together no longer cancel each other, a request written while the job is busy is
  kept for its next run (it was deleted unanswered), and a second `/setup` keeps the first one's changes while they
  wait. A request that reaches the job more than an hour late is not applied (you are told).
- Phone answers: a budget of `10,000` meant $10 and `1234567` was saved rounded; budgets are now read the way people
  write them. Re-entering the current check interval or report hour is no longer offered as a change. Choosing the
  trend rule and then the hourly agents again (or the reverse) in one session now leaves your saved coins, slots and
  scout alone. The trend coins question takes only its answers (0 goes back). A very long coin message is refused
  before any Binance lookup, and the lookups stop at the first unknown coin. `Trend` or `Testnet` typed by hand in the
  settings file is read as the desk reads it. A phone change no longer fills a missing trading mode with the demo
  account or turns an emptied checklist back on.
- Before you confirm, the setup names the coins the trend rule would sell because they are not in the new list. The
  trading mode is not changed from the phone while coins are held, and the demo account's keys are checked first.
- A message `*` with no setup open gets the help again.

Fixes to the daily trend rule from the same review:
- An hourly position whose trend sale failed (exchange busy, no price) was "adopted" in the same step: its stop was
  loosened and you were told it now follows the rule. It now keeps its exits until the next try sells it.
- In paper trading, a simulated stop is recorded at the minute it was hit (the re-entry rule counts from it), and parts
  of a protective order that sold on the demo exchange are recorded at their sale time.
- Sale and hourly buy messages keep the digits of cheap coins' prices.
- Texts: the start message says "simulated stop orders" in paper trading, the "incomplete after N tries" lines give
  the real number of tries, a sale with no live price is shown as a sale, and a held coin without enough daily history
  says so instead of "still above its average".

## 1.7.4 - 2026-10-27

New: **the setup on your phone.** `/setup` on Telegram changes the strategy, coins, risk level, budget, trading mode,
check interval, daily report hour and pulse with buttons. The desk cannot write its own settings file (the server's
sandbox forbids it, on purpose), so it hands the change to the update job, which checks every value again, keeps the
previous file as `data/.env.previous`, writes the new one, restarts the desk and confirms on Telegram. Keys and tokens
are never asked for on Telegram; they stay a `desk setup` job on the server. A settings change never installs code by
itself.

Fixes from independent reviews of the daily trend strategy:
- A slow memory leak: after an emergency stop the desk kept a new copy of a coin's daily prices every day (hundreds
  of MB in a year on the 1 GB server); it now keeps one per coin.
- A sale the exchange refused was shown in the daily summary as "holds: still above its average"; it now says the
  sale failed and the coin is still held. A day's summary keeps the buys and sales of earlier tries, and a summary
  that could not be sent (Telegram unreachable) is sent at the next check.
- The re-entry rule after a stop counts from the time Binance filled the stop, not from when the desk noticed it at its
  next check (a stop at 23:50 noticed at 00:05 belonged to the wrong day). Exchange exits are recorded at their fill
  time for both strategies.
- `/diagnose` judges what the rule would hold today with the same loss brake and cash limits as the desk.
- The "a rule refused every buy" alarm no longer fires in trend mode for the desk's designed pauses (the loss brakes,
  full slots), and the "decisions late" alert is not repeated for a day already reported as given up.
- `TREND_SMA_DAYS=nan` or `inf` no longer stops the desk.
- After a switch back to the hourly agents, the weekly lab's lessons leave out only the trend rule's own period and
  trades (they had left out everything before the switch).
- In replays, holding a coin listed during the period now counts from its listing, and a request for N days returns N
  finished days.
- Texts: `/strategies` says where the emergency stop lives in paper trading and how full slots work; `/aibudget` no
  longer projects a monthly cost from one `/review`; `desk check` tells a coin whose prices could not be read from one
  with too little history, flags coins without a stop-market order for the trend rule, and treats a busy free AI as
  information in trend mode; prices of cheap coins keep their digits.

## 1.7.3 - 2026-10-27

Your desk keeps trading exactly as before (the hourly agents) until you choose the daily trend rule in `desk setup`.
With the daily trend rule:
- A short summary of each day's decisions arrives on Telegram after 00:00 UTC, silently (no sound at night): what was
  bought and sold, the coins held with how far they are above their average, coins waiting after a stop, refused buys
  and the slots used. Messages also say when a winner's take-profit order is raised and when a position bought by the
  hourly strategy is taken over (with its new emergency stop).
- `/status`, `/watchlist`, `/strategies`, `/ai`, `/aibudget`, the help, the start message and the daily report
  describe the trend desk; `/approve` and `/reject` explain that strategy cards wait for the hourly strategy;
  `desk check` tests the daily history the rule needs instead of the news and forex feeds it does not use.
- An alert when the day's decisions have not run by 02:00 UTC, and the stuck-rule alarm judges the rule over its own
  last 7 days.
- `/review` tells Claude that the desk runs the fixed trend rule; after a switch back to the hourly agents, the weekly
  lab's lessons leave out the trend rule's trades.
- The notebook no longer says the emergency stop is "on the exchange" in paper trading, and shows a refused buy as
  "BUY refused".
- (Correction: the line saying when a day's daily prices were incomplete is in `/agents`' Market data row, since 1.7.2.)

## 1.7.2 - 2026-10-27

Your desk keeps trading exactly as before (the hourly agents) until you choose the daily trend rule in `desk setup`.
- A typo in a trend setting (`TREND_STOP_PCT=0,25`, `20%`, an empty value or a word) no longer stops the desk and its
  updates: a decimal comma and a % sign are understood, anything else falls back to the tested value with a message.
  `/health` names the setting that is out of range.
- `desk setup`: a saved `STRATEGY=Trend` (any capitals) is kept when you press Enter; a risk level you set by hand is
  kept; going back to the hourly agents proposes the coin scout again; the Claude and free-AI steps say that the daily
  trend rule needs neither.
- `/diagnose` compares the desk with what the rule holds after its latest daily decision (it was one day behind and
  reported differences that were not there).
- After an emergency stop older than about ten weeks, the re-entry rule now reads enough days to see whether the
  coin's trend has reset (it could buy again too early with a stop much tighter than the tested 25%).
- The 1.7.1 warning for hourly desks with more than 3 positions is removed: the hourly strategy simply trades within
  its tested limits (3 positions, 10% each), as the README says.
- The guide and README state the risk limits of each strategy as they really work: the trend rule can have up to 80% of
  the account in coins (one 10% slot per coin), its daily-loss limit practically never acts (it buys only at the start
  of the day), and the 10% overall brake will usually trip in a bad stretch; how to replay the rule
  (`backtest --strategy trend`, `/trendtest`), the setup questions in order, and that AI keys are optional for it.

## 1.7.1 - 2026-10-27

The daily trend strategy, finished and made safer (independent reviews of 1.7.0 by subsystem):
- Orders: a coin whose live price could not be read no longer stops the day's decisions at every check; a take-profit
  raise that Binance refuses puts the previous protective pair back (the coin is never left without its stop), and is
  announced only when it really happened; a position taken over from the hourly strategy is marked as taken over only
  once its new stop is really in place; the take-profit placed is what Binance accepts (at most twice its recent
  average price); a coin that offers only stop-limit orders gets a clear message instead of a refused order at every
  check (the desk watches its stop itself); between checks the desk sells a trend position only at its emergency stop,
  never at the take-profit placeholder; a sale filled in part is tried again; the daily step is retried for at least
  an hour.
- `/health`, `/agents`, the pulse and `/diagnose` describe the trend desk: the date of the last daily decision (with
  a warning when it has not run or gave up), the agents that work in trend mode, and `/diagnose` compares what the
  desk holds with what the rule, replayed on the same days, would hold. The notebook (STRATEGY, README, TRADES,
  PERFORMANCE and the digest `/review` reads) is written for the trend rule. The remaining Telegram commands and the
  daily summary of the trend decisions follow in the next release.
- The weekly lab can no longer promote, roll back or record a strategy card while the trend rule trades (`/approve`
  no longer fails in trend mode, it finds nothing to approve), nor judge an
  hourly card on the trend rule's trades after a switch back (its record restarts at the switch, its lessons leave out
  the trend trades, and challengers approved before the trend period are tested again).
- Both strategies: paper trading no longer fills a stop that was moved above the price at that higher price (Binance
  refuses such an order; the desk now sells at the market price), so paper results in fast falls were slightly too
  good; a stop-loss that filled in part and then expired on the thin demo book is recorded as a stop-loss at once.
- Settings: an hourly desk with more than 3 positions or more than 10% per position is told that the hourly strategy
  trades within those limits.

## 1.7.0 - 2026-10-27

New: **the daily trend strategy** (`STRATEGY=trend`, chosen in `desk setup` step 5; README "The daily trend
strategy"). Every replay of the hourly agents lost money after fees; this one plain rule held up in every test:
- Hold a coin while its finished daily close is above its 50-day average, sell after a close below; decide once a day
  at the first check after 00:00 UTC. Each coin's share is 1 / number of coins, smaller for coins that swing more than
  50% a year, at most `MAX_POSITION_PCT`; when slots are short, the strongest 60-day gain goes first.
- A 25% emergency stop on Binance for every position; after it fires the coin is bought again only once its trend has
  reset. No profit target: Binance's protective pair needs a take-profit price below twice the market, so the desk
  keeps it at 1.9x the price and moves it up as the price rises.
- No AI in the decisions, no coin scout, no head trader, no weekly lab (they belong to the hourly strategy and stay
  available for `STRATEGY=hourly`). Every risk limit stays: position slots, the daily-loss limit, the 10% overall
  brake.
- Switching keeps the record: coins outside `SYMBOLS` are sold at the first daily decision, coins in the list follow
  the rule (their stop becomes the emergency stop). The trend goals count from the day the rule started, on the
  trades it opened itself: 26 weeks, 30 trades, profit factor 1.5, worst drop at most 30%.
- Replays on real prices with the desk's limits (8 coins): +192% from Oct 2023 to Apr 2026 while holding made +127%;
  -22% in the 2022 crash while holding lost 76%; -4% in the last 365 days while holding lost 47%; +19% in the last
  180 days while holding made +3%. Worst drops 28-40%; the "Calmer" risk level (`TREND_VOL_TARGET=0.25`) roughly
  halves them.
- `/trendtest [days]` on Telegram replays the rule on your coins (also before you switch); `desk backtest --strategy
  trend` on the server (for servers installed before 1.7.0: `.venv/bin/python -m trader backtest --strategy trend`).
- On the Binance demo exchange a coin that is missing or priced more than 3% from the real market is not bought (the
  desk values its coins at real prices); `desk setup` warns about such coins.
- Buy and sell messages, `/status`, `/report`, `/diagnose`'s replay and the settings lines describe the trend rule.
  The next release finishes the rest (`/health`, `/agents`, `/strategies`, the notebook, the help, and a short daily
  summary of the trend decisions on Telegram).
- Also for both strategies: the Risk Manager's limits are shared by every kind of buy; nothing changes for the hourly
  strategy.

## 1.6.7 - 2026-10-27

Fixes found by an independent review of 1.6.6:
- A stop-loss or take-profit that filled completely between two checks was recorded as "sold on the exchange" instead
  of "stop-loss (exchange)" / "take-profit (exchange)", because the new holdings check found the sale first. Money and
  results were right, but the desk's "no re-buy within 24 hours after a stop-loss" check did not see the stop (it
  could buy the coin straight back), and the reports' exit counts and price-gap measurement left these exits out.
  Sales of the position's own protective orders are now recorded under their real reason and at the price they were
  set at.
- A part-filled protective order whose cancel got no answer from Binance (a timeout) was forgotten although its rest
  still held the coins: the coins stayed locked on the exchange with no stop-loss. The desk now keeps the order on
  record and tries again at the next check.
- A last sale of exactly one step (the smallest amount the exchange trades) was skipped as rounding noise, leaving a
  coin in the journal that the exchange no longer held.
- A sale by an order placed before the position's own buy (for example a protective order an earlier record left
  live after `desk reset --force`) could be counted as this position's sale; such orders are now left out.
- Prices of these recorded sales are the price before fees, as for every other order, so the price-gap figure no
  longer shows a 0.1% gap that did not happen.

## 1.6.6 - 2026-10-27

- Fix: a protective order (stop-loss / take-profit pair) that filled only in part on the thin demo order book left
  the sold part unrecorded when the desk later cancelled or replaced the order (to move the trailing stop, or to
  sell), or while the order stayed part-filled. The journal then kept coins that no longer existed (the owner's
  case: 71.6 UNI recorded, 61 on the exchange), missed the money of that sale, and could end with a position that
  could never be sold, blocking a slot; the warning wrongly advised a full `desk reset`. The desk now reads the
  account's sales of the coin since the position opened and records any part sold that it has not recorded yet:
  in the holdings check, when it finds a part-filled order (it then cancels the rest and protects the remaining
  coins again with a fresh pair), after cancelling an order, and when the exchange reports an exit (only the part not
  recorded yet). Only a true demo reset (no coins left and no sale found) still suggests `desk reset`.

## 1.6.5 - 2026-10-27

- `/health` says how long a market check takes on this server ("Server speed: a check takes about 41 s (slowest of the
  last 96: 2.3 min); plenty of time to spare"), with a warning when the typical check takes more than 5 minutes. It
  answers "is the server too slow?" from the desk's own measurements.

## 1.6.4 - 2026-10-26

- The demo goals say when the 150-trade sample will be complete at the pace so far ("20 of 150 trades needed (at 10 a
  week, complete in about week 15)"). A replay of three years of real prices showed that this strategy closes 4 to 11
  trades a week, so the sample takes about 4 to 7 months, not 12 weeks; the goals stay as they are, and the line now
  says so instead of looking like a failure in the first weeks.

## 1.6.3 - 2026-10-26

Fixes found while reading the owner's first day of real records at $5,000:
- `/diagnose` compared the desk's record with a replay of the full period asked (7 days by default) even when the
  record was one day old, and reported "missing" trades that were simply never recorded. The period is now never
  longer than the record, and the title says so.
- The rules' replay in `/diagnose` downloaded only the period itself, so the checklist's 200-day average could not be
  computed and counted as "unknown" (which does not block): the replay used looser rules than the live desk and
  overstated the trades its rules "would have made". It now downloads 230 days before the period.
- "Demo vs real price gap" judged a stop-loss or take-profit filled by the exchange against the price at the desk's
  next check, up to 30 minutes later, so ordinary market moves counted as a bad fill. Exchange exits are now judged
  against the price the order was set at, and the desk's own orders against the real price read just before sending.
- Wording: a Claude budget with no daily cap reads "no daily cap" (not "$0.00/day cap") and says how to set one; the
  head trader says "no coin needed an AI opinion" instead of "up to 0 question(s)".

## 1.6.2 - 2026-10-26

- Fix: a budget changed after the desk's record began (STARTING_BALANCE_USDT) never took effect. The record keeps the
  budget it started with, and position sizes, loss brakes and every report read it, while a few messages read the
  settings: Telegram kept showing the old ~$99 although the settings said $5,000, and positions stayed under the $10
  minimum order. Now the desk applies the new budget at its next start like a deposit or a withdrawal: the
  difference goes to the cash, the trades, the result so far and the strategy history are kept, the day's loss limit
  moves with it, and Telegram confirms it (💰 Budget changed from ... to ...). The drawdown is measured from the
  change, so a withdrawal is not reported as a loss.
- On the Binance demo account the new budget is applied only if the demo wallet holds enough USDT (Binance refuses
  orders the wallet cannot pay for). Otherwise Telegram and `/health` say so and how to get the budget: paper
  trading, or a budget the wallet can cover. `/health` shows the budget the desk really trades with.
- The setup's "Start a fresh journal?" question explains what "n" does.

## 1.6.1 - 2026-10-25

Fixes from an independent review of 1.6.0 (26 confirmed findings, none affecting a desk without a free AI key):
- Google's "daily quota used up" reply was read as "slow down for a minute", because the deciding part comes after a
  long help text and the desk read only the first 800 characters. The whole reply is now read; "come back tomorrow"
  is recognised by whole words only, so a per-minute refusal is no longer mistaken for a daily one.
- Groq's daily token cap now counts in the plan, so the free AI is not spent by mid-morning.
- A "daily allowance used up" alert also when the desk's own counters run out first (the usual case), once a day.
- After a timeout or an outage the provider rests 10 minutes instead of 1, so a check pays at most one timeout per
  model; a lost connection rests all its models.
- A model that keeps refusing questions (HTTP 400) is switched off with an alert; a model the provider no longer
  accepts is reported once per model with the provider's own words; the JSON-form retry happens only when it can help.
- A key with an invisible or curly character from a copy-paste is reported clearly instead of failing silently.
- A request in flight across the provider's midnight no longer crashes a question; any AI error falls through to the
  next AI and then the rules.
- Privacy: Claude's review of the private notebook is left out of the playbook a free AI reads, and the lab's
  strategy proposals (built from the notebook's lessons and history) stay with Claude.
- The head trader lowers a threshold on strong news only for a reader with its own measured hit rate, and keeps
  Claude's news reserve for the refreshes the free AI cannot cover.
- `/ai default`; a later AI_ORDER change in desk setup wins over an earlier `/ai` choice; the notebook shows the order
  in force. Re-running desk setup keeps a saved free AI when its test question fails, and asks for model names.
- Texts: "no daily cap" instead of "$0.00"; the Claude-budget alert says the free AI takes over; scout picks made from
  Claude's web research are no longer labelled "market data only"; `.env.example` comments no longer read as values.

## 1.6.0 - 2026-10-25

- A free AI next to Claude, for small budgets. `desk setup` has a new step (STEP 3) to add one: Google Gemini
  (recommended: no card, about 500 questions a day per model), Groq, Mistral, Cloudflare Workers AI, OpenRouter or
  any OpenAI-compatible service. The free AI reads the news, double-checks each buy or sell the rules want and picks
  the scout's coins. Web research and `/review` of the private notebook stay with Claude.
- Order: the free AI first and Claude only when it cannot answer (default), or Claude first while its budget lasts.
  `/ai` on Telegram shows both AIs and the free AI's questions used today; `/ai free-first` or `/ai claude-first`
  changes the order at once and keeps it across restarts.
- The free AI is rationed by requests instead of dollars: every request is counted (failed ones too), 10% of each
  daily allowance is kept in reserve, per-minute limits are respected by a short wait or the next model, and nothing
  is retried in a loop. The head trader plans the buy/sell questions from the requests left before the provider's
  daily reset. Answers are checked against the question's form before any agent uses them.
- The scorecard judges each AI separately against the rules, and the news hit rate is shown per reader. Health,
  `/status`, `/aibudget`, `/diagnose`, the notebook and the daily report show the free AI. A rejected key, a
  retired model or a used-up daily allowance is reported once on Telegram. `desk check` tests the free AI.
- A free model may slow the check pace down but not speed it up (faster checks would spend its allowance).
- Fix: the desk assumed a Claude buy/sell question costs about four times what it does (6,000 input tokens instead
  of the measured 1,300), so at the start of each day it rationed Claude more tightly than its budget required.

## 1.5.0 - 2026-10-25

- Claude's budget no longer shrinks with a small demo balance. Until now it was the lower of $5 a day and 0.25% of
  the starting balance a month: on a $100 demo that is one cent a day, so Claude was switched off after one call
  and the free rules decided everything. On demo money there is now no percentage cap: the flat
  `AI_DAILY_BUDGET_USD` ($5 a day of real money) applies. `AI_BUDGET_PCT_MONTH` still works if you set it.
- `/aibudget` on Telegram: Claude's cap, today's spend per agent (news, decisions, coin scout, research, reviews)
  and the month at today's pace. `/aibudget 3` sets $3 a day at once and keeps it across restarts (at most $20 a
  day, so a typo cannot run up a bill); `/aibudget default` goes back to the settings file. Each change is logged.
- Fix: the trailing stop followed the live price inside the hour, while the backtest and the laboratory measured
  it on finished hourly closes. A brief spike raised the stop and the next ordinary dip sold the position: on the
  last 90 days of real prices the rules made +0.24% that way against +2.22% as measured. The live desk now raises
  the stop on finished hourly closes only; the stop order on the exchange still protects against any drop.
- Fix: keyword news (used when Claude is off or out of budget) counted the same story once per feed. Three titles
  of one "Ethereum delays Glamsterdam" story gave ETH the worst possible score (-1.0) and blocked every ETH buy.
  A story now counts once (titles sharing three significant words), words must match whole ("Again" is no
  longer "gain", "bank" is not "ban"), and a keyword score never blocks a buy on its own: only Claude's reading of
  the news can (it still counts in the score with its 10% weight).

## 1.4.6 - 2026-10-25

- Fix: the server rejected 1.4.4 and 1.4.5 because a test failed there and not elsewhere. The update job loads the
  server's `.env` into its environment, and the tests inherited it, so a test saw the real small balance and the
  new 1.4.5 warnings. The 1.3.3 fix had only hidden the file. Now every test runs with none of the settings
  variables set, and the update job runs the library install and the tests without the server's settings and
  API keys in their environment. Rehearsed with the 1.4.3 update job against a copy of a server with a small
  balance: 1.4.5 fails exactly as reported, 1.4.6 passes.

## 1.4.5 - 2026-10-25

- A small starting balance is now reported at start, in `/health` and in `/diagnose`, with its consequences:
  positions next to the $10 minimum order (a small loss stops all buying; at $100 the desk stops after its first
  loss), and a Claude budget of a cent a day (it is 0.25% of the balance a month), which switches Claude off.
- The "Claude's daily budget is used up" alert says where the cap comes from and what raises it.
- `/diagnose` shows the starting balance, equity, cash, position size, the Claude cap and, in demo mode, what the
  Binance demo wallet really holds.
- The setup wizard warns when the demo wallet holds under 1,000 USDT (it proposes 90% of it as the budget).

## 1.4.4 - 2026-10-25

- `/diagnose [days]`: "check the logs" from the phone. The settings in force, every coin's buy signals and what
  stopped each one (checklist rule, risk limit, Claude veto, bad news, the head trader's portfolio tilt), order
  failures, hours the desk was not checking, and the number of trades its own rules would have made on the same
  coins and real prices. When the live desk trades much less than its rules, the report names the largest causes.

## 1.4.3 - 2026-10-25

Fixes from an independent review of 1.4.0 (22 confirmed findings).

- Fix (live trading): the head trader's portfolio and news tilts were also applied to coins already held, where
  a higher threshold makes SELLING harder. With today's correlations (0.8-0.9 between all majors) every held coin's
  sell bar moved from -0.35 to -0.45 with three positions. Held coins now keep the strategy's own sell bar.
- Fix: a per-coin threshold card could never pass the exam, because the coin set it did not touch tied with the
  champion and ties counted as losses. The exam now judges only tests where the card trades differently, counts
  repeated identical windows once, and requires at least three such tests.
- The threshold study is rebuilt on the review's statistics: only the coins the exam trades; a coin needs a
  profitable threshold that beats the common one by a point and wins both half-years with 12+ trades in each;
  shrinkage works in whole steps (it was cancelled by rounding); a card changes at most two coins, each coin
  counting as a change; one study card per 90-day held-out period; the playbook calls a study pick a proposal
  under test, not a rule. On today's data no coin qualifies.
- Fix: 1.4.0 changed every stored strategy id, so `/approve` and `/reject` failed for challengers created
  before it. Ids from before 1.4.0 are valid again and ids stored since are repaired at start.
- The exam and the study run on the card's own rules instead of changing the live desk's rules while they run.
- The forward test keeps waiting (up to 90 days) when too few trades happened, instead of failing the card for a
  quiet market; it judges both exam coin sets.
- The weekly lab stops between tests when the desk restarts (and runs again afterwards) instead of being killed.
- Claude's budget: spend is tracked per agent (news, decisions, scout, research, review); the head trader keeps
  enough for the news agent's remaining refreshes, plans at the desk's actual check pace, and does not spend a
  call on a coin whose recent opinion still applies or whose buy the news veto refuses anyway.
- History downloads retry network errors and rate limits; `backtest --coin-buy` reports a typo instead of crashing.

## 1.4.2 - 2026-10-25

- Fix: the "one rule refused every buy signal" alarm judged the last 24 hours, so right after 1.4.1 corrected the
  old take-profit it reported the refusals made before the correction. It now judges only decisions made under
  the strategy and settings in force; `/health` shows those separately ("Since the strategy in force took effect").

## 1.4.1 - 2026-10-25

- Fix (the reason no trades happened): settings files written before 1.3.0 pinned `TAKE_PROFIT_ATR=3.0`, the
  default of the time. With the 2 ATR stop that is 1.5:1, and the checklist's 2:1 reward rule refused every
  buy. Such a value is now treated as the old default and replaced by 4.0 at start (kept if you also set
  `MIN_REWARD_RISK` to 1.5 or less, which means you chose it); the strategy in force follows; Telegram tells
  you once; `desk setup` saves it to the file. The settings file format is now version 3.
- Settings that make trading impossible (a target the reward rule can never accept, a position below the $10
  minimum) are reported at start and in `/health`; the laboratory refuses strategy cards with such a target.
- One refusal rule blocking every buy signal for a day now triggers its own alert, within hours.
- `/health`: is everything working - running version, last market check, errors, settings problems, update
  state, and what happened to every buy signal in the last 24 hours (the decision funnel).
- `/agents [days]`: the 14 agents and what each did (working, idle, off, failing), the strategy in force, and the
  strategies created, examined, promoted, rejected or rolled back, plus the coins added or removed.
- A pulse every `PULSE_HOURS` (default 6): checks done, buy signals and what happened to them, errors. A silent
  phone now always means something is wrong.
- Watchdog: the update job (every 30 minutes, a separate process) alerts when the desk has stopped checking the
  market, and restarts it if it stays stuck.
- Update messages are reliable: the job reports every outcome, including a crash or the server's time limit
  stopping it; an interrupted update is finished or undone by the next check; after a restart it waits until
  the new desk confirms its version; and the desk itself confirms "Update confirmed: now running version X".
- `/version` says when newer code is installed but the desk has not restarted onto it yet. Commands sent while
  the desk was restarting are answered (if under 15 minutes old) instead of being dropped.

## 1.4.0 - 2026-10-25

- Buy and sell thresholds are no longer one fixed number for every coin. A strategy card can carry a
  threshold per coin, within the same bounds, counted as one change for the laboratory's two-change rule.
- The threshold study (`trader/calibration.py`): every week the head trader replays each watched coin at
  every allowed threshold over a year of history that stops 90 days ago, picks the threshold with the best
  after-fee result, pulls it towards the common threshold in proportion to how little evidence the coin
  produced, and hands the result to the laboratory as a challenger. The exam's most recent window is exactly
  the held-out period; the forward test and the owner's approval follow as for any change. With too few
  trades the study changes nothing, and says so.
- The Head Trader agent (`trader/agents/head.py`) manages the other agents: it decides which coins may consult
  Claude at each check (positions at risk first, then the strongest signals) and spreads the day's AI budget
  over the whole day; it raises a coin's threshold when the desk already holds a coin that moves with it (the
  same bet twice); it tilts for news only once the scorecard shows news scores predict anything; and it hands
  every AI prompt the desk's playbook (strategy, thresholds, lessons, scorecard verdict, last review, lineage).
  It cannot change caps, brakes, the AI budget, the trading mode or promote a strategy.
- `/playbook` on Telegram shows the playbook and how the AI budget was spent at the last check; the notebook
  shows the threshold study and the threshold used for every trade; `python -m trader backtest --coin-buy
  BTC=0.4,ETH=0.3` replicates cards with per-coin thresholds. `HEAD_TRADER=false` switches the agent off.

## 1.3.3 - 2026-10-25

- Fix: two tests read the real `.env` of the machine they ran on, so the update check failed on any server
  whose settings were written by the current setup wizard (its `SETTINGS_VERSION=2` line changed what the
  test expected). Every test now sees an empty settings file; the server's configuration is never read by tests.

## 1.3.2 - 2026-10-25

- The automated tests that guard every update finish about four times faster, so they fit the small free
  server's time limit: indicators are computed with the same arithmetic but much less overhead, the backtester
  and the laboratory compute each coin's indicators once and share them across every window and strategy card
  (the weekly lab benefits too), and the tests exam shorter windows of the same shape.
- The updater allows 25 minutes for the tests and the Telegram rejection message now says which test failed,
  so a failed update can be diagnosed from the phone.
- New installs run the update job at low priority so the trading desk keeps its pace while tests run.

## 1.3.1 - 2026-10-25

- Fix: the live desk now decides on finished candles only, as the backtester and the laboratory do; the
  still-forming candle supplies only the live price for stops, trailing and sizing. Until now the running
  desk was a more trade-happy variant of the measured strategy (about twice the buy signals at 15-minute checks).
- Fix: a coin remainder smaller than the exchange's step size (left when the buy fee is charged in the coin and
  the protective order sells the rounded amount) no longer stays behind as an unsellable, unprotectable position
  that blocked the coin, a position slot and the normal check pace; such dust counts as closed, and old dust is
  written off at the next check.
- Fix: the "AI budget used up" alert quotes the cap actually in force, and the server guide says 10% per coin.
- The Market Scout excludes every Binance tokenized stock or ETF (`<TICKER>B` names), not only a fixed list.
- README: the measured edge is statistically indistinguishable from zero; expectations set accordingly.

## 1.3.0 - 2026-10-25

- The notebook: `data/notes/` holds every strategy, trade, lesson, event and result as Markdown pages, rebuilt
  after every market check; `/notes` sends it as a zip, the weekly backup brings it too, `desk notes` rebuilds it.
- `/review`: Claude reads the notebook and writes a plain-language review (advisory only).
- The research agent receives the lineage of every strategy already tried, so proposals build on what passed.
- Release numbers, this changelog, and update messages that name the version.
- Server guide: one-time upgrade steps for a server installed before automatic updates.
- Fix: `/lab` and `/review` may use the journal from their own thread.

## 1.2.0 - 2026-10-25

- The strategy laboratory: strategy cards within hard bounds, weekly research proposals, the 10-test exam,
  forward tests, owner approval (`/strategies`, `/approve`, `/reject`, `/lab`), automatic rollback.
- Master traders' checklist (trend, Bitcoin regime, cooling-off, reward-to-risk), trailing stops, Turtle sizing
  that can only shrink positions, loss brakes with a 14-day pause and half-size recovery.
- Backtester on real Binance history (`python -m trader backtest`); demo goals and benchmarks in the reports.
- Claude becomes veto-only and is measured by a scorecard computed from real later prices; news weight reduced;
  AI budget capped at a percentage of the account.
- Security audit fixes: sandboxed updater, locked dependency versions, safer limits.

## 1.1.0 - 2026-10-24

- Checks every 15 minutes with an AI-set pace; the Market Scout adds coins by research.
- Stop-loss and take-profit placed on Binance as an OCO pair, with emulation in paper mode.
- Secrets handling, Telegram pairing and the server service hardened.
- Over-the-air updates: tested before install, rolled back on failure, `/update` and `/version` on Telegram.

## 1.0.0 - 2026-10-24

- First server release: news, forex, technical, prediction, decision, risk and execution agents; Binance Spot
  Testnet orders; SQLite journal and reports; Telegram alerts and commands; setup wizard; free Oracle server
  guide and one-command installer.
