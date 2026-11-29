import React, { useEffect, useRef, useState } from 'react'
import { api, inr } from './api.js'
import { RecBadge, StateBadge } from './common.jsx'

const FILTERS = [
  ['All primary invoices', { kind: 'primary' }],
  ['Ready for approval', { kind: 'primary', recommendation: 'READY_FOR_APPROVAL' }],
  ['Dispute recommended', { kind: 'primary', recommendation: 'DISPUTE_RECOMMENDED' }],
  ['Human review', { kind: 'primary', recommendation: 'HUMAN_REVIEW' }],
  ['Duplicate submissions', { kind: 'duplicate' }],
  ['All submissions', {}],
]

export default function Dashboard() {
  const [data, setData] = useState(null)
  const [filter, setFilter] = useState(0)
  const [state, setState] = useState('')
  const [q, setQ] = useState('')
  const [err, setErr] = useState(null)
  const [uploading, setUploading] = useState(false)
  const fileRef = useRef()

  const load = async () => {
    const params = new URLSearchParams({ ...FILTERS[filter][1], ...(state ? { state } : {}), ...(q ? { q } : {}) })
    try { setData(await api(`/invoices?${params}`)); setErr(null) } catch (e) { setErr(e.message) }
  }
  useEffect(() => { load() }, [filter, state, q])

  const upload = async (e) => {
    const f = e.target.files?.[0]; if (!f) return
    const form = new FormData(); form.append('file', f)
    setUploading(true)
    try { const d = await api('/invoices', { method: 'POST', form }); window.location.hash = `#/invoices/${d.id}` }
    catch (ex) { setErr(`Upload failed: ${ex.message}`) }
    finally { setUploading(false); e.target.value = '' }
  }

  const c = data?.counts
  return (
    <div>
      <div className="row between">
        <h2>Operations dashboard</h2>
        <div>
          <input ref={fileRef} type="file" accept="application/pdf,.pdf" hidden onChange={upload} />
          <button className="primary" onClick={() => fileRef.current.click()} disabled={uploading}>{uploading ? 'Analyzing…' : 'Upload invoice PDF'}</button>
        </div>
      </div>
      {err && <div className="error">{err}</div>}
      {c && (
        <div className="tiles">
          <Tile label="Primary invoices" value={c.primary_invoices} onClick={() => setFilter(0)} />
          <Tile label="Ready for approval" value={c.by_recommendation.READY_FOR_APPROVAL} tone="ok" onClick={() => setFilter(1)} />
          <Tile label="Dispute recommended" value={c.by_recommendation.DISPUTE_RECOMMENDED} tone="bad" onClick={() => setFilter(2)} />
          <Tile label="Human review" value={c.by_recommendation.HUMAN_REVIEW} tone="warn" onClick={() => setFilter(3)} />
          <Tile label="Duplicate submissions held" value={c.duplicate_submissions} onClick={() => setFilter(4)} />
          <Tile label="Open confirmed discrepancies" value={inr(c.disputed_amount_open)} sub="gross, before GST; each finding counted separately" />
        </div>
      )}
      {c && (
        <div className="statebar muted">
          Workflow (primary): Open {c.by_state.OPEN} · Needs review {c.by_state.NEEDS_REVIEW} · Approved {c.by_state.APPROVED} · Disputed {c.by_state.DISPUTED}
        </div>
      )}
      <div className="filters">
        {FILTERS.map(([label], i) => <button key={label} className={`chip ${i === filter ? 'active' : ''}`} onClick={() => setFilter(i)}>{label}</button>)}
        <select value={state} onChange={(e) => setState(e.target.value)}>
          <option value="">Any state</option>
          {['OPEN', 'NEEDS_REVIEW', 'APPROVED', 'DISPUTED'].map((s) => <option key={s}>{s}</option>)}
        </select>
        <input placeholder="Search vendor or invoice" value={q} onChange={(e) => setQ(e.target.value)} />
      </div>
      <div className="card flush">
        <table className="list">
          <thead><tr><th>#</th><th>Invoice</th><th>Vendor</th><th className="num">Total</th><th>Recommendation</th><th>State</th><th>Findings</th></tr></thead>
          <tbody>
            {data?.invoices.map((i) => (
              <tr key={i.id} onClick={() => { window.location.hash = `#/invoices/${i.id}` }}>
                <td className="muted">{i.id}</td>
                <td><strong>{i.invoice_no || '—'}</strong><div className="muted small">{i.filename}{i.is_duplicate && <> · copy of #{i.primary_submission_id}</>}{i.source === 'upload' && ' · uploaded'}</div></td>
                <td>{i.vendor || '—'}</td>
                <td className="num">{inr(i.total)}</td>
                <td><RecBadge value={i.recommendation} />{i.is_duplicate && <span className="badge outline neutral">Duplicate hold</span>}</td>
                <td><StateBadge value={i.workflow_state} /></td>
                <td className="small">
                  {i.finding_counts.ISSUE ? <span className="dot bad">{i.finding_counts.ISSUE} issue</span> : null}
                  {(i.finding_counts.NEEDS_INFO || 0) + (i.finding_counts.BLOCKED || 0) ? <span className="dot warn">{(i.finding_counts.NEEDS_INFO || 0) + (i.finding_counts.BLOCKED || 0)} need info</span> : null}
                  {!i.finding_counts.ISSUE && !i.finding_counts.NEEDS_INFO && !i.finding_counts.BLOCKED && <span className="dot ok">all pass</span>}
                </td>
              </tr>
            ))}
            {data && !data.invoices.length && <tr><td colSpan={7} className="muted center">No invoices match.</td></tr>}
          </tbody>
        </table>
      </div>
    </div>
  )
}

const Tile = ({ label, value, tone, sub, onClick }) => (
  <button className={`tile ${tone ? 't-' + tone : ''}`} onClick={onClick} disabled={!onClick}>
    <div className="tile-value">{value}</div><div className="tile-label">{label}</div>{sub && <div className="muted small">{sub}</div>}
  </button>
)
