let csrf = null
export const setCsrf = (t) => { csrf = t }

export async function api(path, { method = 'GET', body, form } = {}) {
  const headers = {}
  if (method !== 'GET' && csrf) headers['X-CSRF-Token'] = csrf
  let payload
  if (form) payload = form
  else if (body !== undefined) { headers['Content-Type'] = 'application/json'; payload = JSON.stringify(body) }
  const res = await fetch(`/api${path}`, { method, headers, body: payload, credentials: 'same-origin' })
  const data = res.headers.get('content-type')?.includes('json') ? await res.json() : null
  if (!res.ok) {
    const detail = data?.detail
    const msg = typeof detail === 'string' ? detail : Array.isArray(detail) ? detail.map((d) => d.msg).join('; ') : `HTTP ${res.status}`
    const err = new Error(msg); err.status = res.status; throw err
  }
  return data
}

export function inr(v) {
  if (v === null || v === undefined || v === '') return '—'
  const s = String(v); const neg = s.startsWith('-'); const [i, f = '00'] = s.replace('-', '').split('.')
  const int = i.replace(/\B(?=(\d{3})+(?!\d))/g, ',')
  return `${neg ? '−' : ''}₹${int}.${(f + '00').slice(0, 2)}`
}

export const fmtTime = (iso) => iso ? new Date(iso).toLocaleString('en-IN', { dateStyle: 'medium', timeStyle: 'short' }) : '—'
