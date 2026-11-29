"""Acceptance + workflow tests. Run from the project root:  python -m pytest backend/tests -q"""
import io
import json
import os
from datetime import timedelta
from decimal import Decimal
from pathlib import Path

import pytest

HERE = Path(__file__).parent
EXPECTED = json.loads((HERE / "expected_outcomes.json").read_text(encoding="utf-8"))["cases"]


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("INVOICE_DB_PATH", str(tmp_path / "test.db"))
    monkeypatch.setenv("REVIEWER_USERNAME", "reviewer")
    monkeypatch.setenv("REVIEWER_PASSWORD", "test-pass")
    monkeypatch.setenv("SESSION_SECRET", "test-secret")
    monkeypatch.delenv("AI_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    for v in ("OPENAI_API_KEY", "AI_PROVIDER", "AI_MODEL", "AI_BASE_URL", "AI_CLAIM_EXTRACTION"):
        monkeypatch.delenv(v, raising=False)
    monkeypatch.setenv("CLAIM_CACHE_PATH", str(tmp_path / "claim_cache.json"))
    from backend import db
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "test.db")
    conn = db.connect()
    db.seed_samples(conn)
    yield db, conn
    conn.close()


def _subs(conn):
    return {r["source_key"]: r for r in conn.execute("SELECT * FROM submissions")}


def _findings(conn, sid):
    return [dict(r) for r in conn.execute("SELECT * FROM findings WHERE submission_id=? ORDER BY seq", (sid,))]


@pytest.mark.parametrize("case", EXPECTED, ids=[c["file"] for c in EXPECTED])
def test_acceptance_case(env, case):
    db, conn = env
    subs = _subs(conn)
    s = subs[case["file"]]
    assert s["recommendation"] == case["recommendation"], s["recommendation_summary"]
    if "total" in case:
        assert Decimal(s["total"]) == Decimal(case["total"])
    if "linked_to" in case:
        assert s["primary_submission_id"] == subs[case["linked_to"]]["id"] and s["is_duplicate"] == 1
    fs = _findings(conn, s["id"])
    for exp in case["expect"]:
        match = [f for f in fs if f["rule_code"] == exp["rule_code"]]
        assert match, f"no {exp['rule_code']} finding"
        f = match[0]
        assert f["outcome"] == exp["outcome"], f["message"]
        if "difference" in exp:
            assert f["difference"] == exp["difference"]
        if "message_contains" in exp:
            assert exp["message_contains"] in f["message"], f["message"]
        if "request_contains" in exp:
            assert exp["request_contains"] in (f["request"] or ""), f["request"]
        assert f["sources_json"] != "[]", "finding must cite sources"


def test_every_contract_finding_cites_section(env):
    db, conn = env
    for f in conn.execute("SELECT * FROM findings WHERE rule_code IN ('QTY_MATCH','UNIT_PRICE','FUEL_CAP','EXTRA_CHARGE','GST_RATE','SLA_DELAY')"):
        assert f["section"] in ("Quantity", "Price", "Fuel", "Extra charges", "Tax", "Delivery SLA", "Exceptions")


def test_seed_twice_is_idempotent(env):
    db, conn = env
    before = [conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in ("submissions", "findings", "audit_events", "reference_cases")]
    res = db.seed_samples(conn)
    after = [conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in ("submissions", "findings", "audit_events", "reference_cases")]
    assert before == after and res["submissions_created"] == [] and before[0] == 11 and before[3] == 10


def test_sla_boundary_exact_24h_is_one_period():
    from backend.analysis import sla_periods
    assert sla_periods(timedelta(0)) == 0
    assert sla_periods(timedelta(minutes=-5)) == 0
    assert sla_periods(timedelta(minutes=1)) == 1
    assert sla_periods(timedelta(hours=24)) == 1
    assert sla_periods(timedelta(hours=24, seconds=1)) == 2


def test_workbook_placeholders_missing_but_zero_valid(env):
    db, conn = env
    rows = {r["case_id"]: r for r in db.reference_rows(conn)}
    assert rows["C10"]["data"]["Receiver_Delivery_Time"] is None
    assert rows["C10"]["data"]["Received_Qty"] is None
    assert rows["C01"]["data"]["Damaged_Qty"] == "0"
    assert rows["C10"]["raw"]["Receiver_Delivery_Time"] == "Not recorded"
    assert rows["C04"]["row_number"] == 5 and rows["C04"]["sheet"] == "Case Data"


@pytest.fixture()
def client(env):
    from fastapi.testclient import TestClient
    from backend.main import app
    c = TestClient(app)
    r = c.post("/api/session", json={"username": "reviewer", "password": "test-pass"})
    assert r.status_code == 200
    c.headers["X-CSRF-Token"] = r.json()["csrf_token"]
    return c


def _id(conn, key):
    return _subs(conn)[key]["id"]


def test_auth_and_csrf_required(env):
    from fastapi.testclient import TestClient
    from backend.main import app
    c = TestClient(app)
    assert c.get("/api/invoices").status_code == 401
    assert c.post("/api/session", json={"username": "reviewer", "password": "wrong"}).status_code == 401
    c.post("/api/session", json={"username": "reviewer", "password": "test-pass"})
    _, conn = env
    sid = _id(conn, "Invoices/AR-401.pdf")
    assert c.post(f"/api/invoices/{sid}/actions", json={"action": "approve"}).status_code == 403


def test_dashboard_counts(client):
    d = client.get("/api/invoices").json()
    assert d["counts"]["primary_invoices"] == 10 and d["counts"]["duplicate_submissions"] == 1
    assert d["counts"]["by_recommendation"] == {"READY_FOR_APPROVAL": 1, "DISPUTE_RECOMMENDED": 3, "HUMAN_REVIEW": 6}
    assert len(client.get("/api/invoices", params={"recommendation": "DISPUTE_RECOMMENDED"}).json()["invoices"]) == 3


def test_df220_dispute_flow_persists_across_restart(client, env):
    db, conn = env
    sid = _id(conn, "Invoices/DF-220.pdf")
    det = client.get(f"/api/invoices/{sid}").json()
    assert det["actions"]["approve"]["allowed"] is False and det["actions"]["dispute"]["allowed"] is True
    draft = client.post(f"/api/invoices/{sid}/draft").json()
    assert draft["source"] == "Template draft" and "600.00" in draft["text"]
    assert client.post(f"/api/invoices/{sid}/actions", json={"action": "dispute"}).status_code == 422
    r = client.post(f"/api/invoices/{sid}/actions", json={"action": "dispute", "dispute_text": draft["text"], "draft_source": draft["source"]})
    assert r.status_code == 200 and r.json()["workflow_state"] == "DISPUTED"
    assert client.post(f"/api/invoices/{sid}/actions", json={"action": "dispute", "dispute_text": "again please"}).status_code == 409
    conn2 = db.connect()
    row = conn2.execute("SELECT workflow_state FROM submissions WHERE id=?", (sid,)).fetchone()
    assert row["workflow_state"] == "DISPUTED"
    ev = conn2.execute("SELECT * FROM audit_events WHERE submission_id=? AND action='DISPUTE_RECORDED'", (sid,)).fetchone()
    assert ev["prev_state"] == "OPEN" and ev["new_state"] == "DISPUTED" and ev["actor"] == "reviewer"
    assert conn2.execute("SELECT COUNT(*) FROM disputes WHERE submission_id=?", (sid,)).fetchone()[0] == 1


def test_ar401_approve_and_copy_blocked(client, env):
    _, conn = env
    p, c = _id(conn, "Invoices/AR-401.pdf"), _id(conn, "Invoices/AR-401_copy.pdf")
    r = client.post(f"/api/invoices/{c}/actions", json={"action": "approve"})
    assert r.status_code == 409 and "Linked copy" in r.json()["detail"]
    r = client.post(f"/api/invoices/{p}/actions", json={"action": "approve", "reason": "All checks passed"})
    assert r.status_code == 200 and r.json()["workflow_state"] == "APPROVED"
    assert client.post(f"/api/invoices/{p}/actions", json={"action": "approve"}).status_code == 409
    assert conn.execute("SELECT workflow_state FROM submissions WHERE id=?", (p,)).fetchone()[0] == "APPROVED"


def test_je045_request_review(client, env):
    _, conn = env
    sid = _id(conn, "Invoices/JE-045.pdf")
    assert client.post(f"/api/invoices/{sid}/actions", json={"action": "approve"}).status_code == 409
    r = client.post(f"/api/invoices/{sid}/actions", json={"action": "request_review", "reason": "Request receiver-confirmed proof of delivery."})
    assert r.status_code == 200 and r.json()["workflow_state"] == "NEEDS_REVIEW"
    assert client.post(f"/api/invoices/{sid}/actions", json={"action": "request_review", "reason": "again"}).status_code == 409


def test_upload_validation_and_damaged_pdf_cannot_be_approved(client):
    assert client.post("/api/invoices", files={"file": ("x.pdf", b"hello world", "application/pdf")}).status_code == 415
    r = client.post("/api/invoices", files={"file": ("broken.pdf", b"%PDF-1.4\n garbage \x00\x01", "application/pdf")})
    assert r.status_code == 201
    d = r.json()
    assert d["recommendation"] == "HUMAN_REVIEW" and d["actions"]["approve"]["allowed"] is False
    assert client.post(f"/api/invoices/{d['id']}/actions", json={"action": "approve"}).status_code == 409
    from backend import main
    big = b"%PDF-" + b"0" * (main.MAX_UPLOAD + 1)
    assert client.post("/api/invoices", files={"file": ("big.pdf", big, "application/pdf")}).status_code == 413


def test_upload_same_path_as_seed_and_conflict(client, env):
    """Uploading a real sample goes through the same analysis; an edited resubmission conflicts."""
    db, conn = env
    sample = Path(db.SAMPLE_DIR) / "Invoices" / "DF-220.pdf"
    r = client.post("/api/invoices", files={"file": ("DF-220.pdf", sample.read_bytes(), "application/pdf")}).json()
    assert r["is_duplicate"] and r["recommendation"] == "HUMAN_REVIEW"
    from pypdf import PdfWriter
    from pypdf.generic import NameObject
    w = PdfWriter(clone_from=io.BytesIO((Path(db.SAMPLE_DIR) / "Invoices" / "GP-332.pdf").read_bytes()))
    page = w.pages[0]
    content = page.get_contents()
    data = content.get_data().replace(b"2,810.00", b"2,916.00").replace(b"19,010.00", b"19,116.00")
    content.set_data(data)
    page[NameObject("/Contents")] = w._add_object(content)
    buf = io.BytesIO(); w.write(buf)
    r = client.post("/api/invoices", files={"file": ("GP-332-v2.pdf", buf.getvalue(), "application/pdf")}).json()
    assert any(f["rule_code"] == "DUPLICATE_CONFLICT" for f in r["findings"]), [f["rule_code"] for f in r["findings"]]
    primary = client.get(f"/api/invoices/{_id(conn, 'Invoices/GP-332.pdf')}").json()
    assert primary["duplicate_conflict"] and primary["recommendation"] == "HUMAN_REVIEW"
    assert any(e["action"] == "CONFLICT_FLAGGED" for e in primary["timeline"])


def test_document_served(client, env):
    _, conn = env
    r = client.get(f"/api/invoices/{_id(conn, 'Invoices/DF-220.pdf')}/document")
    assert r.status_code == 200 and r.content.startswith(b"%PDF") and r.headers["content-type"] == "application/pdf"


@pytest.mark.parametrize("key,step", [
    ("Invoices/JE-045.pdf", "Request receiver-confirmed proof of delivery."),
    ("Invoices/CT-550.pdf", "Request the signed PO amendment for the claimed rate change."),
    ("Invoices/BL-118.pdf", "Request the disposition or credit record for the 2 damaged unit(s)."),
    ("Invoices/HL-810.pdf", "Request the written customer approval for the claimed delay exception."),
])
def test_review_summary_template(client, env, key, step):
    _, conn = env
    sid = _id(conn, key)
    before = conn.execute("SELECT recommendation, workflow_state FROM submissions WHERE id=?", (sid,)).fetchone()
    r = client.post(f"/api/invoices/{sid}/review-summary")
    assert r.status_code == 200
    s = r.json()
    assert s["source"] == "Template summary" and "fallback_reason" in s
    assert step in s["next_steps"] and step in s["text"]
    assert "What is open:" in s["text"]
    after = conn.execute("SELECT recommendation, workflow_state FROM submissions WHERE id=?", (sid,)).fetchone()
    assert tuple(before) == tuple(after)
    ev = conn.execute("SELECT * FROM audit_events WHERE submission_id=? AND action='REVIEW_SUMMARY_GENERATED'", (sid,)).fetchone()
    assert ev and ev["prev_state"] == ev["new_state"]


def test_review_summary_only_for_review_invoices(client, env):
    _, conn = env
    assert client.post(f"/api/invoices/{_id(conn, 'Invoices/DF-220.pdf')}/review-summary").status_code == 409
    assert client.post(f"/api/invoices/{_id(conn, 'Invoices/AR-401.pdf')}/review-summary").status_code == 409
    d = client.get(f"/api/invoices/{_id(conn, 'Invoices/FM-071.pdf')}").json()
    assert d["actions"]["review_summary"]["allowed"] is True


def test_review_summary_model_path_and_amount_check(client, env, monkeypatch):
    """Model output is labeled AI summary; amounts not in the findings are flagged."""
    _, conn = env
    from backend import ai
    monkeypatch.setattr(ai, "_call_model", lambda system, prompt, max_tokens=2000: (
        "What is open: the ₹1,800.00 waiting fee lacks approval. Also ₹9,999.00 something.", "test-model"))
    s = client.post(f"/api/invoices/{_id(conn, 'Invoices/FM-071.pdf')}/review-summary").json()
    assert s["source"] == "AI summary" and s["model"] == "test-model"
    assert len(s["warnings"]) == 1 and "9999.00" in s["warnings"][0]


def test_review_summary_prompt_uses_findings_only(env, monkeypatch):
    from backend import ai
    seen = {}
    monkeypatch.setattr(ai, "_call_model", lambda system, prompt, max_tokens=2000: (seen.setdefault("p", prompt), "m"))
    findings = [{"outcome": "NEEDS_INFO", "title": "Quantity vs receipt", "section": "Quantity", "message": "No receipt.",
                 "difference": None, "request": "Request POD."},
                {"outcome": "PASS", "title": "GST at 18%", "section": "Tax", "message": "ok", "difference": None, "request": None}]
    ai.generate_review_summary({"invoice_no": "JE-045", "vendor": "Juniper Express"}, findings)
    assert "Quantity vs receipt" in seen["p"] and "Request POD." in seen["p"] and "GST at 18%" not in seen["p"]


class _FakeOpenAI:
    calls = []
    reply = "Subject: Invoice DF-220\n\nPlease credit the ₹600.00 fuel excess.\n\nAccounts Payable"
    finish_reason = "stop"
    reject = None

    def __init__(self, **kwargs):
        _FakeOpenAI.calls.append({"init": kwargs})
        outer = self

        class _Completions:
            def create(self_inner, **kw):
                _FakeOpenAI.calls.append({"create": kw})
                if _FakeOpenAI.reject and _FakeOpenAI.reject in kw:
                    import httpx, openai
                    raise openai.BadRequestError(
                        f"Unsupported parameter: '{_FakeOpenAI.reject}' is not supported with this model.",
                        response=httpx.Response(400, request=httpx.Request("POST", "https://example.invalid")),
                        body=None)
                from types import SimpleNamespace as NS
                reply = _FakeOpenAI.reply(kw) if callable(_FakeOpenAI.reply) else _FakeOpenAI.reply
                msg = NS(content=reply, refusal=None)
                return NS(model=kw["model"], choices=[NS(message=msg, finish_reason=_FakeOpenAI.finish_reason)])

        from types import SimpleNamespace as NS
        self.chat = NS(completions=_Completions())


@pytest.fixture()
def fake_openai(monkeypatch):
    import openai
    _FakeOpenAI.calls = []
    _FakeOpenAI.finish_reason = "stop"
    _FakeOpenAI.reject = None
    monkeypatch.setattr(_FakeOpenAI, "reply", _FakeOpenAI.reply)
    monkeypatch.setattr(openai, "OpenAI", _FakeOpenAI)
    return _FakeOpenAI


def test_provider_autodetect_and_defaults(monkeypatch):
    from backend import ai
    for v in ("AI_PROVIDER", "AI_API_KEY", "ANTHROPIC_API_KEY", "OPENAI_API_KEY", "AI_MODEL"):
        monkeypatch.delenv(v, raising=False)
    assert ai.provider_config()["provider"] == "openai" and ai.provider_config()["key"] is None
    monkeypatch.setenv("OPENAI_API_KEY", "test-openai")
    cfg = ai.provider_config()
    assert cfg["provider"] == "openai" and cfg["model"] == "gpt-4o-mini" and cfg["key"] == "test-openai"
    monkeypatch.setenv("AI_PROVIDER", "anthropic")
    with pytest.raises(RuntimeError):
        ai.provider_config()
    monkeypatch.setenv("AI_PROVIDER", "bogus")
    with pytest.raises(RuntimeError):
        ai.provider_config()


def test_openai_dispute_draft(client, env, fake_openai, monkeypatch):
    _, conn = env
    monkeypatch.setenv("AI_PROVIDER", "openai")
    monkeypatch.setenv("OPENAI_API_KEY", "test-openai")
    d = client.post(f"/api/invoices/{_id(conn, 'Invoices/DF-220.pdf')}/draft").json()
    assert d["source"] == "AI draft" and d["model"] == "gpt-4o-mini" and d["warnings"] == []
    init = next(c["init"] for c in fake_openai.calls if "init" in c)
    create = next(c["create"] for c in fake_openai.calls if "create" in c)
    assert init["timeout"] == 20.0 and init["max_retries"] == 0
    assert create["messages"][0]["role"] == "system" and "DF-220" in create["messages"][1]["content"]
    assert "600.00" in create["messages"][1]["content"]
    assert create["max_completion_tokens"] == 4000 and "max_tokens" not in create and "temperature" not in create


def test_openai_newer_model_rejecting_max_tokens(client, env, fake_openai, monkeypatch):
    _, conn = env
    monkeypatch.setenv("OPENAI_API_KEY", "test-openai")
    monkeypatch.setenv("AI_MODEL", "gpt-6-luna")
    fake_openai.reject = "max_tokens"
    d = client.post(f"/api/invoices/{_id(conn, 'Invoices/DF-220.pdf')}/draft").json()
    assert d["source"] == "AI draft" and d["model"] == "gpt-6-luna"
    assert len([c for c in fake_openai.calls if "create" in c]) == 1


def test_openai_old_endpoint_retries_with_max_tokens(client, env, fake_openai, monkeypatch):
    _, conn = env
    monkeypatch.setenv("OPENAI_API_KEY", "test-openai")
    fake_openai.reject = "max_completion_tokens"
    d = client.post(f"/api/invoices/{_id(conn, 'Invoices/DF-220.pdf')}/draft").json()
    creates = [c["create"] for c in fake_openai.calls if "create" in c]
    assert d["source"] == "AI draft" and len(creates) == 2
    assert "max_completion_tokens" in creates[0] and creates[1]["max_tokens"] == 4000


def test_openai_reasoning_budget_exhausted_falls_back(client, env, fake_openai, monkeypatch):
    _, conn = env
    monkeypatch.setenv("OPENAI_API_KEY", "test-openai")
    fake_openai.reply, fake_openai.finish_reason = "", "length"
    d = client.post(f"/api/invoices/{_id(conn, 'Invoices/DF-220.pdf')}/draft").json()
    assert d["source"] == "Template draft" and "token budget" in d["fallback_reason"]


def test_openai_review_summary_and_amount_warning(client, env, fake_openai, monkeypatch):
    _, conn = env
    monkeypatch.setenv("OPENAI_API_KEY", "test-openai")
    fake_openai.reply = "What is open: waiting fee ₹1,800.00 and an invented ₹5,000.00."
    s = client.post(f"/api/invoices/{_id(conn, 'Invoices/FM-071.pdf')}/review-summary").json()
    assert s["source"] == "AI summary" and len(s["warnings"]) == 1 and "5000.00" in s["warnings"][0]


def test_openai_refusal_falls_back_to_template(client, env, fake_openai, monkeypatch):
    _, conn = env
    monkeypatch.setenv("OPENAI_API_KEY", "test-openai")
    fake_openai.finish_reason = "content_filter"
    d = client.post(f"/api/invoices/{_id(conn, 'Invoices/DF-220.pdf')}/draft").json()
    assert d["source"] == "Template draft" and "declined" in d["fallback_reason"]


def test_openai_error_falls_back(client, env, monkeypatch):
    import httpx
    import openai
    _, conn = env
    monkeypatch.setenv("OPENAI_API_KEY", "test-openai")

    class Boom:
        def __init__(self, **kw):
            raise openai.APITimeoutError(request=httpx.Request("POST", "https://example.invalid"))
    monkeypatch.setattr(openai, "OpenAI", Boom)
    s = client.post(f"/api/invoices/{_id(conn, 'Invoices/JE-045.pdf')}/review-summary").json()
    assert s["source"] == "Template summary" and "APITimeoutError" in s["fallback_reason"]


SAMPLE = Path(__file__).resolve().parents[2] / "sample_data" / "Invoices"


def _pairs(text):
    """Turn the 'label\\nvalue' layout into (label, value) pairs."""
    from backend.analysis import DISPLAY_LABELS
    labels = {v.casefold() for v in DISPLAY_LABELS.values()}
    lines = [l.strip() for l in text.splitlines() if l.strip()]
    out, i = [], 0
    while i < len(lines):
        if lines[i].casefold() in labels and i + 1 < len(lines):
            out.append((lines[i], lines[i + 1])); i += 2
        else:
            i += 1
    return lines[:2], out


def _patched(monkeypatch, plain_fn, layout_fn=None):
    import pypdf
    real = pypdf.PageObject.extract_text

    def fake(self, *a, **kw):
        base = real(self)
        if kw.get("extraction_mode") == "layout":
            return layout_fn(base) if layout_fn else real(self, extraction_mode="layout")
        return plain_fn(base)
    monkeypatch.setattr(pypdf.PageObject, "extract_text", fake)


def _same_line(text):
    head, pairs = _pairs(text)
    return "\n".join(head + [f"{l} {v}" for l, v in pairs])


def _colon(text):
    head, pairs = _pairs(text)
    return "\n".join(head + [f"{l}:\t{v}" for l, v in pairs])


def _one_line(text):
    head, pairs = _pairs(text)
    return "   ".join(head + [f"{l}   {v}" for l, v in pairs])


@pytest.mark.parametrize("layout", [_same_line, _colon, _one_line], ids=["same-line", "colon-tab", "single-line-columns"])
@pytest.mark.parametrize("name,rec", [("DF-220", "DISPUTE_RECOMMENDED"), ("FM-071", "HUMAN_REVIEW"), ("AR-401", "READY_FOR_APPROVAL")])
def test_extraction_handles_layouts(monkeypatch, layout, name, rec):
    from backend import analysis
    _patched(monkeypatch, layout)
    ex = analysis.extract_invoice((SAMPLE / f"{name}.pdf").read_bytes())
    assert ex.value("invoice_no") == name and ex.value("total") is not None
    assert all(ex.value(f) is not None for f in analysis.REQUIRED_FIELDS)
    from backend import db as _db
    import sqlite3
    conn = _db.connect(":memory:")
    _db.import_workbook(conn, SAMPLE.parent / "Reference_Data" / "Vendor_PO_Shipment_Data.xlsx")
    res = analysis.analyze_invoice((SAMPLE / f"{name}.pdf").read_bytes(), _db.reference_rows(conn), [])
    assert res["recommendation"] == rec, res["recommendation_summary"]


def test_extraction_falls_back_to_layout_mode(monkeypatch):
    from backend import analysis
    _patched(monkeypatch, lambda t: "Delta Freight DF220 30 1000 30000 3000")
    ex = analysis.extract_invoice((SAMPLE / "DF-220.pdf").read_bytes())
    assert ex.method == "layout" and ex.value("fuel") == Decimal("3000.00") and ex.value("vendor") == "Delta Freight"


def test_label_value_parser_keeps_longest_label():
    from backend.analysis import parse_label_values
    f = parse_label_values("Vendor Acme\nVendor note Paid late\nInvoice number X-1\nInvoice total INR 1,180.00", 1)
    assert f["vendor"]["raw"] == "Acme" and f["vendor_note"]["raw"] == "Paid late"
    assert f["invoice_no"]["raw"] == "X-1" and f["total"]["value"] == Decimal("1180.00")


def _claims_json(*claims):
    return json.dumps({"claims": [
        {"type": t, "note": n, "quote": q, "evidence_claimed": e, "confidence": c} for t, n, q, e, c in claims]})


def _case(env, key, vendor_note, record_note=None):
    """Extraction and matched workbook row for a sample invoice, with its notes replaced."""
    db, conn = env
    from backend import analysis
    pdf = conn.execute("SELECT pdf FROM submissions WHERE source_key=?", (key,)).fetchone()["pdf"]
    ex = analysis.extract_invoice(pdf)
    ex.fields["vendor_note"] = {"label": "Vendor note", "raw": vendor_note, "value": vendor_note, "page": 1}
    ref, _ = analysis.match_reference(ex, db.reference_rows(conn))
    ref = {**ref, "data": {**ref["data"], "Record_Note": record_note}}
    return analysis, ex, ref


def _ai_on(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "test-openai")


def test_claims_paraphrase_detected_by_ai(env, fake_openai, monkeypatch):
    note = "The highway was shut for two days, so the late delivery is excused."
    analysis, ex, ref = _case(env, "Invoices/EC-944.pdf", note)
    assert analysis.check_sla(ex, ref)["outcome"] == "ISSUE"
    _ai_on(monkeypatch)
    fake_openai.reply = _claims_json(("delay_exception", "vendor_note", "highway was shut", "none", 0.9))
    det = analysis.detect_claims(ex, ref)
    assert det["source"] == "ai" and det["claims"][0]["quote"] == "highway was shut"
    f = analysis.check_sla(ex, ref, det)
    assert f["outcome"] == "NEEDS_INFO" and "“highway was shut”" in f["message"]
    claim = next(s for s in f["sources"] if s["type"] == "note")["claim"]
    assert claim["source"] == "AI" and claim["model"] == "gpt-4o-mini"
    create = next(c["create"] for c in fake_openai.calls if "create" in c)
    assert create["response_format"]["type"] == "json_schema" and create["response_format"]["json_schema"]["strict"]
    assert note in create["messages"][1]["content"] and "16,200" not in create["messages"][1]["content"]


def test_claims_negation_ignored(env, fake_openai, monkeypatch):
    note = "No amendment was agreed and the revised rate was not approved."
    analysis, ex, ref = _case(env, "Invoices/CT-550.pdf", note)
    assert analysis.check_price(ex, ref)["outcome"] == "NEEDS_INFO"
    _ai_on(monkeypatch)
    fake_openai.reply = _claims_json()
    f = analysis.check_price(ex, ref)
    assert f["outcome"] == "ISSUE" and "No amendment is claimed" in f["message"]


def test_claims_fake_quote_and_low_confidence_rejected(env, fake_openai, monkeypatch):
    analysis, ex, ref = _case(env, "Invoices/CT-550.pdf", "Rate per PO.")
    _ai_on(monkeypatch)
    fake_openai.reply = _claims_json(
        ("rate_change", "vendor_note", "rate approved by the CFO on a call", "verbal", 0.95),
        ("rate_change", "vendor_note", "Rate per PO", "none", 0.3),
        ("refund", "vendor_note", "Rate per PO", "none", 0.9))
    det = analysis.detect_claims(ex, ref)
    assert det["source"] == "ai" and det["claims"] == []
    reasons = [r["reason"] for r in det["rejected"]]
    assert "quote does not appear in the notes" in reasons and any("below 0.6" in r for r in reasons)
    assert any("unknown claim type" in r for r in reasons)
    assert analysis.check_price(ex, ref, det)["outcome"] == "ISSUE"


def test_claims_ai_quote_and_evidence_shown(env, fake_openai, monkeypatch):
    note = "Invoice says “revised rate approved by email”; signed amendment not attached."
    analysis, ex, ref = _case(env, "Invoices/CT-550.pdf", note)
    _ai_on(monkeypatch)
    fake_openai.reply = _claims_json(("rate_change", "vendor_note", "Revised rate approved by email", "email", 0.92))
    f = analysis.check_price(ex, ref)
    assert f["outcome"] == "NEEDS_INFO" and "Revised rate approved by email" in f["message"]
    assert "cites an email, which is not on file" in f["message"]
    assert f["request"] == "Request the signed PO amendment for the claimed rate change."


@pytest.mark.parametrize("reply", ["not json", json.dumps({"claims": "x"}), json.dumps({"items": []})])
def test_claims_invalid_json_falls_back_to_keywords(env, fake_openai, monkeypatch, reply):
    note = "Invoice says “revised rate approved by email”; signed amendment not attached."
    analysis, ex, ref = _case(env, "Invoices/CT-550.pdf", note)
    _ai_on(monkeypatch)
    fake_openai.reply = reply
    det = analysis.detect_claims(ex, ref)
    assert det["source"] == "keyword" and det["fallback_reason"]
    f = analysis.check_price(ex, ref, det)
    assert f["outcome"] == "NEEDS_INFO" and "revised rate" in f["message"]
    assert next(s for s in f["sources"] if s["type"] == "note")["claim"]["source"] == "keyword"


def test_claims_no_key_or_turned_off_uses_keywords(env, fake_openai, monkeypatch):
    analysis, ex, ref = _case(env, "Invoices/HL-810.pdf", "Carrier note says “road closure”.")
    det = analysis.detect_claims(ex, ref)
    assert det["source"] == "keyword" and "OPENAI_API_KEY" in det["fallback_reason"]
    _ai_on(monkeypatch)
    monkeypatch.setenv("AI_CLAIM_EXTRACTION", "0")
    assert analysis.detect_claims(ex, ref)["source"] == "keyword"
    assert not [c for c in fake_openai.calls if "create" in c]


def test_claims_cached_by_note_hash(env, fake_openai, monkeypatch, tmp_path):
    analysis, ex, ref = _case(env, "Invoices/HL-810.pdf", "Carrier note says “road closure”.")
    _ai_on(monkeypatch)
    fake_openai.reply = _claims_json(("delay_exception", "vendor_note", "road closure", "none", 0.9))
    first = analysis.detect_claims(ex, ref)
    fake_openai.reply = _claims_json()
    second = analysis.detect_claims(ex, ref)
    assert first["claims"] == second["claims"] and second["cached"] is True
    assert len([c for c in fake_openai.calls if "create" in c]) == 1
    assert (tmp_path / "claim_cache.json").exists()


def _smart_reply(kw):
    """A well-behaved model for the sample notes."""
    text = kw["messages"][1]["content"]
    claims = []
    if "revised rate approved by email" in text:
        claims.append(("rate_change", "vendor_note", "revised rate approved by email", "email", 0.93))
    if "road closure" in text:
        claims.append(("delay_exception", "vendor_note", "road closure", "none", 0.88))
    return _claims_json(*claims)


def test_acceptance_outcomes_unchanged_with_ai_claims(tmp_path, monkeypatch, fake_openai):
    monkeypatch.setenv("INVOICE_DB_PATH", str(tmp_path / "ai.db"))
    monkeypatch.setenv("CLAIM_CACHE_PATH", str(tmp_path / "claim_cache.json"))
    monkeypatch.setenv("OPENAI_API_KEY", "test-openai")
    for v in ("AI_PROVIDER", "AI_MODEL", "AI_BASE_URL", "AI_CLAIM_EXTRACTION", "AI_API_KEY"):
        monkeypatch.delenv(v, raising=False)
    fake_openai.reply = _smart_reply
    from backend import db
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "ai.db")
    conn = db.connect()
    try:
        db.seed_samples(conn)
        subs = _subs(conn)
        for case in EXPECTED:
            assert subs[case["file"]]["recommendation"] == case["recommendation"], case["file"]
        ct = next(f for f in _findings(conn, subs["Invoices/CT-550.pdf"]["id"]) if f["rule_code"] == "UNIT_PRICE")
        assert ct["outcome"] == "NEEDS_INFO"
        assert json.loads(ct["sources_json"])[-1]["claim"]["source"] == "AI"
        audit = conn.execute("SELECT details_json FROM audit_events WHERE submission_id=? AND action='INTAKE'",
                             (subs["Invoices/HL-810.pdf"]["id"],)).fetchone()
        det = json.loads(audit["details_json"])["claim_detection"]
        assert det["source"] == "ai" and det["raw"] and det["model"] == "gpt-4o-mini"
    finally:
        conn.close()
