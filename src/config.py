"""Config: loads .env (QUEUE, TEAM_ID, API_KEY, WEBHOOK_SECRET, optional ANTHROPIC_API_KEY)."""
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
SNAPSHOT_DB = DATA / "snapshot.db"
PRICES_DB = DATA / "prices.db"
PDF_DIR = DATA / "price-lists"
STATE_FILE = ROOT / "cache" / "state.json"
LOG_FILE = ROOT / "cache" / "actions.log"

def load_env(path: Path = ROOT / ".env") -> None:
    if not path.exists():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


load_env()

QUEUE = os.environ.get("QUEUE", "").rstrip("/")
TEAM_ID = os.environ.get("TEAM_ID", "")
API_KEY = os.environ.get("API_KEY", "")
WEBHOOK_SECRET = os.environ.get("WEBHOOK_SECRET", "")

# LLM: any OpenAI-compatible endpoint. Vercel AI Gateway by default.
LLM_API_KEY = os.environ.get("LLM_API_KEY") or os.environ.get("AI_GATEWAY_API_KEY") or os.environ.get("VERCEL_API_KEY", "")
LLM_BASE_URL = os.environ.get("LLM_BASE_URL", "https://ai-gateway.vercel.sh/v1").rstrip("/")
LLM_MODEL = os.environ.get("LLM_MODEL", "")  # set in .env, e.g. anthropic/claude-sonnet-4.5
