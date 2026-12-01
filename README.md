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
    fundamentals.py      financials from exchange XBRL results
    flows.py             bulk/block deals (stored; shown publicly only after a data licence)
  web/                   FastAPI site: home, company dossier, calendar, news, signup/login,
                         account (watchlist, consent, export, delete), privacy notice, admin
  cli.py                 run any agent, or `schedule` for the worker
research_private/        your stockagent (Kite, Graham/Piotroski/Buffett, prediction): never exposed
tests/test_e2e.py        agents -> DB -> site, signup, CSRF, DPDP flows, advice-wording linter
```

## Deploy on the Linode VM
```bash
# Ubuntu 24.04, 4 vCPU / 8 GB. Point your domain's A record at the VM first.
curl -fsSL https://get.docker.com | sh
git clone <your repo> /opt/invplat && cd /opt/invplat
cp .env.example .env && nano .env          # DOMAIN, passwords, SECRET_KEY, ANTHROPIC_API_KEY
docker compose up -d --build
docker compose exec web python -m invplat.cli companies      # first load
docker compose exec web python -m invplat.cli filings --days 30
docker compose exec web python -m invplat.cli news
# sign up on the site, then:
docker compose exec web python -m invplat.cli make-admin you@yourdomain.in
# next sign-in: scan the QR code with an authenticator app (two-step verification is mandatory for admins)
crontab -e   # 15 2 * * * /opt/invplat/ops/backup.sh
```
The `worker` container then runs everything on schedule (IST): filings every 15 min, news every 10 min, digests twice an hour, company master and deals daily. Caddy handles HTTPS automatically.

Firewall: `ufw allow 22,80,443/tcp && ufw enable`. Postgres is not exposed outside Docker.

## Admin sign-in (MFA)
Admins sign in with a password plus a 6-digit code from an authenticator app (TOTP). On first sign-in after `make-admin`, you're taken to setup: scan the QR code and save the 10 one-time recovery codes. `/admin` asks for a fresh code every 12 hours (`ADMIN_MFA_MAX_AGE_H`). If you lose your phone, use a recovery code. If those are gone too, run `docker compose exec web python -m invplat.cli reset-mfa you@yourdomain.in` on the VM. Regular users can turn MFA on from their account page. See `SECURITY.md` for the security review.

## Data sources: what to check on day one
* **Exchange endpoints change without notice, and the exchanges may block bots.** Watch `/admin` (agent health). If `filings` shows errors, drop exports into `data/inbox/announcements_*.json|csv`, or plug in a licensed feed in `VendorSource` (filings.py). For production, the licensed feed is the right answer.
* **BSE company list:** download it from bseindia.com and save it as `data/inbox/bse_scrips.csv`.
* **XBRL results:** save them to `data/inbox/xbrl/`. The next step is auto-download from results filings.
* **News feeds:** edit `FEEDS` in news.py or set `NEWS_FEEDS` in `.env`.

## Compliance switches (default OFF)
`SHOW_PRICES` turns on once a data vendor licence is signed. `SHOW_RESEARCH_VERDICTS` turns on after SEBI RA registration. The test suite fails if advice words ("buy", "target price", "undervalued", ...) appear in any template.

## Local dev
```bash
pip install -r requirements.txt
python -m pytest -q tests
uvicorn invplat.web.app:app --reload     # SQLite in data/dev.db
```

## Kite Connect: private research (personal use only)
Zerodha doesn't allow Kite data to be shown to anyone else, so this runs as a separate private service. It has its own database, listens on the VM's `127.0.0.1` only, and the public site can't reach it (a test enforces this).

**One-time setup**
1. Subscribe to the **paid** Kite Connect plan (₹500/month): it includes live WebSocket prices and historical candles. The free Personal plan has no market data.
2. In the Kite developer console, set the redirect URL to `http://127.0.0.1:8765/kite/callback`.
3. `cp .env.private.example .env.private` and fill in the API key and secret, a generated `KITE_TOKEN_KEY` and a dashboard password.
4. `docker compose up -d --build research research-scheduler`

**Every trading morning (about 30 seconds)**
```bash
ssh -L 8765:127.0.0.1:8765 you@your-vm      # from your laptop
# open http://127.0.0.1:8765 -> "Log in to Zerodha" -> Zerodha login + TOTP -> back on the dashboard
```
Exchange rules require this manual login once a day; the session expires at 06:00 IST. Once you've logged in, the scheduler streams live prices for your watchlist and holdings from 09:10 to 15:35. At 16:15 it syncs instruments, candles and a portfolio snapshot.

**What you get:** holdings with P&L, portfolio weights and the value score (from Screener exports in `inbox/`); a live watchlist with price alerts (`private_data/alerts.json`); and the walk-forward model ranking at `/predictions`.

**CLI:** `python -m research_private.kite login | status | sync-instruments | sync-history TCS INFY | snapshot | stream | daily`

**Read-only by default.** Order methods are blocked. Placing API orders also needs your static IP registered on the Kite developer console (SEBI/NSE rule since 1 April 2026).
