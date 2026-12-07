// ── Health poller — updates sidebar footer + topbar health card ──────────────
import { api } from './api.js'
import { isAuthPending } from './auth_state.js'

let _timer = null
let _inFlight = false
let _onVisibilityChange = null

export function startHealthPoller(intervalMs = 10000) {
  stopHealthPoller()
  void poll()
  _timer = setInterval(() => { void poll() }, intervalMs)
  _onVisibilityChange = () => {
    if (!document.hidden) void poll()
  }
  document.addEventListener('visibilitychange', _onVisibilityChange)
}

export function stopHealthPoller() {
  if (_timer) {
    clearInterval(_timer)
    _timer = null
  }
  if (_onVisibilityChange) {
    document.removeEventListener('visibilitychange', _onVisibilityChange)
    _onVisibilityChange = null
  }
}

export async function pollHealthNow() {
  return poll()
}

async function poll() {
  if (_inFlight || document.hidden || isAuthPending()) return
  _inFlight = true
  try {
    const [ready, meta] = await Promise.all([api.ready(), api.meta()])
    setOnline(ready, meta)
  } catch {
    setOffline()
  } finally {
    _inFlight = false
  }
}

function setOnline(ready, meta) {
  const dot  = document.getElementById('health-dot')
  const text = document.getElementById('health-text')
  const port = document.getElementById('health-port')
  const icon = document.getElementById('health-icon')
  setIndicatorState(dot, 'online')
  if (text) text.textContent = 'Daemon online'
  setIndicatorState(icon, 'online')

  try {
    const url = new URL(localStorage.getItem('tram_base_url') || window.location.origin)
    if (port) port.textContent = url.port ? `:${url.port}` : ''
  } catch { /**/ }

  // Populate health card
  const set = (id, val) => { const el = document.getElementById(id); if (el) el.textContent = val }
  set('hc-status',    ready.status    || '—')
  set('hc-scheduler', ready.scheduler || '—')
  set('hc-db',        ready.db        || '—')
  set('hc-pipelines', ready.pipelines_loaded ?? '—')
  set('hc-version',   meta?.version   || '—')

  // Update brand version
  const bv = document.getElementById('brand-ver')
  if (bv && meta?.version) bv.textContent = `v${meta.version}`
}

function setOffline() {
  const dot  = document.getElementById('health-dot')
  const text = document.getElementById('health-text')
  const icon = document.getElementById('health-icon')
  setIndicatorState(dot, 'offline')
  if (text) text.textContent = 'Daemon offline'
  setIndicatorState(icon, 'offline')
  const set = (id) => { const el = document.getElementById(id); if (el) el.textContent = '—' }
  ;['hc-status','hc-scheduler','hc-db','hc-pipelines','hc-version'].forEach(set)
}

function setIndicatorState(el, state) {
  if (!el) return
  el.classList.remove('is-online', 'is-offline')
  el.classList.add(state === 'online' ? 'is-online' : 'is-offline')
}
