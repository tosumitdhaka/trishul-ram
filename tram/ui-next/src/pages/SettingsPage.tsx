import { useRequestWait } from '../lib/useRequestWait'
import * as Dialog from '@radix-ui/react-dialog'
import * as Tabs from '@radix-ui/react-tabs'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { AlertTriangle, Check, Copy, KeyRound, Plus, RefreshCw, Shield, Sparkles, Trash2, Upload, Wifi } from 'lucide-react'
import { useEffect, useState, type FormEvent } from 'react'
import { api } from '../api/client'
import { queryKeys } from '../api/queries'
import type { AiConfigPayload, ApiKeyMetadata, UserRole } from '../api/types'
import { ConfirmDialog } from '../components/ConfirmDialog'
import { DataTable, type DataTableColumn } from '../components/DataTable'
import { StatusBadge } from '../components/StatusBadge'
import { useAuth } from '../context/AuthContext'
import { useClusterRole } from '../context/ClusterRoleContext'
import { useToast } from '../context/ToastContext'
import { fmtLocalTime, fmtRelTime } from '../lib/format'
import {
  getApiConfig,
  getPollIntervalSeconds,
  MAX_POLL_INTERVAL_SECONDS,
  safeRemoveItem,
  saveApiConfig,
  savePollIntervalSeconds,
  STORAGE_KEYS,
} from '../lib/storage'

type SettingsTab = 'connection' | 'ai' | 'security' | 'keys'

export function SettingsPage() {
  const { session, hasRole, refreshSession } = useAuth()
  const { toast } = useToast()
  const { isStandby, standbyReason } = useClusterRole()
  const qc = useQueryClient()

  const isAdmin = hasRole('admin')
  const isBearerUser = Boolean(session?.authenticated && session?.auth_mode === 'bearer')

  const [tab, setTab] = useState<SettingsTab>('connection')

  // Connection state
  const [baseUrl, setBaseUrl] = useState(() => getApiConfig().baseUrl)
  const [apiKey, setApiKey] = useState(() => getApiConfig().apiKey)
  const [pollSec, setPollSec] = useState(() => String(getPollIntervalSeconds()))
  const [connStatus, setConnStatus] = useState<string>('')
  const [connTesting, setConnTesting] = useState(false)

  // AI Assist state
  const [aiProvider, setAiProvider] = useState('anthropic')
  const [aiApiKey, setAiApiKey] = useState('')
  const [aiModel, setAiModel] = useState('')
  const [aiBaseUrl, setAiBaseUrl] = useState('')
  const [clearedAiFields, setClearedAiFields] = useState<Set<'api_key' | 'model' | 'base_url'>>(() => new Set())
  const [aiStatusMsg, setAiStatusMsg] = useState('')
  const [aiSaving, setAiSaving] = useState(false)
  const [aiTesting, setAiTesting] = useState(false)
  const providerWait = useRequestWait()

  // Password state
  const [curPwd, setCurPwd] = useState('')
  const [newPwd, setNewPwd] = useState('')
  const [confirmPwd, setConfirmPwd] = useState('')
  const [pwdMsg, setPwdMsg] = useState('')
  const [pwdSaving, setPwdSaving] = useState(false)

  // API Keys state (Admin)
  const [includeRevoked, setIncludeRevoked] = useState(false)
  const [newKeyName, setNewKeyName] = useState('')
  const [newKeyRole, setNewKeyRole] = useState<UserRole>('viewer')
  const [newKeyPipelines, setNewKeyPipelines] = useState('')
  const [newKeyDays, setNewKeyDays] = useState('')
  const [creatingKey, setCreatingKey] = useState(false)

  const [uploadKeyName, setUploadKeyName] = useState('')
  const [uploadKeyRole, setUploadKeyRole] = useState<UserRole>('viewer')
  const [uploadKeySecret, setUploadKeySecret] = useState('')
  const [uploadKeyHash, setUploadKeyHash] = useState('')
  const [uploadKeyPipelines, setUploadKeyPipelines] = useState('')
  const [uploadingKey, setUploadingKey] = useState(false)

  const [createdSecret, setCreatedSecret] = useState<{ name: string; key: string } | null>(null)
  const [copiedSecret, setCopiedSecret] = useState(false)
  const [revokeTarget, setRevokeTarget] = useState<string | null>(null)
  const [revoking, setRevoking] = useState(false)

  const aiConfigQuery = useQuery({
    queryKey: queryKeys.aiConfig,
    queryFn: () => api.ai.getConfig(),
    enabled: isAdmin,
    retry: false,
  })

  useEffect(() => {
    const cfg = aiConfigQuery.data
    if (!cfg) return
    setAiProvider(cfg.provider || 'anthropic')
    setAiModel(cfg.model || '')
    setAiBaseUrl(cfg.base_url || '')
  }, [aiConfigQuery.data])

  const keysQuery = useQuery({
    queryKey: queryKeys.apiKeys(includeRevoked),
    queryFn: () => api.keys.list(includeRevoked),
    enabled: isAdmin && tab === 'keys',
  })

  // ── Connection handlers ────────────────────────────────────────────────────
  const handleSaveConnection = async (e: FormEvent) => {
    e.preventDefault()
    saveApiConfig(baseUrl.trim() || window.location.origin, apiKey.trim())
    const parsedPoll = Number(pollSec)
    savePollIntervalSeconds(Number.isFinite(parsedPoll) && parsedPoll >= 0 ? parsedPoll : 10)
    setPollSec(String(getPollIntervalSeconds()))
    setConnStatus('Saved')
    toast('Connection settings saved', 'success')
    await refreshSession()
  }

  const handleResetBaseUrl = () => {
    safeRemoveItem(STORAGE_KEYS.BASE_URL)
    setBaseUrl(window.location.origin)
    setConnStatus('Reset Base URL to current origin')
  }

  const handleTestConnection = async () => {
    setConnTesting(true)
    setConnStatus('Testing…')
    try {
      await api.ready()
      const meta = await api.meta()
      setConnStatus(`Connected · v${meta.version}`)
      toast(`Connected to TRAM v${meta.version}`, 'success')
    } catch (err) {
      const msg = err instanceof Error ? err.message : 'Connection failed'
      setConnStatus(msg)
      toast(msg, 'error')
    } finally {
      setConnTesting(false)
    }
  }

  // ── AI Assist handlers ─────────────────────────────────────────────────────
  const markAiFieldClear = (field: 'api_key' | 'model' | 'base_url', label: string) => {
    if (field === 'api_key') setAiApiKey('')
    if (field === 'model') setAiModel('')
    if (field === 'base_url') setAiBaseUrl('')
    setClearedAiFields((prev) => new Set(prev).add(field))
    setAiStatusMsg(`${label} marked to clear (will send null on Save)`)
  }

  const handleSaveAi = async (e: FormEvent) => {
    e.preventDefault()
    const loaded = aiConfigQuery.data
    const payload: AiConfigPayload = {}
    if (aiProvider) payload.provider = aiProvider

    if (aiApiKey.trim()) {
      payload.api_key = aiApiKey.trim()
    } else if (clearedAiFields.has('api_key')) {
      payload.api_key = null
    }

    if (aiModel.trim()) {
      payload.model = aiModel.trim()
    } else if (clearedAiFields.has('model') || loaded?.model) {
      payload.model = null
    }

    if (aiBaseUrl.trim()) {
      payload.base_url = aiBaseUrl.trim()
    } else if (clearedAiFields.has('base_url') || loaded?.base_url) {
      payload.base_url = null
    }

    setAiSaving(true)
    setAiStatusMsg('Saving…')
    try {
      await api.ai.saveConfig(payload)
      setClearedAiFields(new Set())
      setAiApiKey('')
      setAiStatusMsg('AI configuration saved')
      toast('AI configuration saved', 'success')
      await qc.invalidateQueries({ queryKey: queryKeys.aiConfig })
      await qc.invalidateQueries({ queryKey: queryKeys.aiStatus })
    } catch (err) {
      const msg = err instanceof Error ? err.message : 'Failed to save AI config'
      setAiStatusMsg(msg)
      toast(msg, 'error')
    } finally {
      setAiSaving(false)
    }
  }

  const handleTestAi = async () => {
    const controller = providerWait.start()
    setAiTesting(true)
    setAiStatusMsg('Testing AI connection…')
    try {
      const res = await api.ai.test(controller.signal)
      if (controller.signal.aborted) return
      const msg = `Connected · ${res.provider || aiProvider} / ${res.model || aiModel || 'default'}`
      setAiStatusMsg(msg)
      toast(msg, 'success')
    } catch (err) {
      if (controller.signal.aborted) return
      const msg = err instanceof Error ? err.message : 'AI test failed'
      setAiStatusMsg(msg)
      toast(msg, 'error')
    } finally {
      if (providerWait.finish(controller)) setAiTesting(false)
    }
  }

  // ── Password handler ───────────────────────────────────────────────────────
  const handleChangePassword = async (e: FormEvent) => {
    e.preventDefault()
    if (!curPwd) { setPwdMsg('Enter current password'); return }
    if (newPwd.length < 6) { setPwdMsg('New password must be at least 6 characters'); return }
    if (newPwd !== confirmPwd) { setPwdMsg('Passwords do not match'); return }
    setPwdSaving(true)
    setPwdMsg('Saving…')
    try {
      await api.auth.changePassword(curPwd, newPwd)
      setCurPwd('')
      setNewPwd('')
      setConfirmPwd('')
      setPwdMsg('Password changed successfully')
      toast('Password changed', 'success')
    } catch (err) {
      const msg = err instanceof Error ? err.message : 'Failed to change password'
      setPwdMsg(msg)
      toast(msg, 'error')
    } finally {
      setPwdSaving(false)
    }
  }

  // ── API Key handlers ───────────────────────────────────────────────────────
  const parseScopes = (raw: string): string[] | null => {
    const items = raw
      .split(',')
      .map((s) => s.trim())
      .filter(Boolean)
    return items.length > 0 ? items : null
  }

  const handleCreateKey = async (e: FormEvent) => {
    e.preventDefault()
    if (!newKeyName.trim()) return
    setCreatingKey(true)
    try {
      const days = newKeyDays.trim() ? Number(newKeyDays) : null
      const res = await api.keys.create({
        name: newKeyName.trim(),
        role: newKeyRole,
        allowed_pipelines: parseScopes(newKeyPipelines),
        expires_in_days: days && Number.isFinite(days) ? days : null,
      })
      setCreatedSecret({ name: res.name, key: res.key })
      setCopiedSecret(false)
      setNewKeyName('')
      setNewKeyPipelines('')
      setNewKeyDays('')
      toast(`API key "${res.name}" created`, 'success')
      await qc.invalidateQueries({ queryKey: queryKeys.apiKeys(includeRevoked) })
    } catch (err) {
      toast(err instanceof Error ? err.message : 'Failed to create API key', 'error')
    } finally {
      setCreatingKey(false)
    }
  }

  const handleUploadKey = async (e: FormEvent) => {
    e.preventDefault()
    if (!uploadKeyName.trim()) return
    if (!uploadKeySecret.trim() && !uploadKeyHash.trim()) {
      toast('Provide either a plaintext key or a sha256$ hash', 'warning')
      return
    }
    setUploadingKey(true)
    try {
      await api.keys.upload({
        name: uploadKeyName.trim(),
        role: uploadKeyRole,
        key: uploadKeySecret.trim() || undefined,
        key_hash: uploadKeyHash.trim() || undefined,
        allowed_pipelines: parseScopes(uploadKeyPipelines),
      })
      setUploadKeyName('')
      setUploadKeySecret('')
      setUploadKeyHash('')
      setUploadKeyPipelines('')
      toast('API key imported', 'success')
      await qc.invalidateQueries({ queryKey: queryKeys.apiKeys(includeRevoked) })
    } catch (err) {
      toast(err instanceof Error ? err.message : 'Failed to import API key', 'error')
    } finally {
      setUploadingKey(false)
    }
  }

  const handleRevokeKey = async () => {
    if (!revokeTarget) return
    setRevoking(true)
    try {
      await api.keys.revoke(revokeTarget)
      toast(`Revoked API key "${revokeTarget}"`, 'success')
      setRevokeTarget(null)
      await qc.invalidateQueries({ queryKey: queryKeys.apiKeys(includeRevoked) })
    } catch (err) {
      toast(err instanceof Error ? err.message : 'Failed to revoke key', 'error')
    } finally {
      setRevoking(false)
    }
  }

  const keyColumns: DataTableColumn<ApiKeyMetadata>[] = [
    {
      key: 'name',
      header: 'Name',
      render: (k) => (
        <div>
          <div style={{ fontWeight: 600 }}>{k.name}</div>
          <div className="mono" style={{ fontSize: 12, color: 'var(--muted)' }}>{k.key_prefix}…</div>
        </div>
      ),
    },
    {
      key: 'role',
      header: 'Role',
      render: (k) => <StatusBadge status={k.role} />,
    },
    {
      key: 'scope',
      header: 'Pipeline Scope',
      render: (k) =>
        k.allowed_pipelines && k.allowed_pipelines.length > 0 ? (
          <span className="mono" style={{ fontSize: 12 }}>{k.allowed_pipelines.join(', ')}</span>
        ) : (
          <span style={{ color: 'var(--muted)' }}>All pipelines</span>
        ),
    },
    {
      key: 'status',
      header: 'Status',
      render: (k) => <StatusBadge status={k.revoked ? 'revoked' : 'active'} />,
    },
    {
      key: 'expires_at',
      header: 'Expires',
      render: (k) => (
        <span
          className="tabular-nums"
          title={k.expires_at ? fmtLocalTime(k.expires_at) : undefined}
          style={{ color: 'var(--muted)' }}
          data-testid={`key-expires-${k.name}`}
        >
          {k.expires_at ? fmtLocalTime(k.expires_at) : 'Never'}
        </span>
      ),
    },
    {
      key: 'last_used',
      header: 'Last Used',
      render: (k) => (
        <span className="tabular-nums" title={fmtLocalTime(k.last_used_at)} style={{ color: 'var(--muted)' }}>
          {fmtRelTime(k.last_used_at)}
        </span>
      ),
    },
    {
      key: 'actions',
      header: 'Actions',
      align: 'right',
      render: (k) =>
        !k.revoked ? (
          <button
            type="button"
            className="tui-btn tui-btn-danger tui-btn-sm"
            disabled={isStandby}
            title={isStandby ? standbyReason : undefined}
            onClick={() => setRevokeTarget(k.name)}
            data-testid={`revoke-key-${k.name}`}
          >
            <Trash2 size={13} /> Revoke
          </button>
        ) : (
          <span style={{ fontSize: 12, color: 'var(--muted)' }}>Revoked</span>
        ),
    },
  ]

  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 18 }}>
      <h1 style={{ margin: 0, fontSize: 22, fontWeight: 700 }}>Settings</h1>

      <Tabs.Root value={tab} onValueChange={(v) => setTab(v as SettingsTab)}>
        <Tabs.List aria-label="Settings sections" className="tui-tab-list" style={{ marginBottom: 18 }}>
          <Tabs.Trigger
            value="connection"
            className={`tui-tab ${tab === 'connection' ? 'is-active' : ''}`}
            data-testid="settings-tab-connection"
          >
            <Wifi size={14} /> Connection
          </Tabs.Trigger>
          <Tabs.Trigger
            value="ai"
            className={`tui-tab ${tab === 'ai' ? 'is-active' : ''}`}
            data-testid="settings-tab-ai"
          >
            <Sparkles size={14} /> AI Assist
          </Tabs.Trigger>
          {isBearerUser && (
            <Tabs.Trigger
              value="security"
              className={`tui-tab ${tab === 'security' ? 'is-active' : ''}`}
              data-testid="settings-tab-security"
            >
              <Shield size={14} /> Security &amp; Password
            </Tabs.Trigger>
          )}
          {isAdmin && (
            <Tabs.Trigger
              value="keys"
              className={`tui-tab ${tab === 'keys' ? 'is-active' : ''}`}
              data-testid="settings-tab-keys"
            >
              <KeyRound size={14} /> API Keys
            </Tabs.Trigger>
          )}
        </Tabs.List>

      <Tabs.Content value="connection">
        <section className="tui-card" style={{ padding: 18, maxWidth: 640 }}>
          <h2 style={{ margin: '0 0 12px', fontSize: 16, fontWeight: 600 }}>Connection &amp; Polling</h2>
          <form onSubmit={(e) => void handleSaveConnection(e)} style={{ display: 'flex', flexDirection: 'column', gap: 14 }}>
            <label style={{ display: 'flex', flexDirection: 'column', gap: 4, fontSize: 13 }}>
              <span>API Base URL</span>
              <div style={{ display: 'flex', gap: 8 }}>
                <input
                  type="url"
                  className="tui-input mono"
                  style={{ flex: 1 }}
                  value={baseUrl}
                  onChange={(e) => { setBaseUrl(e.target.value); setConnStatus('') }}
                  data-testid="cfg-base-url"
                />
                <button type="button" className="tui-btn tui-btn-sm" onClick={handleResetBaseUrl}>
                  Reset
                </button>
              </div>
            </label>

            <label style={{ display: 'flex', flexDirection: 'column', gap: 4, fontSize: 13 }}>
              <span>X-API-Key (optional — overrides Bearer token when set)</span>
              <input
                type="password"
                className="tui-input mono"
                value={apiKey}
                onChange={(e) => { setApiKey(e.target.value); setConnStatus('') }}
                placeholder="tram_…"
                data-testid="cfg-api-key"
              />
            </label>

            <label style={{ display: 'flex', flexDirection: 'column', gap: 4, fontSize: 13, maxWidth: 200 }}>
              <span>Poll Interval (seconds, 0 disables, 2–{MAX_POLL_INTERVAL_SECONDS})</span>
              <input
                type="number"
                min={0}
                max={MAX_POLL_INTERVAL_SECONDS}
                className="tui-input tabular-nums"
                value={pollSec}
                onChange={(e) => setPollSec(e.target.value)}
                data-testid="cfg-poll-interval"
              />
            </label>

            <div style={{ display: 'flex', alignItems: 'center', gap: 10, flexWrap: 'wrap' }}>
              <button type="submit" className="tui-btn tui-btn-primary tui-btn-sm" data-testid="cfg-save-btn">
                Save Connection
              </button>
              <button
                type="button"
                className="tui-btn tui-btn-sm"
                disabled={connTesting}
                onClick={() => void handleTestConnection()}
                data-testid="cfg-test-btn"
              >
                {connTesting ? 'Testing…' : 'Test Connection'}
              </button>
              {connStatus && (
                <span style={{ fontSize: 12.5, color: 'var(--muted)' }} data-testid="cfg-status">
                  {connStatus}
                </span>
              )}
            </div>
          </form>
        </section>
      </Tabs.Content>

      <Tabs.Content value="ai">
        <section className="tui-card" style={{ padding: 18, maxWidth: 680 }}>
          <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', marginBottom: 12 }}>
            <h2 style={{ margin: 0, fontSize: 16, fontWeight: 600 }}>AI Assist Configuration</h2>
            {!isAdmin ? (
              <StatusBadge status="admin-only" label="Admin only" tone="neutral" data-testid="ai-admin-only-badge" />
            ) : (
              <StatusBadge
                status={(aiConfigQuery.data?.enabled ?? aiConfigQuery.data?.api_key_set) ? 'enabled' : 'disabled'}
                tone={(aiConfigQuery.data?.enabled ?? aiConfigQuery.data?.api_key_set) ? 'success' : 'neutral'}
              />
            )}
          </div>

          {isAdmin && aiConfigQuery.isError && (
            <div
              role="alert"
              data-testid="ai-config-error"
              style={{
                padding: '10px 12px',
                marginBottom: 12,
                borderRadius: 'var(--tui-radius-sm)',
                backgroundColor: 'var(--danger-bg)',
                border: '1px solid var(--danger-border)',
                color: 'var(--danger)',
                fontSize: 13,
                display: 'flex',
                alignItems: 'center',
                justifyContent: 'space-between',
                gap: 8,
              }}
            >
              <span style={{ display: 'inline-flex', alignItems: 'center', gap: 6 }}>
                <AlertTriangle size={14} aria-hidden="true" />
                {aiConfigQuery.error instanceof Error ? aiConfigQuery.error.message : 'Failed to load AI configuration.'}
              </span>
              <button type="button" className="tui-btn tui-btn-sm" onClick={() => void aiConfigQuery.refetch()}>
                Retry
              </button>
            </div>
          )}

          {!isAdmin ? (
            <p style={{ margin: 0, fontSize: 13, color: 'var(--muted)' }}>
              Admin role is required to view or modify AI provider configuration.
            </p>
          ) : (
            <form onSubmit={(e) => void handleSaveAi(e)} style={{ display: 'flex', flexDirection: 'column', gap: 14 }}>
              <label style={{ display: 'flex', flexDirection: 'column', gap: 4, fontSize: 13 }}>
                <span>Provider</span>
                <select
                  className="tui-select"
                  value={aiProvider}
                  onChange={(e) => { setAiProvider(e.target.value); setAiStatusMsg('') }}
                  data-testid="ai-provider-select"
                >
                  <option value="anthropic">Anthropic</option>
                  <option value="openai">OpenAI</option>
                  <option value="bedrock">Bedrock</option>
                </select>
                <span style={{ fontSize: 12, color: 'var(--muted)' }}>
                  For OpenAI-compatible endpoints (vLLM, Ollama, LiteLLM), select OpenAI and set a custom Base URL below.
                </span>
              </label>

              <div style={{ display: 'flex', flexDirection: 'column', gap: 4, fontSize: 13 }}>
                <label htmlFor="ai-api-key-input">
                  API Key{' '}
                  <span style={{ fontSize: 12, color: 'var(--muted)' }}>
                    ({aiConfigQuery.data?.api_key_set
                      ? `Current: ${aiConfigQuery.data.api_key_hint} (${aiConfigQuery.data.source})`
                      : 'Not configured'})
                  </span>
                </label>
                <div style={{ display: 'flex', gap: 8 }}>
                  <input
                    id="ai-api-key-input"
                    type="password"
                    className="tui-input mono"
                    style={{ flex: 1 }}
                    placeholder="Leave blank to keep existing key"
                    value={aiApiKey}
                    onChange={(e) => {
                      setAiApiKey(e.target.value)
                      setAiStatusMsg('')
                      if (e.target.value.trim()) {
                        setClearedAiFields((prev) => {
                          const next = new Set(prev)
                          next.delete('api_key')
                          return next
                        })
                      }
                    }}
                    data-testid="ai-api-key-input"
                  />
                  <button
                    type="button"
                    className="tui-btn tui-btn-sm"
                    disabled={isStandby}
                    title={isStandby ? standbyReason : undefined}
                    onClick={() => markAiFieldClear('api_key', 'API Key')}
                    data-testid="ai-api-key-clear"
                  >
                    Clear
                  </button>
                </div>
              </div>

              <div style={{ display: 'flex', flexDirection: 'column', gap: 4, fontSize: 13 }}>
                <label htmlFor="ai-model-input">Model</label>
                <div style={{ display: 'flex', gap: 8 }}>
                  <input
                    id="ai-model-input"
                    type="text"
                    className="tui-input mono"
                    style={{ flex: 1 }}
                    value={aiModel}
                    onChange={(e) => {
                      setAiModel(e.target.value)
                      setAiStatusMsg('')
                      if (e.target.value.trim()) {
                        setClearedAiFields((prev) => {
                          const next = new Set(prev)
                          next.delete('model')
                          return next
                        })
                      }
                    }}
                    data-testid="ai-model-input"
                  />
                  <button
                    type="button"
                    className="tui-btn tui-btn-sm"
                    disabled={isStandby}
                    title={isStandby ? standbyReason : undefined}
                    onClick={() => markAiFieldClear('model', 'Model')}
                    data-testid="ai-model-clear"
                  >
                    Clear
                  </button>
                </div>
              </div>

              <div style={{ display: 'flex', flexDirection: 'column', gap: 4, fontSize: 13 }}>
                <label htmlFor="ai-base-url-input">Base URL</label>
                <div style={{ display: 'flex', gap: 8 }}>
                  <input
                    id="ai-base-url-input"
                    type="url"
                    className="tui-input mono"
                    style={{ flex: 1 }}
                    value={aiBaseUrl}
                    onChange={(e) => {
                      setAiBaseUrl(e.target.value)
                      setAiStatusMsg('')
                      if (e.target.value.trim()) {
                        setClearedAiFields((prev) => {
                          const next = new Set(prev)
                          next.delete('base_url')
                          return next
                        })
                      }
                    }}
                    data-testid="ai-base-url-input"
                  />
                  <button
                    type="button"
                    className="tui-btn tui-btn-sm"
                    disabled={isStandby}
                    title={isStandby ? standbyReason : undefined}
                    onClick={() => markAiFieldClear('base_url', 'Base URL')}
                    data-testid="ai-base-url-clear"
                  >
                    Clear
                  </button>
                </div>
              </div>

              <div style={{ display: 'flex', alignItems: 'center', gap: 10, flexWrap: 'wrap' }}>
                <button
                  type="submit"
                  className="tui-btn tui-btn-primary tui-btn-sm"
                  disabled={aiSaving || isStandby}
                  title={isStandby ? standbyReason : undefined}
                  data-testid="ai-save-btn"
                >
                  {aiSaving ? 'Saving…' : 'Save AI Config'}
                </button>
                <button
                  type="button"
                  className="tui-btn tui-btn-sm"
                  disabled={aiTesting}
                  onClick={() => void handleTestAi()}
                  data-testid="ai-test-btn"
                >
                  {aiTesting ? 'Testing…' : 'Test AI'}
                </button>
                {aiTesting && (
                  <button type="button" className="tui-btn tui-btn-sm" onClick={() => {
                    providerWait.stop()
                    setAiStatusMsg('Stopped waiting for the provider')
                  }}>
                    Stop waiting
                  </button>
                )}
                {aiStatusMsg && (
                  <span style={{ fontSize: 12.5, color: 'var(--muted)' }} data-testid="ai-cfg-status">
                    {aiStatusMsg}
                  </span>
                )}
              </div>
            </form>
          )}
        </section>
      </Tabs.Content>

      {isBearerUser && (
      <Tabs.Content value="security">
        <section className="tui-card" style={{ padding: 18, maxWidth: 500 }}>
          <h2 style={{ margin: '0 0 12px', fontSize: 16, fontWeight: 600 }}>Change Password</h2>
          <form onSubmit={(e) => void handleChangePassword(e)} style={{ display: 'flex', flexDirection: 'column', gap: 12 }}>
            <label style={{ display: 'flex', flexDirection: 'column', gap: 4, fontSize: 13 }}>
              <span>Current Password</span>
              <input
                type="password"
                className="tui-input"
                autoComplete="current-password"
                value={curPwd}
                onChange={(e) => setCurPwd(e.target.value)}
                required
              />
            </label>
            <label style={{ display: 'flex', flexDirection: 'column', gap: 4, fontSize: 13 }}>
              <span>New Password (min 6 characters)</span>
              <input
                type="password"
                className="tui-input"
                autoComplete="new-password"
                value={newPwd}
                onChange={(e) => setNewPwd(e.target.value)}
                required
              />
            </label>
            <label style={{ display: 'flex', flexDirection: 'column', gap: 4, fontSize: 13 }}>
              <span>Confirm New Password</span>
              <input
                type="password"
                className="tui-input"
                autoComplete="new-password"
                value={confirmPwd}
                onChange={(e) => setConfirmPwd(e.target.value)}
                required
              />
            </label>
            <div style={{ display: 'flex', alignItems: 'center', gap: 10 }}>
              <button type="submit" className="tui-btn tui-btn-primary tui-btn-sm" disabled={pwdSaving || isStandby} title={isStandby ? standbyReason : undefined}>
                {pwdSaving ? 'Updating…' : 'Update Password'}
              </button>
              {pwdMsg && <span style={{ fontSize: 12.5, color: 'var(--muted)' }}>{pwdMsg}</span>}
            </div>
          </form>
        </section>
      </Tabs.Content>
      )}

      {isAdmin && (
      <Tabs.Content value="keys">
        <div style={{ display: 'flex', flexDirection: 'column', gap: 18 }}>
          <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(min(100%, 340px), 1fr))', gap: 16 }}>
            <section className="tui-card" style={{ padding: 16 }}>
              <h2 style={{ margin: '0 0 12px', fontSize: 15, fontWeight: 600 }}>Create API Key</h2>
              <form onSubmit={(e) => void handleCreateKey(e)} style={{ display: 'flex', flexDirection: 'column', gap: 10 }}>
                <label style={{ display: 'flex', flexDirection: 'column', gap: 4, fontSize: 12.5 }}>
                  <span>Name</span>
                  <input
                    type="text"
                    className="tui-input mono"
                    placeholder="ci-operator"
                    value={newKeyName}
                    onChange={(e) => setNewKeyName(e.target.value)}
                    data-testid="create-key-name"
                    required
                  />
                </label>
                <div className="grid grid-cols-1 sm:grid-cols-2 gap-2.5">
                  <label style={{ display: 'flex', flexDirection: 'column', gap: 4, fontSize: 12.5 }}>
                    <span>Role</span>
                    <select
                      className="tui-select"
                      value={newKeyRole}
                      onChange={(e) => setNewKeyRole(e.target.value as UserRole)}
                      data-testid="create-key-role"
                    >
                      <option value="viewer">viewer</option>
                      <option value="operator">operator</option>
                      <option value="admin">admin</option>
                    </select>
                  </label>
                  <label style={{ display: 'flex', flexDirection: 'column', gap: 4, fontSize: 12.5 }}>
                    <span>Expires in (days, optional)</span>
                    <input
                      type="number"
                      min={1}
                      max={3650}
                      className="tui-input tabular-nums"
                      value={newKeyDays}
                      onChange={(e) => setNewKeyDays(e.target.value)}
                    />
                  </label>
                </div>
                <label style={{ display: 'flex', flexDirection: 'column', gap: 4, fontSize: 12.5 }}>
                  <span>Allowed Pipelines (comma-separated globs, blank = all)</span>
                  <input
                    type="text"
                    className="tui-input mono"
                    placeholder="sftp-*, snmp-to-kafka"
                    value={newKeyPipelines}
                    onChange={(e) => setNewKeyPipelines(e.target.value)}
                    data-testid="create-key-pipelines"
                  />
                </label>
                <button
                  type="submit"
                  className="tui-btn tui-btn-primary tui-btn-sm"
                  disabled={creatingKey || isStandby}
                  title={isStandby ? standbyReason : undefined}
                  data-testid="create-key-submit"
                  style={{ alignSelf: 'flex-start' }}
                >
                  <Plus size={14} /> {creatingKey ? 'Creating…' : 'Generate Key'}
                </button>
              </form>
            </section>

            <section className="tui-card" style={{ padding: 16 }}>
              <h2 style={{ margin: '0 0 12px', fontSize: 15, fontWeight: 600 }}>Import Existing Key</h2>
              <form onSubmit={(e) => void handleUploadKey(e)} style={{ display: 'flex', flexDirection: 'column', gap: 10 }}>
                <div className="grid grid-cols-1 sm:grid-cols-[1fr_140px] gap-2.5">
                  <label style={{ display: 'flex', flexDirection: 'column', gap: 4, fontSize: 12.5 }}>
                    <span>Name</span>
                    <input
                      type="text"
                      className="tui-input mono"
                      placeholder="legacy-automation"
                      value={uploadKeyName}
                      onChange={(e) => setUploadKeyName(e.target.value)}
                      required
                    />
                  </label>
                  <label style={{ display: 'flex', flexDirection: 'column', gap: 4, fontSize: 12.5 }}>
                    <span>Role</span>
                    <select
                      className="tui-select"
                      value={uploadKeyRole}
                      onChange={(e) => setUploadKeyRole(e.target.value as UserRole)}
                    >
                      <option value="viewer">viewer</option>
                      <option value="operator">operator</option>
                      <option value="admin">admin</option>
                    </select>
                  </label>
                </div>
                <label style={{ display: 'flex', flexDirection: 'column', gap: 4, fontSize: 12.5 }}>
                  <span>Plaintext Key (min 16 chars)</span>
                  <input
                    type="password"
                    className="tui-input mono"
                    value={uploadKeySecret}
                    onChange={(e) => setUploadKeySecret(e.target.value)}
                  />
                </label>
                <label style={{ display: 'flex', flexDirection: 'column', gap: 4, fontSize: 12.5 }}>
                  <span>Or Pre-hashed Key (sha256$&lt;64-hex&gt;)</span>
                  <input
                    type="text"
                    className="tui-input mono"
                    value={uploadKeyHash}
                    onChange={(e) => setUploadKeyHash(e.target.value)}
                  />
                </label>
                <label style={{ display: 'flex', flexDirection: 'column', gap: 4, fontSize: 12.5 }}>
                  <span>Allowed Pipelines (optional)</span>
                  <input
                    type="text"
                    className="tui-input mono"
                    value={uploadKeyPipelines}
                    onChange={(e) => setUploadKeyPipelines(e.target.value)}
                  />
                </label>
                <button
                  type="submit"
                  className="tui-btn tui-btn-sm"
                  disabled={uploadingKey || isStandby}
                  title={isStandby ? standbyReason : undefined}
                  style={{ alignSelf: 'flex-start' }}
                >
                  <Upload size={14} /> {uploadingKey ? 'Importing…' : 'Import Key'}
                </button>
              </form>
            </section>
          </div>

          <section style={{ display: 'flex', flexDirection: 'column', gap: 10 }}>
            <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', flexWrap: 'wrap', gap: 10 }}>
              <h2 style={{ margin: 0, fontSize: 15, fontWeight: 600 }}>Issued API Keys</h2>
              <div style={{ display: 'flex', alignItems: 'center', gap: 12 }}>
                <label style={{ display: 'inline-flex', alignItems: 'center', gap: 6, fontSize: 12.5 }}>
                  <input
                    type="checkbox"
                    checked={includeRevoked}
                    onChange={(e) => setIncludeRevoked(e.target.checked)}
                  />
                  Include revoked
                </label>
                <button type="button" className="tui-btn tui-btn-sm" onClick={() => void keysQuery.refetch()}>
                  <RefreshCw size={13} /> Refresh
                </button>
              </div>
            </div>

            {keysQuery.isError && (
              <div
                role="alert"
                data-testid="keys-query-error"
                style={{
                  padding: '10px 12px',
                  borderRadius: 'var(--tui-radius-sm)',
                  backgroundColor: 'var(--danger-bg)',
                  border: '1px solid var(--danger-border)',
                  color: 'var(--danger)',
                  fontSize: 13,
                  display: 'flex',
                  alignItems: 'center',
                  justifyContent: 'space-between',
                  gap: 8,
                }}
              >
                <span style={{ display: 'inline-flex', alignItems: 'center', gap: 6 }}>
                  <AlertTriangle size={14} aria-hidden="true" />
                  {keysQuery.error instanceof Error ? keysQuery.error.message : 'Failed to load API keys.'}
                </span>
                <button type="button" className="tui-btn tui-btn-sm" onClick={() => void keysQuery.refetch()}>
                  Retry
                </button>
              </div>
            )}

            <DataTable
              columns={keyColumns}
              rows={keysQuery.data?.keys || []}
              getRowKey={(k) => k.name}
              ariaLabel="API Keys"
              emptyMessage={keysQuery.isLoading ? 'Loading API keys…' : 'No API keys found.'}
            />
          </section>
        </div>
      </Tabs.Content>
      )}
      </Tabs.Root>

      {/* Copy-once secret modal */}
      <Dialog.Root open={createdSecret !== null} onOpenChange={(open) => { if (!open) setCreatedSecret(null) }}>
        <Dialog.Portal>
          <Dialog.Overlay className="tui-overlay" />
          <Dialog.Content className="tui-dialog" data-testid="api-key-secret-modal">
            <Dialog.Title style={{ margin: '0 0 8px', fontSize: 16, fontWeight: 600 }}>
              Copy API Key — {createdSecret?.name}
            </Dialog.Title>
            <Dialog.Description style={{ margin: '0 0 12px', fontSize: 13, color: 'var(--muted)' }}>
              This plaintext secret is shown only once. Store it securely before closing this dialog.
            </Dialog.Description>
            <div className="tui-terminal" style={{ padding: 12, marginBottom: 14, wordBreak: 'break-all' }} data-testid="api-key-secret-value">
              {createdSecret?.key}
            </div>
            <div style={{ display: 'flex', justifyContent: 'flex-end', gap: 8 }}>
              <button
                type="button"
                className="tui-btn tui-btn-primary tui-btn-sm"
                onClick={async () => {
                  if (!createdSecret) return
                  try {
                    await navigator.clipboard.writeText(createdSecret.key)
                    setCopiedSecret(true)
                    toast('API key copied to clipboard', 'success')
                  } catch {
                    toast('Copy failed — select manually', 'warning')
                  }
                }}
              >
                {copiedSecret ? <Check size={14} /> : <Copy size={14} />}
                {copiedSecret ? 'Copied' : 'Copy Secret'}
              </button>
              <Dialog.Close asChild>
                <button type="button" className="tui-btn tui-btn-sm">
                  Done
                </button>
              </Dialog.Close>
            </div>
          </Dialog.Content>
        </Dialog.Portal>
      </Dialog.Root>

      <ConfirmDialog
        open={revokeTarget !== null}
        onOpenChange={(open) => { if (!open) setRevokeTarget(null) }}
        title={`Revoke API key "${revokeTarget || ''}"?`}
        description="Any clients authenticating with this key will immediately receive 401 Unauthorized."
        confirmLabel="Revoke Key"
        danger
        loading={revoking}
        onConfirm={handleRevokeKey}
      />
    </div>
  )
}
