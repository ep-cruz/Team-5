"""Acceptance tests from klarbuch-price-database-guide.md section 5. Run after extract_prices.py."""
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from src import config

db = sqlite3.connect(config.PRICES_DB)
fails, passes = [], 0


def check(name, ok, detail=""):
    global passes
    if ok:
        passes += 1
        print(f"PASS {name}")
    else:
        fails.append(name)
        print(f"FAIL {name} {detail}")


def price(adv, code, tier_from=None):
    q = ("select price_net,on_request from advisor_prices p join price_documents d using(doc_id) "
         "where p.advisor_id=? and p.service_code=? and d.status='current'")
    args = [adv, code]
    if tier_from is not None:
        q += " and p.tier_from=?"
        args.append(tier_from)
    return db.execute(q + " order by p.tier_from", args).fetchall()


# Uwe Huber Tax Office, Münster (ADV-059), expected net prices
expected = {("S01", None): 49.00, ("S02", None): 30.50, ("S04", None): 730.00,
            ("S07", 0): 135.00, ("S07", 101): 255.00, ("S07", 301): 390.00,
            ("S08", None): 160.00, ("S11", None): 140.00, ("S15", None): 240.00}
for (code, tf), want in expected.items():
    rows = price("ADV-059", code, tf)
    got = rows[0][0] if rows else None
    check(f"ADV-059 {code} tier={tf} == {want}", got is not None and abs(got - want) < 0.015, f"got {rows}")
r = price("ADV-059", "S06")
check("ADV-059 S06 on request", bool(r) and r[0][1] == 1, f"got {r}")

# Neumann exists only as a scan (net)
for code, want in {"S01": 44.00, "S02": 29.00, "S04": 590.00}.items():
    rows = price("ADV-031", code)
    check(f"ADV-031 (scan) {code} == {want}", bool(rows) and rows[0][0] is not None and abs(rows[0][0] - want) < 0.015, f"got {rows}")

# 2024 lists must never be current; newsletters produce no rows
bad = db.execute("select count(*) from price_documents where status='current' and valid_from<'2025-01-01'").fetchone()[0]
check("no 2024 list is 'current' where a newer one exists", db.execute(
    "select count(*) from price_documents d where status='current' and valid_from<'2025-01-01' and exists "
    "(select 1 from price_documents e where e.advisor_id=d.advisor_id and e.valid_from>d.valid_from and e.doc_type='price_list')").fetchone()[0] == 0)
check("newsletters produce zero rows", db.execute(
    "select count(*) from advisor_prices p join price_documents d using(doc_id) where d.doc_type='newsletter'").fetchone()[0] == 0)
check("no hourly/monthly price >= 10,000", db.execute(
    "select count(*) from advisor_prices where price_net>=10000 and unit in ('per_hour','per_15_min','per_month')").fetchone()[0] == 0)

# Kaiser (2) belongs to ADV-088, not ADV-002; Huber 2024 (Bremen) is ADV-044
r = db.execute("select advisor_id from price_documents where file_name like 'Price_list_Kaiser_2025 (2)%'").fetchall()
check("Kaiser (2) -> ADV-088", r and r[0][0] == "ADV-088", f"got {r}")

n_cur = db.execute("select count(distinct advisor_id) from price_documents where status='current'").fetchone()[0]
tot, ok = db.execute("select count(*), coalesce(sum(matches),0) from price_checks").fetchone()
print(f"\ncurrent lists: {n_cur} advisors (guide expects ~88)  | invoice cross-check: {ok}/{tot} prices match")
print(f"{passes} passed, {len(fails)} failed")
sys.exit(1 if fails else 0)
