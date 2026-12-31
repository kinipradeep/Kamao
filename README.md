# Kamao: research platform for Indian listed companies

The plan doc covers the product, the compliance rules and the roadmap. This repo is the Phase 1 build.

```
invplat/
  db.py                  Postgres schema (companies, people, board_roles, filings, events,
                         financials, shareholding, deals, news, summaries, users, consents, watchlist)
  fetch.py               polite fetcher: robots.txt, 1 req / 3 s per host, retries, identifying UA
  agents/
    company_master.py    NSE list (+ BSE list from data/inbox/bse_scrips.csv), ISIN-keyed
    filings.py           announcements -> filings + events calendar + director/KMP changes
    news.py              RSS headlines + links, matched to companies
    digest.py            Claude summaries of filing PDFs (factual only, advice words blocked)
    fundamentals.py      financials from NSE's results (Integrated Filing) and annual-report XBRL feeds
    flows.py             bulk/block deals (stored; shown publicly only after a data licence)
  web/                   FastAPI members' site (invitation-only): home, dossier, calendar, news, login, admin console,
                         account (watchlist, consent, export, delete), privacy notice, admin
  cli.py                 run any agent, or `schedule` for the worker
research_private/        your stockagent (Kite, Graham/Piotroski/Buffett, prediction): never exposed
tests/test_e2e.py        agents -> DB -> site, members-only gate, invitations, CSRF, DPDP flows, advice-wording linter
```

## Deploy on Linode (one click)
**Option A: StackScript (one click, reusable).**
1. Linode Cloud Manager → **StackScripts → Create StackScript**. Paste `deploy/linode-stackscript.sh` and choose the **Ubuntu 24.04 LTS** image. Save.
2. Open the StackScript → **Deploy New Linode**. Fill the form:
   - email (required);
   - optional: domain, private-app hostname, SSH public key, Kite and AI keys.

   Pick a plan with **4 GB RAM or more** in the **Mumbai** region (low latency to the exchanges), then click **Create Linode**.
3. About 10 minutes later: `ssh root@<ip>` (or `kamao@<ip>` if you gave a key), then `cat /root/kamao-credentials.txt`. You get the site URL, the private-app login, and the IP to whitelist on Kite. Watch progress with `tail -f /var/log/kamao-install.log`.

**Option B: any fresh Ubuntu server.**
```bash
curl -fsSL https://raw.githubusercontent.com/kinipradeep/Kamao/main/deploy/install.sh -o install.sh
sudo bash install.sh                      # then edit /opt/kamao/kamao.env and run: sudo kamao-update
```

**What the installer does:**
- system updates, automatic security updates, fail2ban, 2 GB swap, IST timezone;
- SSH key-only login with root disabled (when you give a key);
- a firewall allowing 22, 80 and 443 only (everything works with **443 alone**: certificates are issued over 443, and the private app is served there too);
- Docker;
- generates every secret (session keys, MFA and Kite encryption keys, database passwords), keeps them on re-runs, and writes `.env` (public) and `.env.private` (Kite and research) with `600` permissions;
- builds and starts all services, with HTTPS via Let's Encrypt (`<ip>.sslip.io` works with no domain);
- creates the read-only research DB role and your private-app admin (password in `/root/kamao-credentials.txt`);
- loads the first data;
- schedules nightly backups at 02:15 IST.

**Settings:** one file, `/opt/kamao/kamao.env` (template: `deploy/kamao.env.example`). Edit it and run `sudo kamao-update`, which backs up, pulls the latest code, re-applies settings, rebuilds and health-checks.

**After the install:**
- Both admin passwords in `/root/kamao-credentials.txt` are one-time: each app makes you choose your own after setting up the authenticator, so delete the file afterwards (`sudo shred -u /root/kamao-credentials.txt`). The file is root-only and never printed to the install log.
- The installer creates the site admin (your email, or `KAMAO_ADMIN_EMAIL`) with a generated password, saved in `/root/kamao-credentials.txt`. Sign in at `/login`: the first sign-in asks you to set up the authenticator. To add an admin later: `docker compose exec web python -m invplat.cli create-admin you@example.com` (new account) or `make-admin` (someone who already signed up).
- DNS: an A record for `DOMAIN` (e.g. `trade.digitrust.asia`) and one for the private app, `PRIVATE_DOMAIN` (default `app.<DOMAIN>`, e.g. `app.trade.digitrust.asia`), both pointing at the server.
- On developers.kite.trade: whitelist the server IPv4 as your static IP, and on every app set the redirect URL to `https://<PRIVATE_DOMAIN>/kite/callback` and the postback URL to `https://<PRIVATE_DOMAIN>/kite/postback`.
- Optional off-site backups: configure an `rclone` remote named `kamao-backup` (e.g. Linode Object Storage). The backup script copies to it automatically.
- Optional daily browser capture: `rclone sync gdrive:Kamao/browser-captures /var/lib/docker/volumes/kamao_privatedata/_data/browser_captures` in root's crontab at 19:15.

## Invitation-only access
Nothing on the site is public: every page except **Log in**, the invitation page and the privacy notice needs an account, search engines are told not to index it, and there is no sign-up. People join by **invitation**:

- **From the browser:** Admin → **People & invitations** → enter their email (and Member or Admin) → **Create invitation link** → **Copy link**, **Send by email** or **Send on WhatsApp**. The link works once and expires (1 to 30 days; 7 by default). The person chooses their own password and agrees to the privacy notice; admins also set up an authenticator before they see anything.
- **From the server:** `sudo kamao-admin invite you@example.com --admin` prints a link. This is the easiest way to get your own first admin account, or back in if you're locked out.

**Admin console (`/admin`):**
- **Overview:** people, who signed in this week, open invitations, data counts, and each data agent's last run with a **Run now** button.
- **People & invitations:** invite, revoke an open invitation, and per person: **Reset password** (one-time temporary password shown once), **Reset authenticator** (lost phone), **Sign out everywhere**, **Make admin / Remove admin**, **Switch off / Switch on** (blocks sign-in, keeps their data), **Delete** (account, watchlist and consents). You can't switch off, demote or delete yourself, so there's always an admin.
- **Activity log:** every invitation, reset, role or access change and manual agent run, with who did it.

**Choose your own admin passwords.** `sudo kamao-update --admin` (or answer **y** when `kamao-update` asks at the end, or any time `sudo kamao-admin setup`) asks for the members' site admin email and the private app admin username, then the passwords (typed hidden, twice, 12+ characters, optionally the same for both). Accounts are created if missing or updated if they exist; other sessions are signed out; authenticators are kept (or set up at first sign-in). Passwords go straight into the apps over stdin: never on a command line, in kamao.env or in a file. `kamao-update --no-admin` never asks (for scripts).

**Server command** (root): `sudo kamao-admin setup | users | invite EMAIL [--admin] | reset-password EMAIL | reset-mfa EMAIL | make-admin EMAIL | disable EMAIL | enable EMAIL`.

## Old data clean-up
A weekly job (Sunday 03:10 / 03:40 IST) deletes data that's no longer useful. Check what it would delete with `sudo kamao-admin purge --dry-run`; run it now with `sudo kamao-admin purge`.
- **Members' site:**
  - sign-in throttle records: 2 days;
  - used or expired invitations: 30 days;
  - agent log: 90 days;
  - cached PDFs: 180 days;
  - news headlines: 400 days;
  - bulk/block deals and admin log: ~3 years.
- **Private app:**
  - expired Zerodha sessions: 1 day;
  - intraday candles: 90 days (15-minute: 200, which the lab uses); daily candles: ~3 years;
  - delisted stocks and their candles: 30 days after they leave Zerodha's list. This is skipped if the list itself is stale, so a long break from logging in can't wipe your prices.
  - portfolio snapshots: thinned to one a day after 30 days, deleted after 2 years;
  - news sentiment: 180 days;
  - daily captures: 120 days;
  - recommendations: 400 days;
  - scored ideas and forecasts: 2 years;
  - postbacks: 2 years;
  - AI lessons: the newest 300 are kept;
  - learned-model weights files: those in use, in shadow and last demoted, plus the newest 5 per list.

  The private database file is then compacted, so the freed space goes back to the disk.
- **Server (Sunday 04:30 IST, `sudo kamao-cleanup`, also after every `kamao-update`):**
  - Docker images that no container uses and that are older than 7 days, and Docker build cache older than 7 days;
  - stopped containers;
  - the system journal beyond 200 MB, and apt's package cache;
  - backups older than 14 days.

  It prints disk use before and after, and warns at 85% full. `sudo kamao-cleanup --dry-run` shows what it would remove. Docker volumes (the databases and private data) are never touched. Container logs are capped at 3 × 10 MB per service.
- **Never deleted:** order audit, activity logs, people and accounts, Zerodha links, privacy consents, learned setup weights, and company facts (filings, events, people, financials).

Every period can be changed with `RETAIN_<NAME>_DAYS` in kamao.env (names in `invplat/agents/housekeeping.py` and `research_private/housekeeping.py`).

## Admin sign-in (MFA)
Admins sign in with a password plus a 6-digit code from an authenticator app (TOTP). On an admin's first sign-in (installer-created or after `make-admin`), you're taken to setup: scan the QR code and save the 10 one-time recovery codes. `/admin` asks for a fresh code every 12 hours (`ADMIN_MFA_MAX_AGE_H`). If you lose your phone, use a recovery code. If those are gone too, run `docker compose exec web python -m invplat.cli reset-mfa you@yourdomain.in` on the VM. Regular users can turn MFA on from their account page. See `SECURITY.md` for the security review.

## Recovery, break-glass and backups (root on the server)

**Lost phone.** Every private-app user gets 10 one-time recovery codes when they set up their authenticator; each signs in once in place of the 6-digit code. The admin can reset a family member's authenticator or give them a temporary password (Family & limits). The site has the same recovery codes.

**Break-glass** is for when the admin can't get in (lost phone and codes, forgotten password, or something looks wrong). Whoever has root on the Linode is trusted to use it; there is no other back door.

```bash
sudo kamao-breakglass on 60          # emergency account for 60 min (max 240); prints a one-time password
                                     # sign in to the private app as 'breakglass', set up a fresh authenticator
sudo kamao-breakglass off            # end it early (it also ends by itself when the time is up)
sudo kamao-breakglass stop-trading   # switch trading off on every Zerodha account right now
sudo kamao-breakglass reset-mfa private kini        # or: reset-mfa site you@example.com
sudo kamao-breakglass reset-password private kini   # prints a temporary password (must be replaced)
sudo kamao-breakglass audit          # the private app's activity log
```

The break-glass account can reset the admin's or family's authenticator and password, (de)activate family and stop all trading. It cannot trade, link Zerodha apps or see research. Its password is printed once and never stored, every activation gets a new password and authenticator, every action goes to the activity log, `kamao-breakglass` calls go to the system auth log, and the admin page shows a red banner for 7 days after any use.

**Emergency stop** (admin or break-glass, in the app or `kamao-breakglass stop-trading`): trading off on every account, and orders already previewed can no longer be confirmed. Stop/target orders already placed for existing positions stay in place.

**Backups** run nightly at 02:15 IST and before every `kamao-update`. To make them recoverable after losing the server, encrypt them:

1. On your laptop: `age-keygen -o kamao-backup.key`. Keep this file offline (password manager or USB); it's the only way to read the backups.
2. Put the printed public key (`age1...`) in `KAMAO_BACKUP_AGE_RECIPIENT` in `/opt/kamao/kamao.env`, run `sudo kamao-update`.
3. Optional off-site copy: configure an `rclone` remote named `kamao-backup`. Only encrypted files are copied; unencrypted backups never leave the server.

Encrypted backups include your keys (`kamao.env`, `.env`, `.env.private`). Without them, authenticator secrets and saved Zerodha logins can't be read after a restore. The server can write backups but can't read them.

**Restore** (same or new server): install as usual, copy the backup files into `/opt/kamao/backups`, copy `kamao-backup.key` to the server, then `sudo /opt/kamao/ops/restore.sh 2026-12-01 /root/kamao-backup.key`, then `sudo kamao-update`, then `shred -u /root/kamao-backup.key`. The script checks that every archive decrypts before changing anything and keeps the replaced keys in `pre-restore/`.

## Data sources: what to check on day one
* **Exchange endpoints change without notice, and the exchanges may block bots.** Watch `/admin` (agent health). If `filings` shows errors, drop exports into `data/inbox/announcements_*.json|csv`, or plug in a licensed feed in `VendorSource` (filings.py). For production, the licensed feed is the right answer.
* **BSE company list:** download it from bseindia.com and save it as `data/inbox/bse_scrips.csv`.
* **Results and annual accounts (XBRL):** twice a day (07:40, 21:40) the fundamentals agent reads NSE's official RSS feeds for *Integrated Filing - Financials* (quarterly results: P&L, balance sheet, cash flow) and *Annual Report XBRL* (audited annual accounts), downloads each new filing once and stores the numbers in INR crore with the filing's link (Admin -> Agents -> *Results & annual-report XBRL* runs it now; `python -m invplat.cli fundamentals`). Files dropped in `data/inbox/xbrl/` work too. History builds from the day you switch it on: the feeds only list recent filings. The private research turns these into ROE, ROCE, debt/equity, cash conversion, growth and latest-quarter-vs-last-year, and uses them in the fundamental score alongside any Screener export.
* **News feeds:** edit `FEEDS` in news.py or set `NEWS_FEEDS` in `.env`.

## Compliance switches (default OFF)
`SHOW_PRICES` turns on once a data vendor licence is signed. `SHOW_RESEARCH_VERDICTS` turns on after SEBI RA registration. The test suite fails if advice words ("buy", "target price", "undervalued", ...) appear in any template.

## Local dev
```bash
pip install -r requirements.txt
python -m pytest -q tests
uvicorn invplat.web.app:app --reload     # SQLite in data/dev.db
```

## Private app: trading, forecasts, sentiment (you + close family only)
A separate service with its own database, served by Caddy on port 443 at its own hostname (`PRIVATE_DOMAIN`, default `app.<DOMAIN>`), so it never shares an origin or cookies with the public site. Its container port is never published, and the public site's code can't import it (a test enforces this). Every page needs a password and an authenticator code; `PRIVATE_ALLOWED_NETS` in kamao.env can additionally restrict it to your own networks.

**Who can use it.** You (admin), plus sub-admins who must be **immediate family**: spouse, dependent children, dependent parents. Everyone's orders leave from the VM's single static IP, and Zerodha/NSE only allow sharing that IP within immediate family. Everyone signs in with a password and an authenticator code. Each person trades **only their own** Zerodha account.

**One-time setup**
1. Subscribe to the **paid** Kite Connect plan (₹500/month per app). Create one app for yourself and one per family member, all under your developer profile. On every app set the redirect URL to `https://<PRIVATE_DOMAIN>/kite/callback` and the postback URL to `https://<PRIVATE_DOMAIN>/kite/postback` (the admin page shows both).
2. Whitelist the VM's static IP on the Kite developer console. Order placement only works from it.
3. `cp .env.private.example .env.private` and fill it in (keys, `PRIVATE_SECRET_KEY`, AI model keys).
4. `docker compose exec -T db psql -U invplat invplat < ops/readonly_role.sql`, then the same with `ops/readonly_grants.sql` (the research service gets read-only access to news and filings).
5. `docker compose up -d --build research research-scheduler`
6. `docker compose exec research python -m research_private.kite create-admin kini`, then sign in and scan the QR code.
7. In **Family & limits**: add each family member, link their Kite app (with the family declaration), set limits, and switch trading on. Set `KITE_ALLOW_ORDERS=1` when you're ready.

**Reaching it:** open `https://<PRIVATE_DOMAIN>` from any browser or phone. After you log in to Zerodha, Kite sends you back to `/kite/callback`, which only completes for the signed-in person who started that login (a one-time state value). Zerodha pushes order fills, cancellations and rejections to `/kite/postback`. Each update is accepted only if its SHA-256 checksum matches the API secret of that Zerodha user's linked app, and it then appears under **Orders**. Locally (`python -m research_private.kite serve`) it runs on http://127.0.0.1:8765.

**Adding a family member:** Family & limits → Add a family sub-admin (username, relation, a temporary password you tell them). On their first sign-in they set up an authenticator, then must replace the temporary password. Then Link a Zerodha account (their own Kite app's API key/secret, with the family declaration), set their limits and switch trading on. Each day they press Connect Zerodha and log in to Zerodha themselves.

**Recommendations (market scanner + AI).** Open **Recommendations** in the private app. Every weekday at 16:45 IST (or **Run the scan now**):
1. **Scan:** the most liquid NSE stocks (top `SCAN_UNIVERSE_SIZE` by traded value from Kite quotes), daily candles from Kite, Chartink-style setups:
   - short term: 20-day breakout on volume, pullback to the 20 EMA, near the 52-week high, short-term oversold in an uptrend, NR7 squeeze, bullish reversal candle;
   - long term: stage-2 trend template, relative-strength leader, quality business in an uptrend.
   Your **Chartink / Screener lists** are added too, either pasted on the page or from the daily browser capture.
2. **Evidence:** forecast engine (P(up) and expected move), relative strength vs NIFTY, volume, fundamentals (Graham / Piotroski / Buffett from a Screener export, or the capture's ratios), news sentiment, results or board meetings within 5 days, governance filings.
3. **Plan:** short term: stop under the 10-day low or 1.5 ATR (max 8%), target 2R, up to 10 days. Long term: stop under the 150-day average or 3 ATR (max 20%), target 3R or the 52-week high, up to about 6 months. Quantity is sized to your risk per trade.
4. **AI review:** your models (Anthropic / Gemini / OpenAI) each give take / watch / avoid, a conviction score, the thesis, the risks and a check of the plan. Their probabilities are scored live like every forecast.
5. **Learning:** every pick becomes a scored trade idea, taken or not. Each setup gains or loses weight from real R-multiples, and the AI writes post-mortems.

**Scheduled scans (weekdays, IST).**
- **08:20 pre-market:** short- and long-term lists refreshed with overnight news and the day's events, using stored candles.
- **09:25 day trade (MIS):** gap-and-go, breaking yesterday's high on heavy early volume, gap-down reversal. Uses live Zerodha quotes for the whole liquid universe: open/high/low, VWAP and volume vs normal for the time of day. Stop under the day's low / VWAP (max 1.5%), target 2R, exit by 15:15; the ticket opens as **Intraday (MIS)**.
- **15:00 buy today, sell tomorrow (BTST, CNC):** strong close near the day's high above VWAP on heavy volume, or a fresh 20-day breakout. Stop under today's low / 1 ATR (max 4%), target 1.5R, sell the next day. Stocks at the upper circuit or with results tomorrow are marked down.
- **16:45 after the close:** short and long term again, with fresh candles.

**Charges.** Every backtest, paper trade and decision uses the Zerodha schedule in `costs.py`: STT, NSE transaction charges, SEBI fees, stamp duty, 18% GST, the DP charge on delivery sells, and 0.05% slippage each way. Brokerage per executed order is set in `kamao.env` to match your contract notes. `BROKERAGE_MIS_PER_ORDER` (intraday) and `BROKERAGE_BTST_PER_ORDER` (BTST: sold before the shares reach demat) both default to ₹20 per order, buy and sell. Set either to `zerodha` for the published rule (intraday 0.03% or ₹20, whichever is lower; BTST zero). On a ₹10,000 position a round trip costs about 0.51% intraday, 0.85% BTST and 0.38% delivery.

**Kamao's own learned model.** Every weekday at 17:30, and on Saturday after the lab, Kamao retrains a weights file per list (swing, day trade, BTST, day-trade shorts). It learns from every closed idea, using the decision engine's 13 features as they were at decision time. For swing and BTST it also uses years of lab signals, with only their price and volume features; AI and Chartink inputs are left blank for those, since they didn't exist then. The model is LightGBM: shallow and regularised, trained walk-forward with a 10-day gap, and calibrated so its P(win) can size trades. The file is saved in LightGBM's text format, which contains no code, under `ml/<list>/` on the private volume. A new file starts in **shadow**: its P(win) is logged beside every decision. It takes over only when its Brier score on at least 50 unseen live ideas beats the model in use, the starting rules and the plain logistic model. A model in use that later does worse than the starting rules on closed decisions is demoted. The **Learning** page shows each list's model, its data and its scores. It only changes P(win), never limits, stops or switches. Commands: `python -m research_private.kite ml status|train|export|lab-rows`.

**Trailing stops.** A stop that trails only ever tightens. When the trade is up by what it risked (1R), the stop moves to breakeven plus charges. Past 1.5R it follows the price: intraday, under the last 15-minute low or VWAP, whichever is higher; delivery, under the 10-day low or 2.5 ATR below the best price, whichever is higher. Shorts mirror this. A trailing trade has no fixed target, so it can run. The lab runs every swing and day-trade test twice, with fixed exits and with trailing (`…_trail`). The Autopilot trails a style, on paper and with real money alike, only if the trailing version passed and beat the fixed exits out of sample. The broker's stop (SL order, GTT or Dhan Forever order) is changed in place and logged in the order audit; if the broker refuses, the old stop stays. Exits that came from a moved stop show as *trail*. On the order ticket, **Trail my stop-loss** does the same for your own trades; Orders lists them. Dhan's modify calls follow DhanHQ v2 but haven't been tried against a live account yet, so test one small Dhan trade (or Dhan's sandbox) first.

**Kamao Index (Index tab).** Your own index of 30 stocks across sectors and sizes, aiming to beat NIFTY 50. The Dhan basket defaults to ₹2,00,000.

**Fundamentals decide what can enter.** A stock needs complete, recent figures that pass every minimum: ROE and ROCE ≥ 12%, debt/equity ≤ 1, positive operating cash flow, two profitable years and promoter pledge ≤ 5% (lenders: ROE, profit and pledge only). Missing data means no entry. If fewer than 30 stocks pass, the index holds fewer stocks and more cash.
- **Where the figures come from:** Kamao collects them itself; no browser or Screener needed.
  1. **NSE's feeds**, every 15 minutes day and night: results, annual reports, and shareholding patterns (promoter pledges and other encumbrances). A file that can't be read is retried later. NSE always wins.
  2. **Each company's own investor pages**, nightly at 22:30 or from **Research → Data coverage**: the newest annual report, results and shareholding PDFs, for past years and gaps. An AI model copies the numbers; code then checks that each is printed on the page, in the stated unit, and that the accounts add up. Figures that fail are dropped, never guessed.
  3. An optional Screener export or browser capture, only as a stopgap.
- **Ratios are calculated here**, including P/E on the last twelve months' profit. If NSE and the company's document disagree by more than 2%, the stock counts as "no data" until that's settled.
- **Data coverage** shows, per stock, what's missing, how old it is, where it came from and what's overdue; Home warns when a feed stops or coverage drops. It starts with 50 companies (`IR_COMPANIES`, with `IR_DOCS_PER_DAY` as the AI budget). Command line: `python -m research_private.kite ir [SYMBOL ...]`.

How passing stocks are ranked, as percentiles:
- **Quality (45%):** ROE, ROCE, debt/equity, operating cash flow / profit and profit growth.
- **Value (20%):** earnings yield, half against the market and half against its own sector.
- **Momentum (20%):** 6- and 12-month returns divided by 1-year volatility, skipping the latest month.
- **Sector rotation (10%)** and **volume accumulation (5%)**. The weakest two sectors take no new stocks.

Who gets in and who leaves:
- **Price checks for entry:** above the 200-day average, a positive 6-month return, at least ₹2 cr traded a day, less than 25% above the 50-day average, within 15% of the 3-month high, and news sentiment above −0.4.
- **Crash exits, every close, whatever the rank:** 15% under cost, 20% under the 3-month high, or a close at the lower circuit. The stock can't return for 60 days. A fall that matches a split or bonus ratio is flagged for you to check instead.
- **Dhan:** index buys are off until you tick the box in Settings; sells always work. A held stock is never topped up when it's 10%+ under cost or lacks full fundamentals. One stock's problem no longer blocks the rest of the basket.
- **Size mix:** 12 large / 9 mid / 6 small / 3 micro, at most 5 stocks per sector. Market cap is shares (from filings) × price, with cut-offs editable in settings to match AMFI's list.
- **Weights:** follow the score, between 1.5% and 6% per stock (micro caps at most 2%) and at most 25% per sector.
- **Market filter:** when NIFTY 50 is below its 200-day average and down over 6 months, only 70% is invested.

When things happen:
- **Every close:** every stock is scored.
- **Daily exits:** a member leaves when it falls below its 200-day average and 15% under its 3-month high, drops beyond rank 60, or fails the quality, pledge or news checks. The best eligible stock takes its weight.
- **Daily profit booking:**
  - A stock that has grown to 1.5× its target weight is trimmed back to target.
  - A stock 25%+ above its 50-day average has a third booked, once per rebuild.
  - The cash waits for the next rebuild.
- **Monthly rebuild (last trading day):** a member keeps its place while it ranks within 1.5 × 30.
- **Trading band:** a kept stock isn't resized unless it is more than 1 point off its target weight.

Tracking and backtest:
- **Paper:** follows each change at the next close.
- **Benchmarks:** NIFTY 50, NIFTY 500, SENSEX and BSE 500 (1 week, 1 month, since start, and a chart), plus a live strip with today's move.
- **Backtest:** every Saturday, with variants without rotation, without the market filter and without profit booking. It uses price factors only, and survivorship bias flatters it.

Real money through Dhan:
- **One confirm:** you preview a basket and confirm it once. That approves the day's plan.
- **Blocks:** each stock is worked in blocks of about ₹15,000 at 09:45, 11:15, 13:00 and 14:50.
  - Early blocks bid 0.4/0.3/0.2% below the market (or offer above it when selling); the last crosses by 0.3%.
  - Buys never go above 1.5% over the price at confirmation.
  - Rebalance and profit sells never go below 1.5% under it. A stock leaving the index is sold without a floor.
  - Unfilled blocks roll into the next; anything left at 15:20 is cancelled, not chased.
- **Stop:** "Stop the plan" cancels open blocks.
- **Limits:** only shares the index itself bought are ever sold. Every block goes through the account's limits and the order audit, so raise "orders per day" for the Dhan account to cover the blocks.

**Market context.** Every weekday at 16:05, on days you're logged in, Kamao downloads daily closes for NIFTY 50, NIFTY BANK, FIN NIFTY, nine sector indices and INDIA VIX. It also downloads MCX gold, silver, crude, natural gas and copper, plus USDINR, as Kite's continuous near-month futures. For each stock it works out:
- which sector index it has moved with most over the last 250 days;
- its 250-day beta to each commodity and to USDINR;
- the "spillover": what yesterday's sector and commodity moves implied for the stock, minus what it actually did.

A positive spillover means the stock lagged its drivers. MCX trades until 23:30, so the evening's crude or gold move is known before our open. These inputs join the market's own trend and VIX, the fundamentals score and news sentiment. Each feature uses only data up to the day before the decision; lab rows use the signal day's close. The learned model tests each group (index, sector, commodity, spillover, fundamentals and news) on unseen data. A group stays only if leaving it out makes the forecast worse, in every test block. The Learning page shows which groups each list keeps, and a **Data health** table shows whether news, filings, results, sentiment and market data are actually arriving. These inputs only change P(win), never limits. Commands: `python -m research_private.kite market sync|status`.

**Rolling day-trade scan (every 10 minutes, 09:35–14:30).** The day-trade and short scans run again through the day. They add up to `ROLLING_TOP_N` new stocks per side to today's lists; earlier picks stay. They also look for setups that suit later in the day: a pullback to VWAP in a trending stock, and a new high or low of the day. Each pick is tagged with its time slot (open before 11:00, midday until 13:00, afternoon), and every setup learns separately per slot. Only new picks get the AI review. Same-day picks are scored on 15-minute candles from the pick time onward, so nothing that happened earlier in the day counts. The Autopilot enters a later pick only within 30 minutes of it being made, and uses real money on a midday or afternoon pick only after that slot's own lab test has passed after charges (`intraday_late_midday`, `intraday_late_afternoon` and their short versions). Paper trades every slot. Chartink DT/DS alerts can trigger a scan until 14:30.

Day trade and BTST need that morning's Zerodha login. On holidays they skip themselves. Each list has its own tab and a **Run now** button. Settings: `INTRADAY_TOP_N`, `INTRADAY_MIN_SCORE`.

**Learning from every pick.** Every recommendation is saved as a trade idea, whether you trade it or not. Each evening it's checked against real prices:
- **target hit**;
- **stopped out** (if both the stop and target fall on the same day, it counts as stopped out);
- **time exit** at the end of its holding period (day trade: same day; BTST: next day).

The return and R-multiple then feed back in three ways:
1. Setups gain or lose weight, which changes how future picks are ranked. Risk limits and sizes never change.
2. The AI writes a lesson on each closed pick, and recent lessons go into every new review.
3. Each tab shows a **track record**: win rate, stop-outs, average return and R per list and per setup, plus the latest results. Each listed pick shows its result so far.

**Chartink alerts (webhook).** With Chartink Premium, open a saved scan → Create / Modify alert → paste the **webhook URL** shown on the Recommendations page (`https://<PRIVATE_DOMAIN>/hooks/chartink/<secret>`). Every time the alert fires, its stocks arrive in Kamao, are listed under "Chartink alerts today" and join the scan. Start the scan's name with **DT** (day trade), **DS** (day-trade short), **BTST** or **SW** (swing) to route it. A DS alert joins the day-trade *short* list under that list's rules (weak market only, liquid F&O stocks, not near the upper circuit, no results due); a short alert never counts as support for a long trade, or the other way round. Timing: a DT or DS alert from 09:15 to 14:30, or a BTST alert between 14:30 and 15:20, re-runs that live scan with the alert's stocks added, at most every 5 minutes. In the opening minutes (09:15–09:30) the gap is 45 seconds, and an alert that arrives during a scan queues one more scan instead of being dropped; SW and unprefixed alerts join the next pre-market / after-close scan. Two optional words in the scan name: **top4** keeps only the scan's 4 best stocks by Kamao's own score as its setup (`CHARTINK_TOP_N` sets a default for all scans; 0 = all), and **by0920** ignores that scan's alerts received after 09:20. Example: "DT 3m inside GP top4 by0920" with Chartink's 1- or 3-minute frequency, or "Market open" (one run at 09:20). The Autopilot may enter a Chartink day-trade pick from 09:16 instead of 09:25. Before 09:25, real money also needs the lab's `intraday_open_inside` test (its short twin for DS picks) to pass after charges; until then only paper takes those early entries. That test uses 3-minute candles: the 09:18 bar inside the 09:15 bar, then a close beyond it before 09:27. Each Chartink scan counts as its own setup, so the learning scores every scan on its own results. The secret in the URL is generated by the installer (`CHARTINK_WEBHOOK_SECRET`); a wrong or missing secret returns 404. **Streak** has no webhooks, so the daily Claude-in-Chrome capture reads your saved Streak scanners (and Chartink scans) from your own signed-in Chrome; nothing logs in for you.

**Trade this plan** opens the order ticket with entry, stop and target filled in; you confirm. Settings: `SCAN_*` and `RECO_*` in kamao.env. Command line: `python -m research_private.kite recommend [--no-llm] [--no-sync]`. We don't log in to Chartink or Screener from the server: their scans run here on Zerodha data, and your own lists come in through the page or the browser capture.

**Fundamentals workbook (Research → Data coverage).** *Export stocks that need data* downloads an Excel file of every followed stock with gaps, most important first. Fill it in by hand or with the Claude plugin in `plugin/kamao-fundamentals`, then *Upload filled file*. Each row must add up and link to its document; refused rows are listed with the reason. A Screener screen exported as CSV works in the same box. To package the plugin: `cd plugin/kamao-fundamentals && zip -r ../kamao-fundamentals.plugin .`

**Risk desk (Research → Risk desk).** Shows what each book (index, Dhan, both Autopilot pots, and all real money together) could lose, forecast from daily candles.
- **Bad day:** the average loss on the worst 1 day in 40, at today's volatility. The index limit is 3% (Index settings); an Autopilot pot's limit is its daily loss stop.
- **One bet:** stocks whose moves are about 0.7 correlated or more share one limit: 25% of the index, 40% of a pot.
- **Lock scenario:** the three largest index positions falling 40% while locked may cost at most 8%.
- **Way out:** a position must be sellable in a day at 10% of normal trading.
- Buys are shrunk or blocked until the limits hold; nothing is enlarged and nothing is sold because of them. Real money never goes into a stock whose risk can't be measured. Orders you place by hand aren't limited. The page also shows how often the forecast was wrong in the last year.

**Crowding and trap score.** Asks who is selling to you: repeated upper circuits, a steep run, heavy trading with no news, large net selling in bulk deals, promoters or institutions leaving, rising pledges. 25 or more is a warning, 50 or more keeps a stock out of the lists, the ideas, the index and momentum. The points are judgement, not fitted; every pick saves its score so results can test them. What couldn't be checked is listed.

**Autopilot (admin only, your own account).** A fixed pot (₹50,000 by default) that trades by itself in four styles: swing (2–15 days, CNC), monthly momentum (top-10 by 6-month strength, rebalanced on the first trading day of the month), day trade (MIS, out by 15:15) and buy today, sell tomorrow. It runs every minute from 09:15 to 15:30.
- **Paper always runs**, with the same rules and full Zerodha charges (STT, exchange, stamp, GST, DP), so you can compare.
- **Live is opt-in**: tick *Live trading on* plus the confirmation box. Real orders also need `KITE_ALLOW_ORDERS=1`, trading switched on for your account (and intraday allowed for MIS), and that style's latest **strategy lab** result must be *passed*.
- **Strategy lab** (Saturdays 06:10, or *Run the lab now*): backtests each strategy on ~2 years of Kite candles after charges and slippage. The last 40% of the period is held out; a style passes only with 30+ out-of-sample trades, a positive average and profit factor ≥ 1.15.
- **Luck test:** a strategy must also have at least a 95% chance of a real edge after allowing for how many strategies were ever tried (deflated Sharpe ratio). Trades on overlapping days are averaged first, so one good week isn't counted many times. Each distinct screen you backtest counts as a try. Lab results from before this rule don't unlock real money or trailing stops until the lab runs again. Most strategies should fail it.
- **Sizing:** 0.5% of the pot at risk per trade, capped per stock and by open positions; quarter-Kelly from each style's own results after 20 trades; halved when NIFTY is under its 200-day average or volatility spikes. Stops are moved off round numbers.
- **Limits:** the live slice starts at 10% of the pot and grows 25% → 50% → 100% only after profitable 20-trade runs. A 3% daily loss pauses entries until tomorrow; a 10% drawdown switches live off until you re-arm it. Every entry gets an exchange-side stop (GTT or SL); exits always run.
- **Decision engine:** before any entry, each candidate is weighed on everything Kamao has on that stock: other Kamao lists today, your Chartink alerts and screens (confluence), the forecast's P(up), the AI reviews, each setup's real track record and the NIFTY regime. That gives P(win) after Zerodha charges and the expected value in R. Real money needs P(win) at least 5 points above break-even and EV of +0.10 R or more; paper also takes EV &ge; 0 trades so it keeps learning. Size is quarter-Kelly on that P(win), never above the risk-per-trade limit. Until there is history it uses a cautious prior; once a list has 150 closed ideas a logistic model is trained walk-forward each Saturday and used only if it beats the prior out of sample. The Autopilot page shows every decision with its reasons, plus calibration (predicted vs actual win rate).
- **Intraday shorts:** the 09:25 day-trade scan also makes a **Day-trade shorts** list (breaking yesterday's low, gap down and falling, failed gap up, heavy selling below VWAP), but only on weak days (NIFTY below its 200-day average, or below today's open and yesterday's close), only for very liquid F&O stocks, never within 3% of the upper circuit or with results due. Shorts are intraday only (sell first, buy back by 15:15; India doesn't allow overnight shorts in cash). The Autopilot trades them on paper first, with their own limits per pot: risk per short (0.25% of the pot, never above the pot's risk per trade), max open shorts (1), all shorts at most 20% of the pot and a shorts-only daily stop (1%). Real-money shorts need a separate tick plus live trading on, the `intraday_orb_short` lab test passing after charges, and **Allow short selling** on the account (Family & limits, with a max short order value; it needs intraday on). A stop-loss BUY order goes in as soon as a short fills. Manual trades get the same checks, and selling delivery shares you don't hold is refused.
- Command line: `python -m research_private.kite autopilot [--status]` and `python -m research_private.kite lab`.

No strategy guarantees profit. Most individual intraday traders lose money (SEBI found 7 in 10 did in FY23), which is why live money waits for the lab and the ladder.

**Placing orders.** Every order is two steps: Preview (checks, margin; nothing sent), then one tap on Confirm. If the ticket says *Preview only right now*, it lists why: usually `KITE_ALLOW_ORDERS=1` isn't in effect (set it once in `/opt/kamao/kamao.env`, then `sudo kamao-update`; the update now stops if a setting appears twice or two settings share a line, and prints the order switches it applied) or the account's **Trading enabled** box is off. The stop-loss goes in once the order has filled (checked straight away, then every minute), so an unfilled limit order can never leave a stop that sells shares you don't hold. Intraday orders are accepted only in market hours.

**Dhan.** Link your Dhan account under Family & limits (client ID + API key + secret; on Dhan Web set the redirect URL to `https://app.<domain>/dhan/callback` and whitelist the server's static IP). Log in to Dhan once a day from Home (Dhan's own page; tokens last 24 hours). Place order lets you pick Zerodha or Dhan; Dhan orders are checked against Zerodha's live quotes (so keep Zerodha logged in too), with the stop placed as a Dhan Forever order (delivery) or SL order (intraday). The Autopilot gets a separate **Dhan pot** with its own size, limits and live switch. Real Dhan orders also need `DHAN_ALLOW_ORDERS=1`. Dhan's trading API is free; Kamao doesn't use the paid data API.

**Screeners.** Build Chartink-style screens on Zerodha daily data: pick from presets (volume breakout, near 52-week high, pullback to 20 EMA, oversold in uptrend, golden cross, RSI momentum turn) or combine up to five conditions (field, comparison, field × multiple or a number). Active screens join every scan, and **Backtest** shows how the screen's signals did after costs.

**Every trading morning:** each person opens the app and taps "Log in to Zerodha" (manual login, required by the exchange; the session ends at 06:00 IST).

**Trading flow:** Ticket → **Preview** (risk checks, Zerodha margin calculation, no order sent) → **Confirm** within 90 seconds → order placed, plus a stop-loss (a GTT for delivery, an SL order for intraday). Every attempt goes in the order log. Risk checks:
- max order value;
- max orders per day;
- max position % of the account;
- circuit band;
- stop-loss on the correct side of the entry;
- intraday only if enabled;
- market orders only during market hours (with market protection).

Position size comes from the risk per trade you set.

**Forecasts** (`/research`, admin only unless `SHARE_RESEARCH_WITH_FAMILY=1`): for each stock and for 5 and 20 days you get:
- P(up), P(down) and P(beat NIFTY);
- the expected % move with an 80% range.

Inputs are price and volume, trend, relative strength, decayed news and filing sentiment, and point-in-time corporate events. The probabilities are calibrated on walk-forward folds, and the ranges are widened until about 80% of past outcomes fall inside. The validation table sits next to every forecast.

**AI models:** Anthropic, Gemini and OpenAI can each be switched in `.env.private`. Uses:
- **Sentiment:** `SENTIMENT_PROVIDER` scores news headlines and filing digests per company. Model-invented tickers are discarded.
- **Second opinions:** `OVERLAY_PROVIDERS` give their own P(up) and a rationale for the strongest signals and your watchlist.

LLMs can't be back-tested honestly (they've read the future of past dates), so every view is logged and scored **live**. A model gets blend weight only after 60+ matured forecasts with a better Brier score than the quant model.

**Schedule (IST, weekdays):**
| Time | Job |
|---|---|
| 09:10–15:35 | Live prices and alerts |
| 09:15–15:30 | Autopilot, every minute (Saturday 06:10: strategy lab) |
| 16:15 | Market data and portfolio sync |
| hourly at :20 | Sentiment |
| 18:40 | Claude-in-Chrome capture of your logged-in sites (runs on your computer) |
| 19:30 | Forecasts and the scoreboard update |

**Holdings review** (`/review`): every holding gets a score from 0 to 100: 40% fundamentals (the Screener composite, or the daily capture's ratios), 35% technicals (trend vs the 50- and 200-day averages, 6-month strength vs NIFTY, RSI, drawdown, volatility) and 25% the 20-day forecast. It then gets **HOLD / REVIEW / SELL** with the reasons listed. SELL needs a hard trigger:
- weak fundamentals and a weak trend together;
- P(up) under 40% while below the 200-day average, with negative news;
- an auditor or pledge filing.

Positions over 20% of the portfolio are flagged for concentration.

**Trade-ideas bot** (`/ideas`): after the 19:30 run it proposes up to 8 ideas, each with:
- probability;
- expected move;
- entry, stop and target (reward:risk at least 1.5);
- a suggested size from your risk per trade.

**You choose which and how much.** Confirming a buy also places a GTT that sells automatically at the target or the stop. If Zerodha rejects the GTT (for example, shares not yet in demat), it's retried at 09:20.

**Learning** (`/learning`): every idea, traded or skipped, is followed to its target, stop or the 20-day time exit, and scored in R-multiples (return ÷ risk). From those scores:
- Strategies that earn R gain weight and losing ones lose it, by at most ±25% per step, within 0.25× to 4×.
- The probability threshold is re-chosen from realised results.
- An AI post-mortem is written for each closed idea and fed into future AI views.

Learning never touches your limits, sizes or the confirm step.

**Daily browser capture:** a scheduled Claude session uses your Chrome (your own Screener and other logins) to collect key ratios for your watchlist, your saved screens' results and tomorrow's events. It saves `Kamao/browser-captures/YYYY-MM-DD.json` to Google Drive. Sync that folder to the VM with `rclone sync gdrive:Kamao/browser-captures /var/lib/docker/volumes/kamao_privatedata/_data/browser_captures`. Screener's terms limit automated use, so the capture is kept small (one visit per page, your watchlist only) and stays in your private research.

**CLI:** `python -m research_private.kite create-admin | login | status | sync-history | snapshot | stream | daily | research [--no-llm] | serve | schedule`
