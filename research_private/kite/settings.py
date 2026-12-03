import os
from pathlib import Path

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

ROOT = Path(__file__).resolve().parents[2]
PRIVATE_DIR = Path(os.getenv("PRIVATE_DATA_DIR", ROOT / "private_data"))
PRIVATE_DIR.mkdir(parents=True, exist_ok=True)

PRIVATE_DATABASE_URL = os.getenv("PRIVATE_DATABASE_URL", f"sqlite:///{PRIVATE_DIR / 'private.db'}")
KITE_API_KEY = os.getenv("KITE_API_KEY", "")
KITE_API_SECRET = os.getenv("KITE_API_SECRET", "")
# Fernet key for encrypting the daily access token at rest:
#   python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
KITE_TOKEN_KEY = os.getenv("KITE_TOKEN_KEY", "")
KITE_ALLOW_ORDERS = os.getenv("KITE_ALLOW_ORDERS", "0") == "1"

# Private app. In production it runs inside the Docker network (PRIVATE_HOST=0.0.0.0, port not published)
# and Caddy serves it at https://PRIVATE_DOMAIN on port 443. Locally it binds to 127.0.0.1.
PRIVATE_HOST = os.getenv("PRIVATE_HOST", "127.0.0.1")
PRIVATE_PORT = int(os.getenv("PRIVATE_PORT", "8765"))
PRIVATE_SECRET_KEY = os.getenv("PRIVATE_SECRET_KEY", "")          # session signing; required to serve
# Optional allowlist of client networks (comma-separated CIDRs). Blank = reachable from anywhere; every
# page still needs password + authenticator code. /kite/postback is always reachable (checksum-verified).
PRIVATE_ALLOWED_NETS = [n.strip() for n in os.getenv("PRIVATE_ALLOWED_NETS", "").split(",") if n.strip()]
# Reverse proxies whose X-Forwarded-For we believe (Caddy on the Docker network, or localhost).
PRIVATE_TRUSTED_PROXIES = [n.strip() for n in os.getenv(
    "PRIVATE_TRUSTED_PROXIES", "127.0.0.1/32,::1/128,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16").split(",") if n.strip()]
# Public HTTPS address of this app, e.g. https://app.trade.digitrust.asia (set by the installer).
# Kite redirect URL = this + /kite/callback, postback URL = this + /kite/postback.
PRIVATE_PUBLIC_URL = os.getenv("PRIVATE_PUBLIC_URL", "").rstrip("/")
# Secure cookies whenever we're served over HTTPS.
PRIVATE_COOKIE_SECURE = os.getenv("PRIVATE_COOKIE_SECURE", "1" if PRIVATE_PUBLIC_URL.startswith("https://") else "0") == "1"
# Showing the admin's research (predictions) to family sub-admins. Off by default: discuss with
# your compliance adviser whether sharing research with family is within personal use.
SHARE_RESEARCH_WITH_FAMILY = os.getenv("SHARE_RESEARCH_WITH_FAMILY", "0") == "1"

WATCHLIST = [s.strip().upper() for s in os.getenv("KITE_WATCHLIST", "").split(",") if s.strip()]
BENCHMARK = os.getenv("BENCHMARK", "NIFTY 50")
