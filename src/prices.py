"""Price lookup against data/prices.db (built by scripts/extract_prices.py). Net prices only."""
import difflib
import sqlite3
from contextlib import closing

from . import config

KEYWORDS = {  # quick keyword -> service_code before fuzzy matching
    "vat": "S01", "umsatzsteuer": "S01", "payroll": "S02", "salary": "S02", "wage": "S02",
    "balance sheet": "S03", "annual": "S03", "eür": "S04", "eur ": "S04", "profit": "S04",
    "income tax": "S05", "private tax": "S05", "corporate": "S06", "trade tax": "S06", "cit": "S06",
    "bookkeeping": "S07", "accounting": "S07", "audit": "S08", "objection": "S09", "appeal": "S09",
    "assessment": "S09", "ec sales": "S10", "recapitulative": "S10", "advice": "S11", "consult": "S11",
    "planning": "S11", "hour": "S11", "formation": "S12", "travel": "S14", "property": "S15",
    "fixed asset": "S13", "asset": "S13", "cash book": "S16", "cash": "S16",
}


def _db():
    con = sqlite3.connect(f"file:{config.PRICES_DB}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    return con


def resolve_service(con, text: str):
    t = (text or "").lower().strip()
    row = con.execute("select service_code from service_aliases where alias=?", (t,)).fetchone()
    if row:
        return row[0]
    for kw, code in KEYWORDS.items():
        if kw in t:
            return code
    aliases = [r[0] for r in con.execute("select alias from service_aliases")]
    m = difflib.get_close_matches(t, aliases, n=1, cutoff=0.6)
    if m:
        return con.execute("select service_code from service_aliases where alias=?", (m[0],)).fetchone()[0]
    return None


def lookup(company_id: str, service: str, date: str = "") -> dict:
    if not config.PRICES_DB.exists():
        return {"status": "price_database_unavailable", "instruction": "Do not quote a price. Escalate to a human."}
    with closing(sqlite3.connect(f"file:{config.SNAPSHOT_DB}?mode=ro", uri=True)) as snap:
        snap.row_factory = sqlite3.Row
        co = snap.execute("select advisor_id,bookings_per_month,annual_revenue_eur from companies where company_id=?", (company_id,)).fetchone()
    if not co:
        return {"status": "unknown_company"}
    with closing(_db()) as con:
        code = resolve_service(con, service)
        if not code:
            return {"status": "service_not_recognised", "instruction": "Ask the customer which service, or escalate."}
        svc = con.execute("select name from services where service_code=?", (code,)).fetchone()[0]
        if date:  # replay: the newest usable list that already existed on that date (never an outdated/unmatched one)
            doc = con.execute(
                "select * from price_documents where advisor_id=? and doc_type='price_list' and status in ('current','superseded') "
                "and valid_from<=? order by valid_from desc limit 1",
                (co["advisor_id"], date[:10]),
            ).fetchone()
        else:
            doc = con.execute(
                "select * from price_documents where advisor_id=? and status='current' order by valid_from desc limit 1",
                (co["advisor_id"],),
            ).fetchone()
        if not doc:
            return {
                "status": "no_current_price_list", "service_code": code, "service": svc, "advisor_id": co["advisor_id"],
                "instruction": "Do NOT guess. Tell the customer the price is being confirmed with their advisor and escalate.",
            }
        rows = [dict(r) for r in con.execute(
            "select tier_basis,tier_from,tier_to,price_net,on_request,unit,source_text from advisor_prices where doc_id=? and service_code=? order by tier_from",
            (doc["doc_id"], code),
        )]
        if not rows:
            return {
                "status": "service_not_in_price_list", "service_code": code, "service": svc, "valid_from": doc["valid_from"],
                "instruction": "Price not listed: do not guess; say it is on request / being confirmed and escalate.",
            }
        for r in rows:
            r["gross_incl_19pct_vat"] = None if r["price_net"] is None else round(r["price_net"] * 1.19, 2)
            r["applies_to_customer"] = None
            if r["tier_basis"] == "bookings_per_month" and co["bookings_per_month"] is not None:
                v = co["bookings_per_month"]
                r["applies_to_customer"] = r["tier_from"] <= v and (r["tier_to"] is None or v <= r["tier_to"])
            if r["tier_basis"] == "annual_revenue" and co["annual_revenue_eur"] is not None:
                v = co["annual_revenue_eur"]
                r["applies_to_customer"] = r["tier_from"] <= v and (r["tier_to"] is None or v <= r["tier_to"])
        chk = con.execute(
            "select avg(matches) from price_checks where advisor_id=?", (co["advisor_id"],)
        ).fetchone()[0]
        return {
            "status": "ok", "service_code": code, "service": svc, "advisor_id": co["advisor_id"],
            "price_list_valid_from": doc["valid_from"], "source_file": doc["file_name"],
            "customer_bookings_per_month": co["bookings_per_month"], "customer_annual_revenue_eur": co["annual_revenue_eur"],
            "list_matches_invoices_share": None if chk is None else round(chk, 2),
            "prices_are": "net (plus 19% VAT); gross shown for convenience", "rows": rows,
        }
