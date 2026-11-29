import React, { useCallback, useEffect, useState } from 'react'
import { api, setCsrf } from './api.js'
import Dashboard from './Dashboard.jsx'
import InvoiceDetail from './InvoiceDetail.jsx'

function useHashRoute() {
  const [hash, setHash] = useState(window.location.hash || '#/')
  useEffect(() => {
    const on = () => setHash(window.location.hash || '#/')
    window.addEventListener('hashchange', on)
    return () => window.removeEventListener('hashchange', on)
  }, [])
  return hash
}

function Login({ onDone }) {
  const [username, setU] = useState(''); const [password, setP] = useState(''); const [err, setErr] = useState(null)
  const submit = async (e) => {
    e.preventDefault(); setErr(null)
    try { const s = await api('/session', { method: 'POST', body: { username, password } }); setCsrf(s.csrf_token); onDone(s) }
    catch (ex) { setErr(ex.message) }
  }
  return (
    <div className="login">
      <form onSubmit={submit} className="card">
        <h1>Invoice Intelligence</h1>
        <p className="muted">Accounts Payable reviewer sign-in</p>
        <label>Username<input value={username} onChange={(e) => setU(e.target.value)} autoFocus /></label>
        <label>Password<input type="password" value={password} onChange={(e) => setP(e.target.value)} /></label>
        {err && <div className="error">{err}</div>}
        <button className="primary" type="submit">Sign in</button>
      </form>
    </div>
  )
}

export default function App() {
  const [session, setSession] = useState(undefined)
  const hash = useHashRoute()
  const load = useCallback(async () => {
    try { const s = await api('/session'); if (s.authenticated) setCsrf(s.csrf_token); setSession(s) }
    catch { setSession({ authenticated: false }) }
  }, [])
  useEffect(() => { load() }, [load])

  if (session === undefined) return <div className="center muted">Loading…</div>
  if (!session.authenticated) return <Login onDone={setSession} />

  const m = hash.match(/^#\/invoices\/(\d+)/)
  const logout = async () => { await api('/session', { method: 'DELETE' }).catch(() => {}); setSession({ authenticated: false }) }
  return (
    <div>
      <header className="topbar">
        <a href="#/" className="brand">Invoice Intelligence <span>&amp; Dispute Management</span></a>
        <div className="who">{session.username} <button className="link" onClick={logout}>Sign out</button></div>
      </header>
      <main>{m ? <InvoiceDetail id={Number(m[1])} /> : <Dashboard />}</main>
    </div>
  )
}
