import os
from pathlib import Path

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

ROOT = Path(__file__).resolve().parent.parent
DATA = Path(os.getenv("DATA_DIR", ROOT / "data"))
PDF_DIR = DATA / "pdfs"
INBOX = DATA / "inbox"
for p in (DATA, PDF_DIR, INBOX):
    p.mkdir(parents=True, exist_ok=True)

DATABASE_URL = os.getenv("DATABASE_URL", f"sqlite:///{DATA / 'dev.db'}")
SECRET_KEY = os.getenv("SECRET_KEY", "dev-only-change-me")
SITE_NAME = os.getenv("SITE_NAME", "FilingLens")          # placeholder brand
ANTHROPIC_API_KEY = os.getenv("ANTHROPIC_API_KEY", "")
DIGEST_MODEL = os.getenv("DIGEST_MODEL", "claude-haiku-5-5")
CONTACT_EMAIL = os.getenv("CONTACT_EMAIL", "grievance@example.com")

# Polite fetching: one request per host every N seconds, identify ourselves.
FETCH_MIN_INTERVAL = float(os.getenv("FETCH_MIN_INTERVAL", "3"))
USER_AGENT = os.getenv("USER_AGENT", f"{SITE_NAME}-research-bot/0.1 (+{CONTACT_EMAIL})")

# Feature flags: these stay OFF until a data-vendor licence / RA registration exists.
SHOW_PRICES = os.getenv("SHOW_PRICES", "0") == "1"
SHOW_RESEARCH_VERDICTS = os.getenv("SHOW_RESEARCH_VERDICTS", "0") == "1"

DISCLAIMER = (f"{SITE_NAME} is not registered with SEBI as an investment adviser or research analyst. "
              "Everything here is information compiled from public disclosures, for education only. "
              "Nothing is a recommendation to buy, sell or hold any security.")
