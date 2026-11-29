# Invoice Intelligence & Dispute Management Platform: Documentation

This document describes the whole prototype: what problem it solves, how it is built, how each decision is reached, and how to run and present it. For quick setup, see the [README](../README.md).

## Contents

1. [Problem and goal](#1-problem-and-goal)
2. [What the user sees](#2-what-the-user-sees)
3. [Architecture](#3-architecture)
4. [Source data and how it is read](#4-source-data-and-how-it-is-read)
5. [Data model](#5-data-model)
6. [End-to-end processing flow](#6-end-to-end-processing-flow)
7. [Contract rules and checks](#7-contract-rules-and-checks)
8. [From findings to a recommendation](#8-from-findings-to-a-recommendation)
9. [Workflow states and reviewer actions](#9-workflow-states-and-reviewer-actions)
10. [Where AI is used, and where it is not](#10-where-ai-is-used-and-where-it-is-not)
11. [Security](#11-security)
12. [API reference](#12-api-reference)
13. [Acceptance cases and evidence](#13-acceptance-cases-and-evidence)
14. [Setup, run and test](#14-setup-run-and-test)
15. [Code map](#15-code-map)
16. [Assumptions](#16-assumptions)
17. [Limitations and next steps](#17-limitations-and-next-steps)
18. [Demo script](#18-demo-script)

---

## 1. Problem and goal

A mid-sized Indian logistics and manufacturing company processes about 10,000 vendor invoices a month. The Accounts Payable (AP) team checks each invoice by hand against purchase orders (POs), shipment records, contract rules and delivery SLAs. This is slow, and errors get through: duplicate submissions, wrong quantities or rates, fuel surcharges above the cap, missed SLA penalties, unapproved extra charges and tax mistakes.

The prototype automates the checking and leaves the decision with a person.

- When an invoice PDF arrives, the system reads it, compares it with the PO, shipment and contract records, and saves an **evidence-backed recommendation**.
- A reviewer opens the invoice, sees every finding with its sources, and **approves** it, **records a dispute** or **requests human review**.
- Every step is written to an **audit timeline**.
- AI helps only with writing: it drafts dispute emails and explains review cases. It never makes a decision and never calculates an amount.

**Guiding principle:** do not guess where evidence is missing. Missing or conflicting evidence goes to a person, and the reviewer is told exactly what to request.

---

## 2. What the user sees

| Screen | Contents |
| --- | --- |
| **Sign in** | One demo reviewer account, configured through environment variables. |
| **Operations dashboard** | Count tiles for primary invoices, ready for approval, dispute recommended, human review, duplicate submissions held, and the gross value of open confirmed discrepancies. A workflow-state bar. Filter chips, a state filter and search. An invoice table, and an upload button. |
| **Invoice detail** | Recommendation and workflow badges, total, a link to the stored PDF, and the recommendation summary. Duplicate and conflict banners. **Findings**, with problems listed first; each shows its outcome, contract section, amount, explanation, next step and sources (PDF page, workbook sheet/row/column, contract section). **Billed values** from the PDF with page numbers. The **PO & shipment record**, showing the original workbook values with the sheet and row. **Review summary** (for HUMAN_REVIEW). **Reviewer actions**, with the reason any action is unavailable. A **Dispute** panel with draft generation. The **recorded dispute** and the **timeline**. |

Screenshots are in [`docs/screenshots/`](screenshots/).

---

## 3. Architecture

```mermaid
flowchart LR
  subgraph Browser
    UI[React + Vite app<br/>Dashboard · Invoice detail]
  end
  subgraph Backend["FastAPI backend (Python)"]
    API[main.py<br/>sessions · CSRF · endpoints · action rules]
    AN[analysis.py<br/>extraction · matching · duplicates · checks · recommendation]
    AI[ai.py<br/>dispute draft · review summary · template fallbacks]
    DB[db.py<br/>schema · workbook import · ingest transaction]
  end
  SQL[(SQLite<br/>backend/data/invoices.db)]
  FILES[[Sample pack<br/>Invoices/*.pdf<br/>Vendor_PO_Shipment_Data.xlsx<br/>Shared_Contract_Rules.pdf]]
  LLM[(Text model<br/>optional)]

  UI -- "/api JSON (Vite proxy → :8000)" --> API
  API --> AN
  API --> AI
  API --> DB
  DB --> AN
  DB --> SQL
  SEED[seed_demo.py] --> DB
  SEED -. reads .-> FILES
  AI -. "verified facts only, timeout" .-> LLM
```

**Design choices**

- **Deterministic core.** Every check, amount and recommendation is plain Python using `Decimal`. The same input always gives the same output, and every result can be traced to its source.
- **One analysis path.** `analyze_invoice(pdf_bytes, reference_rows, existing_submissions)` is a pure function. Seeding, uploads and tests all call it.
- **One transaction per event.** A submission, its findings and its intake audit event are committed together. The same goes for a state change and its audit event.
- **Synchronous processing.** This is enough for the sample workload. A queue is listed as a next step.
- **No build step needed for the backend.** The only dependencies are `fastapi`, `uvicorn`, `python-multipart`, `pypdf`, `openpyxl` and, for the AI features, `openai`.

---

## 4. Source data and how it is read

| Input | How it is used |
| --- | --- |
| `Invoices/*.pdf` (11 files, 10 cases plus one second-channel copy) | Billed values are read from the PDFs. Each value keeps its page number. |
| `Reference_Data/Vendor_PO_Shipment_Data.xlsx`, sheet `Case Data` | PO rates, quantities, received and damaged quantities, due, carrier and receiver times, and notes. Each row keeps its case ID and Excel row number. |
| `Reference_Data/Shared_Contract_Rules.pdf`, page 1 | Seven rule sections: Fuel, Price, Quantity, Extra charges, Delivery SLA, Exceptions, Tax. Each is a named Python check, and findings cite the section title. |

### PDF extraction

The invoices are text PDFs with label/value pairs, such as `Fuel surcharge` followed by `INR 3,000.00`. `extract_invoice` reads the text from each page with `pypdf` and matches these labels:

`Vendor, Invoice number, Invoice date, PO number, Shipment ID, Quantity, Unit rate, Line haul, Fuel surcharge, Other charge, Subtotal, GST, Invoice total, Vendor note, Intake note`

- The parser accepts three text layouts, because different pypdf versions and modes place labels and values differently:
  - `Vendor` and `Delta Freight` on separate lines.
  - `Vendor Delta Freight` on one line.
  - `Vendor:  Delta Freight`, with a colon or column spacing.
- Labels are matched longest-first, so `Vendor note` wins over `Vendor`.
- If plain text extraction misses any required field, pypdf's `extraction_mode="layout"` is tried and the more complete result is kept.
- `pypdf` is pinned to 6.17.0, the version verified with the sample pack.
- To debug extraction, run `python -m backend.diagnose_pdf <file.pdf>`. It prints the pypdf version, the raw text and the parsed fields.
- Money values have `INR`, `₹` and commas removed, then become `Decimal`.
- Each field stores `{label, raw, value, page}`. The raw text is kept as evidence.
- **Required fields:** vendor, invoice number, PO number, shipment ID, quantity, unit rate, line-haul, fuel, subtotal, GST, total. If any is missing or cannot be parsed, an `INTAKE_INCOMPLETE` finding is added and the invoice goes to review.
- If `pypdf` cannot parse the file, an `INTAKE_UNREADABLE` finding is added and the invoice goes to review. It can never reach approval.

### Workbook import

The workbook is imported once, and importing it again is a no-op because rows are unique by file, sheet and row.

- **Typed values** are stored in `data_json`: money and quantities as decimal strings, timestamps as ISO strings with `+05:30` (India local time).
- **Original cell values** are stored in `raw_json`, so the reviewer sees exactly what the workbook says.
- Empty cells and placeholders count as **missing**: `Not recorded`, `N/A`, `NA`, `-`, `--`, `unknown`, `TBD`, `pending`, `missing`, `none`, `null`. **Zero stays a valid value.**
- The match key is `normalize(Vendor) | normalize(PO_No) | normalize(Shipment_ID)`. Normalizing trims the text, collapses whitespace and ignores case.

---

## 5. Data model

```mermaid
erDiagram
  reference_cases ||--o{ submissions : "matched by"
  submissions ||--o{ findings : has
  submissions ||--o{ audit_events : has
  submissions ||--o{ disputes : has
  submissions |o--o{ submissions : "primary_submission_id (duplicate link)"

  reference_cases {
    int id PK
    text case_id
    text source_file
    text sheet
    int row_number
    text match_key
    json data_json "typed values, NULL = missing"
    json raw_json "original cells"
  }
  submissions {
    int id PK
    text source_key UK "relative seed path; NULL for uploads"
    text filename
    blob pdf
    text pdf_sha256
    json fields_json "value + raw + page per field"
    text dup_key "normalized vendor|invoice no"
    json fingerprint_json "material billing facts"
    int extraction_complete
    int reference_case_id FK
    int primary_submission_id FK
    int is_duplicate
    int duplicate_conflict
    text recommendation "system"
    text recommendation_summary
    text workflow_state "reviewer"
  }
  findings {
    int id PK
    int submission_id FK
    int seq
    text rule_code
    text title
    text section "contract section cited"
    text outcome "PASS|ISSUE|NEEDS_INFO|BLOCKED|INFO"
    text message
    json observed_json
    json expected_json
    text difference "decimal string"
    text request "next step"
    json sources_json
  }
  audit_events {
    int id PK
    int submission_id FK
    text at
    text actor
    text action
    text prev_state
    text new_state
    text reason
    json details_json
  }
  disputes {
    int id PK
    int submission_id FK
    text text "reviewer-submitted final text"
    text draft_source "AI draft / Template draft / Reviewer / ... (edited)"
    text created_by
    text created_at
  }
```

A `sessions` table also stores reviewer sessions: an HMAC hash of the token, the username, the CSRF token and the expiry time.

**Key points**

- The **system recommendation** and the **reviewer workflow state** are separate columns. The system never sets a final decision.
- The original PDF bytes are stored and served back as evidence.
- Seeded rows are keyed by `source_key` (for example `Invoices/AR-401_copy.pdf`). Both AR-401 files are kept, and seeding a second time creates nothing.
- Money is stored as decimal strings, never as floats.

---

## 6. End-to-end processing flow

```mermaid
sequenceDiagram
  autonumber
  actor R as Reviewer
  participant UI as React
  participant API as FastAPI
  participant AN as analysis.py
  participant DB as SQLite

  R->>UI: Upload PDF (or seed_demo runs)
  UI->>API: POST /api/invoices (multipart, CSRF)
  API->>API: Size limit (5 MB), %PDF- check
  API->>DB: BEGIN IMMEDIATE
  API->>AN: analyze_invoice(pdf, reference_rows, existing_submissions)
  AN->>AN: 1 Extract fields with page numbers
  AN->>AN: 2 Intake completeness
  AN->>AN: 3 Duplicate check (vendor + invoice no)
  AN->>AN: 4 Match Vendor + PO + Shipment
  AN->>AN: 5 Run checks (qty, price, fuel, extras, arithmetic, GST, SLA)
  AN->>AN: 6 Recommendation from outcomes
  AN-->>API: fields, findings, link, recommendation
  API->>DB: INSERT submission + findings + INTAKE audit event
  API->>DB: (if conflicting resubmission) flag primary + audit
  API->>DB: COMMIT
  API-->>UI: Saved analysis (detail JSON)
  R->>UI: Approve / Record dispute / Request review
  UI->>API: POST /api/invoices/{id}/actions (CSRF)
  API->>DB: BEGIN, re-check eligibility, UPDATE state, INSERT audit, COMMIT
```

### Step by step

1. **Workbook import (once).** Typed rows are stored with their locators (section 4).
2. **Ingest the PDF.** Fields are extracted, each with its page.
3. **Duplicate check.** The key is the normalized `vendor + invoice number`.
   - The **primary** is the first complete, non-duplicate submission with that key.
   - A later submission whose **material billing facts** match the primary is linked to it and gets a `DUPLICATE` hold. Material facts are vendor, invoice number, date, PO, shipment, quantity, rate, line-haul, fuel, other charge, subtotal, GST and total. Intake and vendor notes are ignored.
   - A later submission with the **same key but different facts** gets `DUPLICATE_CONFLICT`. In the same transaction, the primary also gets a `DUPLICATE_CONFLICT` finding, its recommendation becomes `HUMAN_REVIEW`, and a `CONFLICT_FLAGGED` audit event is added. Any decision already recorded on the primary is kept, and further approval is blocked.
   - When seeding, `AR-401.pdf` is processed before `AR-401_copy.pdf`.
4. **Reference match.** The invoice is matched on `Vendor + PO_No + Shipment_ID`. One match is a pass. No match, or more than one, goes to review. Checks that need the reference row are then blocked, but the arithmetic checks still run.
5. **Checks.** Each check runs when its inputs are available, and missing input is shown as `BLOCKED` or `NEEDS_INFO` (section 7).
6. **Recommendation** (section 8), saved with the invoice in the **same commit** as the findings and the audit event.

---

## 7. Contract rules and checks

Every finding stores: `rule_code`, `title`, `section` (the contract section title), `outcome`, `message`, `observed`, `expected`, `difference` (decimal string, where meaningful), `request` (the next step) and `sources`.

### 7.1 Quantity (§ Quantity), `QTY_MATCH`

> Compare invoice quantity with receiver-accepted quantity. Damaged goods need a recorded disposition.

| Situation | Outcome | Shown |
| --- | --- | --- |
| No receiver quantity recorded | NEEDS_INFO | "Request receiver-confirmed proof of delivery." |
| Damaged units > 0 (the workbook has no disposition column, so disposition is unrecorded) | NEEDS_INFO | Quantity difference, its value at the billed rate, and "Request the disposition or credit record…" |
| Billed > received, nothing damaged | ISSUE | Overbilled units × billed rate, before GST |
| Billed ≤ received | PASS | |

**Catches:** BL-118 (20 billed vs 18, 2 damaged → ₹500.00 at stake), IF-209 (50 vs 48 → ₹800.00), JE-045 (no receipt).

### 7.2 Unit price (§ Price), `UNIT_PRICE`

> The approved PO rate applies. A change needs a signed PO amendment.

| Situation | Outcome |
| --- | --- |
| Billed rate = `PO_Unit_Rate_INR` | PASS |
| Different, and a note claims approval (detected by the model, or by keywords such as "revised rate", "approved by email" or "amendment" without a key; see section 10) | NEEDS_INFO. The claim is a lead to verify. Shows the per-unit and total difference and requests the signed amendment. |
| Different, nothing claimed | ISSUE |

**Catches:** CT-550 (₹550.00 vs ₹500.00 → ₹50.00/unit, ₹500.00 on 10 units before GST).

### 7.3 Fuel (§ Fuel), `FUEL_CAP`

> Fuel surcharge is capped at 8% of line-haul value.

- `allowed = line-haul × 8%`, and `excess = billed fuel − allowed`.
- The line-haul basis counts as **verified** only when the quantity check, the unit-price check and `quantity × rate = line-haul` all pass. Otherwise the fuel finding is NEEDS_INFO, "pending verification of the line-haul basis", and shows what the cap would be on the billed basis.
- Excess > 0 gives an ISSUE with the excess before GST. Excess ≤ 0 is a PASS, worded "exactly at" when the fuel equals the cap.

**Catches:** DF-220 (₹3,000.00 vs ₹2,400.00 cap → ₹600.00 excess). AR-401 is exactly at the cap.

### 7.4 Extra charges (§ Extra charges), `EXTRA_CHARGE`

> An accessorial charge needs PO approval or supporting evidence.

An `Other charge` above zero is NEEDS_INFO, because the sample records contain no approval. The fee is shown and support is requested. The fee name is taken from the quoted text in the note, for example "Waiting fee".

**Catches:** FM-071 (₹1,800.00 waiting fee).

### 7.5 Invoice arithmetic and GST (§ Tax and internal arithmetic)

The arithmetic on the bill is checked separately from whether a charge was authorized.

| Rule | Check |
| --- | --- |
| `ARITH_LINE_HAUL` | quantity × unit rate = line-haul |
| `ARITH_SUBTOTAL` | line-haul + fuel + other = stated subtotal |
| `GST_RATE` | 18% × the **recomputed** subtotal, rounded half-up to the paisa, = stated GST. Under-billing is still an ISSUE, because a corrected tax invoice is needed. |
| `ARITH_TOTAL` | stated subtotal + stated GST = printed total |

**Catches:** GP-332 (₹2,810.00 billed vs ₹2,916.00 expected on ₹16,200.00, so GST is ₹106.00 short).

### 7.6 Delivery SLA (§ Delivery SLA), `SLA_DELAY`

> Credit is 2% of line-haul for each started 24-hour period after the PO due time, using receiver-confirmed delivery time.

- `delay = Receiver_Delivery_Time − PO_Due_Time`, with both in India local time.
- `periods = ceil(delay / 24 h)` for a positive delay. Exactly 24 h counts as 1 period, and 24 h plus one second counts as 2. A delay of zero or less is on time.
- `credit = line-haul × 2% × periods`.
- The carrier time is shown too, and the finding says when it would give a different period count. The receiver time governs.
- If the receiver time is missing, the finding is NEEDS_INFO with a request for receiver-confirmed POD.

**Catches:** EC-944 (receiver 24 h 20 min late, carrier 23 h 50 min → 2 periods on ₹20,000.00 → ₹800.00 credit).

### 7.7 Exceptions (§ Exceptions)

> A delay exception needs customer approval in writing.

If a late delivery's notes claim an exception (detected by the model, which also catches paraphrases such as "the highway was shut", or by keywords such as "road closure", "force majeure", "weather" or "strike" without a key; see section 10), the SLA finding is NEEDS_INFO. The credit is shown as **potential**, and the written customer approval is requested.

**Catches:** HL-810 (41 h 10 min late → 2 periods → ₹480.00 potential credit; road closure claimed with no approval).

### 7.8 Supporting checks

| Rule | Purpose |
| --- | --- |
| `INTAKE_OK` / `INTAKE_INCOMPLETE` / `INTAKE_UNREADABLE` | All required fields were extracted, or the invoice goes to review. |
| `REF_MATCH` | Exactly one Vendor + PO + Shipment match. |
| `RECORD_CONSISTENCY` | The workbook repeats some billed values. A disagreement with the PDF goes to review. PDF values remain the billed evidence. |
| `DUPLICATE` / `DUPLICATE_CONFLICT` | See section 6, step 3. |

**Separation of amounts:** SLA credits and charge discrepancies are separate findings. They are never netted into one adjustment, and the original billed amount is never changed.

---

## 8. From findings to a recommendation

| Outcome | Meaning |
| --- | --- |
| `PASS` | The check ran and passed. |
| `ISSUE` | The evidence establishes a problem. |
| `NEEDS_INFO` | Evidence is missing or conflicting, or a claim needs verifying. A person must act. |
| `BLOCKED` | A required input is missing, so the check could not run. |

```mermaid
flowchart TD
  A[All findings] --> B{Any NEEDS_INFO or BLOCKED?}
  B -- yes --> R[HUMAN_REVIEW<br/>shows confirmed issues too]
  B -- no --> C{Any ISSUE?}
  C -- yes --> D[DISPUTE_RECOMMENDED]
  C -- no --> E[READY_FOR_APPROVAL]
```

- **HUMAN_REVIEW** wins over a dispute. Disputing an invoice while a prerequisite is unresolved could ask the vendor for the wrong amount.
- A duplicate always goes to review, because the `DUPLICATE` finding is NEEDS_INFO.
- The recommendation summary lists the findings that drove it.

---

## 9. Workflow states and reviewer actions

The workflow state is stored separately from the recommendation. Every invoice starts as `OPEN`.

```mermaid
stateDiagram-v2
  [*] --> OPEN: intake
  OPEN --> NEEDS_REVIEW: Request review (reason required)
  OPEN --> APPROVED: Approve (if eligible)
  OPEN --> DISPUTED: Record dispute (if eligible)
  NEEDS_REVIEW --> APPROVED: Approve (if eligible)
  NEEDS_REVIEW --> DISPUTED: Record dispute (if eligible)
  APPROVED --> [*]
  DISPUTED --> [*]
```

| Action | Allowed when | Requires |
| --- | --- | --- |
| **Approve** | State is OPEN or NEEDS_REVIEW, the recommendation is `READY_FOR_APPROVAL`, the invoice is not a linked copy, has no open conflict, has complete extraction, and no other submission of the same invoice is already approved | none (reason optional) |
| **Record dispute** | State is OPEN or NEEDS_REVIEW and the recommendation is `DISPUTE_RECOMMENDED` | Dispute text of 10+ characters (an edited draft or the reviewer's own words). Saved as an internal dispute record with its draft source. |
| **Request review** | State is OPEN | A short reason, for example "Request receiver-confirmed proof of delivery." |

- These rules are enforced **in the backend**, inside the write transaction, so two clicks cannot race past the checks. React only displays what is allowed and why.
- Each action updates the state and appends an audit event (actor, time, action, previous state, new state, reason) in **one transaction**.
- A repeated decision on a closed invoice (APPROVED or DISPUTED) is rejected with HTTP 409.

**Audit actions:** `INTAKE`, `CONFLICT_FLAGGED`, `REVIEW_REQUESTED`, `APPROVED`, `DISPUTE_RECORDED`, `DRAFT_GENERATED`, `REVIEW_SUMMARY_GENERATED`.

---

## 10. Where AI is used, and where it is not

| Area | Approach | Why |
| --- | --- | --- |
| Extraction, matching, duplicates | Deterministic Python | The PDFs are structured text, so rules are exact and explainable. |
| Contract checks, amounts, GST, SLA | Deterministic Python with `Decimal` | Money decisions must be reproducible and auditable. A model could miscalculate or invent a number. |
| Recommendation and eligibility | Deterministic Python | Approval is a control. It must not depend on model output. |
| **Dispute draft** | Model, with a template fallback | Writing a clear, polite vendor email is a language task. |
| **Review summary** | Model, with a template fallback | Explaining a multi-finding case in plain words and listing the next steps is a language task. |
| **Claim extraction from notes** | Model with strict JSON, checked in Python, with a keyword fallback | Telling a claim from a negation or a paraphrase in free text is a language task. The model only finds what a note claims; the rules decide. |

### Dispute draft (`POST /api/invoices/{id}/draft`)

- Available on open invoices whose recommendation is `DISPUTE_RECOMMENDED`.
- The model receives only the invoice number, the vendor and the **confirmed (`ISSUE`) findings**: rule, section, message and amount.
- The prompt asks for a short, editable request for a corrected invoice or credit note. It tells the model to quote amounts exactly and invent nothing.
- The reviewer edits the text and must submit it. The dispute record stores the source, for example `AI draft (edited)`.

### Review summary (`POST /api/invoices/{id}/review-summary`)

- Available on `HUMAN_REVIEW` invoices.
- The model receives the **open (`NEEDS_INFO`/`BLOCKED`) and confirmed findings**, including each requested piece of evidence.
- The output has three parts: *What is open*, *Why it matters* and *Next steps*. The next steps also come back as a list, and clicking one fills in the "Request review" reason.
- It does not change the recommendation, any amount or the workflow state. A test checks this.

### Claim extraction from notes (runs during analysis)

The vendor note, intake note and workbook record note are free text. A rate change or delay exception is only *claimed* there, so the claim is a lead to verify and never an approval. The model reads the notes so that paraphrases ("the highway was shut") are caught and negations ("no amendment was agreed") are not.

- **Input:** only the three notes. No amounts, vendor names or other billing fields are sent.
- **Output:** strict JSON through OpenAI's JSON-schema `response_format`. Each claim has `type` (`rate_change`, `delay_exception`, `accessorial_support`, `damage_disposition`, `none`), the `note` it came from, an exact `quote`, `evidence_claimed` (`signed_amendment`, `email`, `verbal`, `written_customer_approval`, `none`) and `confidence`.
- **Checked in Python** (`ai.verify_claims`) before any claim is used: the response must match the schema; the type, evidence and note must be allowed values; confidence must be from 0 to 1 and at least 0.6; and the quote, after normalizing case, whitespace and curly quotes, must appear in the real note text. Claims that fail are dropped and recorded under `rejected` with the reason.
- **Use:** `check_price` uses a verified `rate_change` claim and `check_sla` a verified `delay_exception` claim, in place of the keyword regex. The decision logic is unchanged: a claim without a signed amendment or written approval on record is `NEEDS_INFO`. The model never establishes that an approval exists. `accessorial_support` and `damage_disposition` claims are recorded but do not change any check yet.
- **Fallback:** with no key, `AI_CLAIM_EXTRACTION=0`, a timeout, an API error or invalid JSON, the original keyword regex is used.
- **Shown in the finding:** the note source carries the quote and the detector, for example **Claim detected by AI · gpt-4o-mini** or **Claim detected by Keyword**, plus the claimed evidence and confidence. The message quotes the claim and names the claimed evidence, for example "The note cites an email, which is not on file."
- **Audit and determinism:** the `INTAKE` audit event stores `claim_detection` (source, model, raw JSON, verified and rejected claims, fallback reason). Results are cached by a hash of the model, prompt version and notes in `backend/data/claim_cache.json` (`CLAIM_CACHE_PATH`), so the same notes always give the same claims, including after a restart.
- Analysis stays synchronous: an upload waits for the call, up to `AI_TIMEOUT_SECONDS`.

### Guardrails shared by the AI features

- **One real model call with a timeout:** `AI_TIMEOUT_SECONDS` (default 20), no retries, low effort.
- **Fallback:** if no key is configured, or there is an error, timeout or refusal, a deterministic draft is built from the same findings and labeled **Template draft** or **Template summary**. The reason for the fallback is shown.
- **Labels:** successful model output is labeled **AI draft** or **AI summary**, with the model name.
- **Amount check:** any amount in the model text that does not appear in the findings is shown as a warning.
- **Audit:** each generation is logged with its source, the model and any fallback reason.
- **Provider:** OpenAI only (`AI_PROVIDER` defaults to `openai`; any other value is rejected).
  - OpenAI uses the Chat Completions API (system and user messages). A refusal (`content_filter`) triggers the fallback.
  - The request sends `max_completion_tokens` (4000) and no sampling parameters such as `temperature`, so it works with `gpt-4o-mini` and with newer reasoning models that reject `max_tokens`. If an older compatible endpoint rejects `max_completion_tokens`, the call is retried once with `max_tokens`.
- **Configuration** is read from backend environment variables:
  - `OPENAI_API_KEY` (or `AI_API_KEY`).
  - `AI_MODEL`, which defaults to `gpt-4o-mini`.
  - `AI_BASE_URL` for a compatible endpoint.
- **Key handling:** the browser never sees the key, the key is never logged, and it belongs only in the git-ignored `backend/.env`.

---

## 11. Security

| Concern | Control |
| --- | --- |
| Authentication | A single reviewer account from `REVIEWER_USERNAME` / `REVIEWER_PASSWORD`. Credentials are compared in constant time. If they are not configured, sign-in is refused with HTTP 503. |
| Sessions | A random 256-bit token is set as an `HttpOnly`, `SameSite=Strict` cookie, plus `Secure` when `COOKIE_SECURE=1`. Only an HMAC (with `SESSION_SECRET`) of the token is stored. Sessions expire after `SESSION_TTL_HOURS` (default 12) and survive a restart. |
| CSRF | Every `POST`/`DELETE` needs an `X-CSRF-Token` header that matches the session's token. React gets the token from `/api/session`. |
| Authorization | Every invoice endpoint requires a session. Action eligibility is enforced on the server inside the transaction. |
| Uploads | 5 MB limit (`MAX_UPLOAD_MB`). Must start with `%PDF-` (otherwise HTTP 415). The filename is stripped to its base name. Parsing errors go to review rather than crashing. |
| Serving PDFs | Served as `application/pdf` with `nosniff`, `Content-Security-Policy: sandbox` and a sanitized filename. |
| Secrets | Kept in environment variables or `backend/.env`, which is git-ignored. Nothing is hard-coded. |
| Data sent to the model | Only the invoice number, vendor and finding facts. No PDF, no workbook row and no credentials. |
| SQL | Parameterized queries only. |

For production, you would also need SSO, roles with maker-checker approval, HTTPS, rate limiting on sign-in, encryption at rest, and a retention policy.

---

## 12. API reference

All paths are under `/api`. Money is returned as **decimal strings** (for example `"600.00"`).

| Method and path | Auth | Description |
| --- | --- | --- |
| `GET /session` | none | `{authenticated, username, csrf_token}` |
| `POST /session` | none | Body `{username, password}`. Sets the cookie and returns the CSRF token. |
| `DELETE /session` | session + CSRF | Sign out. |
| `GET /invoices` | session | Query: `recommendation`, `state`, `kind=primary\|duplicate`, `q`. Returns `{counts, invoices[]}`. The counts give primary invoices separately from duplicate submissions, by recommendation and by state, plus the gross value of open confirmed discrepancies. |
| `POST /invoices` | session + CSRF | `multipart/form-data` field `file`. Returns 201 with the saved analysis (same shape as the detail). |
| `GET /invoices/{id}` | session | Detail: summary fields, `billed[]` (label, raw, value, page), `reference_case` (sheet, row, typed and raw values), `findings[]`, `actions` (allowed and reason for approve, dispute, request_review, draft, review_summary), `linked_submissions[]`, `timeline[]`, `disputes[]`. |
| `GET /invoices/{id}/document` | session | The stored PDF. |
| `POST /invoices/{id}/actions` | session + CSRF | `{"action": "approve" \| "dispute" \| "request_review", "reason"?, "dispute_text"?, "draft_source"?}`. Returns the updated detail. Errors: 409 not eligible or already closed, 422 missing reason or text. |
| `POST /invoices/{id}/draft` | session + CSRF | `{source, model, text, facts[], warnings[], fallback_reason?}` |
| `POST /invoices/{id}/review-summary` | session + CSRF | `{source, model, text, facts[], next_steps[], warnings[], fallback_reason?}` |
| `GET /health` | none | `{ok: true}` |

FastAPI also serves interactive docs at `http://127.0.0.1:8000/docs`.

---

## 13. Acceptance cases and evidence

These results were produced by running the real PDFs and workbook through the pipeline. They are kept as a fixture in `backend/tests/expected_outcomes.json` and asserted by the tests.

| # | Sample | Recommendation | Key finding(s) | Amount | Next step shown |
| --- | --- | --- | --- | --- | --- |
| 1 | AR-401 | READY_FOR_APPROVAL | All pass. Fuel ₹800.00 is exactly at the 8% cap of ₹10,000.00. Total ₹12,744.00. | none | Approve |
| 2 | AR-401_copy | HUMAN_REVIEW | `DUPLICATE`: same key and material facts as #1, so it is linked and held. The intake note is ignored. | none | No payment on this copy. Close it as a resubmission. |
| 3 | BL-118 | HUMAN_REVIEW | `QTY_MATCH`: billed 20, received 18, 2 damaged with no disposition. Fuel is pending the basis. | ₹500.00 at stake | Request the disposition or credit record for 2 damaged units |
| 4 | CT-550 | HUMAN_REVIEW | `UNIT_PRICE`: ₹550.00 vs ₹500.00, and "revised rate approved by email" is claimed. Fuel is pending the basis. | ₹500.00 (₹50.00 × 10) | Request the signed PO amendment |
| 5 | DF-220 | DISPUTE_RECOMMENDED | `FUEL_CAP`: ₹3,000.00 vs ₹2,400.00 cap. | ₹600.00 excess before GST | Corrected invoice or credit note |
| 6 | EC-944 | DISPUTE_RECOMMENDED | `SLA_DELAY`: receiver 24 h 20 min late (2 periods); carrier 23 h 50 min (would be 1). Receiver governs. | ₹800.00 credit | Request a credit note of ₹800.00 |
| 7 | FM-071 | HUMAN_REVIEW | `EXTRA_CHARGE`: waiting fee not on the PO. | ₹1,800.00 | Request PO approval or supporting evidence |
| 8 | GP-332 | DISPUTE_RECOMMENDED | `GST_RATE`: ₹2,810.00 vs ₹2,916.00 on ₹16,200.00. | ₹106.00 short | Request a corrected tax invoice |
| 9 | HL-810 | HUMAN_REVIEW | `SLA_DELAY`: 41 h 10 min late (2 periods); "road closure" claimed with no written approval. | ₹480.00 potential credit | Request the written customer approval |
| 10 | IF-209 | HUMAN_REVIEW | `QTY_MATCH`: billed 50, received 48, 2 damaged with no disposition. | ₹800.00 at stake | Request the disposition or credit record |
| 11 | JE-045 | HUMAN_REVIEW | `QTY_MATCH` and `SLA_DELAY`: receiver quantity and time are both missing (`Not recorded`). | none | Request receiver-confirmed proof of delivery |

Dashboard after seeding: **10 primary invoices** and **1 duplicate submission**. Of the primary invoices, 1 is ready for approval, 3 are dispute recommended and 6 need human review.

---

## 14. Setup, run and test

**Prerequisites:** Python 3.10+, Node 18+.

```sh
# from the project root (invoice-platform/)
cp backend/.env.example backend/.env      # set REVIEWER_USERNAME, REVIEWER_PASSWORD, SESSION_SECRET
python -m pip install -r backend/requirements.txt
python -m backend.seed_demo               # imports the workbook + 11 PDFs (idempotent)
python -m uvicorn backend.main:app --reload --port 8000
```

In a second terminal:

```sh
npm --prefix frontend install
npm --prefix frontend run dev             # open the URL Vite prints (usually http://localhost:5173)
```

**Environment variables**

| Variable | Default | Purpose |
| --- | --- | --- |
| `REVIEWER_USERNAME`, `REVIEWER_PASSWORD` | none (required) | Demo reviewer |
| `SESSION_SECRET` | none (required) | HMAC key for session tokens |
| `SAMPLE_DATA_DIR` | `sample_data/` | Folder with `Invoices/` and `Reference_Data/` (also `--sample-dir`) |
| `INVOICE_DB_PATH` | `backend/data/invoices.db` | SQLite file |
| `MAX_UPLOAD_MB` | 5 | Upload limit |
| `SESSION_TTL_HOURS` | 12 | Session lifetime |
| `COOKIE_SECURE` | off | Set to `1` behind HTTPS |
| `AI_PROVIDER` | `openai` | Model provider (only openai is supported) |
| `OPENAI_API_KEY` / `AI_API_KEY` | unset | OpenAI key. Without one, the template fallbacks are used. |
| `AI_MODEL`, `AI_BASE_URL`, `AI_TIMEOUT_SECONDS` | `gpt-4o-mini`, unset, 20 | Model override, compatible endpoint, timeout |
| `AI_CLAIM_EXTRACTION` | on | `0` uses keyword claim detection only |
| `CLAIM_CACHE_PATH` | `backend/data/claim_cache.json` | Cache of claim extractions |

**Reset:** delete `backend/data/invoices.db*` and run the seed again.

**Tests:** `python -m pytest backend/tests -q`. There are 59 tests:

- The 11 acceptance cases. Every contract finding cites a section.
- Seeding twice changes no counts.
- The SLA boundary: 0 s, 1 min, exactly 24 h, and 24 h + 1 s.
- Placeholders count as missing while zero stays valid.
- Sign-in and CSRF are required.
- Dashboard counts.
- The DF-220 draft-to-dispute flow persists across a fresh connection.
- AR-401 is approved, its copy is blocked, and a repeat decision is rejected.
- JE-045 review request.
- Upload: a non-PDF is rejected, a damaged PDF cannot be approved, and an oversized file is rejected.
- An upload goes through the same path as seeding, and a conflicting resubmission flags the primary.
- The stored PDF is served.
- The review summary: template next steps for four cases, no effect on state, only HUMAN_REVIEW invoices, the AI label, the amount warning, and a prompt containing only findings.
- Extraction for each text layout (same-line, colon/tab, single-line columns) on DF-220, FM-071 and AR-401, the layout-mode fallback, and longest-label matching.
- Providers, using mocked clients: auto-detection and default models, the OpenAI draft and summary (timeout set, no retries), an amount warning, and fallback after a refusal or a timeout.
- Request format: `max_completion_tokens` for newer models, the `max_tokens` retry for older endpoints, and an exhausted reasoning budget.
- Claim extraction, using a mocked client: a paraphrase ("highway was shut") is detected, a negation is ignored, a made-up quote, low confidence and an unknown type are rejected, curly quotes still verify, invalid JSON falls back to keywords, no key or `AI_CLAIM_EXTRACTION=0` uses keywords, the cache answers repeat notes, and all 11 acceptance outcomes are unchanged with AI claims on.

---

## 15. Code map

| File | Responsibility |
| --- | --- |
| `backend/analysis.py` | Contract constants; `extract_invoice`; workbook typing; `check_intake`, `match_reference`, `check_record_consistency`, `check_quantity`, `check_price`, `check_fuel`, `check_extra_charges`, `check_arithmetic`, `sla_periods`, `check_sla`, `check_duplicate`; `recommend`; `analyze_invoice` |
| `backend/db.py` | Schema; `.env` loader; `import_workbook`; `ingest_pdf` (one transaction); `_flag_primary_conflict`; `seed_samples` |
| `backend/main.py` | FastAPI app; session and CSRF dependencies; serialization; `_eligibility` (action rules); endpoints |
| `backend/ai.py` | `_call_model`; dispute draft (`generate_draft`, `template_draft`); review summary (`generate_review_summary`, `template_review_summary`); amount checks |
| `backend/seed_demo.py` | CLI for seeding |
| `backend/tests/` | `expected_outcomes.json`, `test_platform.py` |
| `frontend/src/App.jsx` | Sign-in, hash routing, top bar |
| `frontend/src/Dashboard.jsx` | Tiles, filters, table, upload |
| `frontend/src/InvoiceDetail.jsx` | Findings with sources, billed values, PO/shipment row, review summary, actions, dispute draft, timeline |
| `frontend/src/api.js` | Fetch wrapper with CSRF; exact INR formatting from decimal strings |

---

## 16. Assumptions

1. `Received_Qty` is the receiver-accepted quantity.
2. The workbook has no disposition column, so damaged units always have an **unrecorded** disposition.
3. The pack contains no signed PO amendments, accessorial approvals or written customer approvals, so these are always treated as absent.
4. A rate change or delay exception counts as **claimed** when the model finds it in the notes and the quote checks out, or, without a model, when the vendor note or the record note matches keywords. A claim is always a lead to verify, never an approval.
5. Quantity differences are valued at the **billed** unit rate, and the SLA credit uses the **billed** line-haul.
6. Workbook timestamps are India local time (UTC+05:30).
7. GST is 18% of the recomputed subtotal, rounded half-up to the paisa, as the brief specifies for the demo.
8. When the workbook repeats a billed value, the PDF is still the billed evidence. Any difference goes to review.
9. A file that fails the `%PDF-` check is rejected. A real PDF that cannot be parsed is stored and goes to review.

---

## 17. Limitations and next steps

| Limitation | Next step |
| --- | --- |
| Extraction expects label/value text PDFs. | OCR or model-based extraction for scanned or varied layouts, with confidence scores and human confirmation. |
| One reviewer account, no roles. | SSO, roles, maker-checker approval and amount limits. |
| Disputes are internal records only. | Send through email or a vendor portal, and integrate with the ERP for payment holds. No enterprise service was supplied in the pack. |
| Synchronous processing. | A queue with workers, retries and idempotency keys for about 10,000 invoices a month. |
| Claims come from notes only, and the keyword fallback can be fooled by negations. | Attach evidence documents (amendments, approvals, PODs) and check them. Use the `accessorial_support` and `damage_disposition` claims in their checks. |
| Contract parameters are constants. | Per-vendor contract versions with effective dates. |
| SQLite on a single machine. | Postgres, migrations and backups. |
| No live model test was possible in the build environment. | Put a fresh `OPENAI_API_KEY` in `backend/.env` and test once before the panel demo. |

---

## 18. Demo script

**About 10 minutes.** Run the seed first, sign in, and start on the dashboard.

1. **Problem and approach (1 min).** AP checks invoices by hand. We automate the checking, show the evidence, and keep the decision with a person. Rules are deterministic. AI only writes text.
2. **Dashboard (1 min).** There are 10 primary invoices and 1 duplicate held: 1 ready, 3 to dispute, 6 to review. Show the filters and the discrepancy tile.
3. **DF-220, from finding to dispute (3 min).**
   - Open it. The fuel finding shows ₹3,000.00 billed against a ₹2,400.00 cap, an excess of ₹600.00 before GST.
   - Point out its sources: the PDF page, the workbook row, and § Fuel of the contract.
   - Show that the other checks pass, the billed values with their page numbers, and workbook row 5.
   - Click **Generate dispute draft**. It shows the **AI draft** or **Template draft** label. The evidence stays visible next to it.
   - Edit the draft and click **Record dispute**. The state becomes `DISPUTED`.
   - The timeline shows INTAKE, then DRAFT_GENERATED, then DISPUTE_RECORDED, each with the actor and the state change.
4. **JE-045, going to review (1.5 min).**
   - The receiver quantity and time are both `Not recorded`, so nothing is guessed.
   - Click **Generate review summary** and pick the next step "Request receiver-confirmed proof of delivery."
   - Click **Request review**. The state becomes `NEEDS_REVIEW`.
5. **AR-401 and its copy (1.5 min).**
   - Open the copy: it is linked to #1 and held, and Approve is disabled with the reason.
   - Open AR-401: fuel is exactly at the cap. **Approve** it.
   - Try to approve again: it is rejected.
6. **Edge cases (1 min).**
   - EC-944: the carrier time is under 24 h but the receiver time governs, so the credit is ₹800.00.
   - HL-810: ₹480.00 is only a potential credit, because the exception lacks written approval.
   - GP-332: GST is ₹106.00 short, so a corrected invoice is needed even though the vendor under-billed.
7. **Upload (0.5 min).** Upload a PDF. It goes through the same pipeline. A non-PDF is rejected, and a broken PDF goes to review.
8. **Close (0.5 min).** Mention security (sessions, CSRF, upload limits, secrets in environment variables), the tests (`pytest`, 59 passing), the limitations, and the next steps in section 17. Point out that restarting the server keeps all decisions.
