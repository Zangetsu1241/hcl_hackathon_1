import React, { useEffect, useState } from 'react'
import { api, inr, fmtTime } from './api.js'
import { OutcomeBadge, RecBadge, StateBadge } from './common.jsx'

const ORDER = { ISSUE: 0, NEEDS_INFO: 1, BLOCKED: 2, INFO: 3, PASS: 4 }
const REF_COLS = ['Case_ID', 'PO_Unit_Rate_INR', 'PO_Qty', 'Received_Qty', 'Damaged_Qty', 'PO_Due_Time', 'Carrier_Delivery_Time', 'Receiver_Delivery_Time', 'Other_Charge_INR', 'Record_Note']

function Source({ s }) {
  if (s.type === 'invoice_pdf') return <li><span className="src pdf">Invoice PDF p.{s.page}</span> {s.field}: <code>{s.raw}</code></li>
  if (s.type === 'workbook') return <li><span className="src wb">{s.sheet} row {s.row}</span> {s.case_id} · {s.column}: <code>{s.raw ?? '(empty)'}</code></li>
  if (s.type === 'contract') return <li><span className="src rule">{s.document} p.{s.page}</span> § {s.section}</li>
  if (s.type === 'note' && s.claim) {
    const c = s.claim
    const by = c.source === 'AI' ? `AI${c.model ? ` · ${c.model}` : ''}` : 'Keyword'
    return (
      <li>
        <span className="src note">Note</span> {s.text}
        <div className="claim small">
          <span className={`badge ${c.source === 'AI' ? 'ai' : 'neutral'}`}>Claim detected by {by}</span>
          {' '}Quote: <q>{c.quote}</q>
          {c.evidence_claimed && c.evidence_claimed !== 'none' && <> · claimed evidence: {c.evidence_claimed.replace(/_/g, ' ')}</>}
          {typeof c.confidence === 'number' && <> · confidence {c.confidence.toFixed(2)}</>}
          {' '}<span className="muted">(a lead to verify, not an approval)</span>
        </div>
      </li>
    )
  }
  if (s.type === 'note') return <li><span className="src note">Note</span> {s.text}</li>
  return <li>{JSON.stringify(s)}</li>
}

function Finding({ f }) {
  const [open, setOpen] = useState(f.outcome !== 'PASS')
  return (
    <div className={`finding ${f.outcome}`}>
      <div className="finding-head" onClick={() => setOpen(!open)}>
        <OutcomeBadge value={f.outcome} />
        <strong>{f.title}</strong>
        {f.section && <span className="muted small">§ {f.section}</span>}
        <span className="grow" />
        {f.difference && <span className="amount">{inr(f.difference)}</span>}
        <span className="muted small">{f.rule_code}</span>
      </div>
      {open && (
        <div className="finding-body">
          <p>{f.message}</p>
          {f.request && <p className="request">Next step: {f.request}</p>}
          {f.sources.length > 0 && <ul className="sources">{f.sources.map((s, i) => <Source key={i} s={s} />)}</ul>}
        </div>
      )}
    </div>
  )
}

function ReviewSummary({ inv, onChange, onUseStep }) {
  const [sum, setSum] = useState(null)
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState(null)
  const gen = async () => {
    setBusy(true); setErr(null)
    try { setSum(await api(`/invoices/${inv.id}/review-summary`, { method: 'POST' })); onChange(await api(`/invoices/${inv.id}`)) }
    catch (e) { setErr(e.message) } finally { setBusy(false) }
  }
  return (
    <div className="card">
      <h3>Review summary</h3>
      <p className="muted small">Explains what is missing or conflicting and what to request, from the findings only. It does not change the recommendation or any amount.</p>
      <button onClick={gen} disabled={busy}>{busy ? 'Working…' : sum ? 'Regenerate summary' : 'Generate review summary'}</button>
      {sum && (
        <div className="draftmeta">
          <span className={`badge ${sum.source === 'AI summary' ? 'ai' : 'neutral'}`}>{sum.source}</span>
          {sum.model && <span className="muted small"> {sum.model}</span>}
          {sum.fallback_reason && <div className="muted small">Model unavailable: {sum.fallback_reason}</div>}
          {sum.warnings?.map((w) => <div key={w} className="error small">{w}</div>)}
          <pre className="draft">{sum.text}</pre>
          {sum.next_steps.length > 0 && (
            <div className="small">
              <div className="muted">Use a next step as the review reason:</div>
              <div className="btns steps">{sum.next_steps.map((s) => <button key={s} className="chip" disabled={!inv.actions.request_review.allowed} onClick={() => onUseStep(s)}>{s}</button>)}</div>
            </div>
          )}
        </div>
      )}
      {err && <div className="error">{err}</div>}
    </div>
  )
}

function Actions({ inv, onChange, reason, setReason }) {
  const [draft, setDraft] = useState(null)
  const [text, setText] = useState('')
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState(null)
  const a = inv.actions

  const act = async (action, extra = {}) => {
    setBusy(true); setErr(null)
    try { onChange(await api(`/invoices/${inv.id}/actions`, { method: 'POST', body: { action, reason: reason || undefined, ...extra } })); setReason('') }
    catch (e) { setErr(e.message) } finally { setBusy(false) }
  }
  const genDraft = async () => {
    setBusy(true); setErr(null)
    try { const d = await api(`/invoices/${inv.id}/draft`, { method: 'POST' }); setDraft(d); setText(d.text); onChange(await api(`/invoices/${inv.id}`)) }
    catch (e) { setErr(e.message) } finally { setBusy(false) }
  }

  return (
    <div className="card">
      <h3>Reviewer actions</h3>
      <p className="muted small">The system recommendation is <RecBadge value={inv.recommendation} />. Rules are enforced by the server.</p>
      <label className="small">Reason / note
        <textarea rows={2} value={reason} onChange={(e) => setReason(e.target.value)} placeholder="e.g. Request receiver-confirmed proof of delivery." />
      </label>
      <div className="btns">
        <button className="ok" disabled={!a.approve.allowed || busy} title={a.approve.reason || ''} onClick={() => act('approve')}>Approve</button>
        <button className="warn" disabled={!a.request_review.allowed || busy} title={a.request_review.reason || ''} onClick={() => act('request_review')}>Request review</button>
      </div>
      <ul className="why small muted">
        {!a.approve.allowed && <li>Approve: {a.approve.reason}</li>}
        {!a.request_review.allowed && <li>Request review: {a.request_review.reason}</li>}
      </ul>

      {a.dispute.allowed && (
        <div className="dispute">
          <h4>Dispute</h4>
          <button onClick={genDraft} disabled={busy || !a.draft.allowed}>{busy ? 'Working…' : 'Generate dispute draft'}</button>
          {draft && (
            <div className="draftmeta">
              <span className={`badge ${draft.source === 'AI draft' ? 'ai' : 'neutral'}`}>{draft.source}</span>
              {draft.model && <span className="muted small"> {draft.model}</span>}
              {draft.fallback_reason && <div className="muted small">Model unavailable: {draft.fallback_reason}</div>}
              {draft.warnings?.map((w) => <div key={w} className="error small">{w}</div>)}
            </div>
          )}
          <label className="small">Dispute text (edit before submitting)
            <textarea rows={12} value={text} onChange={(e) => setText(e.target.value)} placeholder="Write the dispute reason, or generate a draft and edit it." />
          </label>
          {draft && <p className="muted small">Verify the draft against the evidence on the left. Amounts come from the rules engine.</p>}
          <button className="bad" disabled={busy || text.trim().length < 10}
            onClick={() => act('dispute', { dispute_text: text, draft_source: draft ? (text === draft.text ? draft.source : `${draft.source} (edited)`) : 'Reviewer' })}>
            Record dispute
          </button>
        </div>
      )}
      {!a.dispute.allowed && <p className="muted small">Dispute: {a.dispute.reason}</p>}
      {err && <div className="error">{err}</div>}
    </div>
  )
}

export default function InvoiceDetail({ id }) {
  const [inv, setInv] = useState(null)
  const [reason, setReason] = useState('')
  const [err, setErr] = useState(null)
  useEffect(() => { setInv(null); api(`/invoices/${id}`).then(setInv).catch((e) => setErr(e.message)) }, [id])
  if (err) return <div className="error">{err}</div>
  if (!inv) return <div className="muted">Loading…</div>
  const findings = [...inv.findings].sort((x, y) => ORDER[x.outcome] - ORDER[y.outcome])
  const ref = inv.reference_case

  return (
    <div>
      <a href="#/" className="small">← Dashboard</a>
      <div className="row between">
        <div>
          <h2>{inv.invoice_no || inv.filename} <span className="muted">· {inv.vendor || 'Unknown vendor'}</span></h2>
          <div className="row gap"><RecBadge value={inv.recommendation} /><StateBadge value={inv.workflow_state} />
            <span className="muted small">Submission #{inv.id} · {inv.filename} · {inv.source}</span></div>
        </div>
        <div className="right">
          <div className="total">{inr(inv.total)}</div>
          <a href={`/api/invoices/${inv.id}/document`} target="_blank" rel="noreferrer">Open stored PDF ↗</a>
        </div>
      </div>
      <p className="summary">{inv.recommendation_summary}</p>
      {inv.is_duplicate && <div className="banner warn">Duplicate hold: linked to primary <a href={`#/invoices/${inv.primary_submission_id}`}>submission #{inv.primary_submission_id}</a>. This copy cannot be approved.</div>}
      {inv.duplicate_conflict && <div className="banner bad">A conflicting submission exists for this invoice key. Approval is blocked until it is resolved.</div>}
      {inv.linked_submissions.length > 0 && !inv.is_duplicate && (
        <div className="banner neutral">Other submissions with this vendor + invoice number: {inv.linked_submissions.map((l) => <a key={l.id} href={`#/invoices/${l.id}`}> #{l.id} {l.filename} ({l.workflow_state})</a>)}</div>
      )}

      <div className="grid">
        <div>
          <div className="card">
            <h3>Findings</h3>
            {findings.map((f) => <Finding key={f.id} f={f} />)}
          </div>
          <div className="two">
            <div className="card">
              <h3>Billed values <span className="muted small">from the PDF</span></h3>
              <table className="kv"><tbody>
                {inv.billed.map((b) => <tr key={b.field}><th>{b.label}</th><td>{['unit_rate', 'line_haul', 'fuel', 'other_charge', 'subtotal', 'gst', 'total'].includes(b.field) ? inr(b.value) : b.value}</td><td className="muted small">p.{b.page}</td></tr>)}
              </tbody></table>
            </div>
            <div className="card">
              <h3>PO &amp; shipment record</h3>
              {ref ? (<>
                <p className="muted small">{ref.source_file} · sheet “{ref.sheet}” · row {ref.row_number}</p>
                <table className="kv"><tbody>
                  {REF_COLS.map((c) => <tr key={c}><th>{c}</th><td>{ref.raw[c] === null || ref.raw[c] === undefined || ref.raw[c] === '' ? <span className="muted">(empty)</span> : String(ref.raw[c])}{ref.data[c] === null && ref.raw[c] && <span className="badge warn">missing</span>}</td></tr>)}
                </tbody></table>
              </>) : <p className="muted">No matched reference record.</p>}
            </div>
          </div>
        </div>
        <div>
          {inv.actions.review_summary?.allowed && <ReviewSummary inv={inv} onChange={setInv} onUseStep={setReason} />}
          <Actions inv={inv} onChange={setInv} reason={reason} setReason={setReason} />
          {inv.disputes.length > 0 && (
            <div className="card">
              <h3>Recorded dispute</h3>
              {inv.disputes.map((d) => <div key={d.id}><div className="muted small">{fmtTime(d.created_at)} · {d.created_by} · {d.draft_source}</div><pre className="draft">{d.text}</pre></div>)}
            </div>
          )}
          <div className="card">
            <h3>Timeline</h3>
            <ol className="timeline">
              {inv.timeline.map((e) => (
                <li key={e.id}>
                  <div><strong>{e.action.replaceAll('_', ' ')}</strong> <span className="muted small">{fmtTime(e.at)} · {e.actor}</span></div>
                  {(e.prev_state || e.new_state) && <div className="small">{e.prev_state || '—'} → {e.new_state}</div>}
                  {e.reason && <div className="small muted">{e.reason}</div>}
                </li>
              ))}
            </ol>
          </div>
        </div>
      </div>
    </div>
  )
}
