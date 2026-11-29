"""SQLite persistence: reference cases, submissions, findings, audit events,
disputes and reviewer sessions."""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

from openpyxl import load_workbook

from . import analysis

BACKEND_DIR = Path(__file__).resolve().parent


def _load_env_file(path: Path) -> None:
    """Minimal KEY=VALUE loader for backend/.env. Real environment variables win."""
    if not path.is_file():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


_load_env_file(BACKEND_DIR / ".env")
PROJECT_DIR = BACKEND_DIR.parent
DB_PATH = Path(os.environ.get("INVOICE_DB_PATH", BACKEND_DIR / "data" / "invoices.db"))
SAMPLE_DIR = Path(os.environ.get("SAMPLE_DATA_DIR", PROJECT_DIR / "sample_data"))
WORKBOOK_SHEET = "Case Data"

SCHEMA = """
CREATE TABLE IF NOT EXISTS reference_cases (
  id INTEGER PRIMARY KEY,
  case_id TEXT NOT NULL,
  source_file TEXT NOT NULL,
  sheet TEXT NOT NULL,
  row_number INTEGER NOT NULL,
  vendor TEXT, invoice_no TEXT, po_no TEXT, shipment_id TEXT,
  match_key TEXT NOT NULL,
  data_json TEXT NOT NULL,   -- typed values (decimal / ISO strings, NULL = missing)
  raw_json TEXT NOT NULL,    -- original cell values
  imported_at TEXT NOT NULL,
  UNIQUE(source_file, sheet, row_number)
);
CREATE INDEX IF NOT EXISTS ix_ref_key ON reference_cases(match_key);

CREATE TABLE IF NOT EXISTS submissions (
  id INTEGER PRIMARY KEY,
  source_key TEXT UNIQUE,            -- relative sample path for seeds, NULL for uploads
  filename TEXT NOT NULL,
  pdf BLOB NOT NULL,
  pdf_sha256 TEXT NOT NULL,
  pdf_size INTEGER NOT NULL,
  fields_json TEXT NOT NULL,
  vendor TEXT, invoice_no TEXT, total TEXT,
  dup_key TEXT,
  fingerprint_json TEXT,
  extraction_complete INTEGER NOT NULL,
  reference_case_id INTEGER REFERENCES reference_cases(id),
  primary_submission_id INTEGER REFERENCES submissions(id),
  is_duplicate INTEGER NOT NULL DEFAULT 0,
  duplicate_conflict INTEGER NOT NULL DEFAULT 0,
  recommendation TEXT NOT NULL,
  recommendation_summary TEXT NOT NULL,
  workflow_state TEXT NOT NULL DEFAULT 'OPEN',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_sub_dup ON submissions(dup_key);

CREATE TABLE IF NOT EXISTS findings (
  id INTEGER PRIMARY KEY,
  submission_id INTEGER NOT NULL REFERENCES submissions(id),
  seq INTEGER NOT NULL,
  rule_code TEXT NOT NULL,
  title TEXT NOT NULL,
  section TEXT,
  outcome TEXT NOT NULL,
  message TEXT NOT NULL,
  observed_json TEXT, expected_json TEXT,
  difference TEXT,
  request TEXT,
  sources_json TEXT NOT NULL,
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS audit_events (
  id INTEGER PRIMARY KEY,
  submission_id INTEGER NOT NULL REFERENCES submissions(id),
  at TEXT NOT NULL,
  actor TEXT NOT NULL,
  action TEXT NOT NULL,
  prev_state TEXT, new_state TEXT,
  reason TEXT,
  details_json TEXT
);

CREATE TABLE IF NOT EXISTS disputes (
  id INTEGER PRIMARY KEY,
  submission_id INTEGER NOT NULL REFERENCES submissions(id),
  text TEXT NOT NULL,
  draft_source TEXT,
  created_by TEXT NOT NULL,
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sessions (
  token_hash TEXT PRIMARY KEY,
  username TEXT NOT NULL,
  csrf_token TEXT NOT NULL,
  created_at TEXT NOT NULL,
  expires_at TEXT NOT NULL
);
"""


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def connect(path: Path | str | None = None) -> sqlite3.Connection:
    p = Path(path or DB_PATH)
    p.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(p, isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.executescript(SCHEMA)
    return conn


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise


def import_workbook(conn: sqlite3.Connection, path: Path, source_name: str | None = None) -> int:
    """Import sheet 'Case Data' once. Re-import of the same file/row is a no-op."""
    source_name = source_name or path.name
    wb = load_workbook(path, data_only=True, read_only=True)
    ws = wb[WORKBOOK_SHEET]
    rows = ws.iter_rows(values_only=True)
    headers = [str(h).strip() for h in next(rows)]
    inserted = 0
    with transaction(conn):
        for idx, row in enumerate(rows, start=2):
            if row is None or all(analysis.is_missing(v) for v in row):
                continue
            raw = {h: (v.isoformat() if isinstance(v, datetime) else v) for h, v in zip(headers, row)}
            data = {h: analysis.type_workbook_value(h, v) for h, v in zip(headers, row)}
            cur = conn.execute(
                """INSERT OR IGNORE INTO reference_cases
                   (case_id, source_file, sheet, row_number, vendor, invoice_no, po_no, shipment_id, match_key,
                    data_json, raw_json, imported_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                (data.get("Case_ID"), source_name, WORKBOOK_SHEET, idx, data.get("Vendor"), data.get("Invoice_No"),
                 data.get("PO_No"), data.get("Shipment_ID"),
                 analysis.norm_key(data.get("Vendor"), data.get("PO_No"), data.get("Shipment_ID")),
                 json.dumps(data), json.dumps(raw, default=str), now()))
            inserted += cur.rowcount
    return inserted


def reference_rows(conn: sqlite3.Connection) -> list[dict]:
    out = []
    for r in conn.execute("SELECT * FROM reference_cases ORDER BY id"):
        out.append({"id": r["id"], "case_id": r["case_id"], "sheet": r["sheet"], "row_number": r["row_number"],
                    "source_file": r["source_file"], "match_key": r["match_key"],
                    "data": json.loads(r["data_json"]), "raw": json.loads(r["raw_json"])})
    return out


def existing_submissions(conn: sqlite3.Connection) -> list[dict]:
    return [{"id": r["id"], "dup_key": r["dup_key"], "complete": bool(r["extraction_complete"]),
             "primary_submission_id": r["primary_submission_id"],
             "fingerprint": json.loads(r["fingerprint_json"]) if r["fingerprint_json"] else {}}
            for r in conn.execute("SELECT id, dup_key, extraction_complete, primary_submission_id, fingerprint_json FROM submissions")]


def _insert_findings(conn, submission_id: int, findings: list[dict], start_seq: int = 0) -> None:
    ts = now()
    for i, f in enumerate(findings, start=start_seq):
        conn.execute(
            """INSERT INTO findings (submission_id, seq, rule_code, title, section, outcome, message,
                 observed_json, expected_json, difference, request, sources_json, created_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (submission_id, i, f["rule_code"], f["title"], f.get("section"), f["outcome"], f["message"],
             json.dumps(f.get("observed")), json.dumps(f.get("expected")), f.get("difference"),
             f.get("request"), json.dumps(f.get("sources") or []), ts))


def add_audit(conn, submission_id: int, actor: str, action: str, prev_state, new_state, reason=None, details=None) -> None:
    conn.execute(
        "INSERT INTO audit_events (submission_id, at, actor, action, prev_state, new_state, reason, details_json) VALUES (?,?,?,?,?,?,?,?)",
        (submission_id, now(), actor, action, prev_state, new_state, reason, json.dumps(details) if details else None))


def ingest_pdf(conn: sqlite3.Connection, pdf_bytes: bytes, filename: str, actor: str,
               source_key: str | None = None) -> tuple[int, bool]:
    """Analyze and persist one PDF. Returns (submission_id, created). Seeds pass a
    source_key so re-seeding is idempotent. Submission, findings and the intake
    audit event are written in one transaction."""
    with transaction(conn):
        if source_key:
            row = conn.execute("SELECT id FROM submissions WHERE source_key = ?", (source_key,)).fetchone()
            if row:
                return row["id"], False
        result = analysis.analyze_invoice(pdf_bytes, reference_rows(conn), existing_submissions(conn))
        fields = result["fields"]
        link = result["duplicate"]
        ref = result["reference_case"]
        ts = now()
        cur = conn.execute(
            """INSERT INTO submissions (source_key, filename, pdf, pdf_sha256, pdf_size, fields_json, vendor, invoice_no, total,
                 dup_key, fingerprint_json, extraction_complete, reference_case_id, primary_submission_id, is_duplicate,
                 duplicate_conflict, recommendation, recommendation_summary, workflow_state, created_at, updated_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?, 'OPEN', ?, ?)""",
            (source_key, filename, pdf_bytes, hashlib.sha256(pdf_bytes).hexdigest(), len(pdf_bytes), json.dumps(fields),
             (fields.get("vendor") or {}).get("value"), (fields.get("invoice_no") or {}).get("value"),
             (fields.get("total") or {}).get("value"), link.get("dup_key"),
             json.dumps(result["fingerprint"]) if result["fingerprint"] else None,
             int(result["extraction_complete"]), ref["id"] if ref else None, link.get("primary_submission_id"),
             int(bool(link.get("is_duplicate"))), int(bool(link.get("conflict_with"))),
             result["recommendation"], result["recommendation_summary"], ts, ts))
        sid = cur.lastrowid
        _insert_findings(conn, sid, result["findings"])
        add_audit(conn, sid, actor, "INTAKE", None, "OPEN",
                  reason=f"Analyzed {filename}: {result['recommendation']}",
                  details={"recommendation": result["recommendation"], "source_key": source_key,
                           "findings": {f["rule_code"]: f["outcome"] for f in result["findings"]},
                           "primary_submission_id": link.get("primary_submission_id"),
                           "claim_detection": result.get("claim_detection")})
        if link.get("conflict_with"):
            _flag_primary_conflict(conn, link["conflict_with"], sid, actor)
    return sid, True


def _flag_primary_conflict(conn, primary_id: int, other_id: int, actor: str) -> None:
    """A conflicting submission arrived: flag the primary for review and block
    approval. Any decision already recorded on the primary is preserved."""
    p = conn.execute("SELECT * FROM submissions WHERE id = ?", (primary_id,)).fetchone()
    seq = conn.execute("SELECT COALESCE(MAX(seq), -1) + 1 FROM findings WHERE submission_id = ?", (primary_id,)).fetchone()[0]
    _insert_findings(conn, primary_id, [analysis.finding(
        "DUPLICATE_CONFLICT", "Conflicting submission for the same invoice", analysis.NEEDS_INFO,
        f"Submission #{other_id} uses the same vendor + invoice number with different material billing facts. "
        "Approval is blocked while the conflict is open.",
        observed={"conflicting_submission_id": other_id}, request="Ask the vendor which submission is correct.")], seq)
    new_rec = analysis.REVIEW
    conn.execute("UPDATE submissions SET duplicate_conflict = 1, recommendation = ?, recommendation_summary = ?, updated_at = ? WHERE id = ?",
                 (new_rec, f"Needs human review: conflicting submission #{other_id}. Previously: {p['recommendation_summary']}",
                  now(), primary_id))
    add_audit(conn, primary_id, actor, "CONFLICT_FLAGGED", p["workflow_state"], p["workflow_state"],
              reason=f"Conflicting submission #{other_id} received",
              details={"previous_recommendation": p["recommendation"], "new_recommendation": new_rec})


def seed_samples(conn: sqlite3.Connection, sample_dir: Path = SAMPLE_DIR, actor: str = "system:seed") -> dict:
    wb = sample_dir / "Reference_Data" / "Vendor_PO_Shipment_Data.xlsx"
    ref_new = import_workbook(conn, wb, "Reference_Data/Vendor_PO_Shipment_Data.xlsx")
    pdfs = sorted((sample_dir / "Invoices").glob("*.pdf"),
                  key=lambda p: (p.stem.replace("_copy", ""), "_copy" in p.stem, p.name))
    created = []
    for p in pdfs:
        rel = p.relative_to(sample_dir).as_posix()
        sid, new = ingest_pdf(conn, p.read_bytes(), p.name, actor, source_key=rel)
        if new:
            created.append((rel, sid))
    return {"reference_rows_inserted": ref_new, "submissions_created": created}
