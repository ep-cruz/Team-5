"""Read-only data tools the agent can call. Every query is parameterized; nothing here writes.

Replay mode (evaluation): set AS_OF / HIDE_TICKET so the agent only sees what existed on the day the ticket arrived and
cannot see the human resolution of that very ticket (refunds, credits, advisor answers linked to it)."""
import contextvars
import json
import sqlite3
from contextlib import closing

from . import config

_queue = None  # set by run.py so tools can see post-cutoff records

AS_OF = contextvars.ContextVar("as_of", default=None)  # "YYYY-MM-DD HH:MM:SS" or None (live)
HIDE_TICKET = contextvars.ContextVar("hide_ticket", default=None)


def set_queue(q):
    global _queue
    _queue = q


def _db(path):
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    return con


def _rows(sql, args=()):
    with closing(_db(config.SNAPSHOT_DB)) as con:
        return [dict(r) for r in con.execute(sql, args)]


def _recent(table, company_id):
    """Records created after the snapshot cutoff (released as the run progresses)."""
    if _queue is None or AS_OF.get():
        return []
    try:
        return _queue.records(table, company_id=company_id)
    except Exception:
        return []


def _before(ts, as_of):
    return ts is not None and ts <= as_of


# --------------------------------------------------------------------------- company
def get_company_overview(company_id: str, sender_email: str = "") -> dict:
    co = _rows("select * from companies where company_id=?", (company_id,))
    if not co:
        return {"error": "unknown company"}
    co = co[0]
    as_of = AS_OF.get()
    subs = _rows(
        "select s.*, p.name plan_name, p.max_users, p.bank_accounts, p.included, "
        "p.monthly_price_eur, p.annual_price_eur from subscriptions s "
        "join plans p using(plan_id) where company_id=? order by start_date desc",
        (company_id,),
    )
    contracts = _rows(
        "select service_code,service_name,started_at,ended_at from advisor_contracts where company_id=?",
        (company_id,),
    )
    if as_of:
        subs = [s for s in subs if s["start_date"] <= as_of[:10]]
        for s in subs:  # cancellations that happened after the ticket are not known yet
            if s["end_date"] and s["end_date"] > as_of[:10]:
                s["end_date"], s["status"] = None, "active"
        contracts = [c for c in contracts if c["started_at"] <= as_of[:10]]
        if co.get("cancelled_at") and co["cancelled_at"] > as_of[:10]:
            co["cancelled_at"], co["status"] = None, "active"
    else:
        subs += [dict(r, source="post_cutoff") for r in _recent("subscriptions", company_id)]
    contacts = _rows("select contact_id,name,email,role,language,is_primary from contacts where company_id=?", (company_id,))
    advisor = _rows(
        "select advisor_id,name,firm,city,email,phone from advisors where advisor_id=?",
        (co["advisor_id"],),
    )
    sender_ok = None
    if sender_email:
        sender_ok = any(c["email"].lower() == sender_email.lower() for c in contacts)
    return {
        "company": co,
        "subscriptions": subs[:3],
        "contacts": contacts,
        "sender_is_registered_contact": sender_ok,
        "advisor": advisor[0] if advisor else None,
        "advisor_services_contracted": contracts,
    }


# --------------------------------------------------------------------------- billing
def get_billing(company_id: str, limit: int = 12) -> dict:
    as_of, hide = AS_OF.get(), HIDE_TICKET.get()
    if as_of:
        inv = _rows(
            "select * from invoices where company_id=? and issue_date<=? order by issue_date desc limit ?",
            (company_id, as_of[:10], limit),
        )
    else:
        inv = _rows("select * from invoices where company_id=? order by issue_date desc limit ?", (company_id, limit))
        inv += _recent("invoices", company_id)
    ids = [i["invoice_id"] for i in inv]
    items, pays = [], []
    for iid in ids:
        items += _rows("select * from invoice_items where invoice_id=?", (iid,))
        pays += _rows("select * from payments where invoice_id=?", (iid,))
    if as_of:
        pays = [p for p in pays if p["created_at"] <= as_of]
    else:
        pays += [p for p in _recent("payments", company_id) if p.get("invoice_id") not in ids]
    refunds = _rows("select * from refunds where company_id=?", (company_id,))
    credits = _rows("select * from credits where company_id=?", (company_id,))
    if as_of:
        refunds = [r for r in refunds if r["requested_at"] <= as_of and r["ticket_id"] != hide]
        for r in refunds:
            if r["processed_at"] and r["processed_at"] > as_of:
                r["processed_at"] = None
        credits = [c for c in credits if c["granted_at"] <= as_of and c["ticket_id"] != hide]
    return {"invoices": inv, "invoice_items": items, "payments": pays, "refunds": refunds, "credits": credits}


def find_duplicate_charges(company_id: str) -> dict:
    """A REAL duplicate = 2+ succeeded payments for the SAME invoice_id.
    Two similar amounts on DIFFERENT invoices are NOT duplicates."""
    b = get_billing(company_id, limit=60)
    by_inv = {}
    for p in b["payments"]:
        if p.get("status") == "succeeded":
            by_inv.setdefault(p["invoice_id"], []).append(p)
    dups = {k: v for k, v in by_inv.items() if len(v) > 1}
    refunded = {r["payment_id"] for r in b["refunds"] if r["processed_at"]}
    out = []
    for inv_id, plist in dups.items():
        plist.sort(key=lambda p: p["created_at"])
        extra = plist[1:]
        out.append(
            {
                "invoice_id": inv_id,
                "payments": plist,
                "extra_payment_ids": [p["payment_id"] for p in extra],
                "amount_to_refund_eur": round(sum(p["amount_eur"] for p in extra), 2),
                "already_refunded": all(p["payment_id"] in refunded for p in extra),
            }
        )
    return {"duplicates": out, "note": "empty list = no real duplicate payment exists"}


# --------------------------------------------------------------------------- prices
def lookup_advisor_price(company_id: str, service: str, date: str = "") -> dict:
    """Prices of the customer's own advisor from the verified price database (net)."""
    from . import prices

    return prices.lookup(company_id, service, AS_OF.get() or date)


def get_plan_catalog() -> dict:
    return {"plans": _rows("select * from plans")}


def get_invoice(company_id: str, invoice_id: str) -> dict:
    """One invoice with items and payments. Refuses invoices of other companies."""
    as_of = AS_OF.get()
    inv = _rows("select * from invoices where invoice_id=?", (invoice_id,))
    if not inv:
        inv = [r for r in _recent("invoices", company_id) if r.get("invoice_id") == invoice_id]
    if not inv or (as_of and inv[0]["issue_date"] > as_of[:10]):
        return {"error": "invoice not found"}
    inv = inv[0]
    if inv["company_id"] != company_id:
        return {"error": "invoice does not belong to this customer"}
    items = _rows("select * from invoice_items where invoice_id=?", (invoice_id,))
    if not items:
        items = [r for r in _recent("invoice_items", company_id) if r.get("invoice_id") == invoice_id]
    pays = _rows("select * from payments where invoice_id=?", (invoice_id,))
    if as_of:
        pays = [p for p in pays if p["created_at"] <= as_of]
    adv = _rows("select advisor_id,name,firm from advisors where advisor_id=?", (inv.get("advisor_id"),)) if inv.get("advisor_id") else []
    return {"invoice": inv, "items": items, "payments": pays, "issued_by_advisor": adv[0] if adv else None}


def companies_for_email(email: str) -> dict:
    """All companies this sender email is a registered contact of (to detect ambiguity)."""
    rows = _rows(
        "select c.company_id, c.name from contacts k join companies c using(company_id) where lower(k.email)=lower(?)",
        (email,),
    )
    return {"companies": rows}


TOOL_FUNCS = {
    "get_company_overview": get_company_overview,
    "get_billing": get_billing,
    "find_duplicate_charges": find_duplicate_charges,
    "lookup_advisor_price": lookup_advisor_price,
    "get_plan_catalog": get_plan_catalog,
    "get_invoice": get_invoice,
    "companies_for_email": companies_for_email,
}

TOOL_SCHEMAS = [
    {
        "name": "get_company_overview",
        "description": "Customer's company, plan/subscription, registered contacts, advisor and contracted advisor services. Pass the sender's email to learn whether it belongs to a registered contact.",
        "input_schema": {
            "type": "object",
            "properties": {"company_id": {"type": "string"}, "sender_email": {"type": "string"}},
            "required": ["company_id"],
        },
    },
    {
        "name": "get_billing",
        "description": "Recent invoices (Klarbuch and advisor), their items, payments, refunds and credits for the company.",
        "input_schema": {
            "type": "object",
            "properties": {"company_id": {"type": "string"}},
            "required": ["company_id"],
        },
    },
    {
        "name": "find_duplicate_charges",
        "description": "Checks payments for REAL duplicates (two succeeded payments on the same invoice) and whether they were already refunded.",
        "input_schema": {
            "type": "object",
            "properties": {"company_id": {"type": "string"}},
            "required": ["company_id"],
        },
    },
    {
        "name": "lookup_advisor_price",
        "description": "Price of an advisor service (e.g. 'bookkeeping', 'tax audit', 'salary processing', 'VAT return') for the customer's own advisor, from the verified price database. Returns net prices, tiers, unit, validity date and source file. Never quote prices from memory.",
        "input_schema": {
            "type": "object",
            "properties": {
                "company_id": {"type": "string"},
                "service": {"type": "string", "description": "service name as the customer wrote it"},
            },
            "required": ["company_id", "service"],
        },
    },
    {
        "name": "get_invoice",
        "description": "One invoice by number (e.g. R-ADV-072-0012 or KB-2025-000187) with its line items, payments and issuer. Only works for the customer's own invoices.",
        "input_schema": {
            "type": "object",
            "properties": {"company_id": {"type": "string"}, "invoice_id": {"type": "string"}},
            "required": ["company_id", "invoice_id"],
        },
    },
    {
        "name": "companies_for_email",
        "description": "Which companies the sender's email is registered for. If more than one, ask the customer which company they mean before sharing any company data.",
        "input_schema": {"type": "object", "properties": {"email": {"type": "string"}}, "required": ["email"]},
    },
    {
        "name": "get_plan_catalog",
        "description": "Klarbuch plans (Start/Business/Pro): prices, user limit, bank accounts, what is included.",
        "input_schema": {"type": "object", "properties": {}},
    },
]


def run_tool(name: str, args: dict) -> str:
    fn = TOOL_FUNCS.get(name)
    if not fn:
        return json.dumps({"error": f"unknown tool {name}"})
    try:
        return json.dumps(fn(**args), default=str, ensure_ascii=False)
    except Exception as e:  # tool errors go back to the model, not up the stack
        return json.dumps({"error": f"{type(e).__name__}: {e}"})
