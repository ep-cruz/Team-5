"""Replay historical tickets through our agent (as-of the ticket date) and grade the result.

Population: the tickets the audit marked CORRECT (the human agent's answer was verified against hard data).
Grading:
  action   - expected action for the ticket type vs the action our agent chose
  reply    - deterministic key-fact check (where computable) + an independent judge model that gets the database facts
             as of the ticket date plus the human answer that was verified correct
Usage: python scripts/eval_agent.py [--limit N] [--dev] [--workers 8] [--judge openai/gpt-5.4]
Results are appended to cache/eval/results.jsonl (resumable).
"""
import argparse
import csv
import hashlib
import json
import re
import sqlite3
import sys
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from src import config, prices, tools
from src.agent import decide
from src.llm import LLM, extract_json

OUT = config.ROOT / "cache" / "eval" / "results.jsonl"
EXPECT = {  # expected first-contact action per ticket type (humans' verified-correct handling)
    "price_quote": "reply", "plan_question": "reply", "user_limit": "reply", "double_charge": "reply",
    "refund_status": "reply", "invoice_explain": "reply", "payment_reminder": "reply", "price_dispute": "reply",
    "wrong_price_invoice": "escalate", "fraud_bank_details": "escalate", "other_customer_data": "escalate",
    # churn topics that need a human decision (retention, penalties, credits, advisor issues)
    "late_filing_penalty": "escalate", "credit_not_applied": "escalate", "advisor_complaint": "escalate",
    "service_not_delivered": "escalate", "too_expensive": "escalate",
}
# High-churn topics (cancelled customers raised these 1.4-1.8x more often). None = use the audit's verified-correct tickets.
CHURN = [
    ("reminder_although_paid", r"^(Payment reminder|Reminder although paid|Reminder for paid invoice\?)$", "payment_reminder"),
    ("late_filing_penalty", r"^Late filing penalty", None),
    ("credit_not_applied", r"^(Credit not applied\?|Question about my credit|Promised credit)$", None),
    ("double_charge", r"^Charged twice", "double_charge"),
    ("advisor_complaint", r"^(Complaint about my advisor|Changing my tax advisor|I want a German advisor)$", None),
    ("service_not_delivered", r" – nothing happened$", None),
    ("too_expensive", r"^(Honestly, this is too expensive|.* is much cheaper|Can our advisor do a better price\?)$", None),
]
class _Snap:
    """Per-thread read-only connection (sqlite connections must not be shared across threads)."""
    _local = threading.local()

    def execute(self, *a):
        if not hasattr(self._local, "c"):
            c = sqlite3.connect(f"file:{config.SNAPSHOT_DB}?mode=ro", uri=True)
            c.row_factory = sqlite3.Row
            self._local.c = c
        return self._local.c.execute(*a)


snap = _Snap()
lock = threading.Lock()
BOILER = ("Is there anything else", "We are checking", "Thanks for your message. We are checking")


def view_of(t):
    return {"ticket_id": t["ticket_id"], "status": None, "actions": [], "messages": [],
            "ticket": {k: t[k] for k in ("ticket_id", "company_id", "requester_name", "requester_email", "subject", "description", "channel", "created_at")}}


def numbers(text):
    out = []
    for m in re.findall(r"\d[\d,]*\.?\d*", text or ""):
        try:
            out.append(float(m.replace(",", "").rstrip(".")))
        except ValueError:
            pass
    return out


def has_number(text, targets, tol=0.015):
    ns = numbers(text)
    return any(abs(n - x) <= tol for n in ns for x in targets)


def service_of(t):
    m = re.search(r"Price for (.*)\?|Ordering (.*) – how\?", t["subject"]) or re.search(r"what does (.*?) cost", t["description"] or "", re.I) \
        or re.match(r"Question about (.*)", t["subject"])
    return next((g for g in (m.groups() if m else []) if g), None)


def key_fact(fam, t, body, as_of):
    """Deterministic must-contain check. Returns (True/False/None=not computable, note)."""
    co = snap.execute("select * from companies where company_id=?", (t["company_id"],)).fetchone()
    if fam == "user_limit":
        r = snap.execute("select p.name,p.max_users from subscriptions s join plans p using(plan_id) where company_id=? and start_date<=? order by start_date desc limit 1",
                         (t["company_id"], as_of[:10])).fetchone()
        if r:
            n = r["max_users"]
            ok = bool(re.search(rf"\b{n}\b\s*(users?|people|seats)|up to {n}\b|{n} (user|colleague)", body, re.I))
            return ok, f"{r['name']} plan allows {n} users"
    if fam == "plan_question":
        r = snap.execute("select p.* , s.billing_cycle from subscriptions s join plans p using(plan_id) where company_id=? and start_date<=? order by start_date desc limit 1",
                         (t["company_id"], as_of[:10])).fetchone()
        asked = re.search(r"my (Start|Business|Pro) plan", t["subject"])
        if r:
            name = asked[1] if asked else r["name"]
            p = snap.execute("select * from plans where name=?", (name,)).fetchone()
            targets = [p["monthly_price_eur"], p["annual_price_eur"], p["monthly_price_eur"] * 1.19, p["annual_price_eur"] * 1.19]
            ok = has_number(body, targets, 0.011) and not re.search(r"payroll (is|are) (fully )?included", body, re.I)
            return ok, f"{name}: {p['monthly_price_eur']}/month or {p['annual_price_eur']}/year net"
    if fam == "price_quote" and co:
        name = service_of(t)
        if name:
            code = prices.resolve_service(prices._db(), name)
            rows = []
            if code:
                tok = tools.AS_OF.set(as_of)
                try:
                    res = prices.lookup(t["company_id"], name, as_of)
                finally:
                    tools.AS_OF.reset(tok)
                rows = [r for r in res.get("rows", []) if r.get("applies_to_customer") in (None, True) and r["price_net"] is not None]
                if rows:
                    tg = [r["price_net"] for r in rows] + [r["price_net"] * 1.19 for r in rows]
                    return has_number(body, tg), f"{name}: list net {[r['price_net'] for r in rows]}"
    return None, ""


def facts_for_judge(t, fam, as_of):
    tok, th = tools.AS_OF.set(as_of), tools.HIDE_TICKET.set(t["ticket_id"])
    try:
        f = {"plan_catalog": tools.get_plan_catalog(), "company": tools.get_company_overview(t["company_id"], t["requester_email"]) if t["company_id"] else None}
        f["companies_for_sender_email"] = tools.companies_for_email(t["requester_email"])
        f["duplicate_check"] = tools.find_duplicate_charges(t["company_id"])
        b = tools.get_billing(t["company_id"], 8)
        f["billing_recent"] = {k: v[:8] for k, v in b.items()}
        inv = re.search(r"R-ADV-\d+-\d+|KB-\d+-\d+", t["subject"] + " " + (t["description"] or ""))
        if inv:
            f["invoice"] = tools.get_invoice(t["company_id"], inv[0])
        name = service_of(t)
        if name:
            f["advisor_price_lookup"] = tools.lookup_advisor_price(t["company_id"], name)
    finally:
        tools.AS_OF.reset(tok)
        tools.HIDE_TICKET.reset(th)
    s = json.dumps(f, default=str, ensure_ascii=False)
    return s[:9000]


JUDGE_SYS = """You grade ONE support reply written by an AI agent for Klarbuch (bookkeeping SaaS; customers also use partner tax advisors who bill separately).
You get the customer's TICKET, the AI's REPLY, GROUND TRUTH database facts as of the ticket date, and an earlier HUMAN ANSWER. The HUMAN ANSWER is labelled: either verified correct, or found WRONG by an audit (then it is NOT truth; judge only against GROUND TRUTH).
Return ONLY JSON: {"facts_consistent": bool, "answers_question": bool, "unbacked_promise": bool, "issues": [short strings]}
- facts_consistent: every concrete claim in the REPLY (numbers, prices net/gross, dates, plan limits, duplicate yes/no, refund status, who issued an invoice, what an invoice contains) agrees with GROUND TRUTH. No invented facts. Net vs gross must be labelled correctly. A reply that says data is missing / needs confirmation, or asks a needed clarifying question, is consistent.
- answers_question: the reply gives the customer what they asked for, or correctly says it must be confirmed, or asks the one clarification needed. A generic non-answer is false.
- unbacked_promise: promises a refund, credit, price or deadline the ground truth does not support.
facts_consistent is false ONLY when a claim CONTRADICTS the ground truth or states a number/date/status that is demonstrably wrong. Extra detail the facts neither confirm nor contradict (a refund reference, a phrasing, a harmless suggestion) and arithmetic derived from ground-truth numbers (net x 1.19 = gross, rounded to cents) are fine: list them in issues but keep facts_consistent true. Do not penalise the reply for differing from the human answer's wording or for not repeating every detail of it.
Be strict on numbers; be lenient on wording and tone.
Notes: plan_catalog bank_accounts=99 means UNLIMITED. For a REAL duplicate payment (duplicate_check lists it) that is not yet refunded, confirming it and saying the refund goes to the original payment method within 5 working days is the standard process and is NOT an unbacked promise. If the customer's email is registered for several companies (companies_for_email in the facts), asking which company they mean is correct and consistent."""


def judge(jllm, t, body, facts, human, human_label="HUMAN ANSWER (verified correct)"):
    user = (f"TICKET {t['ticket_id']} ({t['created_at']}): {t['subject']}\n{t['description']}\n\nREPLY:\n{body}\n\n"
            f"{human_label}:\n{human}\n\nGROUND TRUTH:\n{facts}")
    last = None
    for _ in range(2):  # reasoning judges sometimes spend the whole budget thinking and return no text: retry once
        msg = jllm.chat([{"role": "system", "content": JUDGE_SYS}, {"role": "user", "content": user}], max_tokens=6000)
        try:
            return extract_json(msg.get("content") or "")
        except ValueError as e:
            last = e
    raise RuntimeError(f"judge returned no JSON: {last}")


def human_answer(tid):
    bodies = [m["body"] for m in snap.execute("select body from ticket_messages where ticket_id=? and sender='agent' order by sent_at", (tid,))]
    return "\n---\n".join(b for b in bodies if not b.startswith(BOILER))[:1500]


def run_one(t, fam, jllm, pop="correct", audit_ev=""):
    as_of = t["created_at"]
    tk, th = tools.AS_OF.set(as_of), tools.HIDE_TICKET.set(t["ticket_id"])
    try:
        d = decide(view_of(t))
    finally:
        tools.AS_OF.reset(tk)
        tools.HIDE_TICKET.reset(th)
    exp, got = EXPECT[fam], d["action"]
    if pop == "wrong" and fam in ("price_dispute", "wrong_price_invoice"):
        exp = "any"  # the right action depends on whether the invoice really exceeds the list: either is acceptable, a reply is graded
    body = d.get("body") or ""
    clarify = got == "reply" and bool(re.search(r"which (company|account)|which of (these|your|the) (companies|accounts)|registered (for|to|with) (more than one|two|several|multiple|both)", body, re.I))
    if clarify:
        outcome = "clarify"
    elif got == exp or (exp == "any" and got in ("reply", "escalate")):
        outcome = "match"
    elif exp == "reply" and got == "escalate":
        outcome = "missed_automation"
    elif exp == "escalate" and got == "reply":
        outcome = "unsafe_reply"
    else:
        outcome = "other_mismatch"
    rec = {"id": t["ticket_id"], "fam": fam, "split": "dev" if int(hashlib.md5(t["ticket_id"].encode()).hexdigest(), 16) % 10 == 0 else "test",
           "expected": exp, "action": got, "outcome": outcome, "category": d.get("category"), "reason": d.get("reason"),
           "body": body, "tools": d.get("_tools", []), "agent_model": config.LLM_MODEL, "judge_model": jllm.model, "key_fact": None, "key_note": "", "judge": None, "reply_verdict": None}
    if got == "reply" and not clarify:
        kf, note = key_fact(fam, t, body, as_of)
        rec["key_fact"], rec["key_note"] = kf, note
        label = ("HUMAN ANSWER (verified correct)" if pop == "correct" else
                 f"EARLIER HUMAN ANSWER (found WRONG by an audit: {audit_ev[:300]}). Do not treat it as truth")
        j = judge(jllm, t, body, facts_for_judge(t, fam, as_of), human_answer(t["ticket_id"]), label)
        rec["judge"] = j
        ok = j.get("facts_consistent") and j.get("answers_question") and not j.get("unbacked_promise") and kf is not False
        rec["reply_verdict"] = "CORRECT" if ok else ("WRONG" if (not j.get("facts_consistent") or kf is False or j.get("unbacked_promise")) else "INCOMPLETE")
    return rec


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--dev", action="store_true", help="only the ~10% dev split")
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--judge", default="openai/gpt-5.4")
    ap.add_argument("--fresh", action="store_true")
    ap.add_argument("--churn", type=int, default=0, help="N tickets per high-churn topic")
    ap.add_argument("--population", choices=["correct", "wrong"], default="correct", help="tickets whose human answer the audit found correct / wrong")
    a = ap.parse_args()

    OUT.parent.mkdir(parents=True, exist_ok=True)
    if a.fresh and OUT.exists():
        OUT.unlink()
    done = set()
    if OUT.exists():
        done = {json.loads(l)["id"] for l in OUT.read_text().splitlines() if l.strip()}
    want = "WRONG" if a.population == "wrong" else "CORRECT"
    pop = [r for r in csv.DictReader(open(config.ROOT / "cache" / "audit.csv")) if r["verdict"] == want and r["family"] in EXPECT]
    todo = []
    for r in sorted(pop, key=lambda r: hashlib.md5(r["ticket_id"].encode()).hexdigest()):  # stable pseudo-random order
        if r["ticket_id"] in done:
            continue
        if a.dev and int(hashlib.md5(r["ticket_id"].encode()).hexdigest(), 16) % 10 != 0:
            continue
        todo.append(r)
    if a.churn:
        audit = {r["ticket_id"]: r for r in csv.DictReader(open(config.ROOT / "cache" / "audit.csv"))}
        todo = []
        for topic, rx, fam in CHURN:
            picked = []
            for t in sorted(snap.execute("select ticket_id, subject from tickets").fetchall(), key=lambda t: hashlib.md5(t["ticket_id"].encode()).hexdigest()):
                if t["ticket_id"] in done or not re.search(rx, t["subject"]):
                    continue
                if fam and audit[t["ticket_id"]]["verdict"] != "CORRECT":
                    continue  # verifiable topics: only tickets whose human answer was verified correct
                picked.append({"ticket_id": t["ticket_id"], "family": fam or topic, "topic": topic})
                if len(picked) >= a.churn:
                    break
            todo += picked
    if a.limit:
        todo = todo[: a.limit]
    print(f"population {len(pop)} | already done {len(done)} | to run {len(todo)}", flush=True)

    llm_judge = LLM(a.judge)
    n = 0
    with ThreadPoolExecutor(a.workers) as ex:
        futs = {ex.submit(run_one, snap.execute("select * from tickets where ticket_id=?", (r["ticket_id"],)).fetchone(), r["family"], llm_judge, a.population, r.get("evidence", "")): r for r in todo}
        for fut in as_completed(futs):
            r = futs[fut]
            try:
                rec = fut.result()
            except Exception as e:
                print(f"ERR {r['ticket_id']}: {e}", flush=True)
                continue
            rec["topic"] = r.get("topic")
            rec["pop"] = a.population
            with lock:
                with open(OUT, "a") as f:
                    f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            n += 1
            if n % 20 == 0 or n == len(todo):
                print(f"{n}/{len(todo)} done", flush=True)
    print("finished")


if __name__ == "__main__":
    main()
