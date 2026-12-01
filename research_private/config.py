"""Central config. All secrets come from a local .env file — never hard-code them."""
import os
from pathlib import Path

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = Path(os.getenv("STOCKAGENT_DATA", ROOT / "datastore"))
INBOX = ROOT / "inbox"            # drop Screener / StockEdge / ET / BSE exports here
REPORTS = ROOT / "reports"
for p in (DATA_DIR, INBOX, REPORTS):
    p.mkdir(parents=True, exist_ok=True)

KITE_API_KEY = os.getenv("KITE_API_KEY", "")
KITE_API_SECRET = os.getenv("KITE_API_SECRET", "")
KITE_ACCESS_TOKEN_FILE = DATA_DIR / "kite_access_token.txt"

ANTHROPIC_API_KEY = os.getenv("ANTHROPIC_API_KEY", "")   # optional: narrative reports
CLAUDE_MODEL = os.getenv("CLAUDE_MODEL", "claude-sonnet-5-5")

BENCHMARK = os.getenv("BENCHMARK", "NIFTY 50")
HTTP_HEADERS = {
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0 Safari/537.36",
    "Accept": "*/*",
    "Accept-Language": "en-US,en;q=0.9",
}
