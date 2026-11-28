"""Build cache/audit.html: a self-contained UI to browse the snapshot audit (run audit_snapshot.py first).
Contains customer ticket text from snapshot.db: keep it local, do not publish."""
import csv
import json
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from src import config

db = sqlite3.connect(f"file:{config.SNAPSHOT_DB}?mode=ro", uri=True)
db.row_factory = sqlite3.Row
audit = {r["ticket_id"]: r for r in csv.DictReader(open(config.ROOT / "cache" / "audit.csv"))}

msgs = {}
for m in db.execute("select ticket_id,sender,author,sent_at,body from ticket_messages order by sent_at"):
    msgs.setdefault(m["ticket_id"], []).append([m["sender"], m["sent_at"][:16], m["body"]])

data = []
for t in db.execute("select * from tickets order by ticket_id"):
    a = audit[t["ticket_id"]]
    data.append({
        "id": t["ticket_id"], "fam": a["family"], "v": a["verdict"], "st": t["status"], "sat": t["satisfaction"],
        "ev": a["evidence"], "sub": t["subject"], "desc": t["description"], "ch": t["channel"], "at": t["created_at"][:16],
        "co": t["company_id"], "m": msgs.get(t["ticket_id"], []),
    })

BOILER = ("Is there anything else", "We are checking")
ev = []
evp = config.ROOT / "cache" / "eval" / "results.jsonl"
if evp.exists():
    for line in evp.read_text().splitlines():
        r = json.loads(line)
        t = db.execute("select subject,description,created_at,company_id from tickets where ticket_id=?", (r["id"],)).fetchone()
        human = [m["body"] for m in db.execute("select body from ticket_messages where ticket_id=? and sender='agent' order by sent_at", (r["id"],))
                 if not m["body"].startswith(BOILER)]
        r.update(sub=t["subject"], desc=t["description"], at=t["created_at"][:16], co=t["company_id"], human="\n---\n".join(human), quirk=(t["description"] or "").startswith("Is there anything else"))
        ev.append(r)
sp = config.ROOT / "cache" / "eval" / "single.json"
single = json.loads(sp.read_text()) if sp.exists() else None
POP = sum(1 for a in audit.values() if a["verdict"] == "CORRECT")

html = (Path(__file__).parent / "audit_ui_template.html").read_text().replace("__DATA__", json.dumps(data, ensure_ascii=False).replace("</", "<\\/")) \
    .replace("__EVAL__", json.dumps(ev, ensure_ascii=False).replace("</", "<\\/")).replace("__POP__", str(POP)).replace("__SINGLE__", json.dumps(single, ensure_ascii=False).replace("</", "<\\/"))
out = config.ROOT / "cache" / "audit.html"
out.write_text(html)
print(f"wrote {out} ({out.stat().st_size // 1024} KB, {len(data)} tickets, {len(ev)} eval records)")
