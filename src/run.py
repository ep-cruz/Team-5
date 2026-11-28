"""Runner: polls the queue, prioritises by plan, lets the agent decide, acts.

  python -m src.run              # live: acts on tickets
  python -m src.run --dry-run    # decide + log, but do not act
  python -m src.run --once       # drain current events and exit
"""
import argparse
import json
import re
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timezone

from . import config, tools
from .agent import decide
from .queue_client import Queue

PLAN_RANK = {"PLN-PRO": 0, "PLN-BUSINESS": 1, "PLN-START": 2}
DONE_RE = re.compile(r"(that was all|nothing (else|more)|no,? thanks|all good|no further)", re.I)
lock = threading.Lock()


def load_state():
    try:
        return json.loads(config.STATE_FILE.read_text())
    except Exception:
        return {"after": 0, "done_events": []}


def save_state(st):
    config.STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    config.STATE_FILE.write_text(json.dumps(st))


def log(entry):
    config.LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
    entry["ts"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    with lock, open(config.LOG_FILE, "a") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    print(f"{entry['ts'][11:19]} {entry.get('ticket_id')} -> {entry.get('action')} [{entry.get('category')}] {entry.get('reason','')[:110]}", flush=True)


def plan_rank(company_id):
    if not company_id:
        return 3
    with closing(sqlite3.connect(f"file:{config.SNAPSHOT_DB}?mode=ro", uri=True)) as c:
        r = c.execute(
            "select plan_id from subscriptions where company_id=? order by (status='active') desc, start_date desc limit 1",
            (company_id,),
        ).fetchone()
    return PLAN_RANK.get(r[0], 3) if r else 3


def handle(q: Queue, event: dict, dry: bool):
    tid = event["data"]["ticket_id"]
    view = q.ticket(tid)
    msgs = view["messages"]
    last = msgs[-1]["body"] if msgs else ""
    # fast path: customer says they need nothing more -> close without an LLM call
    if event["type"] == "ticket.message_created" and DONE_RE.search(last) and view["status"] in ("replied", "escalated", "closed", None):
        d = {"action": "close", "category": "thanks_close", "body": "", "reason": "customer needs nothing more"}
    else:
        d = decide(view)
    entry = {"ticket_id": tid, "event": event["id"], "company_id": view["ticket"]["company_id"], **d}
    if not dry:
        res = q.act(tid, d["action"], d.get("body") or None, key=f"{event['id']}:{d['action']}")
        entry["action_id"] = res.get("action_id")
    log(entry)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--reset", action="store_true", help="forget the polling cursor and processed events")
    args = ap.parse_args()

    q = Queue()
    tools.set_queue(q)
    st = {"after": 0, "done_events": []} if args.reset else load_state()
    done = set(st["done_events"])
    inflight = set()
    ex = ThreadPoolExecutor(args.workers)
    print(f"agent up. cursor={st['after']} dry_run={args.dry_run}", flush=True)

    def job(ev):
        try:
            handle(q, ev, args.dry_run)
            with lock:
                done.add(ev["id"])
        except Exception as e:
            log({"ticket_id": ev["data"]["ticket_id"], "event": ev["id"], "action": "ERROR", "category": "error", "reason": f"{type(e).__name__}: {e}"})
        finally:
            with lock:
                inflight.discard(ev["data"]["ticket_id"])

    while True:
        page = q.events(after=st["after"], limit=200)
        evs = [e for e in page["events"] if e["id"] not in done]
        # urgent first: Pro > Business > Start > unknown sender (cheap to escalate anyway)
        evs.sort(key=lambda e: (plan_rank(_company(q, e)), e["seq"]))
        for ev in evs:
            tid = ev["data"]["ticket_id"]
            with lock:
                if tid in inflight:
                    continue  # same ticket already being worked; picked up on the next poll
                inflight.add(tid)
            ex.submit(job, ev)
        # advance the cursor only past events that are finished
        if page["events"] and not inflight and all(e["id"] in done for e in page["events"]):
            st["after"] = page["next_after"]  # errored events stay behind the cursor and get retried
        st["done_events"] = list(done)[-5000:]
        save_state(st)
        if args.once and not inflight and not evs:
            break
        time.sleep(2)
    ex.shutdown(wait=True)


_company_cache = {}


def _company(q, ev):
    tid = ev["data"]["ticket_id"]
    if tid not in _company_cache:
        try:
            _company_cache[tid] = q.ticket(tid)["ticket"]["company_id"]
        except Exception:
            _company_cache[tid] = None
    return _company_cache[tid]


if __name__ == "__main__":
    main()
