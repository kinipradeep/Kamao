"""Kite CLI (private).

  python -m research_private.kite login             # prints login URL; paste request_token back
  python -m research_private.kite status
  python -m research_private.kite sync-instruments
  python -m research_private.kite sync-history [SYMBOLS...] [--interval day]
  python -m research_private.kite snapshot          # holdings / positions / margins
  python -m research_private.kite stream            # live prices + alerts for watchlist + holdings
  python -m research_private.kite daily             # instruments + history + snapshot (scheduler job)
  python -m research_private.kite serve             # private dashboard on 127.0.0.1:8765
  python -m research_private.kite schedule          # stream in market hours + 16:15 sync (if logged in)
  python -m research_private.kite logout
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
    logging.info("private scheduler started")
    sch.start()


def main(argv=None):
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    ap = argparse.ArgumentParser(prog="research_private.kite")
    sub = ap.add_subparsers(dest="cmd", required=True)
    for c in ("login", "status", "sync-instruments", "snapshot", "stream", "daily", "serve", "logout", "schedule"):
        sub.add_parser(c)
    p = sub.add_parser("create-admin")
    p.add_argument("username")
    p.add_argument("--password-stdin", action="store_true", help="read the password from stdin (installer)")
    p = sub.add_parser("research")
    p.add_argument("--no-llm", action="store_true")
    p = sub.add_parser("sync-history")
    p.add_argument("symbols", nargs="*")
    p.add_argument("--interval", default="day", choices=list(sync.MAX_DAYS))
    a = ap.parse_args(argv)
    if a.cmd == "create-admin":
        import getpass
        from ..accounts import create_user
        if a.password_stdin:
            pw, generated = sys.stdin.readline().strip(), True
        else:
            pw, generated = os.environ.pop("KAMAO_ADMIN_PASSWORD", "") or getpass.getpass("Password (12+ chars): "), False
        create_user(a.username, pw, "admin", display_name=a.username, must_change=generated)
        print("Admin created. Sign in at http://127.0.0.1:8765 and scan the authenticator QR code."
              + (" You'll then choose your own password." if generated else ""))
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
        uvicorn.run(app, host=settings.PRIVATE_HOST, port=settings.PRIVATE_PORT)
    elif a.cmd == "schedule":
        schedule()
    elif a.cmd == "logout":
        auth.logout()
        print("logged out")
    _ = raw_client  # noqa: keep import for tests that monkeypatch


if __name__ == "__main__":
    main()
