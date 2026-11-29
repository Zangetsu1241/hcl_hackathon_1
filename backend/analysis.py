"""Invoice analysis: PDF extraction, reference matching, duplicate detection,
contract checks and the system recommendation.

Pure functions only (no database access) so the same path serves seeding,
uploads and tests. Money is always ``Decimal``.
"""
from __future__ import annotations

import io
import math
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any, Iterable

from pypdf import PdfReader

CONTRACT_SOURCE = "Shared_Contract_Rules.pdf"
FUEL_CAP_RATE = Decimal("0.08")
SLA_CREDIT_RATE = Decimal("0.02")
SLA_PERIOD = timedelta(hours=24)
GST_RATE = Decimal("0.18")
CONTRACT_SECTIONS = ["Fuel", "Price", "Quantity", "Extra charges", "Delivery SLA", "Exceptions", "Tax"]

IST = timezone(timedelta(hours=5, minutes=30))
PAISE = Decimal("0.01")

PASS = "PASS"
ISSUE = "ISSUE"
NEEDS_INFO = "NEEDS_INFO"
BLOCKED = "BLOCKED"
INFO = "INFO"

READY = "READY_FOR_APPROVAL"
DISPUTE = "DISPUTE_RECOMMENDED"
REVIEW = "HUMAN_REVIEW"

MISSING_PLACEHOLDERS = {"", "not recorded", "n/a", "na", "none", "null", "-", "--", "unknown", "tbd", "pending", "missing"}

RATE_CHANGE_CLAIM = re.compile(r"revised rate|rate (change|increase)|approved by email|amendment|approved rate", re.I)
DELAY_EXCEPTION_CLAIM = re.compile(r"road closure|force majeure|exception|weather|strike|flood|natural disaster|delay approved", re.I)


def money(v: Decimal | None) -> str | None:
    """Format as a decimal string with two places (the API contract)."""
    if v is None:
        return None
    return str(Decimal(v).quantize(PAISE, rounding=ROUND_HALF_UP))


def inr(v: Decimal | None) -> str:
    """Display INR with thousands separators and two decimals, e.g. 12,744.00."""
    if v is None:
        return "—"
    return f"{Decimal(v).quantize(PAISE, rounding=ROUND_HALF_UP):,}"


def qstr(v: Decimal | None) -> str | None:
    if v is None:
        return None
    v = Decimal(v)
    return str(v.quantize(Decimal(1))) if v == v.to_integral_value() else str(v)


def norm_key(*parts: Any) -> str:
    """Normalized matching key: trimmed, whitespace collapsed, case-folded."""
    return "|".join(re.sub(r"\s+", " ", str(p or "")).strip().casefold() for p in parts)


LABELS = {
    "vendor": "vendor",
    "invoice number": "invoice_no",
    "invoice date": "invoice_date",
    "po number": "po_no",
    "shipment id": "shipment_id",
    "quantity": "quantity",
    "unit rate": "unit_rate",
    "line haul": "line_haul",
    "fuel surcharge": "fuel",
    "other charge": "other_charge",
    "subtotal": "subtotal",
    "gst": "gst",
    "invoice total": "total",
    "vendor note": "vendor_note",
    "intake note": "intake_note",
}
FIELD_LABELS = {v: k for k, v in LABELS.items()}
DISPLAY_LABELS = {
    "vendor": "Vendor", "invoice_no": "Invoice number", "invoice_date": "Invoice date", "po_no": "PO number",
    "shipment_id": "Shipment ID", "quantity": "Quantity", "unit_rate": "Unit rate", "line_haul": "Line haul",
    "fuel": "Fuel surcharge", "other_charge": "Other charge", "subtotal": "Subtotal", "gst": "GST",
    "total": "Invoice total", "vendor_note": "Vendor note", "intake_note": "Intake note",
}
MONEY_FIELDS = {"unit_rate", "line_haul", "fuel", "other_charge", "subtotal", "gst", "total"}
QTY_FIELDS = {"quantity"}
REQUIRED_FIELDS = ["vendor", "invoice_no", "po_no", "shipment_id", "quantity", "unit_rate",
                   "line_haul", "fuel", "subtotal", "gst", "total"]
MATERIAL_FIELDS = ["vendor", "invoice_no", "invoice_date", "po_no", "shipment_id", "quantity", "unit_rate",
                   "line_haul", "fuel", "other_charge", "subtotal", "gst", "total"]


def parse_decimal(text: str | None) -> Decimal | None:
    if text is None:
        return None
    cleaned = re.sub(r"(?i)\b(inr|rs\.?)\b|₹|,|\s", "", str(text))
    if not cleaned:
        return None
    try:
        return Decimal(cleaned)
    except InvalidOperation:
        return None


@dataclass
class Extraction:
    fields: dict[str, dict[str, Any]] = field(default_factory=dict)
    readable: bool = True
    error: str | None = None
    page_count: int = 0
    method: str | None = None

    def value(self, name: str):
        f = self.fields.get(name)
        return None if f is None else f.get("value")


_LABEL_ALT = "|".join(re.escape(k) for k in sorted(DISPLAY_LABELS.values(), key=len, reverse=True))
_LINE_START_LABEL = re.compile(rf"(?m)^[ \t]*({_LABEL_ALT})[ \t]*:?(?=[ \t]|$)", re.I)
_COLUMN_LABEL = re.compile(rf"(?m)(?:^|[ ]{{2,}}|\t)[ \t]*({_LABEL_ALT})[ \t]*:?(?=[ \t]|$)", re.I)
_LABEL_TO_KEY = {v.casefold(): k for k, v in DISPLAY_LABELS.items()}


def _typed(key: str, raw: str):
    return parse_decimal(raw) if key in MONEY_FIELDS or key in QTY_FIELDS else raw


def parse_label_values(text: str, page_no: int, pattern: re.Pattern = _LINE_START_LABEL) -> dict[str, dict]:
    """Split page text into label → value spans. Works for all three layouts seen
    across pypdf versions and modes:
      "Vendor\nDelta Freight"   (label and value on separate lines)
      "Vendor Delta Freight"     (same line, space separated)
      "Vendor:   Delta Freight"  (colon / layout-mode columns)
    The value runs from the end of a label to the start of the next label."""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    matches = list(pattern.finditer(text))
    out: dict[str, dict] = {}
    for i, m in enumerate(matches):
        label = m.group(1)
        key = _LABEL_TO_KEY[label.casefold()]
        stop = matches[i + 1].start() if i + 1 < len(matches) else len(text)
        raw = re.sub(r"\s+", " ", text[m.end():stop]).strip(" \t:")
        if not raw or key in out:
            continue
        out[key] = {"label": DISPLAY_LABELS[key], "raw": raw, "value": _typed(key, raw), "page": page_no}
    return out


def _fields_from_pages(pages: list[tuple[int, str]]) -> dict[str, dict]:
    best: dict[str, dict] = {}
    for pattern in (_LINE_START_LABEL, _COLUMN_LABEL):
        fields: dict[str, dict] = {}
        for page_no, text in pages:
            for k, v in parse_label_values(text, page_no, pattern).items():
                fields.setdefault(k, v)
        if _score(fields) > _score(best):
            best = fields
        if _score(best) == len(REQUIRED_FIELDS):
            break
    return best


def _score(fields: dict) -> int:
    return sum(1 for f in REQUIRED_FIELDS if f in fields and fields[f]["value"] not in (None, ""))


def extract_invoice(pdf_bytes: bytes) -> Extraction:
    """Read label/value pairs from a text PDF, keeping the page of each value.
    Tries pypdf's plain text first, then layout mode, and keeps the more complete result."""
    ex = Extraction()
    try:
        reader = PdfReader(io.BytesIO(pdf_bytes))
        ex.page_count = len(reader.pages)
        plain = [(i + 1, (p.extract_text() or "")) for i, p in enumerate(reader.pages)]
    except Exception as e:
        ex.readable = False
        ex.error = f"PDF could not be read: {type(e).__name__}"
        return ex
    ex.fields, ex.method = _fields_from_pages(plain), "plain"
    all_text = [t for _, t in plain]
    if _score(ex.fields) < len(REQUIRED_FIELDS):
        try:
            layout = [(i + 1, (p.extract_text(extraction_mode="layout") or "")) for i, p in enumerate(reader.pages)]
            all_text += [t for _, t in layout]
            alt = _fields_from_pages(layout)
            if _score(alt) > _score(ex.fields):
                ex.fields, ex.method = alt, "layout"
        except Exception:
            pass
    if not any(t.strip() for t in all_text):
        ex.readable = False
        ex.error = "PDF has no extractable text"
    return ex


WORKBOOK_MONEY = {"PO_Unit_Rate_INR", "Invoice_Unit_Rate_INR", "Line_Haul_INR", "Fuel_INR", "Other_Charge_INR", "GST_On_Invoice_INR"}
WORKBOOK_QTY = {"PO_Qty", "Invoice_Qty", "Received_Qty", "Damaged_Qty"}
WORKBOOK_TIME = {"PO_Due_Time", "Carrier_Delivery_Time", "Receiver_Delivery_Time"}


def is_missing(v: Any) -> bool:
    return v is None or (isinstance(v, str) and v.strip().casefold() in MISSING_PLACEHOLDERS)


def parse_time(v: Any) -> datetime | None:
    if is_missing(v):
        return None
    if isinstance(v, datetime):
        return v.replace(tzinfo=IST) if v.tzinfo is None else v
    s = re.sub(r"\s+", " ", str(v)).strip()
    for fmt in ("%d-%b-%Y %H:%M", "%d-%b-%Y %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
        try:
            return datetime.strptime(s, fmt).replace(tzinfo=IST)
        except ValueError:
            pass
    return None


def type_workbook_value(col: str, v: Any) -> Any:
    """Typed value for SQLite storage: Decimal/datetime become ISO/decimal strings; missing → None."""
    if is_missing(v):
        return None
    if col in WORKBOOK_MONEY or col in WORKBOOK_QTY:
        d = parse_decimal(str(v))
        return None if d is None else str(d)
    if col in WORKBOOK_TIME:
        t = parse_time(v)
        return None if t is None else t.isoformat()
    return re.sub(r"\s+", " ", str(v)).strip()


def finding(rule_code, title, outcome, message, *, section=None, observed=None, expected=None,
            difference=None, request=None, sources=None) -> dict:
    return {
        "rule_code": rule_code, "title": title, "section": section, "outcome": outcome,
        "message": message, "observed": observed, "expected": expected,
        "difference": money(difference) if isinstance(difference, Decimal) else difference,
        "request": request, "sources": sources or [],
    }


def pdf_src(ex: Extraction, *names: str) -> list[dict]:
    out = []
    for n in names:
        f = ex.fields.get(n)
        if f:
            out.append({"type": "invoice_pdf", "field": DISPLAY_LABELS[n], "page": f["page"], "raw": f["raw"]})
    return out


def wb_src(ref: dict, *cols: str) -> list[dict]:
    raw = ref.get("raw", {})
    return [{"type": "workbook", "sheet": ref["sheet"], "row": ref["row_number"], "case_id": ref["case_id"],
             "column": c, "raw": None if raw.get(c) is None else str(raw.get(c))} for c in cols]


def contract_src(*sections: str) -> list[dict]:
    return [{"type": "contract", "document": CONTRACT_SOURCE, "page": 1, "section": s} for s in sections]


def ref_dec(ref: dict, col: str) -> Decimal | None:
    v = ref["data"].get(col)
    return None if v is None else Decimal(v)


def ref_time(ref: dict, col: str) -> datetime | None:
    v = ref["data"].get(col)
    return None if v is None else datetime.fromisoformat(v)


def fmt_delta(td: timedelta) -> str:
    sign = "-" if td < timedelta(0) else ""
    mins = int(abs(td.total_seconds()) // 60)
    return f"{sign}{mins // 60} h {mins % 60} min"


def check_intake(ex: Extraction) -> list[dict]:
    if not ex.readable:
        return [finding("INTAKE_UNREADABLE", "Invoice could not be read", NEEDS_INFO,
                        f"{ex.error}. A person must read the document before any decision.",
                        request="Obtain a readable copy of the invoice from the vendor.")]
    missing = [DISPLAY_LABELS[f] for f in REQUIRED_FIELDS if ex.value(f) in (None, "")]
    raw_bad = [DISPLAY_LABELS[f] for f in REQUIRED_FIELDS if f in ex.fields and ex.value(f) is None]
    if missing:
        msg = "Required fields not found or unreadable: " + ", ".join(missing) + "."
        if raw_bad:
            msg += " Unparseable values: " + ", ".join(raw_bad) + "."
        return [finding("INTAKE_INCOMPLETE", "Invoice fields incomplete", NEEDS_INFO, msg,
                        observed={"missing_fields": missing},
                        request="Confirm the missing invoice fields with the vendor or key them in manually.")]
    return [finding("INTAKE_OK", "Invoice fields extracted", PASS,
                    f"All {len(REQUIRED_FIELDS)} required fields extracted from {ex.page_count} page(s).",
                    sources=pdf_src(ex, *REQUIRED_FIELDS))]


def match_reference(ex: Extraction, reference_rows: list[dict]) -> tuple[dict | None, dict]:
    vendor, po, sh = ex.value("vendor"), ex.value("po_no"), ex.value("shipment_id")
    if not (vendor and po and sh):
        return None, finding("REF_MATCH", "Reference record match", BLOCKED,
                             "Vendor, PO number or shipment ID missing on the invoice; cannot look up PO and shipment records.",
                             request="Confirm vendor, PO number and shipment ID.")
    key = norm_key(vendor, po, sh)
    hits = [r for r in reference_rows if r["match_key"] == key]
    if len(hits) == 1:
        r = hits[0]
        return r, finding("REF_MATCH", "Reference record match", PASS,
                          f"Matched workbook case {r['case_id']} on Vendor + PO_No + Shipment_ID.",
                          observed={"vendor": vendor, "po_no": po, "shipment_id": sh},
                          sources=pdf_src(ex, "vendor", "po_no", "shipment_id") + wb_src(r, "Vendor", "PO_No", "Shipment_ID"))
    if not hits:
        return None, finding("REF_MATCH", "Reference record match", NEEDS_INFO,
                             f"No PO/shipment record for {vendor} / {po} / {sh}.",
                             observed={"vendor": vendor, "po_no": po, "shipment_id": sh},
                             request="Locate the PO and shipment record for this invoice.",
                             sources=pdf_src(ex, "vendor", "po_no", "shipment_id"))
    return None, finding("REF_MATCH", "Reference record match", NEEDS_INFO,
                         f"{len(hits)} reference rows match {vendor} / {po} / {sh}; match is ambiguous.",
                         observed={"case_ids": [h["case_id"] for h in hits]},
                         request="Choose the correct PO/shipment record.",
                         sources=[s for h in hits for s in wb_src(h, "Case_ID")])


def check_record_consistency(ex: Extraction, ref: dict) -> list[dict]:
    """The workbook repeats some billed values. PDF values stay the billed evidence;
    a disagreement is surfaced, not silently resolved."""
    pairs = [("quantity", "Invoice_Qty"), ("unit_rate", "Invoice_Unit_Rate_INR"), ("line_haul", "Line_Haul_INR"),
             ("fuel", "Fuel_INR"), ("other_charge", "Other_Charge_INR"), ("gst", "GST_On_Invoice_INR")]
    diffs = []
    for f, col in pairs:
        pv, wv = ex.value(f), ref_dec(ref, col)
        if f == "other_charge" and pv is None:
            pv = Decimal(0)
        if pv is not None and wv is not None and Decimal(pv) != wv:
            diffs.append({"field": DISPLAY_LABELS[f], "pdf": str(pv), "workbook": str(wv), "column": col})
    inv_no = ref["data"].get("Invoice_No")
    if inv_no and ex.value("invoice_no") and norm_key(inv_no) != norm_key(ex.value("invoice_no")):
        diffs.append({"field": "Invoice number", "pdf": ex.value("invoice_no"), "workbook": inv_no, "column": "Invoice_No"})
    if not diffs:
        return []
    return [finding("RECORD_CONSISTENCY", "Workbook copy of billed values differs from PDF", NEEDS_INFO,
                    "The shipment workbook records different billed values than the invoice PDF: "
                    + "; ".join(f"{d['field']} PDF {d['pdf']} vs workbook {d['workbook']}" for d in diffs) + ".",
                    observed=diffs, request="Confirm which billed values are correct.",
                    sources=wb_src(ref, *[d["column"] for d in diffs]))]


def check_quantity(ex: Extraction, ref: dict) -> dict:
    billed = ex.value("quantity")
    received = ref_dec(ref, "Received_Qty")
    damaged = ref_dec(ref, "Damaged_Qty")
    rate = ex.value("unit_rate")
    src = pdf_src(ex, "quantity") + wb_src(ref, "Received_Qty", "Damaged_Qty") + contract_src("Quantity")
    if billed is None:
        return finding("QTY_MATCH", "Quantity vs receipt", BLOCKED, "Billed quantity missing.", section="Quantity", sources=src)
    if received is None:
        return finding("QTY_MATCH", "Quantity vs receipt", NEEDS_INFO,
                       f"Billed {qstr(billed)} units but no receiver-accepted quantity is recorded.",
                       section="Quantity", observed={"billed_qty": qstr(billed)}, expected={"received_qty": None},
                       request="Request receiver-confirmed proof of delivery.", sources=src)
    diff_qty = billed - received
    amount = diff_qty * rate if rate is not None else None
    obs = {"billed_qty": qstr(billed), "received_qty": qstr(received), "damaged_qty": qstr(damaged)}
    if damaged and damaged > 0:
        return finding("QTY_MATCH", "Quantity vs receipt", NEEDS_INFO,
                       f"Billed {qstr(billed)} units, receiver recorded {qstr(received)}. {qstr(damaged)} damaged unit(s) "
                       f"have no recorded disposition. Quantity difference {qstr(diff_qty)} unit(s)"
                       + (f" (₹{inr(amount)} at the billed rate, before GST)" if amount is not None and diff_qty > 0 else "")
                       + ". Adjustment cannot be decided until the disposition is known.",
                       section="Quantity", observed=obs, expected={"received_qty": qstr(received)},
                       difference=amount if diff_qty > 0 else None,
                       request=f"Request the disposition or credit record for the {qstr(damaged)} damaged unit(s).", sources=src)
    if diff_qty > 0:
        return finding("QTY_MATCH", "Quantity vs receipt", ISSUE,
                       f"Billed {qstr(billed)} units but receiver accepted {qstr(received)}. "
                       f"Over-billed by {qstr(diff_qty)} unit(s), ₹{inr(amount)} before GST.",
                       section="Quantity", observed=obs, expected={"received_qty": qstr(received)}, difference=amount, sources=src)
    if diff_qty < 0:
        return finding("QTY_MATCH", "Quantity vs receipt", PASS,
                       f"Billed {qstr(billed)} units, fewer than the {qstr(received)} received (vendor under-billed).",
                       section="Quantity", observed=obs, expected={"received_qty": qstr(received)}, sources=src)
    return finding("QTY_MATCH", "Quantity vs receipt", PASS,
                   f"Billed quantity {qstr(billed)} equals receiver-accepted quantity.",
                   section="Quantity", observed=obs, expected={"received_qty": qstr(received)}, sources=src)


def notes_text(ex: Extraction, ref: dict | None) -> str:
    return " ".join(filter(None, [ex.value("vendor_note"), (ref or {}).get("data", {}).get("Record_Note")]))


def note_fields(ex: Extraction, ref: dict | None) -> dict[str, str]:
    """The free-text notes claim detection may read. Billing fields are never included."""
    raw = {"vendor_note": ex.value("vendor_note"), "intake_note": ex.value("intake_note"),
           "record_note": (ref or {}).get("data", {}).get("Record_Note")}
    return {k: str(v).strip() for k, v in raw.items() if isinstance(v, str) and v.strip()}


KEYWORD_PATTERNS = (("rate_change", RATE_CHANGE_CLAIM), ("delay_exception", DELAY_EXCEPTION_CLAIM))


def keyword_claims(notes: dict[str, str]) -> list[dict]:
    """Fallback detection: the original keyword heuristics over the vendor and record notes."""
    text = " ".join(notes[k] for k in ("vendor_note", "record_note") if k in notes)
    out = []
    for ctype, pattern in KEYWORD_PATTERNS:
        m = pattern.search(text)
        if m:
            out.append({"type": ctype, "note": None, "quote": m.group(0), "evidence_claimed": None, "confidence": None})
    return out


def detect_claims(ex: Extraction, ref: dict | None) -> dict:
    """Claims made in the notes: AI extraction (verified against the note text) when a
    model is configured, else the keyword heuristics. A claim is a lead to verify, never proof."""
    notes = note_fields(ex, ref)
    if not notes:
        return {"source": "keyword", "model": None, "claims": [], "rejected": [], "raw": None,
                "fallback_reason": "no notes"}
    try:
        from . import ai
        return {**ai.extract_claims(notes), "fallback_reason": None}
    except Exception as e:
        return {"source": "keyword", "model": None, "claims": keyword_claims(notes), "rejected": [], "raw": None,
                "fallback_reason": f"{type(e).__name__}: {e}"[:300]}


def _claim_of(detection: dict | None, ctype: str) -> dict | None:
    return next((c for c in (detection or {}).get("claims", []) if c["type"] == ctype), None)


def _claim_source(ex: Extraction, ref: dict | None, detection: dict, claim: dict) -> dict:
    return {"type": "note", "text": notes_text(ex, ref),
            "claim": {"source": "AI" if detection["source"] == "ai" else "keyword", "model": detection.get("model"),
                      "type": claim["type"], "quote": claim["quote"], "note": claim.get("note"),
                      "evidence_claimed": claim.get("evidence_claimed"), "confidence": claim.get("confidence")}}


_EVIDENCE_WORDS = {"email": "an email", "verbal": "a verbal agreement", "signed_amendment": "a signed amendment",
                   "written_customer_approval": "written customer approval"}


def _evidence_phrase(claim: dict) -> str:
    w = _EVIDENCE_WORDS.get(claim.get("evidence_claimed") or "")
    return f" The note cites {w}, which is not on file." if w else ""


def check_price(ex: Extraction, ref: dict, claims: dict | None = None) -> dict:
    billed = ex.value("unit_rate")
    po_rate = ref_dec(ref, "PO_Unit_Rate_INR")
    qty = ex.value("quantity")
    src = pdf_src(ex, "unit_rate") + wb_src(ref, "PO_Unit_Rate_INR") + contract_src("Price")
    if billed is None or po_rate is None:
        return finding("UNIT_PRICE", "Unit rate vs PO", BLOCKED, "Billed rate or PO rate missing.", section="Price", sources=src)
    obs, exp = {"billed_rate": money(billed)}, {"po_rate": money(po_rate)}
    if billed == po_rate:
        return finding("UNIT_PRICE", "Unit rate vs PO", PASS, f"Billed rate ₹{inr(billed)} matches the PO rate.",
                       section="Price", observed=obs, expected=exp, sources=src)
    per_unit = billed - po_rate
    total = per_unit * qty if qty is not None else None
    detection = claims if claims is not None else detect_claims(ex, ref)
    claim = _claim_of(detection, "rate_change")
    base = (f"Billed ₹{inr(billed)} per unit versus ₹{inr(po_rate)} on the PO, a difference of ₹{inr(per_unit)} per unit"
            + (f" (₹{inr(total)} on {qstr(qty)} units, before GST)" if total is not None else "") + ".")
    if claim:
        return finding("UNIT_PRICE", "Unit rate vs PO", NEEDS_INFO,
                       base + f" The notes claim a change (“{claim['quote']}”) but no signed PO amendment is on file; "
                              "the claim is a lead to verify, not an approval." + _evidence_phrase(claim),
                       section="Price", observed=obs, expected=exp, difference=total,
                       request="Request the signed PO amendment for the claimed rate change.",
                       sources=src + [_claim_source(ex, ref, detection, claim)])
    return finding("UNIT_PRICE", "Unit rate vs PO", ISSUE, base + " No amendment is claimed or on file.",
                   section="Price", observed=obs, expected=exp, difference=total, sources=src)


def check_fuel(ex: Extraction, basis_verified: bool, basis_reason: str) -> dict:
    fuel, lh = ex.value("fuel"), ex.value("line_haul")
    src = pdf_src(ex, "fuel", "line_haul") + contract_src("Fuel")
    if fuel is None or lh is None:
        return finding("FUEL_CAP", "Fuel surcharge cap", BLOCKED, "Fuel or line-haul missing.", section="Fuel", sources=src)
    allowed = (lh * FUEL_CAP_RATE).quantize(PAISE, rounding=ROUND_HALF_UP)
    pct = (fuel / lh * 100).quantize(Decimal("0.01")) if lh else None
    obs = {"billed_fuel": money(fuel), "line_haul": money(lh), "fuel_pct_of_line_haul": str(pct) if pct is not None else None}
    exp = {"allowed_fuel": money(allowed), "cap_pct": "8.00"}
    if not basis_verified:
        return finding("FUEL_CAP", "Fuel surcharge cap", NEEDS_INFO,
                       f"Pending verification of the line-haul basis ({basis_reason}). On the billed line-haul of ₹{inr(lh)} "
                       f"the cap would be ₹{inr(allowed)}; billed ₹{inr(fuel)}.",
                       section="Fuel", observed=obs, expected=exp,
                       request="Resolve the line-haul basis first, then reassess fuel.", sources=src)
    excess = fuel - allowed
    if excess > 0:
        return finding("FUEL_CAP", "Fuel surcharge cap", ISSUE,
                       f"₹{inr(fuel)} fuel billed against a ₹{inr(allowed)} cap (8% of ₹{inr(lh)}). "
                       f"Excess is ₹{inr(excess)} before GST.",
                       section="Fuel", observed=obs, expected=exp, difference=excess,
                       request=f"Request a corrected invoice or credit note for the ₹{inr(excess)} fuel excess (plus GST on it).",
                       sources=src)
    at = " exactly at" if excess == 0 else " within"
    return finding("FUEL_CAP", "Fuel surcharge cap", PASS,
                   f"Fuel ₹{inr(fuel)} is{at} the 8% cap of ₹{inr(allowed)}.",
                   section="Fuel", observed=obs, expected=exp, sources=src)


def check_extra_charges(ex: Extraction, ref: dict | None) -> dict:
    other = ex.value("other_charge")
    src = pdf_src(ex, "other_charge") + (wb_src(ref, "Other_Charge_INR", "Record_Note") if ref else []) + contract_src("Extra charges")
    if other is None or other == 0:
        return finding("EXTRA_CHARGE", "Accessorial charges", PASS, "No accessorial charge billed.",
                       section="Extra charges", sources=contract_src("Extra charges"))
    note = notes_text(ex, ref)
    name = re.search(r"[“\"]([^”\"]+)[”\"]", note or "")
    label = name.group(1) if name else "accessorial fee"
    return finding("EXTRA_CHARGE", "Accessorial charges", NEEDS_INFO,
                   f"₹{inr(other)} {label.lower()} billed. The sample records contain no PO approval or supporting evidence for it.",
                   section="Extra charges", observed={"other_charge": money(other), "description": label},
                   expected={"po_approved_accessorials": None}, difference=other,
                   request=f"Request PO approval or supporting evidence for the ₹{inr(other)} {label.lower()}.", sources=src)


def check_arithmetic(ex: Extraction) -> list[dict]:
    q, r, lh, fuel = ex.value("quantity"), ex.value("unit_rate"), ex.value("line_haul"), ex.value("fuel")
    other = ex.value("other_charge") or Decimal(0)
    sub, gst, total = ex.value("subtotal"), ex.value("gst"), ex.value("total")
    out = []
    if q is not None and r is not None and lh is not None:
        calc = q * r
        ok = calc == lh
        out.append(finding("ARITH_LINE_HAUL", "Quantity × rate = line-haul", PASS if ok else ISSUE,
                           f"{qstr(q)} × ₹{inr(r)} = ₹{inr(calc)}; invoice states ₹{inr(lh)}."
                           + ("" if ok else f" Difference ₹{inr(lh - calc)}."),
                           section="Invoice arithmetic", observed={"line_haul": money(lh)}, expected={"line_haul": money(calc)},
                           difference=None if ok else lh - calc, sources=pdf_src(ex, "quantity", "unit_rate", "line_haul")))
    recomputed = None
    if lh is not None and fuel is not None:
        recomputed = lh + fuel + other
        if sub is not None:
            ok = recomputed == sub
            out.append(finding("ARITH_SUBTOTAL", "Components sum to subtotal", PASS if ok else ISSUE,
                               f"Line-haul + fuel + other = ₹{inr(recomputed)}; invoice states ₹{inr(sub)}."
                               + ("" if ok else f" Difference ₹{inr(sub - recomputed)}."),
                               section="Invoice arithmetic", observed={"subtotal": money(sub)}, expected={"subtotal": money(recomputed)},
                               difference=None if ok else sub - recomputed,
                               sources=pdf_src(ex, "line_haul", "fuel", "other_charge", "subtotal")))
    if recomputed is not None and gst is not None:
        expected_gst = (recomputed * GST_RATE).quantize(PAISE, rounding=ROUND_HALF_UP)
        diff = gst - expected_gst
        ok = diff == 0
        direction = "over" if diff > 0 else "short"
        out.append(finding("GST_RATE", "GST at 18%", PASS if ok else ISSUE,
                           f"₹{inr(gst)} GST billed versus ₹{inr(expected_gst)} expected on ₹{inr(recomputed)}."
                           + ("" if ok else f" GST is ₹{inr(abs(diff))} {direction}; a corrected invoice is required."),
                           section="Tax", observed={"gst": money(gst)}, expected={"gst": money(expected_gst), "rate_pct": "18"},
                           difference=None if ok else diff,
                           request=None if ok else "Request a corrected tax invoice.",
                           sources=pdf_src(ex, "gst", "subtotal") + contract_src("Tax")))
    if sub is not None and gst is not None and total is not None:
        calc = sub + gst
        ok = calc == total
        out.append(finding("ARITH_TOTAL", "Subtotal + GST = total", PASS if ok else ISSUE,
                           f"Stated subtotal ₹{inr(sub)} + stated GST ₹{inr(gst)} = ₹{inr(calc)}; printed total ₹{inr(total)}."
                           + ("" if ok else f" Difference ₹{inr(total - calc)}."),
                           section="Invoice arithmetic", observed={"total": money(total)}, expected={"total": money(calc)},
                           difference=None if ok else total - calc, sources=pdf_src(ex, "subtotal", "gst", "total")))
    return out


def sla_periods(delay: timedelta) -> int:
    """Started 24-hour periods after the due time. Exactly 24 h → 1."""
    if delay <= timedelta(0):
        return 0
    return math.ceil(delay / SLA_PERIOD)


def check_sla(ex: Extraction, ref: dict, claims: dict | None = None) -> dict:
    due = ref_time(ref, "PO_Due_Time")
    recv = ref_time(ref, "Receiver_Delivery_Time")
    carrier = ref_time(ref, "Carrier_Delivery_Time")
    lh = ex.value("line_haul")
    src = wb_src(ref, "PO_Due_Time", "Receiver_Delivery_Time", "Carrier_Delivery_Time") + pdf_src(ex, "line_haul") + contract_src("Delivery SLA")
    if due is None:
        return finding("SLA_DELAY", "Delivery SLA", BLOCKED, "PO due time not recorded; SLA cannot be assessed.",
                       section="Delivery SLA", request="Confirm the PO due time.", sources=src)
    if recv is None:
        msg = "Receiver-confirmed delivery time is missing; SLA cannot be assessed from carrier data alone."
        if carrier:
            cd = carrier - due
            rel = f"{fmt_delta(cd)} late" if cd > timedelta(0) else f"{fmt_delta(-cd)} early"
            msg += f" Carrier (unconfirmed) reports {carrier.strftime('%d-%b-%Y %H:%M')}, {rel}."
        return finding("SLA_DELAY", "Delivery SLA", NEEDS_INFO, msg, section="Delivery SLA",
                       observed={"receiver_time": None, "carrier_time": carrier.isoformat() if carrier else None},
                       expected={"due_time": due.isoformat()},
                       request="Request receiver-confirmed proof of delivery.", sources=src)
    delay = recv - due
    periods = sla_periods(delay)
    obs = {"due_time": due.isoformat(), "receiver_time": recv.isoformat(), "receiver_delay": fmt_delta(delay),
           "carrier_time": carrier.isoformat() if carrier else None,
           "carrier_delay": fmt_delta(carrier - due) if carrier else None, "periods": periods}
    carrier_note = ""
    if carrier and carrier != recv:
        cp = sla_periods(carrier - due)
        carrier_note = (f" Carrier recorded {fmt_delta(carrier - due)}"
                        + (f" ({cp} period(s)); receiver time governs." if cp != periods else "; receiver time governs."))
    if periods == 0:
        return finding("SLA_DELAY", "Delivery SLA", PASS,
                       f"Delivered {fmt_delta(-delay)} before the due time (receiver time).{carrier_note}",
                       section="Delivery SLA", observed=obs, sources=src)
    if lh is None:
        return finding("SLA_DELAY", "Delivery SLA", BLOCKED, f"Delivered {fmt_delta(delay)} late but line-haul is missing.",
                       section="Delivery SLA", observed=obs, sources=src)
    credit = (lh * SLA_CREDIT_RATE * periods).quantize(PAISE, rounding=ROUND_HALF_UP)
    obs["credit"] = money(credit)
    base = (f"Receiver recorded {fmt_delta(delay)} late.{carrier_note} {periods} started 24-hour period(s) × 2% "
            f"of ₹{inr(lh)} = ₹{inr(credit)} credit.")
    detection = claims if claims is not None else detect_claims(ex, ref)
    claim = _claim_of(detection, "delay_exception")
    if claim:
        return finding("SLA_DELAY", "Delivery SLA", NEEDS_INFO,
                       base + f" A delay exception is claimed (“{claim['quote']}”) without written customer approval; "
                              f"₹{inr(credit)} is a potential credit pending review." + _evidence_phrase(claim),
                       section="Exceptions", observed=obs, expected={"periods": periods}, difference=credit,
                       request="Request the written customer approval for the claimed delay exception.",
                       sources=src + contract_src("Exceptions") + [_claim_source(ex, ref, detection, claim)])
    return finding("SLA_DELAY", "Delivery SLA", ISSUE, base, section="Delivery SLA", observed=obs,
                   expected={"periods": periods}, difference=credit,
                   request=f"Request a credit note of ₹{inr(credit)}.", sources=src)


def material_fingerprint(fields: dict[str, Any]) -> dict[str, str | None]:
    """Normalized material billing facts (notes excluded)."""
    out = {}
    for f in MATERIAL_FIELDS:
        v = fields.get(f)
        if isinstance(v, dict):
            v = v.get("value")
        if f == "other_charge" and v in (None, "", "0", "0.00"):
            v = Decimal(0)
        if f in MONEY_FIELDS or f in QTY_FIELDS:
            v = None if v is None else str(Decimal(str(v)).normalize())
        else:
            v = None if v is None else norm_key(v)
        out[f] = v
    return out


def check_duplicate(ex: Extraction, existing: list[dict], complete: bool) -> tuple[dict | None, dict]:
    """Returns (finding or None, link info). `existing` rows: id, dup_key, fingerprint, complete, primary_submission_id."""
    vendor, inv = ex.value("vendor"), ex.value("invoice_no")
    if not (vendor and inv):
        return None, {"dup_key": None}
    key = norm_key(vendor, inv)
    link = {"dup_key": key, "primary_submission_id": None, "is_duplicate": False, "conflict_with": None}
    primaries = [e for e in existing if e["dup_key"] == key and e["complete"] and not e["primary_submission_id"]]
    if not primaries:
        return None, link
    primary = min(primaries, key=lambda e: e["id"])
    mine = material_fingerprint(ex.fields)
    diffs = [f for f in MATERIAL_FIELDS if mine.get(f) != primary["fingerprint"].get(f)]
    link["primary_submission_id"] = primary["id"]
    link["is_duplicate"] = True
    src = pdf_src(ex, "vendor", "invoice_no")
    if not diffs:
        return finding("DUPLICATE", "Duplicate submission", NEEDS_INFO,
                       f"Same vendor + invoice number as submission #{primary['id']} with identical material billing facts. "
                       "Held as a duplicate and linked to the primary; it cannot be approved.",
                       observed={"key": f"{vendor} + {inv}", "primary_submission_id": primary["id"]},
                       request="No payment on this copy. Confirm it is a resubmission and close it.", sources=src), link
    link["conflict_with"] = primary["id"]
    return finding("DUPLICATE_CONFLICT", "Conflicting submission for the same invoice", NEEDS_INFO,
                   f"Same vendor + invoice number as submission #{primary['id']} but material fields differ: "
                   + ", ".join(DISPLAY_LABELS[d] for d in diffs) + ". Both submissions are flagged for review and approval is blocked.",
                   observed={"differing_fields": [DISPLAY_LABELS[d] for d in diffs],
                             "this": {d: mine.get(d) for d in diffs}, "primary": {d: primary["fingerprint"].get(d) for d in diffs}},
                   request="Ask the vendor which submission is correct.", sources=src), link


def recommend(findings: list[dict]) -> tuple[str, str]:
    review = [f for f in findings if f["outcome"] in (NEEDS_INFO, BLOCKED)]
    issues = [f for f in findings if f["outcome"] == ISSUE]
    if review:
        return REVIEW, "Needs human review: " + "; ".join(f["title"] for f in review) + (
            f". Confirmed issues: {'; '.join(f['title'] for f in issues)}." if issues else ".")
    if issues:
        return DISPUTE, "Dispute recommended: " + "; ".join(f["title"] for f in issues) + "."
    return READY, "All applicable checks passed."


def analyze_invoice(pdf_bytes: bytes, reference_rows: list[dict], existing_submissions: list[dict]) -> dict:
    """Full pipeline for one PDF. Returns fields, findings, reference match, duplicate link and recommendation."""
    ex = extract_invoice(pdf_bytes)
    findings: list[dict] = check_intake(ex)
    complete = findings[0]["outcome"] == PASS

    dup_finding, link = check_duplicate(ex, existing_submissions, complete) if ex.readable else (None, {"dup_key": None})
    if dup_finding:
        findings.append(dup_finding)

    ref, match_f = (None, None)
    if ex.readable:
        ref, match_f = match_reference(ex, reference_rows)
        findings.append(match_f)

    detection = detect_claims(ex, ref) if ex.readable else None
    if ex.readable:
        if ref:
            findings += check_record_consistency(ex, ref)
            qty_f = check_quantity(ex, ref)
            price_f = check_price(ex, ref, detection)
            findings += [qty_f, price_f]
        arith = check_arithmetic(ex)
        lh_ok = any(f["rule_code"] == "ARITH_LINE_HAUL" and f["outcome"] == PASS for f in arith)
        if ref:
            unresolved = [n for f, n in ((qty_f, "quantity"), (price_f, "unit rate")) if f["outcome"] != PASS]
            if not lh_ok:
                unresolved.append("line-haul arithmetic")
            findings.append(check_fuel(ex, not unresolved, ", ".join(unresolved) + " unresolved"))
        else:
            findings.append(check_fuel(ex, False, "no matched PO/shipment record"))
        findings.append(check_extra_charges(ex, ref))
        findings += arith
        if ref:
            findings.append(check_sla(ex, ref, detection))
        else:
            findings.append(finding("SLA_DELAY", "Delivery SLA", BLOCKED, "No matched shipment record; SLA not assessed.",
                                    section="Delivery SLA"))

    rec, summary = recommend(findings)
    return {
        "fields": {k: {**v, "value": (str(v["value"]) if isinstance(v["value"], Decimal) else v["value"])}
                   for k, v in ex.fields.items()},
        "readable": ex.readable,
        "extraction_complete": complete,
        "reference_case": ref,
        "findings": findings,
        "duplicate": link,
        "fingerprint": material_fingerprint(ex.fields) if complete else None,
        "recommendation": rec,
        "recommendation_summary": summary,
        "claim_detection": detection,
    }
