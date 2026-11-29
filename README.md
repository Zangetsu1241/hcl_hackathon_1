# Invoice Intelligence & Dispute Management Platform

A local prototype for an Accounts Payable reviewer. Each invoice PDF is read, compared with the PO, shipment and contract records, and saved with an evidence-backed recommendation. The reviewer then approves the invoice, records a dispute or requests human review, and every step is written to an audit timeline.

**Full documentation:** [docs/DOCUMENTATION.md](docs/DOCUMENTATION.md) covers the architecture, data model, rules, AI use, security, API, acceptance cases and a demo script.

**Stack:** FastAPI + SQLite (backend), React + Vite (frontend), Python for the rules engine and the AI draft generator. Money uses `Decimal` throughout and is returned to React as decimal strings.

## Run it

You need Python 3.10+ and Node 18+. Run these commands from this folder (the project root).

```sh
# 1. Configure the reviewer account and session secret
cp backend/.env.example backend/.env        # then edit the values
#    (or export REVIEWER_USERNAME / REVIEWER_PASSWORD / SESSION_SECRET in your shell)

# 2. Backend
python -m pip install -r backend/requirements.txt
python -m backend.seed_demo
python -m uvicorn backend.main:app --reload --port 8000
```

In a second terminal:

```sh
npm --prefix frontend install
npm --prefix frontend run dev
```

Open the URL Vite prints (usually http://localhost:5173) and sign in with the reviewer credentials. Vite proxies `/api` to `http://127.0.0.1:8000`.

The sample pack is in `sample_data/`. To use another copy, set `SAMPLE_DATA_DIR` or run `python -m backend.seed_demo --sample-dir PATH`. Seeding is idempotent: rows are keyed by relative source path, so running it again creates no extra rows or audit events. To start over, delete `backend/data/invoices.db`.

**Tests** (59 tests: 11 acceptance cases plus workflow, security, persistence, AI fallbacks and AI claim extraction):

```sh
python -m pytest backend/tests -q
```

**Extraction gives all HUMAN_REVIEW with blank vendors?** Run `python -m backend.diagnose_pdf sample_data/Invoices/DF-220.pdf` and check that `pypdf==6.17.0` is installed.

**AI features:** there are three, and all use the same model settings:
- **Dispute draft:** on dispute-recommended invoices, it writes an editable request for a corrected invoice or credit note.
- **Review summary:** on `HUMAN_REVIEW` invoices, it explains what evidence is missing or conflicting, why that blocks a decision, and the next steps (for example, request a POD, the signed amendment or the damaged-goods disposition). A reviewer can click a next step to use it as the "Request review" reason.
- **Claim extraction:** during analysis, the model reads only the vendor, intake and record notes and returns strict JSON listing claimed rate changes, delay exceptions, accessorial support and damage dispositions, each with an exact quote. Python checks the schema, that the quote really appears in the notes, and a confidence of at least 0.6. The price and SLA checks use these claims, so a paraphrase like "the highway was shut" is caught and "no amendment was agreed" is not. A claim still only makes a finding `NEEDS_INFO`; the model never confirms an approval. Without a key, on a timeout or on bad JSON, the keyword rules are used. The finding shows the quote and "Claim detected by AI · model" or "by Keyword". Results are cached in `backend/data/claim_cache.json`. Set `AI_CLAIM_EXTRACTION=0` to turn it off.

The draft and summary do not change the recommendation, any amount or the workflow state. Each one only sees findings from the rules engine. Model output is checked for amounts that don't appear in those findings, and each generation is written to the audit timeline.

To use a model, put the key in `backend/.env`, which is git-ignored. Never commit a key.

- **OpenAI** is the only provider: set `OPENAI_API_KEY=...` (uncommented). The default model is `gpt-4o-mini`.

`AI_MODEL` and `AI_BASE_URL` are optional overrides. If no key is set, or the call fails or times out (20 s by default), the app shows a deterministic **Template draft** built from the same findings. Model output is labeled **AI draft** or **AI summary**. Without a model, the fallbacks are labeled **Template draft** and **Template summary**.

## Layout

| Path | Responsibility |
| --- | --- |
| `backend/main.py` | FastAPI: session/CSRF, upload, list/detail, document, reviewer actions, dispute draft |
| `backend/analysis.py` | PDF extraction, reference matching, duplicate detection, contract checks, recommendation (`analyze_invoice`) |
| `backend/ai.py` | Dispute draft and review summary: one model call with a timeout each, plus labeled template fallbacks |
| `backend/db.py` | SQLite schema, workbook import, ingest (one transaction per submission), seeding |
| `backend/seed_demo.py` | Imports the workbook and runs the sample PDFs through the same path as uploads |
| `backend/tests/` | `expected_outcomes.json` (acceptance fixture) and `test_platform.py` |
| `frontend/src/` | Dashboard (counts, filters, upload), invoice detail (billed values, PO/shipment row, findings with sources, actions, draft, timeline) |

## API

| Endpoint | Use |
| --- | --- |
| `GET/POST/DELETE /api/session` | Check, sign in, or sign out. Returns the CSRF token. |
| `GET /api/invoices?recommendation=&state=&kind=primary\|duplicate&q=` | Dashboard counts and the filtered list |
| `POST /api/invoices` | Multipart PDF upload (5 MB limit, `%PDF-` check). Returns the saved analysis. |
| `GET /api/invoices/{id}` | Detail: billed values, reference row, findings, allowed actions, timeline |
| `GET /api/invoices/{id}/document` | Stored PDF |
| `POST /api/invoices/{id}/actions` | `{"action": "approve" \| "dispute" \| "request_review", "reason", "dispute_text", "draft_source"}` |
| `POST /api/invoices/{id}/draft` | Editable dispute draft with its source label |
| `POST /api/invoices/{id}/review-summary` | Review summary and next steps for a `HUMAN_REVIEW` invoice, with its source label |

Every request except `GET /api/session` needs a session. Each `POST` and `DELETE` also needs the `X-CSRF-Token` header.

## How a decision is reached

Each check stores a finding with a rule code, an outcome, observed and expected values, any amount difference, and its sources: the PDF page and field, the workbook sheet, row and column, and the contract section.

| Outcome | Meaning | Effect |
| --- | --- | --- |
| `PASS` | Check ran and passed | none |
| `ISSUE` | Evidence establishes a problem | `DISPUTE_RECOMMENDED` |
| `NEEDS_INFO` / `BLOCKED` | Evidence is missing or conflicting, or the input is absent | `HUMAN_REVIEW` (takes priority over an issue) |

Checks: intake completeness, duplicate (normalized vendor + invoice number), reference match (vendor + PO + shipment), workbook/PDF consistency, quantity, unit price, fuel cap (8%, pending if the line-haul basis is unresolved), accessorials, line-haul arithmetic, subtotal, GST at 18% (half-up to the paisa), subtotal + GST = total, and delivery SLA (receiver time minus PO due time, started 24-hour periods × 2% of line-haul). SLA credits and charge discrepancies are separate findings and are never netted together.

Workflow state (`OPEN`, `NEEDS_REVIEW`, `APPROVED`, `DISPUTED`) is stored separately from the system recommendation. Each state change and its audit event are written in one transaction, and the eligibility rules are checked again inside that transaction.

## Acceptance results (from the real PDFs and workbook)

| Sample | Recommendation | Key evidence |
| --- | --- | --- |
| AR-401 | READY_FOR_APPROVAL | ₹12,744.00; fuel exactly at the 8% cap |
| AR-401_copy | HUMAN_REVIEW | Linked to #1; duplicate hold; cannot be approved |
| BL-118 | HUMAN_REVIEW | Billed 20, received 18, 2 damaged with no disposition |
| CT-550 | HUMAN_REVIEW | ₹550 vs ₹500 PO; request the signed amendment |
| DF-220 | DISPUTE_RECOMMENDED | ₹3,000 fuel vs ₹2,400 cap; ₹600 excess before GST |
| EC-944 | DISPUTE_RECOMMENDED | Receiver 24 h 20 min late (carrier 23 h 50 min); 2 periods; ₹800 credit |
| FM-071 | HUMAN_REVIEW | ₹1,800 waiting fee; request approval or evidence |
| GP-332 | DISPUTE_RECOMMENDED | ₹2,810 GST vs ₹2,916 expected; ₹106 short; corrected invoice |
| HL-810 | HUMAN_REVIEW | Road closure claimed without written approval; ₹480 potential credit |
| IF-209 | HUMAN_REVIEW | Billed 50, received 48; request disposition or credit for 2 damaged |
| JE-045 | HUMAN_REVIEW | No receiver quantity or time; request receiver-confirmed POD |

## Assumptions

- `Received_Qty` is treated as the receiver-accepted quantity. The workbook has no disposition column, so damaged units always have an unrecorded disposition.
- No signed PO amendment, accessorial approval or written customer approval exists in the pack, so these are always treated as absent.
- A rate change or delay exception counts as "claimed" when the model finds it in the notes and its quote checks out, or, without a model, when the vendor note or the record note matches keywords (for example "revised rate", "approved by email", "road closure", "force majeure"). A claim is only a lead to verify.
- Quantity differences are valued at the billed unit rate.
- The SLA credit uses the billed line-haul.
- Workbook timestamps are India local time (UTC+05:30).
- Empty cells and placeholders such as `Not recorded`, `N/A` and `-` count as missing. Zero is a valid value.
- A PDF that fails the `%PDF-` check is rejected. A PDF that passes but cannot be parsed is stored with an intake finding and goes to review.

## Limitations and next steps

- Extraction expects label/value text PDFs like the samples. Scanned invoices would need OCR or a model-based extractor, with confidence scores.
- There is one reviewer account and no roles or segregation of duties. A real deployment would need SSO, maker-checker approval and limits on approval amounts.
- Disputes are internal records only. Nothing is emailed or sent to an ERP. No enterprise service was supplied in the pack.
- Processing is synchronous, which is fine for the sample. At 10,000 invoices a month it should move to a queue with retries.
- The AI only writes text. The dispute draft receives the invoice number, the vendor and the confirmed `ISSUE` findings. The review summary receives the open and confirmed findings. Model text is checked for amounts that don't appear in the findings.
