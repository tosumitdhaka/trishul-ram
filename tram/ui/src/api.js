// ── TRAM REST API client ─────────────────────────────────────────────────────
import { isAuthPending } from './auth_state.js'

export function getConfig() {
  return {
    baseUrl: localStorage.getItem('tram_base_url') || window.location.origin,
    apiKey:  localStorage.getItem('tram_api_key')  || '',
  }
}

export function saveConfig(baseUrl, apiKey) {
  localStorage.setItem('tram_base_url', baseUrl)
  localStorage.setItem('tram_api_key',  apiKey)
}

function withAuthHeaders(headers = {}) {
  const next = { ...headers }
  const { apiKey } = getConfig()
  if (apiKey) next['X-API-Key'] = apiKey
  const token = localStorage.getItem('tram_auth_token')
  if (token && !apiKey) next['Authorization'] = `Bearer ${token}`
  return next
}

function parseJsonSafe(text) {
  if (!text) return null
  try { return JSON.parse(text) } catch (_) { return null }
}

function formatDetail(detail) {
  if (!detail) return null
  if (typeof detail === 'string') return detail
  if (Array.isArray(detail)) {
    return detail
      .map(item => {
        if (typeof item === 'string') return item
        if (item && typeof item === 'object') {
          const loc = Array.isArray(item.loc) ? item.loc.join('.') : ''
          const msg = item.msg || JSON.stringify(item)
          return loc ? `${loc}: ${msg}` : msg
        }
        return String(item)
      })
      .join('; ')
  }
  if (typeof detail === 'object') return detail.message || JSON.stringify(detail)
  return String(detail)
}

function errorFromResponse(text, fallback) {
  const detail = formatDetail(parseJsonSafe(text)?.detail)
  return new Error(detail || fallback)
}

// A 401 from any API call means the session expired mid-session. Route back
// to the login overlay once (main.js listens) instead of letting every page
// toast the same auth error on its next poll.
function handleUnauthorized() {
  if (isAuthPending()) return
  window.dispatchEvent(new CustomEvent('tram:unauthorized'))
}

function encodePathSegment(value) {
  return encodeURIComponent(String(value ?? ''))
}

function encodePath(value) {
  return String(value ?? '')
    .split('/')
    .map(segment => encodePathSegment(segment))
    .join('/')
}

function buildQuery(params = {}) {
  const query = new URLSearchParams()
  Object.entries(params).forEach(([key, value]) => {
    if (value === undefined || value === null || value === '') return
    query.set(key, String(value))
  })
  const text = query.toString()
  return text ? `?${text}` : ''
}

async function reqText(path) {
  const { baseUrl } = getConfig()
  const headers = withAuthHeaders()
  const res = await fetch(`${baseUrl}${path}`, { headers })
  if (!res.ok) {
    if (res.status === 401) handleUnauthorized()
    const text = await res.text()
    throw Object.assign(errorFromResponse(text, res.statusText), { status: res.status })
  }
  return res.text()
}

function normalizeDryRunResult(result) {
  const issues = result?.issues || result?.errors || []
  return {
    ...result,
    valid: result?.valid ?? (result?.status === 'ok'),
    issues,
    errors: result?.errors || issues,
    warnings: result?.warnings || [],
  }
}

async function req(path, options = {}) {
  const { baseUrl } = getConfig()
  const headers = withAuthHeaders(options.headers)
  if (options.body && typeof options.body === 'object' && !(options.body instanceof FormData)) {
    headers['Content-Type'] = 'application/json'
    options = { ...options, body: JSON.stringify(options.body) }
  }
  const res = await fetch(`${baseUrl}${path}`, { ...options, headers })
  if (res.status === 204) return null
  const text = await res.text()
  const json = parseJsonSafe(text)
  if (!res.ok) {
    if (res.status === 401) handleUnauthorized()
    throw Object.assign(new Error(formatDetail(json?.detail) || res.statusText), { status: res.status })
  }
  return json ?? text ?? null
}

async function reqBlob(path, options = {}) {
  const { baseUrl } = getConfig()
  const headers = withAuthHeaders(options.headers)
  if (options.body && typeof options.body === 'object' && !(options.body instanceof FormData)) {
    headers['Content-Type'] = 'application/json'
    options = { ...options, body: JSON.stringify(options.body) }
  }
  const res = await fetch(`${baseUrl}${path}`, { ...options, headers })
  if (!res.ok) {
    if (res.status === 401) handleUnauthorized()
    const text = await res.text()
    throw Object.assign(errorFromResponse(text, res.statusText), { status: res.status })
  }
  return res.blob()
}

// ── Health & Meta ────────────────────────────────────────────────────────────
export const api = {
  health:  () => req('/api/health'),
  ready:   () => req('/api/ready'),
  meta:    () => req('/api/meta'),
  plugins: () => req('/api/plugins'),

  // ── Auth ───────────────────────────────────────────────────────────────────
  auth: {
    me:             ()                              => req('/api/auth/me'),
    login:          (username, password)             => req('/api/auth/login', { method: 'POST', body: { username, password } }),
    changePassword: (current_password, new_password) => req('/api/auth/change-password', { method: 'POST', body: { current_password, new_password } }),
  },

  // ── Pipelines ──────────────────────────────────────────────────────────────
  pipelines: {
    list:     ()           => req('/api/pipelines'),
    get:      (name, { revealSecrets = false } = {}) => req(`/api/pipelines/${encodePathSegment(name)}${buildQuery({ reveal_secrets: revealSecrets ? 'true' : undefined })}`),
    placement:(name)       => req(`/api/pipelines/${encodePathSegment(name)}/placement`),
    dryRun:   async (yaml) => normalizeDryRunResult(await req('/api/pipelines/dry-run', { method: 'POST', headers: { 'Content-Type': 'application/yaml' }, body: yaml })),
    create:   (yaml)       => req('/api/pipelines', { method: 'POST', headers: { 'Content-Type': 'text/plain' }, body: yaml }),
    update:   (name, yaml) => req(`/api/pipelines/${encodePathSegment(name)}`, { method: 'PUT', headers: { 'Content-Type': 'application/yaml' }, body: yaml }),
    delete:   (name)       => req(`/api/pipelines/${encodePathSegment(name)}`, { method: 'DELETE' }),
    start:    (name)       => req(`/api/pipelines/${encodePathSegment(name)}/start`,   { method: 'POST' }),
    stop:     (name)       => req(`/api/pipelines/${encodePathSegment(name)}/stop`,    { method: 'POST' }),
    restart:  (name)       => req(`/api/pipelines/${encodePathSegment(name)}/restart`, { method: 'POST' }),
    run:      (name)       => req(`/api/pipelines/${encodePathSegment(name)}/run`,     { method: 'POST' }),
    reload:   ()           => req('/api/pipelines/reload',          { method: 'POST' }),
    versions: (name)       => req(`/api/pipelines/${encodePathSegment(name)}/versions`),
    // v1.8.0 (V18-09): lifecycle operation rows — the audit trail behind the
    // 202 trigger receipts (op_kind/state/detail/timestamps, newest first).
    operations: (name, params = {}) => req(`/api/pipelines/${encodePathSegment(name)}/operations${buildQuery(params)}`),
    rollback: (name, ver)  => req(`/api/pipelines/${encodePathSegment(name)}/rollback${buildQuery({ version: ver })}`, { method: 'POST' }),
  },

  // ── Runs ───────────────────────────────────────────────────────────────────
  runs: {
    list:      (params = {}) => req(`/api/runs${buildQuery(params)}`),
    count:     (params = {}) => req(`/api/runs/count${buildQuery(params)}`),
    get:       (id)          => req(`/api/runs/${encodePathSegment(id)}`),
    exportCsv: (params = {}) => reqBlob(`/api/runs${buildQuery({ ...params, format: 'csv' })}`),
  },

  // ── Schemas ────────────────────────────────────────────────────────────────
  schemas: {
    list:   ()          => req('/api/schemas'),
    get:    (filepath)  => reqText(`/api/schemas/${encodePath(filepath)}`),
    delete: (filepath)  => req(`/api/schemas/${encodePath(filepath)}`, { method: 'DELETE' }),
    upload: (file, subdir) => {
      const fd = new FormData()
      fd.append('file', file)
      const qs = buildQuery({ subdir })
      return req(`/api/schemas/upload${qs}`, { method: 'POST', body: fd })
    },
  },

  // ── MIBs ───────────────────────────────────────────────────────────────────
  mibs: {
    list:     ()        => req('/api/mibs'),
    get:      (name)    => reqText(`/api/mibs/${encodePathSegment(name)}`),
    source:   (name)    => reqText(`/api/mibs/${encodePathSegment(name)}/source`),
    delete:   (name)    => req(`/api/mibs/${encodePathSegment(name)}`, { method: 'DELETE' }),
    download: (names)   => req('/api/mibs/download', { method: 'POST', body: { names } }),
    upload:   (file, { resolveMissing = false } = {}) => {
      const fd = new FormData()
      fd.append('file', file)
      const qs = buildQuery({ resolve_missing: resolveMissing || undefined })
      return req(`/api/mibs/upload${qs}`, { method: 'POST', body: fd })
    },
  },

  // ── Daemon ─────────────────────────────────────────────────────────────────
  daemon: {
    status: () => req('/api/daemon/status'),
  },

  // ── Cluster ────────────────────────────────────────────────────────────────
  cluster: {
    nodes:        ()          => req('/api/cluster/nodes'),
    streams:      ()          => req('/api/cluster/streams'),
    drainWorker:  (workerUrl) => req('/api/cluster/nodes/drain',  { method: 'POST', body: { worker_url: workerUrl } }),
    resumeWorker: (workerUrl) => req('/api/cluster/nodes/resume', { method: 'POST', body: { worker_url: workerUrl } }),
  },

  // ── DLQ Spool ──────────────────────────────────────────────────────────────
  dlq: {
    list:   (params = {}) => req(`/api/dlq${buildQuery(params)}`),
    get:    (id)          => req(`/api/dlq/${encodePathSegment(id)}`),
    replay: (id)          => req(`/api/dlq/${encodePathSegment(id)}/replay`, { method: 'POST' }),
    delete: (id)          => req(`/api/dlq/${encodePathSegment(id)}`,        { method: 'DELETE' }),
  },

  // ── Connectors ─────────────────────────────────────────────────────────────
  connectors: {
    test:         (type, config) => req('/api/connectors/test', { method: 'POST', body: { type, config } }),
    testPipeline: (yaml)         => req('/api/connectors/test-pipeline', { method: 'POST', headers: { 'Content-Type': 'text/plain' }, body: yaml }),
  },

  // ── Alert rules ────────────────────────────────────────────────────────────
  alerts: {
    list:   (name)            => req(`/api/pipelines/${encodePathSegment(name)}/alerts`),
    create: (name, rule)      => req(`/api/pipelines/${encodePathSegment(name)}/alerts`, { method: 'POST', body: rule }),
    update: (name, idx, rule) => req(`/api/pipelines/${encodePathSegment(name)}/alerts/${encodePathSegment(idx)}`, { method: 'PUT', body: rule }),
    delete: (name, idx)       => req(`/api/pipelines/${encodePathSegment(name)}/alerts/${encodePathSegment(idx)}`, { method: 'DELETE' }),
  },

  // ── Templates ──────────────────────────────────────────────────────────────
  templates: {
    list: () => req('/api/templates'),
  },

  // ── Config schema (plugin field metadata for the Plugins page) ─────────────
  configSchema: {
    get: () => req('/api/config/schema'),
  },

  // ── Stats ──────────────────────────────────────────────────────────────────
  stats: {
    get: (params = {}) => req(`/api/stats${buildQuery(params)}`),
  },

  // ── AI assist ──────────────────────────────────────────────────────────────
  ai: {
    status:    ()        => req('/api/ai/status'),
    getConfig: ()        => req('/api/ai/config'),
    saveConfig:(payload) => req('/api/ai/config', { method: 'POST', body: payload }),
    test:      ()        => req('/api/ai/test',   { method: 'POST', body: {} }),
    suggest:   (payload) => req('/api/ai/suggest', { method: 'POST', body: payload }),
    suggestStream: async (payload, { signal, onStatus, onChunk } = {}) => {
      const { baseUrl } = getConfig()
      const headers = withAuthHeaders({ 'Content-Type': 'application/json', Accept: 'text/event-stream' })
      const res = await fetch(`${baseUrl}/api/ai/suggest/stream`, {
        method: 'POST',
        headers,
        body: JSON.stringify(payload),
        signal,
      })
      if (!res.ok) {
        if (res.status === 401) handleUnauthorized()
        const text = await res.text()
        throw Object.assign(errorFromResponse(text, res.statusText), { status: res.status })
      }
      if (!res.body) {
        return req('/api/ai/suggest', { method: 'POST', body: payload, signal })
      }
      const reader = res.body.getReader()
      const decoder = new TextDecoder()
      let buffer = ''
      let finalResult = null
      let streamError = null

      const dispatchBlock = (block) => {
        let evName = 'message'
        const dataLines = []
        for (const rawLine of block.split(/\r?\n/)) {
          if (rawLine.startsWith('event:')) evName = rawLine.slice(6).trim()
          else if (rawLine.startsWith('data:')) dataLines.push(rawLine.slice(5).trim())
        }
        if (!dataLines.length) return
        const parsed = parseJsonSafe(dataLines.join('\n'))
        if (evName === 'status' && typeof onStatus === 'function') onStatus(parsed)
        else if (evName === 'chunk' && typeof onChunk === 'function') onChunk(parsed?.text || '')
        else if (evName === 'result') finalResult = parsed
        else if (evName === 'error') streamError = new Error(parsed?.detail || 'AI stream error')
      }

      while (true) {
        const { done, value } = await reader.read()
        if (done) break
        buffer += decoder.decode(value, { stream: true })
        const parts = buffer.split(/\r?\n\r?\n/)
        buffer = parts.pop() || ''
        for (const part of parts) {
          if (part.trim()) dispatchBlock(part)
        }
      }
      if (buffer.trim()) dispatchBlock(buffer)
      if (streamError) throw streamError
      return finalResult
    },
  },

  // ── Pipeline version YAML ──────────────────────────────────────────────────
  versions: {
    yaml: (name, ver) => reqText(`/api/pipelines/${encodePathSegment(name)}/versions/${encodePathSegment(ver)}`),
  },
}
