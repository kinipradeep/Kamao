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
ENV = os.getenv("ENV", "dev")                     # "prod" in docker compose
SECRET_KEY = os.getenv("SECRET_KEY", "dev-only-change-me")
MFA_KEY = os.getenv("MFA_KEY", "")                 # Fernet key for TOTP secrets at rest
COOKIE_SECURE = os.getenv("COOKIE_SECURE", "1" if ENV == "prod" else "0") == "1"
NOTICE_VERSION = "2026-12-01"                     # privacy notice version logged with each consent
ADMIN_MFA_MAX_AGE_H = int(os.getenv("ADMIN_MFA_MAX_AGE_H", "12"))   # re-verify MFA for /admin after this
ATTACHMENT_HOSTS = {h.strip() for h in os.getenv(
    "ATTACHMENT_HOSTS", "nsearchives.nseindia.com,nsearchives.nseindia.in,archives.nseindia.com,www.nseindia.com,"
    "www.nseindia.in,www.bseindia.com"
).split(",") if h.strip()}
MAX_ATTACHMENT_MB = int(os.getenv("MAX_ATTACHMENT_MB", "20"))


def check_production_config():
    """Refuse to boot in prod with unsafe defaults."""
    if ENV != "prod":
        return
    problems = []
    if SECRET_KEY in ("", "dev-only-change-me") or len(SECRET_KEY) < 32:
        problems.append("SECRET_KEY must be set to 32+ random characters")
    if not MFA_KEY:
        problems.append("MFA_KEY must be set (Fernet key)")
    if not COOKIE_SECURE:
        problems.append("COOKIE_SECURE must be 1 behind HTTPS")
    if problems:
        raise RuntimeError("Unsafe production config: " + "; ".join(problems))
SITE_NAME = os.getenv("SITE_NAME", "FilingLens")          # placeholder brand
DOMAIN = os.getenv("DOMAIN", "")
# Base address used in invitation links (https://<DOMAIN> in production).
SITE_URL = os.getenv("SITE_URL", f"https://{DOMAIN}" if DOMAIN and DOMAIN != "localhost" else "http://127.0.0.1:8000").rstrip("/")
INVITE_DAYS = int(os.getenv("INVITE_DAYS", "7"))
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
