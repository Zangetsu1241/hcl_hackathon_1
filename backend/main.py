"""FastAPI entry point: reviewer session, invoice upload, list/detail, reviewer
actions and dispute drafts.

Environment:
  REVIEWER_USERNAME, REVIEWER_PASSWORD  the single demo reviewer (required to sign in)
  SESSION_SECRET                        HMAC key for session tokens (required)
  SESSION_TTL_HOURS                     default 12
  MAX_UPLOAD_MB                         default 5
  COOKIE_SECURE                         "1" to mark the cookie Secure (behind HTTPS)
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from fastapi import Depends, FastAPI, File, Header, HTTPException, Request, Response, UploadFile
from pydantic import BaseModel, Field

from . import ai, analysis, db

SESSION_COOKIE = "ap_session"
MAX_UPLOAD = int(float(os.environ.get("MAX_UPLOAD_MB", "5")) * 1024 * 1024)
TTL = timedelta(hours=float(os.environ.get("SESSION_TTL_HOURS", "12")))
OPEN, NEEDS_REVIEW, APPROVED, DISPUTED = "OPEN", "NEEDS_REVIEW", "APPROVED", "DISPUTED"
CLOSED = {APPROVED, DISPUTED}

app = FastAPI(title="Invoice Intelligence & Dispute Management")


def get_conn():
    conn = db.connect()
    try:
        yield conn
    finally:
        conn.close()


def _secret() -> bytes:
    s = os.environ.get("SESSION_SECRET")
    if not s:
        raise HTTPException(503, "SESSION_SECRET is not set on the server")
    return s.encode()


def _hash_token(token: str) -> str:
    return hmac.new(_secret(), token.encode(), hashlib.sha256).hexdigest()


def current_session(request: Request, conn=Depends(get_conn)) -> dict | None:
    token = request.cookies.get(SESSION_COOKIE)
    if not token or not os.environ.get("SESSION_SECRET"):
        return None
    row = conn.execute("SELECT * FROM sessions WHERE token_hash = ?", (_hash_token(token),)).fetchone()
    if not row or datetime.fromisoformat(row["expires_at"]) < datetime.now(timezone.utc):
        return None
    return {"username": row["username"], "csrf_token": row["csrf_token"], "token_hash": row["token_hash"]}


def require_reviewer(session=Depends(current_session)) -> dict:
    if not session:
        raise HTTPException(401, "Sign in required")
    return session


def require_csrf(session=Depends(require_reviewer), x_csrf_token: str | None = Header(default=None)) -> dict:
    if not x_csrf_token or not hmac.compare_digest(x_csrf_token, session["csrf_token"]):
        raise HTTPException(403, "Invalid CSRF token")
    return session


class Login(BaseModel):
    username: str
    password: str


@app.get("/api/session")
def get_session(session=Depends(current_session)):
    if not session:
        return {"authenticated": False}
    return {"authenticated": True, "username": session["username"], "csrf_token": session["csrf_token"]}


@app.post("/api/session")
def login(body: Login, response: Response, conn=Depends(get_conn)):
    user, pw = os.environ.get("REVIEWER_USERNAME"), os.environ.get("REVIEWER_PASSWORD")
    if not user or not pw:
        raise HTTPException(503, "Reviewer credentials are not configured (REVIEWER_USERNAME / REVIEWER_PASSWORD)")
    ok = hmac.compare_digest(body.username.encode(), user.encode()) & hmac.compare_digest(body.password.encode(), pw.encode())
    if not ok:
        raise HTTPException(401, "Invalid username or password")
    token, csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
    now = datetime.now(timezone.utc)
    with db.transaction(conn):
        conn.execute("DELETE FROM sessions WHERE expires_at < ?", (now.isoformat(),))
        conn.execute("INSERT INTO sessions VALUES (?,?,?,?,?)",
                     (_hash_token(token), user, csrf, now.isoformat(), (now + TTL).isoformat()))
    response.set_cookie(SESSION_COOKIE, token, httponly=True, samesite="strict", max_age=int(TTL.total_seconds()),
                        secure=os.environ.get("COOKIE_SECURE") == "1", path="/")
    return {"authenticated": True, "username": user, "csrf_token": csrf}


@app.delete("/api/session")
def logout(response: Response, session=Depends(require_csrf), conn=Depends(get_conn)):
    with db.transaction(conn):
        conn.execute("DELETE FROM sessions WHERE token_hash = ?", (session["token_hash"],))
    response.delete_cookie(SESSION_COOKIE, path="/")
    return {"authenticated": False}


def _finding_row(r) -> dict:
    return {"id": r["id"], "rule_code": r["rule_code"], "title": r["title"], "section": r["section"],
            "outcome": r["outcome"], "message": r["message"], "observed": json.loads(r["observed_json"] or "null"),
            "expected": json.loads(r["expected_json"] or "null"), "difference": r["difference"],
            "request": r["request"], "sources": json.loads(r["sources_json"])}


def _findings(conn, sid: int) -> list[dict]:
    return [_finding_row(r) for r in conn.execute("SELECT * FROM findings WHERE submission_id = ? ORDER BY seq", (sid,))]


def _summary(r, counts: dict | None = None) -> dict:
    fields = json.loads(r["fields_json"])
    v = lambda k: (fields.get(k) or {}).get("value")
    return {"id": r["id"], "filename": r["filename"], "vendor": r["vendor"], "invoice_no": r["invoice_no"],
            "invoice_date": v("invoice_date"), "po_no": v("po_no"), "shipment_id": v("shipment_id"),
            "total": analysis.money(Decimal(r["total"])) if r["total"] else None,
            "recommendation": r["recommendation"], "recommendation_summary": r["recommendation_summary"],
            "workflow_state": r["workflow_state"], "is_duplicate": bool(r["is_duplicate"]),
            "duplicate_conflict": bool(r["duplicate_conflict"]), "primary_submission_id": r["primary_submission_id"],
            "extraction_complete": bool(r["extraction_complete"]), "created_at": r["created_at"],
            "source": "seed" if r["source_key"] else "upload", "finding_counts": counts or {}}


def _eligibility(conn, r) -> dict:
    """Backend-enforced action rules. Returned to React for display only."""
    state, rec = r["workflow_state"], r["recommendation"]
    closed = state in CLOSED
    approve = None
    if closed:
        approve = f"Invoice is already {state}."
    elif r["is_duplicate"]:
        approve = f"Linked copy of submission #{r['primary_submission_id']} cannot be approved."
    elif rec != analysis.READY:
        approve = f"Recommendation is {rec}."
    elif r["duplicate_conflict"]:
        approve = "A conflicting submission for this invoice is open."
    elif not r["extraction_complete"]:
        approve = "Invoice fields are incomplete."
    elif r["dup_key"] and conn.execute(
            "SELECT 1 FROM submissions WHERE dup_key = ? AND id != ? AND workflow_state = 'APPROVED'",
            (r["dup_key"], r["id"])).fetchone():
        approve = "Another submission of this invoice is already approved."
    dispute = None
    if closed:
        dispute = f"Invoice is already {state}."
    elif rec != analysis.DISPUTE:
        dispute = f"Recommendation is {rec}; a dispute is not recommended."
    review = None if state == OPEN else f"Review can only be requested on an OPEN invoice (now {state})."
    return {"approve": {"allowed": approve is None, "reason": approve},
            "dispute": {"allowed": dispute is None, "reason": dispute},
            "request_review": {"allowed": review is None, "reason": review},
            "review_summary": {"allowed": rec == analysis.REVIEW,
                               "reason": None if rec == analysis.REVIEW else "Summaries are available on HUMAN_REVIEW invoices."},
            "draft": {"allowed": rec == analysis.DISPUTE and not closed,
                      "reason": None if rec == analysis.DISPUTE and not closed else "Draft is available on open dispute-recommended invoices."}}


def _get_sub(conn, sid: int):
    r = conn.execute("SELECT * FROM submissions WHERE id = ?", (sid,)).fetchone()
    if not r:
        raise HTTPException(404, "Invoice not found")
    return r


def _detail(conn, sid: int) -> dict:
    r = _get_sub(conn, sid)
    ref = None
    if r["reference_case_id"]:
        rr = conn.execute("SELECT * FROM reference_cases WHERE id = ?", (r["reference_case_id"],)).fetchone()
        ref = {"id": rr["id"], "case_id": rr["case_id"], "source_file": rr["source_file"], "sheet": rr["sheet"],
               "row_number": rr["row_number"], "data": json.loads(rr["data_json"]), "raw": json.loads(rr["raw_json"])}
    fields = json.loads(r["fields_json"])
    billed = [{"field": k, "label": analysis.DISPLAY_LABELS.get(k, k), "raw": f["raw"],
               "value": analysis.money(Decimal(f["value"])) if k in analysis.MONEY_FIELDS and f["value"] is not None else f["value"],
               "page": f["page"]} for k, f in sorted(fields.items(), key=lambda kv: list(analysis.DISPLAY_LABELS).index(kv[0]))]
    linked = [{"id": x["id"], "filename": x["filename"], "workflow_state": x["workflow_state"],
               "recommendation": x["recommendation"], "is_primary": x["primary_submission_id"] is None}
              for x in conn.execute("SELECT * FROM submissions WHERE dup_key = ? AND id != ? ORDER BY id", (r["dup_key"], sid))] if r["dup_key"] else []
    timeline = [{"id": a["id"], "at": a["at"], "actor": a["actor"], "action": a["action"], "prev_state": a["prev_state"],
                 "new_state": a["new_state"], "reason": a["reason"], "details": json.loads(a["details_json"] or "null")}
                for a in conn.execute("SELECT * FROM audit_events WHERE submission_id = ? ORDER BY id", (sid,))]
    disputes = [dict(d) for d in conn.execute("SELECT id, text, draft_source, created_by, created_at FROM disputes WHERE submission_id = ? ORDER BY id", (sid,))]
    return {**_summary(r), "pdf_sha256": r["pdf_sha256"], "pdf_size": r["pdf_size"], "billed": billed,
            "reference_case": ref, "findings": _findings(conn, sid), "actions": _eligibility(conn, r),
            "linked_submissions": linked, "timeline": timeline, "disputes": disputes}


@app.get("/api/invoices")
def list_invoices(recommendation: str | None = None, state: str | None = None, kind: str | None = None,
                  q: str | None = None, _=Depends(require_reviewer), conn=Depends(get_conn)):
    rows = conn.execute("SELECT * FROM submissions ORDER BY id").fetchall()
    fc = {}
    for x in conn.execute("SELECT submission_id, outcome, COUNT(*) n FROM findings GROUP BY submission_id, outcome"):
        fc.setdefault(x["submission_id"], {})[x["outcome"]] = x["n"]
    primaries = [r for r in rows if not r["is_duplicate"]]
    counts = {
        "primary_invoices": len(primaries),
        "duplicate_submissions": len(rows) - len(primaries),
        "by_recommendation": {k: sum(1 for r in primaries if r["recommendation"] == k) for k in (analysis.READY, analysis.DISPUTE, analysis.REVIEW)},
        "by_state": {k: sum(1 for r in primaries if r["workflow_state"] == k) for k in (OPEN, NEEDS_REVIEW, APPROVED, DISPUTED)},
        "disputed_amount_open": analysis.money(sum((abs(Decimal(f["difference"])) for f in conn.execute(
            "SELECT f.difference FROM findings f JOIN submissions s ON s.id=f.submission_id "
            "WHERE f.outcome='ISSUE' AND f.difference IS NOT NULL AND s.is_duplicate=0 AND s.workflow_state IN ('OPEN','NEEDS_REVIEW')")),
            Decimal(0))),
    }
    out = []
    for r in rows:
        if recommendation and r["recommendation"] != recommendation:
            continue
        if state and r["workflow_state"] != state:
            continue
        if kind == "primary" and r["is_duplicate"] or kind == "duplicate" and not r["is_duplicate"]:
            continue
        if q and q.casefold() not in f"{r['vendor']} {r['invoice_no']} {r['filename']}".casefold():
            continue
        out.append(_summary(r, fc.get(r["id"])))
    return {"counts": counts, "invoices": out}


@app.post("/api/invoices", status_code=201)
async def upload_invoice(file: UploadFile = File(...), session=Depends(require_csrf), conn=Depends(get_conn)):
    data = await file.read(MAX_UPLOAD + 1)
    if len(data) > MAX_UPLOAD:
        raise HTTPException(413, f"File exceeds the {MAX_UPLOAD // (1024 * 1024)} MB upload limit")
    if not data.lstrip()[:5] == b"%PDF-":
        raise HTTPException(415, "File is not a PDF")
    name = os.path.basename(file.filename or "upload.pdf")[:200]
    sid, _ = db.ingest_pdf(conn, data, name, actor=session["username"])
    return _detail(conn, sid)


@app.get("/api/invoices/{sid}")
def invoice_detail(sid: int, _=Depends(require_reviewer), conn=Depends(get_conn)):
    return _detail(conn, sid)


@app.get("/api/invoices/{sid}/document")
def invoice_document(sid: int, _=Depends(require_reviewer), conn=Depends(get_conn)):
    r = _get_sub(conn, sid)
    safe = "".join(c for c in r["filename"] if c.isalnum() or c in "._-") or "invoice.pdf"
    return Response(r["pdf"], media_type="application/pdf",
                    headers={"Content-Disposition": f'inline; filename="{safe}"', "X-Content-Type-Options": "nosniff",
                             "Content-Security-Policy": "sandbox"})


class Action(BaseModel):
    action: str = Field(pattern="^(approve|dispute|request_review)$")
    reason: str | None = Field(default=None, max_length=4000)
    dispute_text: str | None = Field(default=None, max_length=8000)
    draft_source: str | None = Field(default=None, max_length=40)


@app.post("/api/invoices/{sid}/actions")
def invoice_action(sid: int, body: Action, session=Depends(require_csrf), conn=Depends(get_conn)):
    actor = session["username"]
    with db.transaction(conn):
        r = _get_sub(conn, sid)
        elig = _eligibility(conn, r)[body.action]
        if not elig["allowed"]:
            raise HTTPException(409, elig["reason"])
        prev = r["workflow_state"]
        reason = (body.reason or "").strip()
        if body.action == "approve":
            new, label = APPROVED, "APPROVED"
        elif body.action == "dispute":
            text = (body.dispute_text or "").strip() or reason
            if len(text) < 10:
                raise HTTPException(422, "A dispute needs a reason or the edited draft text (10+ characters)")
            new, label = DISPUTED, "DISPUTE_RECORDED"
            conn.execute("INSERT INTO disputes (submission_id, text, draft_source, created_by, created_at) VALUES (?,?,?,?,?)",
                         (sid, text, body.draft_source or "Reviewer", actor, db.now()))
            reason = reason or "Dispute recorded with reviewer-submitted text"
        else:
            if len(reason) < 5:
                raise HTTPException(422, "Give a short reason for the review request")
            new, label = NEEDS_REVIEW, "REVIEW_REQUESTED"
        conn.execute("UPDATE submissions SET workflow_state = ?, updated_at = ? WHERE id = ? AND workflow_state = ?",
                     (new, db.now(), sid, prev))
        db.add_audit(conn, sid, actor, label, prev, new, reason or None,
                     {"recommendation": r["recommendation"], "draft_source": body.draft_source} if body.action == "dispute"
                     else {"recommendation": r["recommendation"]})
    return _detail(conn, sid)


@app.post("/api/invoices/{sid}/draft")
def invoice_draft(sid: int, session=Depends(require_csrf), conn=Depends(get_conn)):
    r = _get_sub(conn, sid)
    if not _eligibility(conn, r)["draft"]["allowed"]:
        raise HTTPException(409, "Drafts are available on open dispute-recommended invoices")
    draft = ai.generate_draft({"invoice_no": r["invoice_no"], "vendor": r["vendor"]}, _findings(conn, sid))
    with db.transaction(conn):
        db.add_audit(conn, sid, session["username"], "DRAFT_GENERATED", r["workflow_state"], r["workflow_state"],
                     f"{draft['source']} generated", {"source": draft["source"], "model": draft.get("model"),
                                                      "fallback_reason": draft.get("fallback_reason")})
    return draft


@app.post("/api/invoices/{sid}/review-summary")
def invoice_review_summary(sid: int, session=Depends(require_csrf), conn=Depends(get_conn)):
    """Explains why a HUMAN_REVIEW invoice is open and what to request. Read-only:
    it never changes the recommendation, amounts or workflow state."""
    r = _get_sub(conn, sid)
    if r["recommendation"] != analysis.REVIEW:
        raise HTTPException(409, "Review summaries are available on HUMAN_REVIEW invoices")
    summary = ai.generate_review_summary({"invoice_no": r["invoice_no"], "vendor": r["vendor"]}, _findings(conn, sid))
    with db.transaction(conn):
        db.add_audit(conn, sid, session["username"], "REVIEW_SUMMARY_GENERATED", r["workflow_state"], r["workflow_state"],
                     f"{summary['source']} generated", {"source": summary["source"], "model": summary.get("model"),
                                                        "fallback_reason": summary.get("fallback_reason")})
    return summary


@app.get("/api/health")
def health():
    return {"ok": True}
