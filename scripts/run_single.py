"""Run ONE historical ticket through the agent (as of the ticket date) and write cache/eval/single.json for the UI.

Usage: python scripts/run_single.py TKT-002911
Then:  python scripts/build_audit_ui.py   (the "Single ticket" tab shows the run)
"""
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import sqlite3

from scripts.eval_agent import BOILER, view_of
from src import config, tools
from src.agent import decide

tid = sys.argv[1]
db = sqlite3.connect(f"file:{config.SNAPSHOT_DB}?mode=ro", uri=True)
db.row_factory = sqlite3.Row
t = db.execute("select * from tickets where ticket_id=?", (tid,)).fetchone()
if not t:
    sys.exit(f"unknown ticket {tid}")
tk, th = tools.AS_OF.set(t["created_at"]), tools.HIDE_TICKET.set(tid)
try:
    d = decide(view_of(t))
finally:
    tools.AS_OF.reset(tk)
    tools.HIDE_TICKET.reset(th)
human = [m["body"] for m in db.execute("select body from ticket_messages where ticket_id=? and sender='agent' order by sent_at", (tid,)) if not m["body"].startswith(BOILER)]
out = {"source": "live run", "ran_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "id": tid, "subject": t["subject"],
       "desc": t["description"], "at": t["created_at"][:16], "company": t["company_id"], "channel": t["channel"],
       "decision": {k: d.get(k) for k in ("action", "category", "body", "reason")}, "tools": d.get("_tools", []),
       "trace": d.get("_trace", []), "human": "\n---\n".join(human)}
p = config.ROOT / "cache" / "eval" / "single.json"
p.parent.mkdir(parents=True, exist_ok=True)
p.write_text(json.dumps(out, ensure_ascii=False, indent=1))
print(f"{tid}: {out['decision']['action']} [{out['decision']['category']}]  -> wrote {p}")
