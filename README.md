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
crontab -e   # 15 2 * * * /opt/invplat/ops/backup.sh
```
The `worker` container then runs everything on schedule (IST): filings every 15 min, news every 10 min, digests twice an hour, company master and deals daily. Caddy handles HTTPS automatically.

Firewall: `ufw allow 22,80,443/tcp && ufw enable`. Postgres is not exposed outside Docker.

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
