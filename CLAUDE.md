# Kamao: working rules

Research platform for Indian listed companies (NSE/BSE). The members' site shows facts from exchange
disclosures; the owner's private research (Kite data, scoring, prediction engine) never reaches it.
The members' site is invitation-only (owner decision, Dec 2026): every page except login, `/invite/*` and
`/privacy` needs a signed-in account (`members_only` in `invplat/web/app.py`), no self sign-up, noindex.
Don't add public pages or a sign-up form without the owner saying so. Invitation tokens are stored hashed only.

## Compliance rules (do not relax without the owner saying so explicitly)
- We are NOT a SEBI-registered RA/IA. Public pages, AI summaries and emails must never contain buy/sell/hold
  calls, price targets, "undervalued", rankings of stocks to own, performance claims or testimonials.
  `tests/test_e2e.py::test_no_advice_language_in_templates` enforces this; extend it, never weaken it.
- Kite Connect data is personal-use only: nothing from `research_private/` or Kite may be rendered by `invplat/web`.
- Prices on the public site only behind `SHOW_PRICES` (needs a licensed data vendor).
  Value verdicts / predictions only behind `SHOW_RESEARCH_VERDICTS` (needs SEBI RA registration + disclosures).
- Exchange/web fetching goes through `invplat/fetch.py` (robots.txt, per-host rate limit, identifying UA).
  Prefer licensed feeds (`VendorSource`). News: store headline + link only, never article bodies.
- Screener/StockEdge/ET exports are third-party data: private research only, never on the public site.
- Personal data (DPDP Act 2023): collect the minimum, log consent with notice version, keep export + delete working.

## Layout
- `invplat/db.py` schema (ISIN = company key; facts keep `source_url`, `fetched_at`)
- `invplat/agents/*` one module per agent, each idempotent and recording an `AgentRun`
- `invplat/web/` FastAPI + Jinja templates; `invplat/cli.py` agents + scheduler
- `research_private/` owner's stock agent (Graham/Piotroski/Buffett, walk-forward prediction)
- `research_private/kite/` Kite Connect: daily manual login (never automate credentials/TOTP), encrypted token,
  private DB (`PRIVATE_DATABASE_URL`), read-only unless `KITE_ALLOW_ORDERS=1`. The private app is served on 443 at its own
  hostname (`PRIVATE_DOMAIN`, never the public site's origin) behind password + TOTP (owner decision, Dec 2026); never
  publish its container port, never weaken its sign-in, and accept postbacks only with a valid checksum.
  `tests/test_kite_private.py` asserts invplat/ never imports research_private or kiteconnect — keep it passing.
- `research_private/dhan.py` Dhan (DhanHQ v2), trading only: prices/candles always come from Kite (no paid Dhan data
  API). Daily login via Dhan's API-key consent page (owner decision, Dec 2026); never automate the PIN/TOTP and never
  use Dhan's PIN+TOTP token endpoint. Token encrypted, 24 h. Orders need DHAN_ALLOW_ORDERS=1, the account's
  trading_enabled and the VM's static IP whitelisted on Dhan. No Dhan postback endpoint (unsigned): order status is
  polled. Same family rule, limits, preview -> confirm and audit (`order_audit.broker`) as Zerodha.
- Private app users: one admin + sub-admins who must be IMMEDIATE FAMILY (spouse, dependent child, dependent
  parent) because all accounts share the VM's static IP. Never relax `accounts.FAMILY_RELATIONS`. TOTP is mandatory.
  Each person trades only their own account (`trading.py`): preview -> one-tap confirm, never auto-execute
  unless the owner explicitly asks. Keep orders well under 10/second. A manual order's stop-loss goes to the broker only
  after the entry fills (`pending_stops`, checked right after confirm and every minute); never before the fill.
- Bot (`bot.py`) only PROPOSES ideas; the person picks symbol and quantity and confirms. Automatic selling happens
  only through the GTT target/stop attached to a confirmed buy. Learning (arm weights, threshold, lessons) must
  never change risk limits, position sizes or the confirm step. Skipped ideas are scored too.
- Autopilot (`autopilot.py`, owner decision Dec 2026) is the ONE place that places orders without a per-trade confirm:
  the owner asked for it explicitly. Keep its guard rails: fixed pot; paper always runs alongside; real orders only when
  the owner ticks the live box (explicit "understand" confirmation), KITE_ALLOW_ORDERS=1, the linked account allows
  trading, and that style's latest `lab.py` backtest passed out-of-sample after Zerodha charges (`costs.py`). Live slice
  starts at 10% of the pot and moves only via the ladder; daily loss stop pauses entries, drawdown stop kills live until
  the owner re-arms. Every entry gets an exchange-side stop. Exits always run. It trades only the admin's own account,
  goes through `trading.py` risk checks and order audit, and learning/Kelly may shrink sizes but never raise limits.
  A Dhan pot (owner decision, Dec 2026) runs beside it with its own AutoState row (`broker="dhan"`), size, live
  opt-in, daily stop, drawdown kill and ladder; its real-money positions use mode "dhan". Same lab gate and decisions.
  Its decision engine (`decide.py`) weighs every candidate on all private evidence (lists, Chartink alerts, screens,
  forecast, live-logged AI verdicts, setup records as of that day) into P(win) after costs and EV; it may skip or
  shrink a trade, never enlarge it. Intraday shorts (owner decision, Dec 2026) are MIS only, never overnight in cash:
  scan list "ishort" only on weak days (Chartink "DS ..." alerts feed it; short evidence never backs a long), paper first; live needs the pot's separate shorts_live tick, the
  `intraday_orb_short` lab pass and the account's allow_short + max_short_value; the pot's short limits
  (short_risk_pct <= risk_per_trade_pct, max_shorts, short_exposure_pct, short_daily_loss_pct) are hard limits;
  every short gets an exchange-side BUY stop on fill.
  Chartink opening scans (owner decision, Dec 2026): DT/DS alerts are analysed from 09:15 (queued, never dropped,
  until 09:30); "topN"/"byHHMM" in the scan name cap its stocks by Kamao's score / ignore later alerts. The Autopilot
  may enter a Chartink day-trade pick from 09:16 (other picks still from 09:25); before 09:25 real money needs the
  `intraday_open_inside` (or `_short`) lab pass, else paper only.
  Rolling day-trade scan (owner decision, Dec 2026): every 10 min to 14:30, merges new picks into today's lists, tags
  each with its slot (open/midday/afternoon; setups learn per slot); live on a later slot only after its own
  `intraday_late_*` lab pass; later picks expire 30 min after the pick; same-day picks are scored only on bars after
  the pick time.
  Trailing stops (`trail.py`, owner decision Dec 2026): a stop may only ever tighten; a style trails (paper and live) only
  if its lab `*_trail` test passed and beat fixed exits out of sample; the broker's stop is modified in place (never
  cancel-and-replace), audited, and left as it was if the broker refuses. Manual trades trail only when ticked.
  Market context (`market.py`, owner decision Dec 2026): indices, VIX, sectors, MCX commodities, USDINR (Kite) +
  spillover betas + fundamentals/news as decision inputs; point-in-time (closes before the decision day only); a group
  stays in the learned model only if it improves unseen forecasts in every test block; inputs only, never limits.
  Kamao Index (`kindex.py`, owner decision Dec 2026): 30 stocks, daily scoring + exits + profit booking, monthly
  rebuild, score-weighted, paper always; Dhan orders ONLY after the owner previews and confirms a basket. That one
  confirm approves the day's block plan (owner decision): blocks are placed at their times as CNC limit orders,
  never above the confirmed cap (buys) / below the floor (rebalance sells), unfilled remainder cancelled at 15:20,
  never chased. Sells only the index's own book (IndexHolding), never other holdings; "Stop the plan" always works.
  Fundamentals first (owner decision, 30 Dec 2026): entry needs complete, recent fundamentals passing every minimum;
  missing data is never neutral or a pass. Crash exits run daily whatever the rank. Real buys stay off until the owner
  ticks `live_buys`; sells always work. Never top up a stock well under cost. A stock locked at its lower circuit gets
  one sell at the circuit price from the open. The backtest can't test the fundamentals part: always say so.
  Learned model (`learn_ml.py`, owner decision Dec 2026): retrained nightly into a LightGBM text weights file per list
  (never pickle); point-in-time features only (lab rows leave AI/Chartink/forecast missing, never back-filled); it
  decides only after beating the model in use, the prior and the logistic model on >= 50 unseen live ideas, is
  demoted if it does worse than the prior live, and may change P(win) only, never limits, stops or switches. Delivery SELLs of shares not held are refused. Live needs P(win) >= break-even + 5 points and EV >= +0.10 R; paper may explore
  at EV >= 0. Training features must be point-in-time (no later results, no Chartink hits after the decision time).
- Safety check (`safety.py`, owner decision 30 Dec 2026): every long that a list, trade idea, Chartink alert or the
  Autopilot suggests must pass it, whatever its score: no recent lower-circuit close, crash, locked upper-circuit run,
  over-stretched price, thin trading or narrow circuit band. The lab applies the same columns; daily and momentum lab
  passes from older rules don't unlock real money. The long-term list needs fundamentals that pass every minimum.
  Outcomes and backtests never assume a sell while a stock is locked, and a gap fills at the open, not at the stop.
- Risk desk (`riskdesk.py`, owner decision 30 Dec 2026): forecasts what a whole book could lose (bad day = worst 1 in 40,
  correlated groups, three largest locked, days to sell). It may only shrink or block a buy of the index or the
  Autopilot, never enlarge one, pick a stock or force a sale. Real money needs measured risk: no price history or a
  model error means no buy. Index bad-day limit 3% (1-5 in settings); the Autopilot's is its daily loss stop.
- Crowding / trap score (`crowding.py`, owner decision 30 Dec 2026): 25+ is a warning, 50+ blocks a new buy; it never raises a
  score, picks or sells. "Not checked" is never shown as clear. Its points are judgement until live results test them.
- Luck test (`luck.py`, owner decision 30 Dec 2026): a lab pass also needs 95% confidence (deflated Sharpe) that the edge isn't
  the luckiest of every strategy ever tried. `strategy_trials` only grows: never purge or reset it, and count every new
  strategy or screen tested. Never lower the 95% to make a strategy pass.
- Fundamentals (owner decision, 30 Dec 2026): Kamao collects them itself, with no dependence on a browser session.
  Order: NSE feeds (`invplat/agents/fundamentals.py`, `shareholding.py`, polled every 15 min through `feeds.py`), then the
  companies' own investor pages (`ir_reader.py`, private DB only, never on the members' site), then an optional export.
  AI only copies figures; every one must be printed on its page, in the stated unit, and the accounts must add up, all
  checked in code. PDF text is untrusted data. Unknown is never zero (pledge, borrowings). NSE wins; a disagreement over
  2% blocks the stock. `coverage.py` measures completeness and raises warnings. New public tables the private app reads
  need a grant in `ops/readonly_grants.sql`.
- The company list (`company_master.py`) is what every agent uses to match a filing to a stock: the worker loads it at start and
  retries every 30 min until it holds 1,000+, failures are recorded, and Data coverage shows it as its own feed.
  NSE doesn't answer the production server (found 31 Dec 2026, IPv4 and IPv6; BSE does). The owner loads NSE's lists by hand on the
  members' admin page. `fetch.py` pauses a silent host for 3 hours; never pose as a browser or route around a refusal.
- Fundamentals workbook (`sheet.py`, `figures.py`, owner decision 31 Dec 2026): export the stocks that lack data, fill in,
  upload. Optional extra source: collection above must keep working without it. Every row passes `figures.check` (accounts add
  up, https link per block, blank is never zero); filings come first and a disagreement over 2% blocks. Private only.
  `plugin/kamao-fundamentals/` is the owner's Claude plugin for filling it; its `figures.py` is an identical copy (tested).
  The plugin never scrapes Screener or signs in, and the app has no unattended upload door: adding one needs the owner's OK.
- Screeners (`screens.py`) run on private Kite data; their output stays in the private app.
- Predictions (`predict/v2.py`) stay private. LLM views are logged and only blended after beating the quant
  model live (`predict/tracker.py`) — never back-test LLMs on past dates (training-data leakage).

## Dev
- `pip install -r requirements.txt && python -m pytest -q tests` (SQLite); prod is Postgres via docker compose.
- Add a test for every new agent using sample data; never hit live exchange sites in tests.
