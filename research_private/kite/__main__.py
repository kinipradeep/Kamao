"""Kite CLI (private).

  python -m research_private.kite login             # prints login URL; paste request_token back
  python -m research_private.kite status
  python -m research_private.kite sync-instruments
  python -m research_private.kite sync-history [SYMBOLS...] [--interval day]
  python -m research_private.kite snapshot          # holdings / positions / margins
  python -m research_private.kite stream            # live prices + alerts for watchlist + holdings
  python -m research_private.kite daily             # instruments + history + snapshot (scheduler job)
  python -m research_private.kite serve             # private app (127.0.0.1:8765 locally; https://PRIVATE_DOMAIN in prod)
  python -m research_private.kite schedule          # stream in market hours + 16:15 sync + 16:45 scan
  python -m research_private.kite recommend [--mode swing|intraday|btst] [--no-llm] [--no-sync]
  python -m research_private.kite autopilot [--status]  # one Autopilot pass (every minute in market hours by itself)
  python -m research_private.kite lab                # backtest the Autopilot's strategies (Saturdays 06:10 by itself)
  python -m research_private.kite purge [--dry-run]   # delete old private data (weekly by itself, Sunday 03:40)
  python -m research_private.kite logout
Root / break-glass (run on the server; see deploy/breakglass.sh):
  python -m research_private.kite breakglass on [--minutes 60] | off | status
  python -m research_private.kite reset-mfa USERNAME          # lost phone
  python -m research_private.kite reset-password USERNAME     # temporary password, must be replaced
  python -m research_private.kite emergency-stop [--reason TEXT]
  python -m research_private.kite audit [--limit 30]
"""
import argparse
import logging
import os
import sys
from urllib.parse import parse_qs, urlparse
from . import auth, settings, sync
from .client import get_client, raw_client


def cli_login():
    print("1. Open this URL and log in to Zerodha:\n\n   " + auth.login_url() + "\n")
    print("2. After login you'll land on your redirect URL. Paste the full URL (or just request_token):")
    raw = input("> ").strip()
    rt = parse_qs(urlparse(raw).query).get("request_token", [raw])[0]
    info = auth.complete_login(rt)
    print(f"Logged in as {info['user_id']}; session valid until {info['expires_at']:%d %b %H:%M} (06:00 IST).")


def universe() -> list[str]:
    from ..agent import universe as research_universe
    syms = set(settings.WATCHLIST) | set(research_universe())
    hold = sync.holdings_frame()
    if not hold.empty:
        syms |= set(hold.loc[hold["exchange"] == "NSE", "tradingsymbol"])
    try:
        from ..browser_capture import screen_symbols
        syms |= screen_symbols()                 # stocks from your saved screens (daily browser capture)
    except Exception:
        pass
    return sorted(syms)


def daily(account_id: int | None = None):
    """Market data (instruments, candles) via the admin's session + that account's portfolio snapshot."""
    kite = get_client(account_id)
    n_inst = sync.sync_instruments(kite)
    snap = sync.snapshot_portfolio(kite, account_id)
    added = 0
    for s in universe() + [settings.BENCHMARK]:
        try:
            added += sync.sync_history(kite, s, "day")
        except Exception as e:
            logging.warning("history %s: %s", s, e)
    logging.info("instruments=%s snapshot=%s new_candles=%s", n_inst, snap, added)


def schedule():
    """Weekdays IST: live stream 09:10-15:35 and the after-market sync at 16:15 — each only if
    you've logged in that morning (login stays manual, as the exchange requires)."""
    import threading
    from apscheduler.schedulers.blocking import BlockingScheduler
    from kiteconnect import KiteTicker  # noqa: F401  (fail fast if the library is missing)
    state = {"ticker": None}

    def start_stream():
        if not auth.status()["logged_in"]:
            logging.warning("not logged in to Kite today; live stream skipped")
            return
        from .ticker import stream
        t = threading.Thread(target=stream, args=(universe(),), daemon=True)
        t.start()
        state["ticker"] = t

    def after_market():
        if auth.status()["logged_in"]:
            daily()
        else:
            logging.warning("not logged in to Kite today; after-market sync skipped")

    sch = BlockingScheduler(timezone="Asia/Kolkata")
    sch.add_job(start_stream, "cron", day_of_week="mon-fri", hour=9, minute=10)
    sch.add_job(lambda: os._exit(0), "cron", day_of_week="mon-fri", hour=15, minute=36)  # restart clears ticker
    sch.add_job(after_market, "cron", day_of_week="mon-fri", hour=16, minute=15)

    def sentiment_job():
        from ..sentiment import run as score
        logging.info("sentiment: %s new scores", score(hours=6))

    def research_job():
        from ..browser_capture import run as import_captures
        from ..daily import run as research
        import_captures()                       # the 18:40 browser capture, synced from Drive
        out = research(use_llm=True, sync_prices=auth.status()["logged_in"])
        logging.info("research: %d predictions as of %s", len(out["predictions"]), out["as_of"])

    def exits_job():
        from ..bot import ensure_exits
        logging.info("exits: %s", ensure_exits())

    sch.add_job(sentiment_job, "cron", minute=20, hour="7-22")
    sch.add_job(exits_job, "cron", day_of_week="mon-fri", hour=9, minute=20)
    sch.add_job(research_job, "cron", day_of_week="mon-fri", hour=19, minute=30)

    def recommend_job():
        from ..recommend import run as recommend
        out = recommend(use_llm=True, sync=auth.status()["logged_in"])
        logging.info("recommend: scanned %s, %s candidates; short %s; long %s", out["scanned"], out["candidates"],
                     out["short"], out["long"])

    sch.add_job(recommend_job, "cron", day_of_week="mon-fri", hour=16, minute=45)     # after close
    sch.add_job(recommend_job, "cron", day_of_week="mon-fri", hour=8, minute=20)      # pre-market

    def live_job(mode):
        if not auth.status()["logged_in"]:
            logging.warning("not logged in to Kite today; %s scan skipped (log in before 09:25)", mode)
            return
        from ..intraday import MarketClosed, run as live_scan
        try:
            logging.info("%s scan: %s", mode, live_scan(mode))
        except MarketClosed as e:
            logging.info("%s scan skipped: %s", mode, e)

    sch.add_job(live_job, "cron", args=["intraday"], day_of_week="mon-fri", hour=9, minute=25)   # day trade
    sch.add_job(live_job, "cron", args=["btst"], day_of_week="mon-fri", hour=15, minute=0)       # buy today, sell tomorrow

    def rolling_job():
        """Every 10 minutes 09:35-14:25: the day-trade scan again (adds new picks, later-day setups per slot)."""
        import datetime as _dt
        now = _dt.datetime.now(_dt.timezone(_dt.timedelta(hours=5, minutes=30)))
        if now.time() < _dt.time(9, 35) or not auth.status()["logged_in"]:
            return
        from ..intraday import MarketClosed, run as live_scan
        try:
            out = live_scan("intraday", rolling=True)
            if out["picks"] or out.get("shorts"):
                logging.info("rolling scan: %s", out)
        except MarketClosed as e:
            logging.info("rolling scan skipped: %s", e)
        except Exception:
            logging.exception("rolling scan failed")

    sch.add_job(rolling_job, "cron", day_of_week="mon-fri", hour="9-14", minute="5-55/10", max_instances=1,
                coalesce=True)

    def purge_job():
        from ..housekeeping import run as purge
        purge()

    sch.add_job(purge_job, "cron", day_of_week="sun", hour=3, minute=40)                       # old data clean-up

    def autopilot_job():
        from ..autopilot import cycle
        try:
            r = cycle()
            if r["entries"] or r["exits"] or [n for n in r["notes"] if n != "market closed"]:
                logging.info("autopilot %s", r)
        except Exception:
            logging.exception("autopilot cycle failed")

    def stops_job():
        from ..trading import attach_pending_stops, trail_manual
        try:
            done = attach_pending_stops()
            if done:
                logging.info("stop-losses placed after fill: %s", done)
        except Exception:
            logging.exception("pending stop-losses failed")
        try:
            moved = trail_manual()
            if moved:
                logging.info("trailing stops moved: %s", moved)
        except Exception:
            logging.exception("trailing stops failed")

    def market_job():
        """Indices, VIX, sectors, MCX commodities and USDINR for the market context (needs today's login)."""
        try:
            if not auth.status()["logged_in"]:
                return
            from ..market import sync as market_sync
            out = market_sync(get_client())
            logging.info("market context: %s", {k: v for k, v in out.items() if v})
        except Exception:
            logging.exception("market context sync failed")

    sch.add_job(market_job, "cron", day_of_week="mon-fri", hour=16, minute=5)          # after the close

    def lab_job():
        from ..lab import run as lab_run
        try:
            kite = get_client() if auth.status()["logged_in"] else None
        except Exception:
            kite = None
        market_job()
        try:
            logging.info("lab: %s", {k: v["passed"] for k, v in lab_run(kite=kite).items()})
        except Exception:
            logging.exception("lab failed")
        try:
            from ..decide import refit_all
            logging.info("decision models: %s", {g: m.get("note") for g, m in refit_all().items()})
        except Exception:
            logging.exception("decision model refit failed")
        try:                                           # rebuild the historical rows, then retrain the weights files
            from .. import learn_ml
            logging.info("ml lab rows: %s", learn_ml.refresh_lab())
            ml_job()
        except Exception:
            logging.exception("ml refresh failed")

    def ml_job():
        """Retrain Kamao's own models on everything closed so far; promote / demote by unseen live results."""
        from .. import learn_ml
        out = learn_ml.nightly()
        logging.info("ml: %s", {g: (r.get("train", {}).get("why") or r.get("train", {}).get("note") or r.get("error"))
                                for g, r in out.items()})

    sch.add_job(ml_job, "cron", day_of_week="mon-fri", hour=17, minute=30)            # after the 16:45 scoring

    # every minute 09:15-15:30 (exits, limits, entries in each style's window); max_instances=1 so passes never overlap
    sch.add_job(autopilot_job, "cron", day_of_week="mon-fri", hour="9-15", minute="*", max_instances=1, coalesce=True)
    sch.add_job(lab_job, "cron", day_of_week="sat", hour=6, minute=10)                         # weekly backtests
    # manual orders: place the stop-loss once the entry has filled
    sch.add_job(stops_job, "cron", day_of_week="mon-fri", hour="9-15", minute="*", max_instances=1, coalesce=True)

    def index_job():
        """Kamao Index after the close: benchmarks, today's scores, the monthly rebuild on the month's last trading
        day, otherwise the daily exit / profit-booking check (a proposal only if something changes), then the
        paper book is valued. Real orders only after the owner confirms a basket."""
        import datetime as dt
        from .. import kindex
        today = dt.datetime.now(kindex.IST).date()
        try:
            if auth.status()["logged_in"]:
                kindex.sync_benchmarks(get_client())
            if kindex.latest_rebalance() is not None:
                r = kindex.propose("monthly" if kindex.is_month_end(today) else "daily")
                logging.info("index: %s", f"{r.kind} proposal {r.id}" if r else "no exits or profit booking today")
                logging.info("index nav: %s", kindex.update_nav(today))
        except Exception:
            logging.exception("index job failed")

    def index_orders_job():
        """Work confirmed baskets in blocks: place due blocks, settle fills, cancel what's left at 15:20."""
        from .. import kindex
        try:
            out = kindex.execute_due()
            if any(out.values()):
                logging.info("index blocks: %s", out)
        except Exception:
            logging.exception("index blocks failed")

    def index_weekly():
        """Saturday: three years of daily candles for the index universe, then the backtest."""
        from .. import kindex
        try:
            if auth.status()["logged_in"]:
                logging.info("index backfill: %s candles", kindex.backfill(get_client(), kindex.universe()))
            res = kindex.run_backtest()
            logging.info("index backtest: %s", {k: v.get("cagr") for k, v in res.items() if isinstance(v, dict)})
        except Exception:
            logging.exception("index backtest failed")

    def ir_job():
        """Nightly: read the investor pages of the next companies that are due, then record the day's coverage."""
        from .. import coverage, ir_reader
        try:
            logging.info("company sites: %s", ir_reader.run(limit=12))
        except Exception:
            logging.exception("company-site run failed")
        try:
            logging.info("coverage: %s", coverage.snapshot())
        except Exception:
            logging.exception("coverage snapshot failed")

    sch.add_job(ir_job, "cron", hour=22, minute=30, max_instances=1, coalesce=True)
    sch.add_job(index_job, "cron", day_of_week="mon-fri", hour=16, minute=30)
    sch.add_job(index_orders_job, "cron", day_of_week="mon-fri", hour="9-15", minute="*", max_instances=1, coalesce=True)
    sch.add_job(index_weekly, "cron", day_of_week="sat", hour=8, minute=10)
    logging.info("private scheduler started")
    sch.start()


def root_command(a) -> int:
    """Server-side recovery. Whoever can run this has root on the VM, which is the trust anchor; every
    action is written to the private app's activity log as 'root (server CLI)'."""
    from .. import accounts
    try:
        if a.cmd == "breakglass":
            if a.action == "on":
                pw = accounts.activate_breakglass(a.minutes)
                print(f"Break-glass ON for {a.minutes} minutes.\n"
                      f"  username: {accounts.BREAKGLASS_USER}\n  password: {pw}   (shown once, not stored)\n"
                      "Sign in to the private app; you'll set up a fresh authenticator. It can reset the admin's or\n"
                      "family's authenticator/password and stop all trading. It cannot trade or see research.\n"
                      "End early with: kamao-breakglass off")
            elif a.action == "off":
                print("Break-glass OFF" if accounts.deactivate_breakglass() else "Break-glass was already off")
            else:
                u = accounts.find_user(accounts.BREAKGLASS_USER)
                on = bool(u and accounts.usable(u))
                print(f"Break-glass is {'ON until ' + format(accounts._aware(u.expires_at), '%Y-%m-%d %H:%M') + ' UTC' if on else 'OFF'}")
        elif a.cmd in ("reset-mfa", "reset-password"):
            u = accounts.find_user(a.username)
            if not u:
                print(f"No such user: {a.username}", file=sys.stderr)
                return 2
            if a.cmd == "reset-mfa":
                accounts.reset_mfa(u.id)
                print(f"Authenticator removed for {u.username}; they set up a new one at next sign-in.")
            else:
                print(f"Temporary password for {u.username}: {accounts.set_temp_password(u.id)}\n"
                      "(shown once; they must replace it after signing in)")
        elif a.cmd == "emergency-stop":
            print(f"Trading switched off on {accounts.emergency_stop(None, a.reason)} account(s).")
        elif a.cmd == "audit":
            for e in accounts.recent_audit(a.limit):
                print(f"{accounts._aware(e.at):%Y-%m-%d %H:%M} UTC  {e.actor:<20} {e.action:<18} {e.detail or ''}")
    except accounts.NotAllowed as e:
        print(f"Refused: {e}", file=sys.stderr)
        return 1
    return 0


def main(argv=None):
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    ap = argparse.ArgumentParser(prog="research_private.kite")
    sub = ap.add_subparsers(dest="cmd", required=True)
    for c in ("login", "status", "sync-instruments", "snapshot", "stream", "daily", "serve", "logout", "schedule"):
        sub.add_parser(c)
    p = sub.add_parser("create-admin")
    p.add_argument("username")
    p.add_argument("--password-stdin", action="store_true", help="read the password from stdin (installer)")
    p = sub.add_parser("set-admin", help="set the admin's username + password (root; password on stdin)")
    p.add_argument("username")
    p = sub.add_parser("breakglass")
    p.add_argument("action", choices=["on", "off", "status"])
    p.add_argument("--minutes", type=int, default=60)
    for c in ("reset-mfa", "reset-password"):
        p = sub.add_parser(c)
        p.add_argument("username")
    p = sub.add_parser("emergency-stop")
    p.add_argument("--reason", default="")
    p = sub.add_parser("audit")
    p.add_argument("--limit", type=int, default=30)
    p = sub.add_parser("purge", help="delete old private data (see research_private/housekeeping.py)")
    p.add_argument("--dry-run", action="store_true", help="only count what would be deleted")
    p = sub.add_parser("autopilot", help="run one Autopilot pass now (exits, limits, entries)")
    p.add_argument("--status", action="store_true", help="only print the P&L summary")
    p = sub.add_parser("ir", help="read companies' own investor pages for fundamentals")
    p.add_argument("symbols", nargs="*")
    p.add_argument("--limit", type=int, default=12)
    sub.add_parser("lab", help="backtest the Autopilot strategies after charges and record pass/fail")
    p = sub.add_parser("market", help="market context (indices, VIX, sectors, commodities, USDINR): sync | status")
    p.add_argument("action", choices=["sync", "status"])
    p = sub.add_parser("ml", help="Kamao's own learned models: status | train | export")
    p.add_argument("action", choices=["status", "train", "export", "lab-rows"])
    p.add_argument("--group", choices=["swing", "intraday", "btst", "ishort"])
    p.add_argument("--out", help="CSV path for export")
    p = sub.add_parser("recommend")
    p.add_argument("--mode", choices=["swing", "intraday", "btst"], default="swing",
                   help="swing = short + long term (pre-market/evening); intraday = day trade; btst = buy today, sell tomorrow")
    p.add_argument("--no-llm", action="store_true")
    p.add_argument("--no-sync", action="store_true", help="use stored candles only")
    p = sub.add_parser("research")
    p.add_argument("--no-llm", action="store_true")
    p = sub.add_parser("sync-history")
    p.add_argument("symbols", nargs="*")
    p.add_argument("--interval", default="day", choices=list(sync.MAX_DAYS))
    a = ap.parse_args(argv)
    if a.cmd == "set-admin":
        from ..accounts import NotAllowed, set_admin
        pw = sys.stdin.readline().rstrip("\n")
        try:
            created = set_admin(a.username, pw)
        except NotAllowed as e:
            print(f"Refused: {e}", file=sys.stderr)
            sys.exit(1)
        print(f"Private app admin '{a.username.lower()}' {'created' if created else 'updated'}; other sessions signed out.")
        return
    if a.cmd == "create-admin":
        import getpass
        from ..accounts import create_user
        if a.password_stdin:
            pw, generated = sys.stdin.readline().strip(), True
        else:
            pw, generated = os.environ.pop("KAMAO_ADMIN_PASSWORD", "") or getpass.getpass("Password (12+ chars): "), False
        create_user(a.username, pw, "admin", display_name=a.username, must_change=generated)
        print(f"Admin created. Sign in at {settings.PRIVATE_PUBLIC_URL or 'http://127.0.0.1:8765'} and scan the "
              "authenticator QR code."
              + (" You'll then choose your own password." if generated else ""))
    elif a.cmd in ("breakglass", "reset-mfa", "reset-password", "emergency-stop", "audit"):
        sys.exit(root_command(a))
    elif a.cmd == "research":
        from ..daily import run
        out = run(use_llm=not a.no_llm)
        print(f"{len(out['predictions'])} predictions as of {out['as_of']}")
    elif a.cmd == "login":
        cli_login()
    elif a.cmd == "status":
        print(auth.status())
    elif a.cmd == "sync-instruments":
        print(sync.sync_instruments(get_client()), "instruments")
    elif a.cmd == "sync-history":
        kite = get_client()
        for s in a.symbols or universe() + [settings.BENCHMARK]:
            print(s, sync.sync_history(kite, s, a.interval), "new candles")
    elif a.cmd == "snapshot":
        print(sync.snapshot_portfolio(get_client()))
    elif a.cmd == "stream":
        from .ticker import stream
        stream(universe())
    elif a.cmd == "daily":
        daily()
    elif a.cmd == "serve":
        import uvicorn
        from .server import app
        uvicorn.run(app, host=settings.PRIVATE_HOST, port=settings.PRIVATE_PORT, proxy_headers=False,
                    server_header=False)          # X-Forwarded-For is handled (and checked) by the app
    elif a.cmd == "purge":
        from ..housekeeping import run as purge
        out = purge(dry_run=a.dry_run)
        print(("Would delete" if a.dry_run else "Deleted") + ": " +
              (", ".join(f"{k} {v}" for k, v in out.items() if v) or "nothing (all data is within its retention period)"))
    elif a.cmd == "autopilot":
        from .. import autopilot
        if not a.status:
            print(autopilot.cycle())
        sm = autopilot.summary()
        for mode in ("paper", "live") + (("dhan",) if "dhan" in sm else ()):
            m = sm[mode]
            print(f"{mode}: {m['trades']} closed trades, P&L Rs {m['pnl']:,.0f} (today {m['today']:,.0f}), "
                  f"{len(m['open'])} open, capital Rs {m['capital']:,.0f}")
    elif a.cmd == "ir":
        from .. import coverage, ir_reader
        out = ir_reader.run([x.upper() for x in a.symbols] or None, limit=a.limit)
        print(out.get("note") or "\n".join(f"{x['symbol']:14} {x['status']:16} {x['docs']} document(s)" for x in out["read"]))
        t = coverage.snapshot()
        print(f"Complete data: {t['complete']} of {t['n']} ({t['pct']}%); agrees with NSE: {t['agree_pct']}% of {t['compared']} figures")
    elif a.cmd == "lab":
        from ..lab import run as lab_run
        try:
            kite = get_client()
        except Exception:
            kite = None
        for name, r in lab_run(kite=kite).items():
            o = r["metrics"].get("out_of_sample", {})
            print(f"{name:<20} {'PASSED' if r['passed'] else 'not passed':<11} {o}")
        from ..decide import refit_all
        for g, m in refit_all().items():
            print(f"decision model {g:<9} {m.get('note')}  (closed ideas: {m.get('n')}, Brier: {m.get('brier', '-')})")
    elif a.cmd == "market":
        from .. import market
        if a.action == "sync":
            print(market.sync(get_client()))
        for name, st in market.status().items():
            print(f"{name:20s} {st['days']:5d} days, last {st['last']}")
        for h in market.health():
            print(f"{'ok  ' if h['ok'] else 'LATE'} {h['feed']:28s} 24h {h.get('day')}  7d {h.get('week')}  last {h.get('last')}")
            if h.get("why"):
                print(f"     {h['why']}")
    elif a.cmd == "ml":
        from .. import learn_ml
        groups = [a.group] if a.group else list(learn_ml.GROUPS)
        if a.action == "lab-rows":
            print(learn_ml.refresh_lab())
        elif a.action == "export":
            for g in groups:
                path = a.out or f"kamao-ml-{g}.csv"
                print(f"{g}: {learn_ml.export(g, path)} rows -> {path}")
        elif a.action == "train":
            for g in groups:
                r = learn_ml.train(g)
                print(f"{g:<9} {r.get('why') or r.get('note')}  (rows {r.get('n')}, live {r.get('n_live')})")
        else:
            for g, st in learn_ml.status().items():
                print(f"{g:<9} " + ("; ".join(f"{k}: {v.get('file')} ({v.get('why') or ''})" for k, v in st.items())
                                    or "no model yet"))
    elif a.cmd == "recommend" and a.mode != "swing":
        from ..intraday import run as live_scan
        out = live_scan(a.mode, use_llm=not a.no_llm)
        print(f"{a.mode} at {out['at']} IST: scanned {out['scanned']} stocks; picks: {', '.join(out['picks']) or 'none'}")
    elif a.cmd == "recommend":
        from ..recommend import run as recommend
        out = recommend(use_llm=not a.no_llm, sync=not a.no_sync)
        print(f"Scanned {out['scanned']} stocks, {out['candidates']} candidates.\n"
              f"Short term: {', '.join(out['short']) or 'none'}\nLong term:  {', '.join(out['long']) or 'none'}\n"
              "Details: Recommendations page in the private app.")
    elif a.cmd == "schedule":
        schedule()
    elif a.cmd == "logout":
        auth.logout()
        print("logged out")
    _ = raw_client  # noqa: keep import for tests that monkeypatch


if __name__ == "__main__":
    main()
