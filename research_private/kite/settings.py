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
PRIVATE_USER = os.getenv("PRIVATE_USER", "kini")
PRIVATE_PASSWORD = os.getenv("PRIVATE_PASSWORD", "")

WATCHLIST = [s.strip().upper() for s in os.getenv("KITE_WATCHLIST", "").split(",") if s.strip()]
BENCHMARK = os.getenv("BENCHMARK", "NIFTY 50")
