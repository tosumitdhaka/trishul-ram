import { getApiConfig, getAuthToken } from '../lib/storage'
import type {
  AiConfigPayload,
  AiConfigResponse,
  AiStatusResponse,
  AiSuggestResponse,
  AlertEvaluation,
  AlertRule,
  AlertRulePayload,
  ApiKeyCreateResponse,
  ApiKeyListResponse,
  ApiKeyMetadata,
  AuditLogResponse,
  AuthSession,
  BulkPipelineAction,
  BulkPipelineResponse,
  ClusterNodesResponse,
  ClusterStreamsResponse,
  ConfigSchemaResponse,
  ConnectorTestItem,
  ConnectorTestPipelineResult,
  DaemonStatusResponse,
  DlqEnvelopeDetail,
  DlqListResponse,
  DryRunResult,
  HealthResponse,
  LifecycleOperation,
  MetaResponse,
  MibDownloadResult,
  MibItem,
  MibUploadResult,
  PipelineDetail,
  PipelineGraphResponse,
  PipelinePlacement,
  PipelineRunReceipt,
  PipelineSummary,
  PipelineTemplate,
  PipelineVersion,
  PluginsResponse,
  ReadyResponse,
  RunRecord,
  SchemaItem,
  StatsResponse,
  UserRole,
  WsTicketResponse,
} from './types'

export class ApiError extends Error {
  status: number
  payload: unknown
  retryAfterSeconds: number | null

  constructor(message: string, status: number, payload?: unknown, retryAfterSeconds: number | null = null) {
    super(message)
    this.name = 'ApiError'
    this.status = status
    this.payload = payload
    this.retryAfterSeconds = retryAfterSeconds
  }
}

function parseRetryAfter(header: string | null): number | null {
  if (!header) return null
  const num = Number(header.trim())
  if (Number.isFinite(num) && num >= 0) return num
  const dt = Date.parse(header)
  if (!Number.isNaN(dt)) {
    return Math.max(0, Math.ceil((dt - Date.now()) / 1000))
  }
  return null
}

let _suppressUnauthorized = false

export function setSuppressUnauthorized(val: boolean): void {
  _suppressUnauthorized = val
}

function notifyUnauthorized(): void {
  if (_suppressUnauthorized) return
  window.dispatchEvent(new CustomEvent('tram:unauthorized'))
}

function withAuthHeaders(extra: Record<string, string> = {}): Record<string, string> {
  const headers: Record<string, string> = { ...extra }
  const { apiKey } = getApiConfig()
  if (apiKey) {
    headers['X-API-Key'] = apiKey
  } else {
    const token = getAuthToken()
    if (token) headers['Authorization'] = `Bearer ${token}`
  }
  return headers
}

function parseJsonSafe(text: string): unknown {
  if (!text) return null
  try {
    return JSON.parse(text)
  } catch {
    return null
  }
}

function formatDetail(detail: unknown): string | null {
  if (!detail) return null
  if (typeof detail === 'string') return detail
  if (Array.isArray(detail)) {
    return detail
      .map((item) => {
        if (typeof item === 'string') return item
        if (item && typeof item === 'object') {
          const rec = item as Record<string, unknown>
          const loc = Array.isArray(rec.loc) ? rec.loc.join('.') : ''
          const msg = typeof rec.msg === 'string' ? rec.msg : JSON.stringify(item)
          return loc ? `${loc}: ${msg}` : msg
        }
        return String(item)
      })
      .join('; ')
  }
  if (typeof detail === 'object') {
    const rec = detail as Record<string, unknown>
    return typeof rec.message === 'string' ? rec.message : JSON.stringify(detail)
  }
  return String(detail)
}

function buildQuery(params: Record<string, string | number | boolean | undefined | null> = {}): string {
  const sp = new URLSearchParams()
  for (const [k, v] of Object.entries(params)) {
    if (v === undefined || v === null || v === '') continue
    sp.set(k, String(v))
  }
  const s = sp.toString()
  return s ? `?${s}` : ''
}

function encSeg(val: string): string {
  return encodeURIComponent(val)
}

function encPath(val: string): string {
  return val.split('/').map(encSeg).join('/')
}

function normalizeDryRunResult(result: Record<string, unknown> | null): DryRunResult {
  const raw = result || {}
  const issues = Array.isArray(raw.issues)
    ? raw.issues.map(String)
    : Array.isArray(raw.errors)
      ? raw.errors.map(String)
      : []
  const errors = Array.isArray(raw.errors) ? raw.errors.map(String) : issues
  const warnings = Array.isArray(raw.warnings) ? raw.warnings.map(String) : []
  const valid =
    typeof raw.valid === 'boolean' ? raw.valid : raw.status === 'ok'
  return {
    valid,
    status: typeof raw.status === 'string' ? raw.status : undefined,
    issues,
    errors,
    warnings,
    records_out: typeof raw.records_out === 'number' ? raw.records_out : undefined,
  }
}

export function buildWebSocketUrl(path: string, params: Record<string, string | number | undefined | null> = {}): string {
  const { baseUrl } = getApiConfig()
  const qs = buildQuery(params)
  if (baseUrl) {
    const trimmed = baseUrl.replace(/\/+$/, '')
    const wsBase = trimmed.replace(/^https:/i, 'wss:').replace(/^http:/i, 'ws:')
    return `${wsBase}${path}${qs}`
  }
  const proto = window.location.protocol === 'https:' ? 'wss:' : 'ws:'
  return `${proto}//${window.location.host}${path}${qs}`
}

const DEFAULT_FETCH_TIMEOUT_MS = 15_000
// Provider SDK retries, Retry-After and YAML validation retries have no single
// server wall-clock deadline. Let the caller stop waiting rather than guessing.
const PROVIDER_DEADLINE = null
// A lifecycle request can perform up to 50 sequential server-side mutations.
// Losing the response is not cancellation; do not time out and imply a safe retry.
const OPERATION_DEADLINE = null
// Remote dependency resolution and large transfers are not interactive polling.
const MIB_COMPILE_TIMEOUT_MS = 300_000
const TRANSFER_TIMEOUT_MS = 300_000

function createTimeoutSignal(
  timeoutMs: number | null = DEFAULT_FETCH_TIMEOUT_MS,
  callerSignal?: AbortSignal,
): { signal: AbortSignal; cleanup: () => void } {
  const controller = new AbortController()
  const onCallerAbort = () => {
    controller.abort(callerSignal?.reason)
  }

  if (callerSignal) {
    if (callerSignal.aborted) {
      controller.abort(callerSignal.reason)
      return { signal: controller.signal, cleanup: () => {} }
    }
    callerSignal.addEventListener('abort', onCallerAbort, { once: true })
  }

  const timer = timeoutMs === null ? null : window.setTimeout(() => {
    controller.abort(new DOMException(`Request timed out after ${timeoutMs}ms`, 'TimeoutError'))
  }, timeoutMs)

  return {
    signal: controller.signal,
    cleanup: () => {
      if (timer !== null) window.clearTimeout(timer)
      if (callerSignal) {
        callerSignal.removeEventListener('abort', onCallerAbort)
      }
    },
  }
}

interface ReqOptions {
  method?: string
  headers?: Record<string, string>
  body?: unknown
  signal?: AbortSignal
  timeoutMs?: number | null
  skipUnauthorizedEvent?: boolean
}

async function req<T>(path: string, options: ReqOptions = {}): Promise<T> {
  const { baseUrl } = getApiConfig()
  const headers = withAuthHeaders(options.headers)
  let body: BodyInit | undefined
  if (options.body instanceof FormData || typeof options.body === 'string') {
    body = options.body
  } else if (options.body !== undefined) {
    headers['Content-Type'] = 'application/json'
    body = JSON.stringify(options.body)
  }

  const { signal, cleanup } = createTimeoutSignal(options.timeoutMs, options.signal)
  let res: Response
  let text: string
  try {
    res = await fetch(`${baseUrl}${path}`, {
      method: options.method || 'GET',
      headers,
      body,
      signal,
    })
    if (res.status === 401 && !options.skipUnauthorizedEvent) notifyUnauthorized()
    if (res.status === 204) return null as T
    text = await res.text()
  } finally {
    cleanup()
  }

  const parsed = parseJsonSafe(text) as Record<string, unknown> | null

  if (!res.ok) {
    const msg = formatDetail(parsed?.detail) || res.statusText || `HTTP ${res.status}`
    throw new ApiError(msg, res.status, parsed, parseRetryAfter(res.headers.get('Retry-After')))
  }

  return (parsed ?? text ?? null) as T
}

// A 2xx from an intermediary can still be HTML, a partial body, or another
// batch's receipt. No client-side retry is safe unless this result accounts
// for every submitted pipeline exactly once.
function readBulkReceipt(value: unknown, action: BulkPipelineAction, names: string[]): BulkPipelineResponse {
  const receipt = value as Partial<BulkPipelineResponse> | null
  const remaining = new Set(names)
  const results = receipt?.results
  if (receipt?.action !== action || !Array.isArray(results) || results.length !== remaining.size) {
    throw new Error('Bulk operation receipt was not recognized')
  }
  let succeeded = 0
  for (const item of results) {
    if (!item || typeof item.ok !== 'boolean' || !remaining.delete(item.name)) {
      throw new Error('Bulk operation receipt did not match the submitted names')
    }
    if (item.ok) succeeded++
  }
  const failed = results.length - succeeded
  if (receipt.succeeded !== succeeded || receipt.failed !== failed) {
    throw new Error('Bulk operation receipt totals did not match its results')
  }
  return { action, succeeded, failed, results }
}

async function reqText(path: string, callerSignal?: AbortSignal): Promise<string> {
  const { baseUrl } = getApiConfig()
  const { signal, cleanup } = createTimeoutSignal(TRANSFER_TIMEOUT_MS, callerSignal)
  let res: Response
  let text: string
  try {
    res = await fetch(`${baseUrl}${path}`, { headers: withAuthHeaders(), signal })
    if (res.status === 401) notifyUnauthorized()
    text = await res.text()
  } finally {
    cleanup()
  }
  if (!res.ok) {
    const parsed = parseJsonSafe(text) as Record<string, unknown> | null
    throw new ApiError(
      formatDetail(parsed?.detail) || res.statusText,
      res.status,
      parsed,
      parseRetryAfter(res.headers.get('Retry-After')),
    )
  }
  return text
}

async function reqBlob(path: string, callerSignal?: AbortSignal): Promise<Blob> {
  const { baseUrl } = getApiConfig()
  const { signal, cleanup } = createTimeoutSignal(TRANSFER_TIMEOUT_MS, callerSignal)
  let res: Response
  let errorText = ''
  let blob: Blob | null = null
  try {
    res = await fetch(`${baseUrl}${path}`, { headers: withAuthHeaders(), signal })
    if (res.status === 401) notifyUnauthorized()
    if (!res.ok) {
      errorText = await res.text()
    } else {
      blob = await res.blob()
    }
  } finally {
    cleanup()
  }
  if (!res.ok) {
    const parsed = parseJsonSafe(errorText) as Record<string, unknown> | null
    throw new ApiError(
      formatDetail(parsed?.detail) || res.statusText,
      res.status,
      parsed,
      parseRetryAfter(res.headers.get('Retry-After')),
    )
  }
  return blob as Blob
}

function suggestAi(payload: Record<string, unknown>, signal?: AbortSignal) {
  return req<AiSuggestResponse>('/api/ai/suggest', {
    method: 'POST', body: payload, signal, timeoutMs: PROVIDER_DEADLINE,
  })
}

export const api = {
  health: () => req<HealthResponse>('/api/health'),
  ready: () => req<ReadyResponse>('/api/ready'),
  meta: () => req<MetaResponse>('/api/meta'),
  plugins: () => req<PluginsResponse>('/api/plugins'),

  daemon: {
    status: () => req<DaemonStatusResponse>('/api/daemon/status'),
  },

  configSchema: {
    get: () => req<ConfigSchemaResponse>('/api/config/schema'),
  },

  templates: {
    list: () => req<PipelineTemplate[]>('/api/templates', { timeoutMs: TRANSFER_TIMEOUT_MS }),
  },

  connectors: {
    test: (type: string, config: Record<string, unknown>) =>
      req<ConnectorTestItem>('/api/connectors/test', {
        method: 'POST',
        body: { type, config },
      }),
    testPipeline: (yaml: string) =>
      req<ConnectorTestPipelineResult>('/api/connectors/test-pipeline', {
        method: 'POST', timeoutMs: TRANSFER_TIMEOUT_MS,
        headers: { 'Content-Type': 'text/plain' },
        body: yaml,
      }),
  },

  auth: {
    session: () => req<AuthSession>('/api/auth/session', { skipUnauthorizedEvent: true }),
    login: (username: string, password: string) =>
      req<{ token: string; username: string }>('/api/auth/login', {
        method: 'POST',
        body: { username, password },
        skipUnauthorizedEvent: true,
      }),
    changePassword: (current_password: string, new_password: string) =>
      req<{ ok: boolean; username: string }>('/api/auth/change-password', {
        method: 'POST',
        body: { current_password, new_password },
      }),
    wsTicket: (pipeline: string, signal?: AbortSignal) =>
      req<WsTicketResponse>('/api/auth/ws-ticket', {
        method: 'POST',
        body: { pipeline },
        signal,
      }),
  },

  keys: {
    list: (includeRevoked = false) =>
      req<ApiKeyListResponse>(`/api/keys${buildQuery({ include_revoked: includeRevoked || undefined })}`),
    create: (payload: {
      name: string
      role: UserRole
      allowed_pipelines?: string[] | null
      expires_in_days?: number | null
    }) => req<ApiKeyCreateResponse>('/api/keys', { method: 'POST', body: payload }),
    upload: (payload: {
      name: string
      key?: string
      key_hash?: string
      role: UserRole
      allowed_pipelines?: string[] | null
      expires_in_days?: number | null
    }) => req<ApiKeyMetadata>('/api/keys/upload', { method: 'POST', body: payload }),
    revoke: (name: string) =>
      req<{ ok: boolean; name: string; revoked: boolean }>(`/api/keys/${encSeg(name)}`, {
        method: 'DELETE',
      }),
  },

  audit: {
    list: (params: {
      actor?: string
      resource_type?: string
      resource_id?: string
      method?: string
      since?: string
      until?: string
      limit?: number
      offset?: number
    } = {}) => req<AuditLogResponse>(`/api/audit${buildQuery(params)}`),
  },

  stats: {
    get: (params: { period?: string; granularity?: string; pipeline?: string } = {}) =>
      req<StatsResponse>(`/api/stats${buildQuery(params)}`),
  },

  pipelines: {
    list: () => req<PipelineSummary[]>('/api/pipelines'),
    graph: () => req<PipelineGraphResponse>('/api/pipelines/graph'),
    get: (name: string, { revealSecrets = false, signal }: { revealSecrets?: boolean; signal?: AbortSignal } = {}) =>
      req<PipelineDetail>(
        `/api/pipelines/${encSeg(name)}${buildQuery({ reveal_secrets: revealSecrets ? 'true' : undefined })}`,
        { signal, timeoutMs: TRANSFER_TIMEOUT_MS },
      ),
    download: (name: string, signal?: AbortSignal) =>
      req<PipelineDetail>(`/api/pipelines/${encSeg(name)}`, { signal, timeoutMs: TRANSFER_TIMEOUT_MS }),
    placement: (name: string) =>
      req<PipelinePlacement>(`/api/pipelines/${encSeg(name)}/placement`),
    operations: (
      name: string,
      params: { limit?: number; state?: string; op_kind?: string } = {},
    ) => req<LifecycleOperation[]>(`/api/pipelines/${encSeg(name)}/operations${buildQuery(params)}`),
    versions: (name: string) =>
      req<PipelineVersion[]>(`/api/pipelines/${encSeg(name)}/versions`),
    versionYaml: (name: string, version: number, { revealSecrets = false, signal }: { revealSecrets?: boolean; signal?: AbortSignal } = {}) =>
      reqText(
        `/api/pipelines/${encSeg(name)}/versions/${encodeURIComponent(String(version))}${buildQuery({
          reveal_secrets: revealSecrets ? 'true' : undefined,
        })}`,
        signal,
      ),
    rollback: (name: string, version: number) =>
      req<PipelineSummary & { rolled_back_to_version: number }>(
        `/api/pipelines/${encSeg(name)}/rollback${buildQuery({ version })}`,
        { method: 'POST', timeoutMs: OPERATION_DEADLINE },
      ),
    alerts: (name: string) =>
      req<AlertRule[]>(`/api/pipelines/${encSeg(name)}/alerts`),
    createAlert: (name: string, payload: AlertRulePayload) =>
      req<AlertRule>(`/api/pipelines/${encSeg(name)}/alerts`, {
        method: 'POST',
        body: payload,
      }),
    updateAlert: (name: string, idx: number, payload: AlertRulePayload) =>
      req<AlertRule>(`/api/pipelines/${encSeg(name)}/alerts/${idx}`, {
        method: 'PUT',
        body: payload,
      }),
    deleteAlert: (name: string, idx: number) =>
      req<null>(`/api/pipelines/${encSeg(name)}/alerts/${idx}`, {
        method: 'DELETE',
      }),
    alertHistory: (name: string, limit = 100) =>
      req<AlertEvaluation[]>(`/api/pipelines/${encSeg(name)}/alerts/history${buildQuery({ limit })}`),
    create: (yaml: string) =>
      req<PipelineDetail>('/api/pipelines', {
        method: 'POST', timeoutMs: OPERATION_DEADLINE,
        headers: { 'Content-Type': 'text/plain' },
        body: yaml,
      }),
    update: (name: string, yaml: string) =>
      req<PipelineDetail>(`/api/pipelines/${encSeg(name)}`, {
        method: 'PUT', timeoutMs: OPERATION_DEADLINE,
        headers: { 'Content-Type': 'application/yaml' },
        body: yaml,
      }),
    delete: (name: string) =>
      req<null>(`/api/pipelines/${encSeg(name)}`, { method: 'DELETE', timeoutMs: OPERATION_DEADLINE }),
    dryRun: async (yaml: string): Promise<DryRunResult> => {
      const res = await req<Record<string, unknown>>('/api/pipelines/dry-run', {
        method: 'POST', timeoutMs: TRANSFER_TIMEOUT_MS,
        headers: { 'Content-Type': 'application/yaml' },
        body: yaml,
      })
      return normalizeDryRunResult(res)
    },
    start: (name: string) =>
      req<PipelineRunReceipt>(`/api/pipelines/${encSeg(name)}/start`, { method: 'POST', timeoutMs: OPERATION_DEADLINE }),
    stop: (name: string) =>
      req<PipelineRunReceipt>(`/api/pipelines/${encSeg(name)}/stop`, { method: 'POST', timeoutMs: OPERATION_DEADLINE }),
    restart: (name: string) =>
      req<PipelineRunReceipt>(`/api/pipelines/${encSeg(name)}/restart`, { method: 'POST', timeoutMs: OPERATION_DEADLINE }),
    run: (name: string) =>
      req<PipelineRunReceipt>(`/api/pipelines/${encSeg(name)}/run`, { method: 'POST', timeoutMs: OPERATION_DEADLINE }),
    reload: () =>
      req<Record<string, unknown>>('/api/pipelines/reload', { method: 'POST', timeoutMs: OPERATION_DEADLINE }),
    bulk: async (action: BulkPipelineAction, names: string[]) => {
      const value = await req<unknown>(`/api/pipelines/bulk/${action}`, {
        method: 'POST', timeoutMs: OPERATION_DEADLINE,
        body: { names },
      })
      return readBulkReceipt(value, action, names)
    },
  },

  cluster: {
    nodes: () => req<ClusterNodesResponse>('/api/cluster/nodes'),
    streams: () => req<ClusterStreamsResponse>('/api/cluster/streams'),
    drainWorker: (worker_url: string) =>
      req<{ ok: boolean; worker_url: string; result?: unknown }>('/api/cluster/nodes/drain', {
        method: 'POST', timeoutMs: OPERATION_DEADLINE,
        body: { worker_url },
      }),
    resumeWorker: (worker_url: string) =>
      req<{ ok: boolean; worker_url: string; result?: unknown }>('/api/cluster/nodes/resume', {
        method: 'POST', timeoutMs: OPERATION_DEADLINE,
        body: { worker_url },
      }),
  },

  dlq: {
    list: (params: { pipeline?: string; limit?: number } = {}) =>
      req<DlqListResponse>(`/api/dlq${buildQuery(params)}`),
    get: (envelopeId: string) =>
      req<DlqEnvelopeDetail>(`/api/dlq/${encSeg(envelopeId)}`),
    replay: (envelopeId: string) =>
      req<{ replayed: boolean; id: string; pipeline: string }>(`/api/dlq/${encSeg(envelopeId)}/replay`, {
        method: 'POST', timeoutMs: OPERATION_DEADLINE,
      }),
    delete: (envelopeId: string) =>
      req<{ deleted: boolean; id: string }>(`/api/dlq/${encSeg(envelopeId)}`, {
        method: 'DELETE',
      }),
  },

  runs: {
    list: (params: {
      pipeline?: string
      status?: string
      from_dt?: string
      limit?: number
      offset?: number
    } = {}) => req<RunRecord[]>(`/api/runs${buildQuery(params)}`),
    count: (params: { pipeline?: string; status?: string; from_dt?: string } = {}) =>
      req<{ total: number | null }>(`/api/runs/count${buildQuery(params)}`),
    get: (runId: string) => req<RunRecord>(`/api/runs/${encSeg(runId)}`),
    exportCsv: (params: { pipeline?: string; status?: string; from_dt?: string; limit?: number } = {}, signal?: AbortSignal) =>
      reqBlob(`/api/runs${buildQuery({ ...params, format: 'csv' })}`, signal),
  },

  schemas: {
    list: () => req<SchemaItem[]>('/api/schemas'),
    get: (filepath: string, signal?: AbortSignal) => reqText(`/api/schemas/${encPath(filepath)}`, signal),
    delete: (filepath: string) => req<Record<string, unknown>>(`/api/schemas/${encPath(filepath)}`, { method: 'DELETE' }),
    upload: (file: File, subdir?: string, signal?: AbortSignal) => {
      const fd = new FormData()
      fd.append('file', file)
      return req<Record<string, unknown>>(`/api/schemas/upload${buildQuery({ subdir: subdir || undefined })}`, {
        method: 'POST',
        body: fd,
        signal,
        timeoutMs: TRANSFER_TIMEOUT_MS,
      })
    },
  },

  mibs: {
    list: () => req<MibItem[]>('/api/mibs'),
    getCompiled: (name: string, signal?: AbortSignal) => reqText(`/api/mibs/${encSeg(name)}`, signal),
    getSource: (name: string, signal?: AbortSignal) => reqText(`/api/mibs/${encSeg(name)}/source`, signal),
    delete: (name: string) => req<Record<string, unknown>>(`/api/mibs/${encSeg(name)}`, { method: 'DELETE' }),
    download: (names: string[], signal?: AbortSignal) =>
      req<MibDownloadResult>('/api/mibs/download', { method: 'POST', body: { names }, signal, timeoutMs: MIB_COMPILE_TIMEOUT_MS }),
    upload: (file: File, resolveMissing = false, signal?: AbortSignal) => {
      const fd = new FormData()
      fd.append('file', file)
      return req<MibUploadResult>(
        `/api/mibs/upload${buildQuery({ resolve_missing: resolveMissing ? 'true' : undefined })}`,
        { method: 'POST', body: fd, signal, timeoutMs: MIB_COMPILE_TIMEOUT_MS },
      )
    },
  },

  ai: {
    status: () => req<AiStatusResponse>('/api/ai/status'),
    getConfig: () => req<AiConfigResponse>('/api/ai/config'),
    saveConfig: (payload: AiConfigPayload) =>
      req<AiConfigResponse>('/api/ai/config', { method: 'POST', body: payload }),
    test: (signal?: AbortSignal) =>
      req<{ ok?: boolean; provider?: string; model?: string; detail?: string }>('/api/ai/test', {
        method: 'POST',
        signal,
        timeoutMs: PROVIDER_DEADLINE,
        body: {},
      }),
    suggest: suggestAi,
    suggestStream: async (
      payload: Record<string, unknown>,
      opts: {
        signal?: AbortSignal
        onStatus?: (data: unknown) => void
        onChunk?: (text: string) => void
      } = {},
    ): Promise<AiSuggestResponse | null> => {
      const { baseUrl } = getApiConfig()
      const res = await fetch(`${baseUrl}/api/ai/suggest/stream`, {
        method: 'POST',
        headers: withAuthHeaders({ 'Content-Type': 'application/json', Accept: 'text/event-stream' }),
        body: JSON.stringify(payload),
        signal: opts.signal,
      })
      if (!res.ok) {
        if (res.status === 401) notifyUnauthorized()
        const text = await res.text()
        const parsed = parseJsonSafe(text) as Record<string, unknown> | null
        throw new ApiError(formatDetail(parsed?.detail) || res.statusText, res.status, parsed)
      }
      if (!res.body) {
        return suggestAi(payload, opts.signal)
      }
      const reader = res.body.getReader()
      const decoder = new TextDecoder()
      let buffer = ''
      let finalResult: AiSuggestResponse | null = null
      let streamError: Error | null = null

      const dispatchBlock = (block: string) => {
        let evName = 'message'
        const dataLines: string[] = []
        for (const rawLine of block.split(/\r?\n/)) {
          if (rawLine.startsWith('event:')) evName = rawLine.slice(6).trim()
          else if (rawLine.startsWith('data:')) dataLines.push(rawLine.slice(5).trim())
        }
        if (!dataLines.length) return
        const parsed = parseJsonSafe(dataLines.join('\n')) as Record<string, unknown> | null
        if (evName === 'status') {
          opts.onStatus?.(parsed)
        } else if (evName === 'chunk') {
          opts.onChunk?.(typeof parsed?.text === 'string' ? parsed.text : '')
        } else if (evName === 'result') {
          finalResult = parsed as AiSuggestResponse
        } else if (evName === 'error') {
          streamError = new Error(typeof parsed?.detail === 'string' ? parsed.detail : 'AI stream error')
        }
      }

      try {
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
      } catch (err) {
        if ((err as Error)?.name === 'AbortError' || opts.signal?.aborted) {
          throw err
        }
        return suggestAi(payload, opts.signal)
      }

      if (streamError) throw streamError
      if (!finalResult && !opts.signal?.aborted) {
        return suggestAi(payload, opts.signal)
      }
      return finalResult
    },
  },
}
