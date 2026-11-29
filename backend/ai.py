"""Dispute draft, review summary and note-claim extraction.

The rules engine owns every decision and amount. This module only turns the
verified findings into an editable request for a corrected invoice or credit.
It sends the model nothing but the invoice identifier and those finding facts.

Configuration (backend environment):
  AI_PROVIDER          optional; only "openai" is supported (the default)
  OPENAI_API_KEY       OpenAI credential (AI_API_KEY also accepted); absent → Template draft / Template summary
  AI_MODEL             default gpt-4o-mini
  AI_BASE_URL          optional OpenAI-compatible endpoint
  AI_TIMEOUT_SECONDS   default 20
  AI_CLAIM_EXTRACTION  "0" turns off AI claim extraction (keyword detection only); default on when a key is set
  CLAIM_CACHE_PATH     JSON cache of claim extractions (default backend/data/claim_cache.json)

Claim extraction reads only the free-text notes (vendor note, intake note,
workbook record note). It finds what a note *claims*; it never establishes that
an approval exists. Every returned claim is checked in Python before use.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import unicodedata
from decimal import Decimal
from pathlib import Path

AI_LABEL = "AI draft"
TEMPLATE_LABEL = "Template draft"

SYSTEM_PROMPT = (
    "You draft short, professional emails from an Accounts Payable team to a freight vendor. "
    "Use only the facts provided. Quote every amount exactly as given (INR, two decimals) and do not compute, "
    "add or invent amounts, dates, names or policies. Ask for a corrected invoice or the applicable credit note. "
    "Plain text, no markdown, under 180 words. Start with a 'Subject:' line, then the body. "
    "Sign off as 'Accounts Payable'."
)


def _facts(invoice: dict, findings: list[dict]) -> list[dict]:
    """Verified finding facts only (outcome ISSUE)."""
    out = []
    for f in findings:
        if f["outcome"] != "ISSUE":
            continue
        out.append({"rule": f["title"], "contract_section": f.get("section"), "finding": f["message"],
                    "amount_inr": f.get("difference"), "request": f.get("request")})
    return out


def template_draft(invoice: dict, findings: list[dict]) -> str:
    facts = _facts(invoice, findings)
    lines = [f"Subject: Invoice {invoice['invoice_no']} – request for corrected invoice / credit note", "",
             f"Dear {invoice.get('vendor') or 'Vendor'} team,", "",
             f"We reviewed invoice {invoice['invoice_no']} against the PO, shipment records and the shared contract rules "
             "and cannot approve it as billed:", ""]
    for i, f in enumerate(facts, 1):
        sec = f" ({f['contract_section']})" if f["contract_section"] else ""
        lines.append(f"{i}. {f['rule']}{sec}: {f['finding']}")
    lines += ["", "Please send a corrected invoice or the applicable credit note for the items above. "
                  "We will process the invoice once the correction is received.", "", "Regards,", "Accounts Payable"]
    return "\n".join(lines)


def _amounts(text: str) -> set[str]:
    return {m.replace(",", "") for m in re.findall(r"\d[\d,]*\.\d{2}", text)}


def _unverified_amounts(text: str, facts: list[dict]) -> list[str]:
    allowed = set()
    for f in facts:
        allowed |= _amounts(f["finding"]) | _amounts(f.get("request") or "")
        if f["amount_inr"]:
            allowed.add(str(abs(Decimal(f["amount_inr"]))))
    return sorted(a for a in _amounts(text) if a not in allowed)


def verify_amounts(draft: str, invoice: dict, findings: list[dict]) -> list[str]:
    """Warn about amounts in a model draft that do not appear in the verified facts."""
    return _unverified_amounts(draft, _facts(invoice, findings))


DEFAULT_PROVIDER = "openai"
DEFAULT_MODEL = "gpt-4o-mini"


def provider_config() -> dict:
    """Resolve key and model from the environment. OpenAI only. Never logs the key."""
    provider = (os.environ.get("AI_PROVIDER") or DEFAULT_PROVIDER).strip().lower()
    if provider != DEFAULT_PROVIDER:
        raise RuntimeError(f"unsupported AI_PROVIDER {provider!r} (only openai is supported)")
    key = os.environ.get("OPENAI_API_KEY") or os.environ.get("AI_API_KEY")
    return {"provider": provider, "key": key, "model": os.environ.get("AI_MODEL") or DEFAULT_MODEL,
            "base_url": os.environ.get("AI_BASE_URL") or None,
            "timeout": float(os.environ.get("AI_TIMEOUT_SECONDS", "20"))}


def _unsupported_param(err: Exception, name: str) -> bool:
    msg = str(err)
    return "nsupported" in msg and name in msg


def _call_openai(cfg: dict, system: str, prompt: str, max_tokens: int,
                 response_format: dict | None = None) -> tuple[str, str]:
    """Chat Completions call. Uses max_completion_tokens (required by newer and reasoning
    models, accepted by gpt-4o-mini) and no sampling params such as temperature. If an
    older compatible endpoint rejects max_completion_tokens, retries once with max_tokens."""
    import openai

    kwargs = {"api_key": cfg["key"], "timeout": cfg["timeout"], "max_retries": 0}
    if cfg["base_url"]:
        kwargs["base_url"] = cfg["base_url"]
    client = openai.OpenAI(**kwargs)
    request = {"model": cfg["model"],
               "messages": [{"role": "system", "content": system}, {"role": "user", "content": prompt}]}
    if response_format:
        request["response_format"] = response_format
    try:
        resp = client.chat.completions.create(**request, max_completion_tokens=max_tokens)
    except openai.BadRequestError as e:
        if not _unsupported_param(e, "max_completion_tokens"):
            raise
        resp = client.chat.completions.create(**request, max_tokens=max_tokens)
    choice = resp.choices[0]
    if choice.finish_reason == "content_filter" or getattr(choice.message, "refusal", None):
        raise RuntimeError("model declined the request")
    text = (choice.message.content or "").strip()
    if not text and choice.finish_reason == "length":
        raise RuntimeError("model used its whole token budget before writing an answer")
    return text, resp.model


def _call_model(system: str, prompt: str, max_tokens: int = 4000,
                response_format: dict | None = None) -> tuple[str, str]:
    """One real model call with a timeout, no retries. Raises on any failure."""
    cfg = provider_config()
    if not cfg["key"]:
        raise RuntimeError("model not configured (OPENAI_API_KEY is not set)")
    text, model = _call_openai(cfg, system, prompt, max_tokens, response_format)
    if not text:
        raise RuntimeError("model returned no text")
    return text, model


def model_draft(invoice: dict, findings: list[dict]) -> tuple[str, str]:
    facts = _facts(invoice, findings)
    prompt = (f"Invoice: {invoice['invoice_no']}\nVendor: {invoice.get('vendor')}\nVerified findings:\n"
              + "\n".join(f"- {f['rule']} [{f['contract_section']}]: {f['finding']}" for f in facts)
              + "\n\nDraft the email.")
    return _call_model(SYSTEM_PROMPT, prompt)


def generate_draft(invoice: dict, findings: list[dict]) -> dict:
    facts = _facts(invoice, findings)
    try:
        text, model = model_draft(invoice, findings)
        return {"source": AI_LABEL, "model": model, "text": text, "facts": facts,
                "warnings": [f"Amount {a} is not in the verified findings; check before sending."
                             for a in verify_amounts(text, invoice, findings)]}
    except Exception as e:
        return {"source": TEMPLATE_LABEL, "model": None, "text": template_draft(invoice, findings), "facts": facts,
                "warnings": [], "fallback_reason": f"{type(e).__name__}: {e}"[:300]}


REVIEW_AI_LABEL = "AI summary"
REVIEW_TEMPLATE_LABEL = "Template summary"
OPEN_OUTCOMES = ("NEEDS_INFO", "BLOCKED")

REVIEW_SYSTEM_PROMPT = (
    "You help an Accounts Payable reviewer understand why an invoice was routed to human review. "
    "Use only the findings provided; they were produced by a rules engine and are the source of truth. "
    "Do not decide whether to approve or dispute, and do not compute, add or invent amounts, dates or policies. "
    "Quote amounts exactly as given. Plain text, no markdown headings, under 150 words, in three parts: "
    "'What is open:' (what evidence is missing or conflicting), 'Why it matters:' (what decision it blocks), "
    "and 'Next steps:' (a short numbered list of the requests the reviewer should make)."
)


def _review_facts(findings: list[dict]) -> list[dict]:
    """Open items (missing/conflicting evidence) and confirmed issues, from the rules engine only."""
    out = []
    for f in findings:
        if f["outcome"] in OPEN_OUTCOMES or f["outcome"] == "ISSUE":
            out.append({"kind": "open" if f["outcome"] in OPEN_OUTCOMES else "confirmed",
                        "rule": f["title"], "contract_section": f.get("section"), "finding": f["message"],
                        "amount_inr": f.get("difference"), "request": f.get("request")})
    return out


def _next_steps(facts: list[dict]) -> list[str]:
    seen, steps = set(), []
    for f in facts:
        r = f.get("request")
        if f["kind"] == "open" and r and r not in seen:
            seen.add(r)
            steps.append(r)
    return steps


def template_review_summary(invoice: dict, findings: list[dict]) -> str:
    facts = _review_facts(findings)
    open_items = [f for f in facts if f["kind"] == "open"]
    confirmed = [f for f in facts if f["kind"] == "confirmed"]
    lines = [f"Invoice {invoice['invoice_no'] or '(unknown)'} needs human review because "
             f"{len(open_items)} check(s) cannot be completed from the available evidence.", "", "What is open:"]
    lines += [f"- {f['rule']}" + (f" ({f['contract_section']})" if f["contract_section"] else "") + f": {f['finding']}"
              for f in open_items]
    if confirmed:
        lines += ["", "Confirmed issues (already established):"]
        lines += [f"- {f['rule']}: {f['finding']}" for f in confirmed]
    lines += ["", "Why it matters: approval or dispute cannot be decided until these items are resolved; "
                  "the system will not guess missing evidence."]
    steps = _next_steps(facts)
    if steps:
        lines += ["", "Next steps:"] + [f"{i}. {s}" for i, s in enumerate(steps, 1)]
    return "\n".join(lines)


def model_review_summary(invoice: dict, findings: list[dict]) -> tuple[str, str]:
    facts = _review_facts(findings)
    prompt = (f"Invoice: {invoice['invoice_no']}\nVendor: {invoice.get('vendor')}\nFindings:\n"
              + "\n".join(f"- [{'OPEN' if f['kind'] == 'open' else 'CONFIRMED'}] {f['rule']} [{f['contract_section']}]: "
                           f"{f['finding']}" + (f" Requested evidence: {f['request']}" if f["request"] and f["kind"] == "open" else "")
                           for f in facts)
              + "\n\nWrite the review summary.")
    return _call_model(REVIEW_SYSTEM_PROMPT, prompt, max_tokens=4000)


def generate_review_summary(invoice: dict, findings: list[dict]) -> dict:
    facts = _review_facts(findings)
    steps = _next_steps(facts)
    try:
        text, model = model_review_summary(invoice, findings)
        return {"source": REVIEW_AI_LABEL, "model": model, "text": text, "facts": facts, "next_steps": steps,
                "warnings": [f"Amount {a} is not in the verified findings; check before relying on it."
                             for a in _unverified_amounts(text, facts)]}
    except Exception as e:
        return {"source": REVIEW_TEMPLATE_LABEL, "model": None, "text": template_review_summary(invoice, findings),
                "facts": facts, "next_steps": steps, "warnings": [],
                "fallback_reason": f"{type(e).__name__}: {e}"[:300]}


CLAIM_TYPES = ("rate_change", "delay_exception", "accessorial_support", "damage_disposition", "none")
EVIDENCE_TYPES = ("signed_amendment", "email", "verbal", "written_customer_approval", "none")
NOTE_FIELDS = ("vendor_note", "intake_note", "record_note")
MIN_CONFIDENCE = 0.6
CLAIM_PROMPT_VERSION = "claims-v1"

CLAIM_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["claims"],
    "properties": {"claims": {"type": "array", "items": {
        "type": "object",
        "additionalProperties": False,
        "required": ["type", "note", "quote", "evidence_claimed", "confidence"],
        "properties": {
            "type": {"type": "string", "enum": list(CLAIM_TYPES)},
            "note": {"type": "string", "enum": list(NOTE_FIELDS)},
            "quote": {"type": "string"},
            "evidence_claimed": {"type": "string", "enum": list(EVIDENCE_TYPES)},
            "confidence": {"type": "number"},
        },
    }}},
}
CLAIM_RESPONSE_FORMAT = {"type": "json_schema",
                         "json_schema": {"name": "note_claims", "strict": True, "schema": CLAIM_SCHEMA}}

CLAIM_SYSTEM_PROMPT = (
    "You read free-text notes attached to a freight invoice and list the claims the notes make. "
    "Claim types: rate_change (the vendor says a higher or revised unit rate was agreed or approved); "
    "delay_exception (late delivery is said to be excused, e.g. road closure, highway shut, weather, strike, "
    "force majeure, customer-approved delay); accessorial_support (a note says an extra fee such as waiting or "
    "detention was approved or supported); damage_disposition (a note says how damaged units were resolved, "
    "e.g. credited, returned, written off). "
    "Rules: report a claim only if a note actually asserts it. Ignore negated or denied statements "
    "(for example 'no amendment was agreed', 'the delay was not approved'). A note that only states that "
    "something is missing or blank is not a claim. Never invent claims. "
    "quote must be copied exactly, character for character, from the note named in 'note', and be the shortest "
    "span that shows the claim. evidence_claimed is the kind of evidence the note itself says exists "
    "(signed_amendment, email, verbal, written_customer_approval) or none. confidence is 0 to 1. "
    "If there are no claims, return an empty list."
)

_cache_lock = threading.Lock()
_memory_cache: dict[str, dict] = {}


def claim_extraction_enabled() -> bool:
    return os.environ.get("AI_CLAIM_EXTRACTION", "1").strip().lower() not in ("0", "false", "no", "off")


def _cache_path() -> Path:
    return Path(os.environ.get("CLAIM_CACHE_PATH") or Path(__file__).resolve().parent / "data" / "claim_cache.json")


def _cache_key(model: str, notes: dict[str, str]) -> str:
    blob = json.dumps({"v": CLAIM_PROMPT_VERSION, "model": model, "notes": notes}, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _cache_get(key: str) -> dict | None:
    with _cache_lock:
        path = str(_cache_path())
        hit = _memory_cache.get(path + key)
        if hit is not None:
            return hit
        try:
            data = json.loads(_cache_path().read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        hit = data.get(key) if isinstance(data, dict) else None
        if hit is not None:
            _memory_cache[path + key] = hit
        return hit


def _cache_put(key: str, value: dict) -> None:
    with _cache_lock:
        path = _cache_path()
        _memory_cache[str(path) + key] = value
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                data = {}
        except (OSError, ValueError):
            data = {}
        data[key] = value
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
            tmp.replace(path)
        except OSError:
            pass


def normalize_text(text: str) -> str:
    """Casefold, unify quote/dash characters and collapse whitespace for substring checks."""
    t = unicodedata.normalize("NFKC", text or "")
    t = (t.replace("\u201c", '"').replace("\u201d", '"').replace("\u2018", "'").replace("\u2019", "'")
          .replace("\u2013", "-").replace("\u2014", "-"))
    return re.sub(r"\s+", " ", t).strip().casefold()


def verify_claims(raw: str, notes: dict[str, str]) -> tuple[list[dict], list[dict]]:
    """Validate the model's JSON against the schema and the real notes.
    Raises ValueError if the response as a whole is not valid JSON of the right shape.
    Returns (verified claims, rejected claims with a reason)."""
    data = json.loads(raw)
    if not isinstance(data, dict) or set(data) != {"claims"} or not isinstance(data["claims"], list):
        raise ValueError("response does not match the claims schema")
    norm_notes = {k: normalize_text(v) for k, v in notes.items()}
    verified, rejected = [], []
    required = set(CLAIM_SCHEMA["properties"]["claims"]["items"]["required"])
    for item in data["claims"]:
        reason = None
        if not isinstance(item, dict) or set(item) != required:
            reason = "fields do not match the schema"
        elif item["type"] not in CLAIM_TYPES:
            reason = f"unknown claim type {item['type']!r}"
        elif item["evidence_claimed"] not in EVIDENCE_TYPES:
            reason = f"unknown evidence type {item['evidence_claimed']!r}"
        elif item["note"] not in NOTE_FIELDS:
            reason = f"unknown note {item['note']!r}"
        elif not isinstance(item["confidence"], (int, float)) or isinstance(item["confidence"], bool) \
                or not 0 <= item["confidence"] <= 1:
            reason = "confidence is not a number from 0 to 1"
        elif not isinstance(item["quote"], str) or not normalize_text(item["quote"]):
            reason = "empty quote"
        elif item["type"] == "none":
            reason = "type none"
        elif item["confidence"] < MIN_CONFIDENCE:
            reason = f"confidence {item['confidence']} below {MIN_CONFIDENCE}"
        else:
            q = normalize_text(item["quote"])
            if q not in norm_notes.get(item["note"], "") and not any(q in n for n in norm_notes.values()):
                reason = "quote does not appear in the notes"
        if reason:
            rejected.append({"claim": item, "reason": reason})
        else:
            verified.append({"type": item["type"], "note": item["note"], "quote": item["quote"].strip(),
                             "evidence_claimed": item["evidence_claimed"], "confidence": float(item["confidence"])})
    return verified, rejected


def extract_claims(notes: dict[str, str]) -> dict:
    """Ask the model which claims the notes make, then verify them.
    Returns {"source": "ai", "model", "claims", "rejected", "raw", "cached"}.
    Raises when AI extraction is off, no key is set, or the call or the JSON fails,
    so the caller can fall back to keyword detection."""
    notes = {k: v for k, v in notes.items() if k in NOTE_FIELDS and v and v.strip()}
    if not claim_extraction_enabled():
        raise RuntimeError("AI claim extraction is turned off (AI_CLAIM_EXTRACTION=0)")
    cfg = provider_config()
    if not cfg["key"]:
        raise RuntimeError("model not configured (OPENAI_API_KEY is not set)")
    key = _cache_key(cfg["model"], notes)
    hit = _cache_get(key)
    if hit is None:
        prompt = "Notes:\n" + "\n".join(f"[{k}] {v}" for k, v in notes.items()) + "\n\nList the claims."
        raw, model = _call_model(CLAIM_SYSTEM_PROMPT, prompt, max_tokens=4000,
                                 response_format=CLAIM_RESPONSE_FORMAT)
        verify_claims(raw, notes)
        hit = {"model": model, "raw": raw}
        _cache_put(key, hit)
        cached = False
    else:
        cached = True
    claims, rejected = verify_claims(hit["raw"], notes)
    return {"source": "ai", "model": hit["model"], "claims": claims, "rejected": rejected,
            "raw": hit["raw"], "cached": cached}
