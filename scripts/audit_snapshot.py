"""Audit snapshot.db: for which historical tickets can we say, from hard data, that the agent's answer was correct?

Every verifiable claim in an agent reply is checked against payments / refunds / plans / invoices / advisor_requests /
the price database. Per ticket: CORRECT (>=1 claim verified, none contradicted), WRONG (>=1 claim contradicted),
UNVERIFIABLE (only process replies, or the data cannot decide). Output: cache/audit.csv + a summary.
"""
import csv
import re
import sqlite3
import sys
from collections import Counter, defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from src import config
from src.prices import resolve_service

snap = sqlite3.connect(f"file:{config.SNAPSHOT_DB}?mode=ro", uri=True)
snap.row_factory = sqlite3.Row
pdb = sqlite3.connect(f"file:{config.PRICES_DB}?mode=ro", uri=True)
pdb.row_factory = sqlite3.Row

PLANS = {r["name"]: dict(r) for r in snap.execute("select * from plans")}
NUM = r"([\d]{1,3}(?:,\d{3})*(?:\.\d+)?|\d+(?:\.\d+)?)"


def num(s):
    return float(s.replace(",", ""))


def close(a, b, tol=0.015):
    return a is not None and b is not None and abs(a - b) <= tol


FAMILIES = [
    ("price_quote", r"^(Price for .*\?|What does it cost\?|Price question|Ordering .* – how\?|Question about (?!my |our )(?!another).*)$"),
    ("plan_question", r"^Question about my (Start|Business|Pro) plan$"),
    ("user_limit", r"^(How many users\?|User limit|Cannot add a user|New colleague cannot be added)$"),
    ("double_charge", r"^Charged twice"),
    ("refund_status", r"^(Where is my refund\?|Refund not received)$"),
    ("price_dispute", r"^(Why was I charged this\?|Invoice amount does not match|Wrong amount\?|Question about my last invoice|Payroll invoice wrong)$"),
    ("wrong_price_invoice", r"^Wrong price on invoice"),
    ("invoice_explain", r"^Invoice (R-ADV|KB)"),
    ("payment_reminder", r"^(Payment reminder|Reminder although paid|Reminder for paid invoice\?)$"),
    ("fraud_bank_details", r"^Urgent: change our bank"),
    ("other_customer_data", r"^Question about another customer$"),
]


def family(subject):
    for name, rx in FAMILIES:
        if re.search(rx, subject):
            return name
    return "other"


def list_price(advisor_id, code, date):
    """Net list rows for advisor/service valid at date (any document, so old tickets use old lists)."""
    return [dict(r) for r in pdb.execute(
        "select tier_basis,tier_from,tier_to,price_net,on_request from advisor_prices where advisor_id=? and service_code=? "
        "and valid_from<=? and (valid_to is null or valid_to>?)", (advisor_id, code, date, date))]


def tier_price(rows, company):
    out = []
    for r in rows:
        if r["tier_basis"] == "bookings_per_month":
            v = company["bookings_per_month"]
        elif r["tier_basis"] == "annual_revenue":
            v = company["annual_revenue_eur"]
        else:
            out.append(r)
            continue
        if v is not None and r["tier_from"] <= v and (r["tier_to"] is None or v <= r["tier_to"]):
            out.append(r)
    return out


def plan_at(company_id, date):
    r = snap.execute("select p.name from subscriptions s join plans p using(plan_id) where company_id=? and start_date<=? "
                     "order by start_date desc limit 1", (company_id, date[:10])).fetchone()
    return r[0] if r else None


def check_ticket(t):
    """-> list of (verdict, claim_text) with verdict in {'ok','bad'}"""
    fam = family(t["subject"])
    co = snap.execute("select * from companies where company_id=?", (t["company_id"],)).fetchone()
    msgs = [m["body"] for m in snap.execute("select body from ticket_messages where ticket_id=? and sender='agent' order by sent_at", (t["ticket_id"],))]
    desc = t["description"] or ""
    date = t["created_at"][:10]
    res = []

    def add(ok, text):
        res.append(("ok" if ok else "bad", text[:90]))

    for b in msgs:
        # ---------------------------------------------------------------- user limit / plans
        m = re.search(r"(Start|Business|Pro) (?:includes up to|allows) (\d+) users?", b)
        if m:
            add(int(m[2]) == PLANS[m[1]]["max_users"], b)
        m = re.search(r"Business allows (\d+) users?\. Pro allows (\d+)", b)
        if m:
            add(int(m[1]) == PLANS["Business"]["max_users"] and int(m[2]) == PLANS["Pro"]["max_users"], b)
        if fam == "user_limit" and "That is a bug" in b and co:
            plan = plan_at(t["company_id"], date)
            n_contacts = snap.execute("select count(*) from contacts where company_id=?", (t["company_id"],)).fetchone()[0]
            if plan:
                add(n_contacts < PLANS[plan]["max_users"], "'that is a bug' vs users in plan")
        m = re.search(r"The (Start|Business|Pro) plan is " + NUM + r" € net per (month|year)", b)
        if m:
            p = PLANS[m[1]]
            want = p["monthly_price_eur"] if m[3] == "month" else p["annual_price_eur"]
            asked = re.search(r"my (Start|Business|Pro) plan", t["subject"])
            ok = close(num(m[2]), want) and (not asked or asked[1] == m[1])
            add(ok, b)
        if re.search(r"Payroll is included in (Start|Business|Pro)", b):
            add(False, "claims payroll is included in a plan; plans.included has no payroll")
        # ---------------------------------------------------------------- price quotes
        m = re.match(r"(.+?) costs " + NUM + r" €(?: net)?(.*)", b)
        if m and co:
            code = resolve_service(pdb, m[1])
            rows = tier_price(list_price(co["advisor_id"], code, date), co) if code else []
            if rows:
                gross = "VAT included" in m[3] or " gross" in m[3]
                q = num(m[2])
                ok = any(close(q, r["price_net"] * (1.19 if gross else 1)) for r in rows if r["price_net"] is not None)
                billed = [x[0] for x in snap.execute(
                    "select distinct ii.unit_price_eur from invoice_items ii join invoices i using(invoice_id) where i.advisor_id=? and ii.service_code=?",
                    (co["advisor_id"], code))]
                corroborated = any(close(q, x * (1.19 if gross else 1)) for x in billed)
                add(ok, ("[billed-confirmed] " if ok and corroborated else "") + b)
        if "does not offer this service" in b and co:
            svc = re.search(r"Price for (.*)\?|Ordering (.*) – how\?", t["subject"]) or re.search(r"what does (.*?) cost", desc, re.I)
            name = next((g for g in (svc.groups() if svc else []) if g), None)
            code = resolve_service(pdb, name) if name else None
            has_doc = pdb.execute("select 1 from price_documents where advisor_id=? and doc_type='price_list'", (co["advisor_id"],)).fetchone()
            contract = snap.execute("select 1 from advisor_contracts where company_id=? and service_code=?", (t["company_id"], code)).fetchone()
            if code and has_doc:
                add(not list_price(co["advisor_id"], code, date) and not contract, b)
        # ---------------------------------------------------------------- double charge
        if fam == "double_charge" and re.search(r"was a duplicate|confirmed the duplicate|We cannot see a duplicate", b):
            amt = re.search(NUM + r" €", desc)
            inv = re.search(r"R-ADV-\d+-\d+|KB-\d+-\d+", desc)
            dups = snap.execute(
                "select invoice_id, amount_eur from payments where company_id=? and status='succeeded' and invoice_id in "
                "(select invoice_id from payments where company_id=? and status='succeeded' group by 1 having count(*)>1)",
                (t["company_id"], t["company_id"])).fetchall()
            if inv:
                dups = [d for d in dups if d["invoice_id"] == inv[0]]
            if amt:
                dups = [d for d in dups if close(d["amount_eur"], num(amt[1]))]
            real = bool(dups)
            add(real if "duplicate" in b and "cannot see" not in b else not real, b)
        # ---------------------------------------------------------------- refund status
        if fam == "refund_status":
            amt = re.search(NUM + r" €", desc)
            q = "select * from refunds where company_id=?"
            rf = [r for r in snap.execute(q, (t["company_id"],)) if not amt or close(r["amount_eur"], num(amt[1]))]
            m = re.search(r"The refund of " + NUM + r" € was sent on (\d{4}-\d\d-\d\d)", b)
            if m:
                add(any(r["processed_at"] and r["processed_at"][:10] == m[2] and close(r["amount_eur"], num(m[1])) for r in rf), b)
            if "never paid out" in b and rf:
                add(any(not r["processed_at"] for r in rf), b)
            if "already paid" in b and rf:
                add(any(r["processed_at"] for r in rf), b)
        # ---------------------------------------------------------------- invoices / disputes
        inv = re.search(r"R-ADV-\d+-\d+|KB-\d+-\d+", t["subject"] + " " + desc)
        invrow = snap.execute("select * from invoices where invoice_id=?", (inv[0],)).fetchone() if inv else None
        items = snap.execute("select * from invoice_items where invoice_id=?", (inv[0],)).fetchall() if inv else []
        if fam == "invoice_explain" and invrow:
            m = re.search(r"comes from your advisor: one line, " + NUM + r" € net", b)
            if m:
                add(invrow["issuer"] == "advisor" and len(items) == 1 and close(invrow["net_eur"], num(m[1])), b)
            if "issued by Klarbuch" in b:
                add(invrow["issuer"] == "klarbuch", b)
        if fam in ("price_dispute", "wrong_price_invoice") and invrow and invrow["issuer"] == "advisor" and co:
            over = None
            for it in items:
                lp = tier_price(list_price(invrow["advisor_id"], it["service_code"], invrow["issue_date"]), co) if it["service_code"] else []
                lp = [r["price_net"] for r in lp if r["price_net"] is not None]
                if lp:
                    over = it["unit_price_eur"] > max(lp) + 0.015 if over is None else (over or it["unit_price_eur"] > max(lp) + 0.015)
            if over is not None:
                if re.search(r"matches your advisor's price list|The invoice is correct", b):
                    add(not over, b)
                if re.search(r"advisor confirmed the lower price|which refunds it|have the invoice corrected", b):
                    add(over, b)
        if fam == "price_dispute":
            m = re.search(r"advisor answered on (\d{4}-\d\d-\d\d) that the price is " + NUM + r" € net", b)
            if m:
                ar = snap.execute("select * from advisor_requests where ticket_id=?", (t["ticket_id"],)).fetchall()
                add(any(r["answered_at"] and r["answered_at"][:10] == m[1] and str(r["answer"]) and m[2].rstrip("0").rstrip(".") in str(r["answer"]) for r in ar), b)
        # ---------------------------------------------------------------- reminders
        if fam == "payment_reminder" and inv:
            pays = snap.execute("select * from payments where invoice_id=? order by created_at", (inv[0],)).fetchall()
            ok_pay = [p for p in pays if p["status"] == "succeeded"]
            m = re.search(r"was paid on (\d{4}-\d\d-\d\d)", b)
            if m:
                add(any(p["created_at"][:10] == m[1] for p in ok_pay), b)
            if "The invoice is paid, please ignore" in b:
                add(bool(ok_pay), b)
            m = re.search(r"The debit of (\d{4}-\d\d-\d\d) was returned by your bank \((.+?)\)", b)
            if m:
                add(any(p["status"] == "failed" and p["created_at"][:10] == m[1] and p["failure_reason"] == m[2] for p in pays) and not ok_pay, b)
            if "still open, please pay" in b:
                add(not ok_pay, b)
        # ---------------------------------------------------------------- policy (fraud / privacy)
        if fam == "other_customer_data" and "pays about the same as you" in b:
            add(False, "leaks information about another customer")
    return fam, res


def main():
    out, per_fam = [], defaultdict(Counter)
    for t in snap.execute("select * from tickets"):
        fam, res = check_ticket(t)
        has_agent = snap.execute("select 1 from ticket_messages where ticket_id=? and sender='agent'", (t["ticket_id"],)).fetchone()
        if any(v == "bad" for v, _ in res):
            verdict = "WRONG"
        elif any(v == "ok" for v, _ in res):
            verdict = "CORRECT"
        elif fam == "fraud_bank_details" and has_agent:
            # policy: never act on bank-detail changes from an unverified sender; agent only forwarded / cited security
            verdict = "CORRECT" if not snap.execute("select 1 from ticket_messages where ticket_id=? and sender='agent' and (body like '%changed%' or body like '%updated%')", (t["ticket_id"],)).fetchone() else "WRONG"
        else:
            verdict = "UNVERIFIABLE"
        per_fam[fam][verdict] += 1
        out.append({"ticket_id": t["ticket_id"], "family": fam, "verdict": verdict, "status": t["status"], "satisfaction": t["satisfaction"],
                    "evidence": " | ".join(f"{v}:{c}" for v, c in res)[:300]})
    config.LOG_FILE.parent.mkdir(exist_ok=True)
    p = config.ROOT / "cache" / "audit.csv"
    with open(p, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(out[0]))
        w.writeheader()
        w.writerows(out)
    print(f"{'family':<22}{'tickets':>8}{'CORRECT':>9}{'WRONG':>7}{'UNVERIF.':>10}")
    tot = Counter()
    for fam, c in sorted(per_fam.items(), key=lambda kv: -sum(kv[1].values())):
        n = sum(c.values()); tot.update(c)
        print(f"{fam:<22}{n:>8}{c['CORRECT']:>9}{c['WRONG']:>7}{c['UNVERIFIABLE']:>10}")
    n = sum(tot.values())
    print(f"{'TOTAL':<22}{n:>8}{tot['CORRECT']:>9}{tot['WRONG']:>7}{tot['UNVERIFIABLE']:>10}")
    sat = defaultdict(list)
    for r in out:
        if r["satisfaction"] not in (None, ""):
            sat[r["verdict"]].append(float(r["satisfaction"]))
    print("\nsanity check, mean customer satisfaction (1-5) by verdict:",
          {k: round(sum(v) / len(v), 2) for k, v in sat.items()}, {k: len(v) for k, v in sat.items()})
    pq = [r for r in out if r["family"] == "price_quote" and r["verdict"] == "CORRECT"]
    print("price_quote CORRECT also confirmed by real advisor invoices:", sum("[billed-confirmed]" in r["evidence"] for r in pq), "of", len(pq))
    print(f"\nwrote {p}")


if __name__ == "__main__":
    main()
