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

# Private dashboard (bind to localhost; reach it over an SSH tunnel)
PRIVATE_HOST = os.getenv("PRIVATE_HOST", "127.0.0.1")
PRIVATE_PORT = int(os.getenv("PRIVATE_PORT", "8765"))
PRIVATE_SECRET_KEY = os.getenv("PRIVATE_SECRET_KEY", "")          # session signing; required to serve
# Who may reach the private app: localhost (SSH tunnel) and your Tailscale network by default.
PRIVATE_ALLOWED_NETS = [n.strip() for n in os.getenv(
    "PRIVATE_ALLOWED_NETS", "127.0.0.1/32,::1/128,100.64.0.0/10").split(",") if n.strip()]
# HTTPS address of this app on your Tailscale network (set by the installer: https://<vm>.ts.net:8443).
# Phones use it, and it's the Kite redirect URL to register for anyone signing in to Zerodha from a phone.
PRIVATE_PUBLIC_URL = os.getenv("PRIVATE_PUBLIC_URL", "").rstrip("/")
# Showing the admin's research (predictions) to family sub-admins. Off by default: discuss with
# your compliance adviser whether sharing research with family is within personal use.
SHARE_RESEARCH_WITH_FAMILY = os.getenv("SHARE_RESEARCH_WITH_FAMILY", "0") == "1"

WATCHLIST = [s.strip().upper() for s in os.getenv("KITE_WATCHLIST", "").split(",") if s.strip()]
BENCHMARK = os.getenv("BENCHMARK", "NIFTY 50")
