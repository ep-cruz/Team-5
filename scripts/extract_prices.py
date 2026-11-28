"""Build data/prices.db from the advisor price-list PDFs (guide: klarbuch-price-database-guide.md).

Pipeline: md5 de-dup -> text (pypdf) or PDF-as-image for scans -> find the price page ->
LLM extracts rows with a strict JSON schema -> normalise to NET -> match advisor by email/phone/city ->
version by valid_from -> validate against invoices.

Usage: python scripts/extract_prices.py [--limit N] [--workers 8]
"""
import argparse
import base64
import hashlib
import io
import json
import re
import sqlite3
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import pypdf

from src import config
from src.llm import LLM, extract_json

SERVICES = {
    "S01": ("VAT advance return", "VAT"),
    "S02": ("Payroll", "Payroll"),
    "S03": ("Annual financial statements (balance sheet)", "Annual statements"),
    "S04": ("Profit determination (EÜR)", "Annual statements"),
    "S05": ("Income tax return", "Tax returns"),
    "S06": ("Corporate and trade tax returns", "Tax returns"),
    "S07": ("Bookkeeping", "Bookkeeping"),
    "S08": ("Tax audit support", "Advice"),
    "S09": ("Objection to a tax assessment", "Advice"),
    "S10": ("EC sales list / recapitulative statement", "VAT"),
    "S11": ("Tax advice by the hour", "Advice"),
    "S12": ("Company formation advice", "Other"),
    "S13": ("Fixed asset accounting", "Bookkeeping"),
    "S14": ("Travel expense report", "Payroll"),
    "S15": ("Property tax return", "Tax returns"),
    "S16": ("Cash book keeping", "Bookkeeping"),
    "S17": ("Succession / business handover advice", "Advice"),
    "S18": ("Social security audit (DRV)", "Other"),
}
ALIASES = {
    "S01": ["Advance VAT return", "VAT advance return", "VAT pre-return", "VAT return incl. submission"],
    "S02": ["Payroll", "Payroll and salary accounting", "Payroll per employee", "Salary processing", "Wage accounting"],
    "S03": ["Annual financial statements (balance sheet)", "Annual statements under HGB", "Balance sheet incl. P&L", "Preparation of annual statements"],
    "S04": ["Cash-basis profit statement (EÜR)", "EÜR", "Income-surplus statement incl. EÜR annex", "Profit determination (EÜR)"],
    "S05": ["Income tax incl. annexes", "Income tax return", "Personal income tax return", "Private tax return (entrepreneur)"],
    "S06": ["Business tax returns (GmbH)", "CIT/trade tax returns", "Corporate and trade tax returns", "Corporate tax returns"],
    "S07": ["Bookkeeping", "Financial accounting", "Monthly bookkeeping", "Ongoing accounting", "Ongoing bookkeeping"],
    "S08": ["Accompaniment of tax audit", "Support during tax audits", "Tax audit", "Tax audit support"],
    "S09": ["Appeal against tax assessment", "Objection proceedings", "Objection to a tax assessment", "Review of assessment & objection"],
    "S11": ["Consultation hour", "Phone and email advice (beyond retainer)", "Planning advice", "Tax advice"],
    "S13": ["Asset register & depreciation", "Fixed asset accounting", "Monthly fixed asset accounting"],
    "S15": ["Property tax declaration", "Property tax return", "Property tax value declaration"],
    "S16": ["Cash accounting (cash businesses)", "Cash book & cash audit", "Cash book keeping"],
}
UNITS = ["per_filing", "per_month", "per_payroll_run", "per_15_min", "per_hour", "fixed"]

SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["doc_type", "advisor_email", "advisor_phone", "advisor_city", "valid_from", "vat_basis", "rows"],
    "properties": {
        "doc_type": {"type": "string", "enum": ["price_list", "newsletter", "other"]},
        "advisor_email": {"type": "string"},
        "advisor_phone": {"type": "string"},
        "advisor_city": {"type": "string"},
        "valid_from": {"type": "string", "description": "YYYY-MM-DD from the footer, or empty"},
        "vat_basis": {"type": "string", "enum": ["net", "gross"], "description": "'plus 19 % VAT' = net, 'incl. 19 % VAT' = gross"},
        "rows": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["service_name", "service_code", "price", "on_request", "unit", "tier_basis", "tier_from", "tier_to", "source_text"],
                "properties": {
                    "service_name": {"type": "string"},
                    "service_code": {"type": "string", "enum": list(SERVICES) + ["OTHER"]},
                    "price": {"type": "number", "description": "amount exactly as printed; 0 when on request"},
                    "on_request": {"type": "boolean"},
                    "unit": {"type": "string", "enum": UNITS},
                    "tier_basis": {"type": "string", "enum": ["none", "bookings_per_month", "annual_revenue"]},
                    "tier_from": {"type": "integer"},
                    "tier_to": {"type": "integer", "description": "-1 = no upper limit"},
                    "source_text": {"type": "string"},
                },
            },
        },
    },
}

PROMPT = f"""You extract an advisor's own price list into JSON.
Rules: copy amounts EXACTLY as printed; never invent services or prices; one row per tier
("up to 100 bookings/month: X / up to 300: Y / above: Z" = 3 rows: 0-100, 101-300, 301-(-1));
"above ... on request" = a row with on_request=true and price 0; tier_basis 'none' and tier_from 0, tier_to -1 when there are no tiers.
Ignore statutory fee tables ("Table A", "up to 3,900,200  4,380.64 €") and general terms.
If the document has no prices (newsletter) return doc_type 'newsletter' and no rows.
service_code: map the service to one of these codes (aliases shown), use OTHER if none fits:
{json.dumps({k: [SERVICES[k][0]] + ALIASES.get(k, []) for k in SERVICES}, ensure_ascii=False)}
unit: per_filing (per filing/submission/return/declaration), per_payroll_run (per payroll run, per employee/month),
per_month (monthly, flat monthly, per month, by bookings per month), per_15_min, per_hour (per started hour/per hour),
fixed (flat fee, fixed price, by annual revenue).
advisor_email/phone/city come from the header line 'Tax advisor <Name> · <City> · <Phone> · <Email>'; valid_from and VAT basis from the footer."""

UNIT_WORDS = re.compile(r"per filing|per submission|per return|flat fee|fixed price|per started hour|on request|per 15 minutes|monthly|per month", re.I)
STAT_LINE = re.compile(r"^\s*up to [\d,\.]+\s+[\d,\.]+\s*€\s*$", re.M)


def page_texts(reader):
    return [(p.extract_text() or "") for p in reader.pages]


def pick_price_page(texts):
    best, best_score = 0, -1
    for i, t in enumerate(texts):
        if re.search(r"Table A|statutory table|General terms", t, re.I):
            continue
        if t.count("€") < 3:
            continue  # legal-text pages mention 'monthly' etc. but carry no amounts
        score = t.count("€") * 3 + len(UNIT_WORDS.findall(t)) - len(STAT_LINE.findall(t)) * 5
        if score > best_score:
            best, best_score = i, score
    return best


def one_page_pdf(reader, idx):
    w = pypdf.PdfWriter()
    w.add_page(reader.pages[idx])
    buf = io.BytesIO()
    w.write(buf)
    return buf.getvalue()


HEADER_RE = re.compile(r"Tax advisor[^\n]*?·\s*(?P<city>[^·\n]+?)\s*·\s*(?P<phone>\+[\d ]+?)\s*·\s*(?P<email>\S+@\S+)")
FOOTER_RE = re.compile(r"valid from\s*(\d{4}-\d{2}-\d{2})\s*·\s*(?:All prices )?(plus|incl\.)\s*19", re.I)


def doc_meta(texts):
    """Header/footer via regex over all pages (guide step 3-4); more reliable than the LLM on the price page."""
    full = "\n".join(texts)
    out = {}
    m = HEADER_RE.search(full)
    if m:
        out.update(advisor_city=m["city"].strip(), advisor_phone=m["phone"].strip(), advisor_email=m["email"].strip())
    m = FOOTER_RE.search(full)
    if m:
        out.update(valid_from=m.group(1), vat_basis="net" if m.group(2).lower() == "plus" else "gross")
    return out


def scan_images(reader):
    """Embedded page images of an image-only PDF, as data URIs (no poppler needed)."""
    parts = []
    for page in reader.pages[:4]:
        for img in page.images[:1]:
            ext = (img.name.rsplit(".", 1)[-1] or "png").lower().replace("jpg", "jpeg")
            parts.append({"type": "image_url", "image_url": {"url": f"data:image/{ext};base64,{base64.b64encode(img.data).decode()}"}})
    return parts


def extract(llm, path: Path):
    raw = path.read_bytes()
    md5 = hashlib.md5(raw).hexdigest()
    cache = config.ROOT / "cache" / "extract" / f"{md5}.json"
    if cache.exists():
        return json.loads(cache.read_text())
    reader = pypdf.PdfReader(io.BytesIO(raw))
    texts = page_texts(reader)
    is_scan = len("".join(texts[:2]).strip()) < 50
    page = None
    if is_scan:
        content = [{"type": "text", "text": "Extract this scanned price list. Return JSON only."}] + scan_images(reader)
    else:
        page = pick_price_page(texts) if len(texts) > 4 else 0
        body = texts[page] if len(texts) > 4 else "\n\f\n".join(texts)
        content = f"Price list text (file page {page + 1} of {len(texts)}):\n\n{body}\n\nReturn JSON only."
    sys_prompt = PROMPT + "\n\nReturn ONLY a JSON object matching this JSON Schema, no prose:\n" + json.dumps(SCHEMA)
    msg = llm.chat([{"role": "system", "content": sys_prompt}, {"role": "user", "content": content}], max_tokens=8000)
    data = extract_json(msg["content"])
    data.setdefault("rows", [])
    for r in data["rows"]:
        r.setdefault("tier_basis", "none"); r.setdefault("tier_from", 0); r.setdefault("tier_to", -1)
        r.setdefault("on_request", False); r.setdefault("price", 0); r.setdefault("service_code", "OTHER"); r.setdefault("source_text", "")
    data["_page"] = None if page is None else page + 1
    data["_is_scan"] = is_scan
    data["_md5"] = md5
    if not is_scan:
        data.update(doc_meta(texts))
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_text(json.dumps(data))
    return data


def digits(s):
    return re.sub(r"\D", "", s or "")


def match_advisor(snap, d):
    email = (d["advisor_email"] or "").lower().strip()
    cands = snap.execute("select * from advisors where lower(email)=?", (email,)).fetchall()
    if len(cands) > 1:
        by_phone = [c for c in cands if digits(c["phone"]) and digits(c["phone"]) == digits(d["advisor_phone"])]
        cands = by_phone or [c for c in cands if (c["city"] or "").lower() == (d["advisor_city"] or "").lower()] or cands
    if not cands and d["advisor_phone"]:
        cands = snap.execute("select * from advisors").fetchall()
        cands = [c for c in cands if digits(c["phone"]) == digits(d["advisor_phone"])]
    return cands[0]["advisor_id"] if len(cands) == 1 else None


def init_db(db):
    db.executescript(
        """
        DROP TABLE IF EXISTS services; DROP TABLE IF EXISTS service_aliases; DROP TABLE IF EXISTS price_documents;
        DROP TABLE IF EXISTS advisor_prices; DROP TABLE IF EXISTS price_checks;
        CREATE TABLE services(service_code TEXT PRIMARY KEY, name TEXT NOT NULL, category TEXT);
        CREATE TABLE service_aliases(alias TEXT PRIMARY KEY, service_code TEXT NOT NULL);
        CREATE TABLE price_documents(doc_id TEXT PRIMARY KEY, advisor_id TEXT, file_name TEXT NOT NULL, md5 TEXT, page INTEGER,
          is_scan INTEGER NOT NULL DEFAULT 0, doc_type TEXT NOT NULL, valid_from DATE, vat_in_source TEXT, status TEXT NOT NULL,
          loaded_at DATETIME DEFAULT CURRENT_TIMESTAMP);
        CREATE TABLE advisor_prices(price_id INTEGER PRIMARY KEY, advisor_id TEXT NOT NULL, service_code TEXT NOT NULL,
          service_name TEXT, tier_basis TEXT NOT NULL DEFAULT 'none', tier_from INTEGER, tier_to INTEGER, price_net NUMERIC,
          on_request INTEGER NOT NULL DEFAULT 0, unit TEXT NOT NULL, valid_from DATE NOT NULL, valid_to DATE, doc_id TEXT NOT NULL,
          source_text TEXT);
        CREATE INDEX idx_prices_lookup ON advisor_prices(advisor_id, service_code, valid_from);
        CREATE TABLE price_checks(advisor_id TEXT, service_code TEXT, tier_from INTEGER, list_price_net NUMERIC, billed_price_net NUMERIC,
          invoice_count INTEGER, matches INTEGER, checked_on DATE);
        """
    )
    for code, (name, cat) in SERVICES.items():
        db.execute("insert into services values (?,?,?)", (code, name, cat))
        for a in [name] + ALIASES.get(code, []):
            db.execute("insert or ignore into service_aliases values (?,?)", (a.lower().strip(), code))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--workers", type=int, default=8)
    args = ap.parse_args()

    llm = LLM()
    files = sorted(config.PDF_DIR.glob("*.pdf"))
    seen, uniq = set(), []
    for f in files:  # step 1: de-duplicate by content hash
        h = hashlib.md5(f.read_bytes()).hexdigest()
        if h not in seen:
            seen.add(h)
            uniq.append(f)
    if args.limit:
        uniq = uniq[: args.limit]
    print(f"{len(files)} files, {len(uniq)} unique", flush=True)

    results = {}
    with ThreadPoolExecutor(args.workers) as ex:
        futs = {ex.submit(extract, llm, f): f for f in uniq}
        for i, fut in enumerate(as_completed(futs), 1):
            f = futs[fut]
            try:
                results[f] = fut.result()
                print(f"[{i}/{len(uniq)}] ok  {f.name} rows={len(results[f]['rows'])}", flush=True)
            except Exception as e:
                print(f"[{i}/{len(uniq)}] ERR {f.name}: {e}", flush=True)

    snap = sqlite3.connect(f"file:{config.SNAPSHOT_DB}?mode=ro", uri=True)
    snap.row_factory = sqlite3.Row
    config.PRICES_DB.unlink(missing_ok=True)
    db = sqlite3.connect(config.PRICES_DB)
    init_db(db)

    docs = []
    for n, (f, d) in enumerate(sorted(results.items(), key=lambda kv: kv[0].name), 1):
        adv = match_advisor(snap, d) if d["doc_type"] == "price_list" else None
        status = "needs_review" if (d["doc_type"] == "price_list" and not adv) else "superseded"
        doc_id = f"D-{n:04d}"
        db.execute(
            "insert into price_documents(doc_id,advisor_id,file_name,md5,page,is_scan,doc_type,valid_from,vat_in_source,status) values (?,?,?,?,?,?,?,?,?,?)",
            (doc_id, adv, f.name, d["_md5"], d["_page"], int(d["_is_scan"]), d["doc_type"], d["valid_from"] or None, d["vat_basis"], status),
        )
        docs.append((doc_id, adv, d))

    # step 8: version per advisor; the newest list is current
    by_adv = {}
    for doc_id, adv, d in docs:
        if adv and d["doc_type"] == "price_list" and d["valid_from"] and d["rows"]:
            by_adv.setdefault(adv, []).append((d["valid_from"], doc_id, d))
    for adv, lst in by_adv.items():
        lst.sort(key=lambda x: x[0])
        for i, (vf, doc_id, d) in enumerate(lst):
            nxt = lst[i + 1][0] if i + 1 < len(lst) else None
            # a 2024 list with nothing newer is OUTDATED (4% match invoices): never 'current', so no price is quoted from it
            status = "superseded" if nxt else ("needs_review" if vf < "2025-01-01" else "current")
            db.execute("update price_documents set status=? where doc_id=?", (status, doc_id))
            for r in d["rows"]:
                if r["service_code"] == "OTHER" and not r["service_name"]:
                    continue
                price = None
                if not r["on_request"]:
                    price = round(r["price"] / 1.19, 2) if d["vat_basis"] == "gross" else round(r["price"], 2)
                    if price >= 10000 and r["unit"] in ("per_hour", "per_15_min", "per_month"):
                        continue  # guard against absurd values (the 641,000 EUR class of error)
                db.execute(
                    "insert into advisor_prices(advisor_id,service_code,service_name,tier_basis,tier_from,tier_to,price_net,on_request,unit,valid_from,valid_to,doc_id,source_text) values (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (adv, r["service_code"], r["service_name"], r["tier_basis"], r["tier_from"],
                     None if r["tier_to"] == -1 else r["tier_to"], price, int(r["on_request"]), r["unit"], vf, nxt, doc_id, r["source_text"]),
                )
    db.commit()

    # step 9: validate against what advisors actually billed
    db.execute("delete from price_checks")
    rows = db.execute(
        "select p.advisor_id,p.service_code,p.tier_from,p.price_net,p.valid_from,p.doc_id from advisor_prices p "
        "join price_documents d using(doc_id) where d.status='current' and p.on_request=0"
    ).fetchall()
    for adv, svc, tf, price, vf, doc_id in rows:
        top = snap.execute(
            "select ii.unit_price_eur u, count(*) n from invoice_items ii join invoices i using(invoice_id) "
            "where i.issuer='advisor' and i.advisor_id=? and ii.service_code=? and i.issue_date>=? group by 1 order by n desc limit 1",
            (adv, svc, vf),
        ).fetchone()
        if top:
            db.execute("insert into price_checks values (?,?,?,?,?,?,?,date('now'))", (adv, svc, tf, price, top["u"], top["n"], int(abs(top["u"] - price) < 0.015)))
    db.commit()
    tot = db.execute("select count(*), sum(matches) from price_checks").fetchone()
    cur = db.execute("select count(distinct advisor_id) from price_documents where status='current'").fetchone()[0]
    print(f"done: {cur} advisors with a current list; invoice cross-check {tot[1]}/{tot[0]} prices match")


if __name__ == "__main__":
    main()
