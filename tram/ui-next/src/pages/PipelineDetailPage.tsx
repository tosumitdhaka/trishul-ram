import * as Dialog from '@radix-ui/react-dialog'
import * as Tabs from '@radix-ui/react-tabs'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import {
  Activity,
  ArrowLeft,
  ArrowLeftRight,
  Bell,
  ChevronDown,
  ChevronRight,
  Copy,
  Download,
  Eye,
  FileDiff,
  Hourglass,
  Pencil,
  Play,
  Plug,
  Plus,
  Receipt,
  RefreshCw,
  RotateCcw,
  Square,
  Terminal,
  Trash2,
  X,
  Zap,
} from 'lucide-react'
import { Fragment, useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { Link, useNavigate, useParams, useSearchParams } from 'react-router-dom'
import { api, ApiError } from '../api/client'
import { queryKeys } from '../api/queries'
import type {
  AlertRule,
  AlertRulePayload,
  PipelineDetail,
  PipelineVersion,
} from '../api/types'
import { ConfirmDialog } from '../components/ConfirmDialog'
import { EmptyState } from '../components/EmptyState'
import { LiveLogDrawer } from '../components/LiveLogDrawer'
import { StatusBadge } from '../components/StatusBadge'
import { YamlDiff } from '../components/YamlDiff'
import { YamlEditor } from '../components/YamlEditor'
import { useAuth } from '../context/AuthContext'
import { useClusterRole } from '../context/ClusterRoleContext'
import { useToast } from '../context/ToastContext'
import {
  fmtBytes,
  fmtDuration,
  fmtNum,
  fmtRelTime,
  fmtUtcTimestamp,
  triggerBrowserDownload,
} from '../lib/format'
import {
  isPipelineTransition,
  monitorTriggeredRun,
  pipelineStartFeedback,
  runOutcomeToast,
} from '../lib/runMonitor'
import { getPollIntervalMs } from '../lib/storage'

type DetailTab = 'runs' | 'operations' | 'config' | 'versions' | 'alerts'

const VALID_TABS: readonly DetailTab[] = ['runs', 'operations', 'config', 'versions', 'alerts']
const OP_STATES = ['', 'pending', 'complete', 'failed'] as const
const OP_KINDS = [
  '',
  'trigger',
  'stop',
  'restart',
  'update',
  'delete',
  'drain',
  'force_release',
  'boot_adopt',
] as const

function formatScheduleLabel(p: PipelineDetail): string {
  if (p.schedule_type === 'interval' && p.interval_seconds) {
    const s = p.interval_seconds
    if (s < 60) return `every ${s}s`
    if (s < 3600) return `every ${Math.round(s / 60)}m`
    return `every ${Math.round(s / 3600)}h`
  }
  if (p.schedule_type === 'cron' && p.cron_expr) {
    return p.cron_expr
  }
  return p.schedule_type || '—'
}

function versionOptionLabel(v?: PipelineVersion): string {
  if (!v) return '—'
  return `v${v.version}${v.is_active ? ' · current' : ''} · ${fmtUtcTimestamp(v.created_at)}`
}

export function PipelineDetailPage() {
  const { name: rawName = '' } = useParams()
  const name = useMemo(() => {
    try {
      return decodeURIComponent(rawName)
    } catch {
      return rawName
    }
  }, [rawName])

  const [searchParams, setSearchParams] = useSearchParams()
  const navigate = useNavigate()
  const qc = useQueryClient()
  const { toast } = useToast()
  const { hasRole, allowsPipeline } = useAuth()

  const rawTab = searchParams.get('tab') || 'runs'
  const activeTab: DetailTab = (VALID_TABS as readonly string[]).includes(rawTab)
    ? (rawTab as DetailTab)
    : 'runs'

  const setActiveTab = useCallback(
    (tab: DetailTab) => {
      const next = new URLSearchParams(searchParams)
      next.set('tab', tab)
      setSearchParams(next, { replace: true })
    },
    [searchParams, setSearchParams],
  )

  const { isStandby, standbyReason } = useClusterRole()
  const canOperate = hasRole('operator') && allowsPipeline(name)
  const canAdmin = hasRole('admin') && allowsPipeline(name)

  // Local UI states
  const [logsOpen, setLogsOpen] = useState(false)
  const [triggerReceipt, setTriggerReceipt] = useState<{ operationId: string; status?: string } | null>(null)
  const [actionBusy, setActionBusy] = useState<string | null>(null)
  const [confirmState, setConfirmState] = useState<
    | { kind: 'stop' }
    | { kind: 'restart' }
    | { kind: 'delete' }
    | { kind: 'rollback'; version: number }
    | { kind: 'delete-alert'; index: number; label: string }
    | null
  >(null)

  // Runs tab expand state
  const [expandedRuns, setExpandedRuns] = useState<Set<string>>(() => new Set())

  // Operations tab filters
  const [opStateFilter, setOpStateFilter] = useState<string>('')
  const [opKindFilter, setOpKindFilter] = useState<string>('')

  // Versions modals
  const [viewVersion, setViewVersion] = useState<{ version: number; yaml: string } | null>(null)
  const [compareState, setCompareState] = useState<{
    leftVersion: number
    rightVersion: number
    leftYaml: string
    rightYaml: string
    loading: boolean
  } | null>(null)
  const versionYamlCacheRef = useRef<Map<string, string>>(new Map())

  // Alert CRUD modal
  const [alertModal, setAlertModal] = useState<{
    index: number | null
    name: string
    condition: string
    action: string
    webhook_url: string
    email_to: string
    subject: string
    cooldown_seconds: string
    cron: string
    timezone: string
  } | null>(null)
  const [alertSaving, setAlertSaving] = useState(false)
  const [alertHistoryFilter, setAlertHistoryFilter] = useState<'all' | 'fired' | 'matched' | 'no_match'>('all')

  const mountedRef = useRef(true)
  const runMonitorTokenRef = useRef(0)

  useEffect(() => {
    mountedRef.current = true
    versionYamlCacheRef.current.clear()
    setLogsOpen(false)
    setTriggerReceipt(null)
    setConfirmState(null)
    setExpandedRuns(new Set())
    setOpStateFilter('')
    setOpKindFilter('')
    setViewVersion(null)
    setCompareState(null)
    setAlertModal(null)
    setAlertHistoryFilter('all')
    return () => {
      mountedRef.current = false
      runMonitorTokenRef.current += 1
    }
  }, [name])

  // Core queries
  const pipelineQuery = useQuery({
    queryKey: queryKeys.pipeline(name),
    queryFn: () => api.pipelines.get(name),
    enabled: Boolean(name),
    refetchInterval: () => getPollIntervalMs(),
    retry: false,
  })

  const placementQuery = useQuery({
    queryKey: queryKeys.pipelinePlacement(name),
    queryFn: async () => {
      try {
        return await api.pipelines.placement(name)
      } catch (err) {
        if (err instanceof ApiError && err.status === 404) return null
        throw err
      }
    },
    enabled: Boolean(name),
    refetchInterval: () => getPollIntervalMs(),
    retry: false,
  })

  const daemonQuery = useQuery({
    queryKey: queryKeys.daemonStatus,
    queryFn: () => api.daemon.status(),
    enabled: Boolean(name),
    refetchInterval: () => getPollIntervalMs(),
    retry: false,
  })

  const versionsQuery = useQuery({
    queryKey: queryKeys.pipelineVersions(name),
    queryFn: () => api.pipelines.versions(name),
    enabled: Boolean(name),
    retry: false,
  })

  const runsQuery = useQuery({
    queryKey: queryKeys.runs({ pipeline: name, limit: 100 }),
    queryFn: () => api.runs.list({ pipeline: name, limit: 100 }),
    enabled: Boolean(name) && activeTab === 'runs',
    refetchInterval: () => getPollIntervalMs(),
  })

  const operationsQuery = useQuery({
    queryKey: queryKeys.pipelineOperations(name, {
      limit: 50,
      state: opStateFilter || undefined,
      op_kind: opKindFilter || undefined,
    }),
    queryFn: () =>
      api.pipelines.operations(name, {
        limit: 50,
        state: opStateFilter || undefined,
        op_kind: opKindFilter || undefined,
      }),
    enabled: Boolean(name) && activeTab === 'operations',
  })

  const alertsQuery = useQuery({
    queryKey: queryKeys.pipelineAlerts(name),
    queryFn: () => api.pipelines.alerts(name),
    enabled: Boolean(name) && activeTab === 'alerts',
  })

  const alertHistoryQuery = useQuery({
    queryKey: queryKeys.pipelineAlertHistory(name),
    queryFn: () => api.pipelines.alertHistory(name, 100),
    enabled: Boolean(name) && activeTab === 'alerts',
  })

  const pipeline = pipelineQuery.data
  const placement = placementQuery.data
  const versions = versionsQuery.data || []

  const nextRunIso = useMemo(() => {
    const jobs = daemonQuery.data?.scheduled_jobs || []
    const match = jobs.find((j) => j.pipeline === name)
    return match?.next_run || null
  }, [daemonQuery.data, name])

  const refreshAll = useCallback(async () => {
    await Promise.all([
      qc.invalidateQueries({ queryKey: queryKeys.pipeline(name) }),
      qc.invalidateQueries({ queryKey: queryKeys.pipelinePlacement(name) }),
      qc.invalidateQueries({ queryKey: queryKeys.pipelineVersions(name) }),
      qc.invalidateQueries({ queryKey: queryKeys.daemonStatus }),
      qc.invalidateQueries({ queryKey: queryKeys.runs({ pipeline: name, limit: 100 }) }),
      qc.invalidateQueries({ queryKey: ['pipeline-operations', name] }),
      qc.invalidateQueries({ queryKey: queryKeys.pipelineAlerts(name) }),
      qc.invalidateQueries({ queryKey: queryKeys.pipelineAlertHistory(name) }),
    ])
  }, [qc, name])

  const fetchVersionYaml = useCallback(
    async (version: number): Promise<string> => {
      const key = `${name}:${version}`
      const cached = versionYamlCacheRef.current.get(key)
      if (cached !== undefined) return cached
      const yaml = await api.pipelines.versionYaml(name, version)
      versionYamlCacheRef.current.set(key, yaml)
      return yaml
    },
    [name],
  )

  // Lifecycle handlers
  const handleStart = async () => {
    setActionBusy('start')
    try {
      const res = await api.pipelines.start(name)
      const fb = pipelineStartFeedback(name, res)
      toast(fb.message, fb.tone)
      await refreshAll()
    } catch (err) {
      toast(err instanceof Error ? err.message : 'Start failed', 'error')
    } finally {
      setActionBusy(null)
    }
  }

  const handleRunNow = async () => {
    setActionBusy('run')
    try {
      const res = await api.pipelines.run(name)
      if (res?.operation_id) {
        setTriggerReceipt({ operationId: String(res.operation_id), status: res.status })
        toast(`Run triggered — receipt ${String(res.operation_id).slice(0, 8)}`, 'info')
      } else {
        toast(`Triggered ${name}`, 'info')
      }
      await refreshAll()
      if (res?.run_id) {
        const token = ++runMonitorTokenRef.current
        void monitorTriggeredRun(res.run_id, {
          isActive: () => mountedRef.current && runMonitorTokenRef.current === token,
        })
          .then((run) => {
            if (!mountedRef.current || runMonitorTokenRef.current !== token) return
            void refreshAll()
            const fb = runOutcomeToast(run, { name })
            if (fb) toast(fb.message, fb.tone)
          })
          .catch((err) => {
            if (mountedRef.current) {
              toast(`Run monitor error: ${err instanceof Error ? err.message : String(err)}`, 'error')
            }
          })
      }
    } catch (err) {
      toast(err instanceof Error ? err.message : 'Run trigger failed', 'error')
    } finally {
      setActionBusy(null)
    }
  }

  const handleTestConnectors = async () => {
    setActionBusy('test')
    try {
      const full = await api.pipelines.get(name, { revealSecrets: true })
      const yaml = full.yaml || full.raw || ''
      if (!yaml) {
        toast('Pipeline YAML not available', 'error')
        return
      }
      const result = await api.connectors.testPipeline(yaml)
      const lines: string[] = []
      const fmtItem = (label: string, r: { ok?: boolean; detail?: string; error?: string; latency_ms?: number | null }) => {
        const ok = r.ok
        const msg = ok ? (r.detail || 'OK') : (r.error || 'failed')
        const lat = r.latency_ms != null ? ` (${r.latency_ms}ms)` : ''
        return `${ok ? '✓' : '✗'} ${label}: ${msg}${lat}`
      }
      if (result.source) lines.push(fmtItem(`source (${result.source.type || 'source'})`, result.source))
      for (const s of result.sinks || []) {
        lines.push(fmtItem(`sink (${s.type || 'sink'})`, s))
      }
      if (result.error) lines.push(`Error: ${result.error}`)
      const allOk = !result.error && result.source?.ok !== false && (result.sinks || []).every((s) => s.ok !== false)
      toast(lines.join(' · ') || 'No connectors found', allOk ? 'success' : 'error')
    } catch (err) {
      toast(`Test connectors error: ${err instanceof Error ? err.message : String(err)}`, 'error')
    } finally {
      setActionBusy(null)
    }
  }

  const handleDownloadYaml = async () => {
    try {
      const yaml =
        pipeline?.yaml ||
        pipeline?.raw ||
        (await api.pipelines.download(name).then((p) => p.yaml || p.raw || JSON.stringify(p, null, 2)))
      const blob = new Blob([yaml || ''], { type: 'text/yaml;charset=utf-8' })
      triggerBrowserDownload(blob, `${name}.yaml`)
    } catch (err) {
      toast(err instanceof Error ? err.message : 'Download failed', 'error')
    }
  }

  const handleConfirmAction = async () => {
    if (!confirmState) return
    setActionBusy(confirmState.kind)
    try {
      if (confirmState.kind === 'stop') {
        await api.pipelines.stop(name)
        toast(`Stopped ${name}`, 'success')
        setConfirmState(null)
        await refreshAll()
      } else if (confirmState.kind === 'restart') {
        await api.pipelines.restart(name)
        toast(`Restarting ${name}`, 'info')
        setConfirmState(null)
        await refreshAll()
      } else if (confirmState.kind === 'delete') {
        await api.pipelines.delete(name)
        toast(`Deleted pipeline ${name}`, 'success')
        setConfirmState(null)
        await qc.invalidateQueries({ queryKey: queryKeys.pipelines })
        navigate('/pipelines')
      } else if (confirmState.kind === 'rollback') {
        await api.pipelines.rollback(name, confirmState.version)
        toast(`Rolled back ${name} to v${confirmState.version}`, 'success')
        setConfirmState(null)
        versionYamlCacheRef.current.clear()
        await refreshAll()
      } else if (confirmState.kind === 'delete-alert') {
        await api.pipelines.deleteAlert(name, confirmState.index)
        toast(`Deleted alert rule ${confirmState.label}`, 'success')
        setConfirmState(null)
        await qc.invalidateQueries({ queryKey: queryKeys.pipelineAlerts(name) })
      }
    } catch (err) {
      toast(err instanceof Error ? err.message : 'Action failed', 'error')
    } finally {
      setActionBusy(null)
    }
  }

  // Version handlers
  const handleViewVersion = async (version: number) => {
    try {
      const yaml = await fetchVersionYaml(version)
      setViewVersion({ version, yaml })
    } catch (err) {
      toast(err instanceof Error ? err.message : 'Could not load version YAML', 'error')
    }
  }

  const handleOpenCompare = async (version: number) => {
    const activeV = versions.find((v) => v.is_active)?.version
    const otherV =
      (activeV && activeV !== version ? activeV : versions.find((v) => v.version !== version)?.version) ??
      version
    setCompareState({
      leftVersion: version,
      rightVersion: otherV,
      leftYaml: '',
      rightYaml: '',
      loading: true,
    })
    try {
      const [leftYaml, rightYaml] = await Promise.all([
        fetchVersionYaml(version),
        fetchVersionYaml(otherV),
      ])
      setCompareState({ leftVersion: version, rightVersion: otherV, leftYaml, rightYaml, loading: false })
    } catch (err) {
      toast(err instanceof Error ? err.message : 'Could not load version diff', 'error')
      setCompareState(null)
    }
  }

  const handleUpdateCompare = async (leftVersion: number, rightVersion: number) => {
    setCompareState((prev) =>
      prev ? { ...prev, leftVersion, rightVersion, loading: true } : null,
    )
    let updated = false
    try {
      const [leftYaml, rightYaml] = await Promise.all([
        fetchVersionYaml(leftVersion),
        fetchVersionYaml(rightVersion),
      ])
      setCompareState({ leftVersion, rightVersion, leftYaml, rightYaml, loading: false })
      updated = true
    } catch (err) {
      toast(err instanceof Error ? err.message : 'Could not load version diff', 'error')
    } finally {
      if (!updated) {
        setCompareState((prev) => (prev ? { ...prev, loading: false } : null))
      }
    }
  }

  // Alert modal handlers
  const openAddAlert = () => {
    setAlertModal({
      index: null,
      name: '',
      condition: '',
      action: 'webhook',
      webhook_url: '',
      email_to: '',
      subject: '',
      cooldown_seconds: '300',
      cron: '',
      timezone: '',
    })
  }

  const openEditAlert = (rule: AlertRule, index: number) => {
    setAlertModal({
      index,
      name: rule.name || '',
      condition: rule.condition || '',
      action: rule.action || 'webhook',
      webhook_url: rule.webhook_url || '',
      email_to: rule.email_to || '',
      subject: rule.subject || '',
      cooldown_seconds: String(rule.cooldown_seconds ?? 300),
      cron: rule.cron || '',
      timezone: rule.timezone || '',
    })
  }

  const handleSaveAlert = async () => {
    if (!alertModal) return
    const condition = alertModal.condition.trim()
    if (!condition) {
      toast('Condition is required', 'error')
      return
    }
    const parsedCooldown = Number.parseInt(alertModal.cooldown_seconds, 10)
    const payload: AlertRulePayload = {
      name: alertModal.name.trim() || null,
      condition,
      action: alertModal.action,
      webhook_url: alertModal.action === 'webhook' ? (alertModal.webhook_url.trim() || null) : null,
      email_to: alertModal.action === 'email' ? (alertModal.email_to.trim() || null) : null,
      subject: alertModal.action === 'email' ? (alertModal.subject.trim() || null) : null,
      cooldown_seconds: Number.isNaN(parsedCooldown) ? 300 : Math.max(0, parsedCooldown),
      cron: alertModal.cron.trim() || null,
      timezone: alertModal.timezone.trim() || null,
    }
    setAlertSaving(true)
    try {
      if (alertModal.index !== null) {
        await api.pipelines.updateAlert(name, alertModal.index, payload)
        toast('Alert rule updated', 'success')
      } else {
        await api.pipelines.createAlert(name, payload)
        toast('Alert rule added', 'success')
      }
      setAlertModal(null)
      await qc.invalidateQueries({ queryKey: queryKeys.pipelineAlerts(name) })
    } catch (err) {
      toast(err instanceof Error ? err.message : 'Failed to save alert rule', 'error')
    } finally {
      setAlertSaving(false)
    }
  }

  if (pipelineQuery.isError) {
    const is404 = pipelineQuery.error instanceof ApiError && pipelineQuery.error.status === 404
    return (
      <div style={{ display: 'flex', flexDirection: 'column', gap: 16 }}>
        <h1 style={{ margin: 0, fontSize: 22, fontWeight: 700 }}>Pipeline Detail</h1>
        <EmptyState
          title={is404 ? `Pipeline "${name}" not found` : 'Could not load pipeline'}
          description={
            is404
              ? 'This pipeline may have been deleted or renamed.'
              : (pipelineQuery.error instanceof Error ? pipelineQuery.error.message : 'Unexpected error')
          }
          action={
            <Link to="/pipelines" className="tui-btn tui-btn-sm">
              <ArrowLeft size={14} /> Back to Pipelines
            </Link>
          }
        />
      </div>
    )
  }

  const isRunning = pipeline?.status === 'running'
  const isActive = isRunning || pipeline?.status === 'scheduled'
  const isTransition = isPipelineTransition(pipeline?.status)
  const isQueued = pipeline?.status === 'queued'
  const isManual = pipeline?.schedule_type === 'manual'
  const isStream = pipeline?.schedule_type === 'stream'
  const activeVersion = versions.find((v) => v.is_active) || versions[0] || null
  const transformsList = Array.isArray(pipeline?.transforms)
    ? pipeline.transforms.map((t) => (typeof t === 'string' ? t : t?.type || '')).filter(Boolean)
    : []

  const confirmDialogConfig = (() => {
    if (!confirmState) return null
    if (confirmState.kind === 'stop') {
      return {
        title: 'Stop pipeline',
        description: `Stop "${name}"? Active execution stops and queued manual runs are cancelled until you start it again.`,
        confirmLabel: 'Stop',
      }
    }
    if (confirmState.kind === 'restart') {
      return {
        title: 'Restart pipeline',
        description: `Restart "${name}"? Active execution stops and the pipeline is immediately rescheduled.`,
        confirmLabel: 'Restart',
      }
    }
    if (confirmState.kind === 'delete') {
      return {
        title: 'Delete pipeline',
        description: `Permanently delete pipeline "${name}"? Active execution stops and the configuration is removed.`,
        confirmLabel: 'Delete',
      }
    }
    if (confirmState.kind === 'rollback') {
      return {
        title: 'Rollback pipeline',
        description: `Rollback "${name}" to version v${confirmState.version}? If active, it stops and restarts on the restored configuration.`,
        confirmLabel: 'Rollback',
      }
    }
    return {
      title: 'Delete alert rule',
      description: `Delete alert rule "${confirmState.label}" from "${name}"?`,
      confirmLabel: 'Delete',
    }
  })()

  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 18 }} data-testid="pipeline-detail-page">
      {/* Hero & Dynamic Toolbar */}
      <div
        style={{
          display: 'flex',
          alignItems: 'flex-start',
          justifyContent: 'space-between',
          gap: 14,
          flexWrap: 'wrap',
        }}
      >
        <div style={{ display: 'flex', flexDirection: 'column', gap: 6 }}>
          <Link
            to="/pipelines"
            style={{
              display: 'inline-flex',
              alignItems: 'center',
              gap: 4,
              fontSize: 13,
              color: 'var(--accent)',
              textDecoration: 'none',
            }}
            data-testid="detail-back-link"
          >
            <ArrowLeft size={14} /> Back to Pipelines
          </Link>
          <div style={{ display: 'flex', alignItems: 'center', gap: 10, flexWrap: 'wrap' }}>
            <h1 style={{ margin: 0, fontSize: 22, fontWeight: 700 }} data-testid="detail-title">
              {pipeline?.name || name}
            </h1>
            {pipeline && <StatusBadge status={pipeline.status} data-testid="detail-status-badge" />}
            {pipeline?.schedule_type && <StatusBadge status={pipeline.schedule_type} />}
            {pipeline?.enabled === false && <StatusBadge status="disabled" tone="neutral" />}
          </div>
          <div style={{ fontSize: 12, color: 'var(--muted)', display: 'flex', gap: 8, flexWrap: 'wrap' }}>
            {activeVersion?.created_at ? (
              <span>
                Updated {fmtUtcTimestamp(activeVersion.created_at)} ({fmtRelTime(activeVersion.created_at)})
              </span>
            ) : pipeline?.registered_at ? (
              <span>Registered {fmtUtcTimestamp(pipeline.registered_at)}</span>
            ) : null}
            <span>·</span>
            <span>{pipeline?.last_run ? `Last run ${fmtRelTime(pipeline.last_run)}` : 'No completed runs yet'}</span>
          </div>
        </div>

        {/* Dynamic Toolbar — NO deprecated Pause/Resume buttons */}
        <div style={{ display: 'flex', alignItems: 'center', gap: 6, flexWrap: 'wrap' }} data-testid="detail-toolbar">
          {canOperate && (
            <>
              {isQueued && isManual ? (
                <button type="button" className="tui-btn tui-btn-sm" disabled data-testid="detail-primary-action-btn">
                  <Hourglass size={14} /> Queued…
                </button>
              ) : isTransition ? (
                <button type="button" className="tui-btn tui-btn-sm" disabled data-testid="detail-primary-action-btn">
                  <Hourglass size={14} /> {pipeline?.status === 'draining' ? 'Draining…' : 'Stopping…'}
                </button>
              ) : isManual && !isActive ? (
                <button
                  type="button"
                  className="tui-btn tui-btn-sm tui-btn-primary"
                  disabled={actionBusy !== null || isStandby}
                  title={isStandby ? standbyReason : undefined}
                  onClick={() => void handleRunNow()}
                  data-testid="detail-run-now-btn"
                >
                  <Zap size={14} /> Run Now
                </button>
              ) : isActive ? (
                <button
                  type="button"
                  className="tui-btn tui-btn-sm tui-btn-danger"
                  disabled={actionBusy !== null || isStandby}
                  title={isStandby ? standbyReason : undefined}
                  onClick={() => setConfirmState({ kind: 'stop' })}
                  data-testid="detail-stop-btn"
                >
                  <Square size={14} /> Stop
                </button>
              ) : (
                <button
                  type="button"
                  className="tui-btn tui-btn-sm tui-btn-primary"
                  disabled={actionBusy !== null || isStandby}
                  title={isStandby ? standbyReason : undefined}
                  onClick={() => void handleStart()}
                  data-testid="detail-start-btn"
                >
                  <Play size={14} /> Start
                </button>
              )}

              {!isStream && !isManual && (
                <button
                  type="button"
                  className="tui-btn tui-btn-sm"
                  disabled={actionBusy !== null || isStandby || isRunning || isTransition || isQueued}
                  title={isStandby ? standbyReason : undefined}
                  onClick={() => void handleRunNow()}
                  data-testid="detail-run-now-btn"
                >
                  <Zap size={14} /> {isQueued ? 'Queued…' : 'Run Now'}
                </button>
              )}

              <button
                type="button"
                className="tui-btn tui-btn-sm"
                disabled={actionBusy !== null || isStandby || isTransition}
                title={isStandby ? standbyReason : undefined}
                onClick={() => setConfirmState({ kind: 'restart' })}
                data-testid="detail-restart-btn"
              >
                <RotateCcw size={14} /> Restart
              </button>

              <button
                type="button"
                className="tui-btn tui-btn-sm"
                disabled={actionBusy !== null}
                onClick={() => void handleTestConnectors()}
                data-testid="detail-test-connectors-btn"
              >
                <Plug size={14} /> Test Connectors
              </button>
            </>
          )}

          {canAdmin && (
            <button
              type="button"
              className="tui-btn tui-btn-sm"
              disabled={isStandby}
              title={isStandby ? standbyReason : undefined}
              onClick={() => navigate(`/editor/${encodeURIComponent(name)}?return=detail`)}
              data-testid="detail-edit-btn"
            >
              <Pencil size={14} /> Edit
            </button>
          )}

          <button
            type="button"
            className="tui-btn tui-btn-sm"
            onClick={() => void handleDownloadYaml()}
            data-testid="detail-download-yaml-btn"
          >
            <Download size={14} /> Download YAML
          </button>

          <button
            type="button"
            className="tui-btn tui-btn-sm"
            onClick={() => setLogsOpen(true)}
            data-testid="detail-live-logs-btn"
          >
            <Terminal size={14} /> Live Logs
          </button>

          <button
            type="button"
            className="tui-btn tui-btn-sm"
            onClick={() => void refreshAll()}
            aria-label="Refresh pipeline details"
            title="Refresh pipeline details"
            data-testid="detail-refresh-btn"
          >
            <RefreshCw size={14} />
          </button>

          {canAdmin && (
            <>
              <span
                aria-hidden="true"
                style={{ width: 1, height: 22, backgroundColor: 'var(--border)', margin: '0 4px' }}
              />
              <button
                type="button"
                className="tui-btn tui-btn-sm tui-btn-danger"
                disabled={actionBusy !== null || isStandby}
                onClick={() => setConfirmState({ kind: 'delete' })}
                title={isStandby ? standbyReason : undefined}
                data-testid="detail-delete-btn"
              >
                <Trash2 size={14} /> Delete
              </button>
            </>
          )}
        </div>
      </div>

      {/* Banners: Queued / Stopping / Draining / 202 Receipt */}
      {pipeline?.status === 'queued' && pipeline.queued_run?.requested_at && (
        <div
          role="status"
          data-testid="detail-queued-banner"
          style={{
            display: 'flex',
            alignItems: 'center',
            gap: 10,
            padding: '10px 14px',
            borderRadius: 'var(--tui-radius-md)',
            backgroundColor: 'var(--warning-bg)',
            border: '1px solid var(--warning-border)',
            color: 'var(--warning)',
            fontSize: 13,
            fontWeight: 500,
          }}
        >
          <Hourglass size={16} aria-hidden="true" />
          <span>
            Queued at {fmtUtcTimestamp(pipeline.queued_run.requested_at)} — expires{' '}
            {fmtUtcTimestamp(pipeline.queued_run.expires_at)}
          </span>
        </div>
      )}

      {isTransition && (
        <div
          role="status"
          data-testid="detail-transition-banner"
          style={{
            display: 'flex',
            alignItems: 'center',
            gap: 10,
            padding: '10px 14px',
            borderRadius: 'var(--tui-radius-md)',
            backgroundColor: 'var(--warning-bg)',
            border: '1px solid var(--warning-border)',
            color: 'var(--warning)',
            fontSize: 13,
            fontWeight: 500,
          }}
        >
          <Hourglass size={16} aria-hidden="true" />
          <span>
            {pipeline?.status === 'draining'
              ? 'Draining — finishing in-flight runs before stopping'
              : 'Stopping — waiting for in-flight work to finish'}
          </span>
        </div>
      )}

      {triggerReceipt && (
        <div
          role="status"
          data-testid="detail-receipt-banner"
          style={{
            display: 'flex',
            alignItems: 'center',
            justifyContent: 'space-between',
            gap: 12,
            flexWrap: 'wrap',
            padding: '10px 14px',
            borderRadius: 'var(--tui-radius-md)',
            backgroundColor: 'var(--info-bg)',
            border: '1px solid var(--info-border)',
            color: 'var(--info)',
            fontSize: 13,
            fontWeight: 500,
          }}
        >
          <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
            <Receipt size={16} aria-hidden="true" />
            <span>
              Manual run triggered — receipt{' '}
              <span className="mono" data-testid="detail-receipt-op-id">
                {triggerReceipt.operationId.slice(0, 8)}
              </span>
            </span>
          </div>
          <Link
            to={`/pipelines/${encodeURIComponent(name)}?tab=operations`}
            style={{ color: 'var(--info)', fontWeight: 600, textDecoration: 'underline' }}
            data-testid="detail-receipt-ops-link"
          >
            View operations
          </Link>
        </div>
      )}

      {/* 6 Overview Cards */}
      <section aria-label="Pipeline overview">
        <h2 className="sr-only">Overview</h2>
        <div
          style={{
            display: 'grid',
            gridTemplateColumns: 'repeat(auto-fit, minmax(180px, 1fr))',
            gap: 12,
          }}
        >
          <div className="tui-card" style={{ padding: '12px 14px' }}>
            <div style={{ fontSize: 12, color: 'var(--muted)', marginBottom: 4 }}>Source</div>
            <div className="mono" style={{ fontSize: 14, fontWeight: 600 }}>
              {pipeline?.source?.type || '—'}
            </div>
          </div>
          <div className="tui-card" style={{ padding: '12px 14px' }}>
            <div style={{ fontSize: 12, color: 'var(--muted)', marginBottom: 4 }}>Sinks</div>
            <div className="mono" style={{ fontSize: 14, fontWeight: 600 }}>
              {Array.isArray(pipeline?.sinks) && pipeline.sinks.length > 0
                ? pipeline.sinks.map((s) => s.type || 'sink').join(', ')
                : '—'}
            </div>
          </div>
          <div className="tui-card" style={{ padding: '12px 14px' }}>
            <div style={{ fontSize: 12, color: 'var(--muted)', marginBottom: 4 }}>Schedule</div>
            <div style={{ fontSize: 14, fontWeight: 600 }}>{pipeline ? formatScheduleLabel(pipeline) : '—'}</div>
            {nextRunIso && (
              <div style={{ fontSize: 12, color: 'var(--muted)', marginTop: 4 }} data-testid="detail-next-run">
                Next run {fmtUtcTimestamp(nextRunIso)} ({fmtRelTime(nextRunIso)})
              </div>
            )}
          </div>
          <div className="tui-card" style={{ padding: '12px 14px' }}>
            <div style={{ fontSize: 12, color: 'var(--muted)', marginBottom: 4 }}>Serializer</div>
            <div className="mono" style={{ fontSize: 14, fontWeight: 600 }}>
              {pipeline?.serializer_in || '—'}
            </div>
          </div>
          <div className="tui-card" style={{ padding: '12px 14px' }}>
            <div style={{ fontSize: 12, color: 'var(--muted)', marginBottom: 4 }}>Transforms</div>
            <div style={{ fontSize: 13, fontWeight: 600, display: 'flex', flexWrap: 'wrap', gap: 4, alignItems: 'center' }}>
              {transformsList.length === 0 ? (
                <span>—</span>
              ) : (
                <>
                  {transformsList.slice(0, 3).map((t, idx) => (
                    <span key={`${t}-${idx}`} style={{ display: 'inline-flex', alignItems: 'center', gap: 4 }}>
                      {idx > 0 && <span style={{ color: 'var(--muted)' }}>→</span>}
                      <span className="mono">{t}</span>
                    </span>
                  ))}
                  {transformsList.length > 3 && (
                    <span style={{ fontSize: 12, color: 'var(--muted)' }}>+{transformsList.length - 3} more</span>
                  )}
                </>
              )}
            </div>
          </div>
          <div className="tui-card" style={{ padding: '12px 14px' }}>
            <div style={{ fontSize: 12, color: 'var(--muted)', marginBottom: 4 }}>Error Policy</div>
            <div className="mono" style={{ fontSize: 14, fontWeight: 600 }}>
              {pipeline?.on_error === 'dlq' && pipeline?.dlq ? 'dlq (configured)' : (pipeline?.on_error || 'continue')}
            </div>
          </div>
        </div>
      </section>

      {/* Broadcast Placement Card (hidden gracefully on 404) */}
      {placement && (
        <section className="tui-card" style={{ padding: 16 }} data-testid="detail-placement-card">
          <div
            style={{
              display: 'flex',
              alignItems: 'center',
              justifyContent: 'space-between',
              gap: 10,
              marginBottom: 12,
              flexWrap: 'wrap',
            }}
          >
            <h2 style={{ margin: 0, fontSize: 15, fontWeight: 600, display: 'flex', alignItems: 'center', gap: 8 }}>
              <Activity size={16} aria-hidden="true" />
              Broadcast Placement
            </h2>
            <span className="tabular-nums" style={{ fontSize: 12, color: 'var(--muted)' }}>
              {placement.active_slots}/{placement.slot_count} active
            </span>
          </div>
          <div style={{ display: 'flex', gap: 12, flexWrap: 'wrap', alignItems: 'center', marginBottom: 12, fontSize: 12, color: 'var(--muted)' }}>
            <StatusBadge status={placement.status} />
            <span>Group: <span className="mono">{placement.placement_group_id || '—'}</span></span>
            <span>Started: {placement.started_at ? fmtRelTime(placement.started_at) : '—'}</span>
            <span className="tabular-nums">{fmtNum(Math.round(placement.records_out_per_sec || 0))} out/s</span>
            <span className="tabular-nums">{fmtNum(placement.error_count || 0)} errors</span>
          </div>
          <div className="tui-table-scroll">
            <table className="tui-table" aria-label="Cluster placement slots">
              <thead>
                <tr>
                  <th>Slot</th>
                  <th>Worker</th>
                  <th>Status</th>
                  <th>Run</th>
                  <th style={{ textAlign: 'right' }}>Out/s</th>
                  <th style={{ textAlign: 'right' }}>Restarts</th>
                </tr>
              </thead>
              <tbody>
                {(placement.slots || []).map((slot, idx) => (
                  <tr key={idx}>
                    <td className="mono">{slot.worker_index ?? '—'}</td>
                    <td>
                      {slot.worker_id ? (
                        <Link
                          to={`/cluster/nodes/${encodeURIComponent(slot.worker_id)}`}
                          style={{ color: 'var(--accent)', textDecoration: 'none' }}
                        >
                          {slot.worker_id}
                        </Link>
                      ) : (
                        <span>{slot.worker_url || '—'}</span>
                      )}
                    </td>
                    <td>
                      <StatusBadge status={slot.status || (slot.stats?.stale ? 'degraded' : 'running')} />
                    </td>
                    <td className="mono" style={{ fontSize: 12, color: 'var(--muted)' }}>
                      {slot.current_run_id || slot.run_id_prefix || '—'}
                    </td>
                    <td className="tabular-nums" style={{ textAlign: 'right' }}>
                      {fmtNum(Math.round(slot.stats?.records_out_per_sec || 0))}
                    </td>
                    <td className="tabular-nums" style={{ textAlign: 'right' }}>
                      {fmtNum(slot.restart_count || 0)}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </section>
      )}

      {/* 5 Tabs (Radix Tabs for automatic ARIA & arrow-key navigation — U16) */}
      <Tabs.Root value={activeTab} onValueChange={(v) => setActiveTab(v as DetailTab)}>
        <Tabs.List
          aria-label="Pipeline detail sections"
          className="tui-tab-list"
          style={{ marginBottom: 14 }}
        >
          {(
            [
              ['runs', 'Runs'],
              ['operations', 'Operations'],
              ['config', 'Config'],
              ['versions', 'Versions'],
              ['alerts', 'Alerts'],
            ] as Array<[DetailTab, string]>
          ).map(([tabKey, label]) => {
            const selected = activeTab === tabKey
            return (
              <Tabs.Trigger
                key={tabKey}
                value={tabKey}
                className={`tui-tab ${selected ? 'is-active' : ''}`}
                data-testid={`detail-tab-${tabKey}`}
              >
                {label}
              </Tabs.Trigger>
            )
          })}
        </Tabs.List>

        {/* TAB 1: Runs (12-col expandable table) */}
        <Tabs.Content value="runs">
          <section className="tui-card" style={{ padding: 16 }} data-testid="detail-panel-runs">
            <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', marginBottom: 12, gap: 10 }}>
              <h2 style={{ margin: 0, fontSize: 15, fontWeight: 600 }}>
                Run History <span style={{ fontSize: 12, color: 'var(--muted)', fontWeight: 500 }}>({runsQuery.data?.length ?? 0})</span>
              </h2>
              <Link
                to={`/runs?pipeline=${encodeURIComponent(name)}`}
                className="tui-btn tui-btn-sm"
                data-testid="detail-open-all-runs-link"
              >
                Open in Runs
              </Link>
            </div>
            <div className="tui-table-scroll">
              <table className="tui-table" data-testid="detail-runs-table" aria-label="Pipeline run history">
                <thead>
                  <tr>
                    <th style={{ width: 28 }} aria-label="Expand" />
                    <th>Run ID</th>
                    <th>Status</th>
                    <th>Started</th>
                    <th style={{ textAlign: 'right' }}>Duration</th>
                    <th style={{ textAlign: 'right' }}>In</th>
                    <th style={{ textAlign: 'right' }}>Out</th>
                    <th style={{ textAlign: 'right' }}>Skipped</th>
                    <th style={{ textAlign: 'right' }}>Failed</th>
                    <th style={{ textAlign: 'right' }}>DLQ</th>
                    <th style={{ textAlign: 'right' }}>Volume</th>
                    <th>Node</th>
                  </tr>
                </thead>
                <tbody>
                  {runsQuery.isLoading ? (
                    <tr>
                      <td colSpan={12} style={{ padding: 20, textAlign: 'center', color: 'var(--muted)' }}>
                        Loading run history…
                      </td>
                    </tr>
                  ) : !runsQuery.data?.length ? (
                    <tr>
                      <td colSpan={12} style={{ padding: 20, textAlign: 'center', color: 'var(--muted)' }}>
                        No runs recorded yet.
                      </td>
                    </tr>
                  ) : (
                    runsQuery.data.map((run) => {
                      const expanded = expandedRuns.has(run.run_id)
                      const outcome = run.outcome || run.status
                      return (
                        <Fragment key={run.run_id}>
                          <tr style={{ borderBottom: '1px solid var(--border)' }}>
                            <td style={{ padding: '8px 6px' }}>
                              <button
                                type="button"
                                className="tui-btn tui-btn-ghost tui-btn-sm"
                                aria-label={expanded ? 'Collapse run details' : 'Expand run details'}
                                aria-expanded={expanded}
                                onClick={() =>
                                  setExpandedRuns((prev) => {
                                    const next = new Set(prev)
                                    if (next.has(run.run_id)) next.delete(run.run_id)
                                    else next.add(run.run_id)
                                    return next
                                  })
                                }
                              >
                                {expanded ? <ChevronDown size={14} /> : <ChevronRight size={14} />}
                              </button>
                            </td>
                            <td className="mono" style={{ fontSize: 12 }}>
                              <Link
                                to={`/runs/${encodeURIComponent(run.run_id)}?pipeline=${encodeURIComponent(name)}`}
                                title={run.run_id}
                                style={{ color: 'var(--accent)', textDecoration: 'none' }}
                              >
                                {run.run_id.slice(0, 12)}
                              </Link>
                            </td>
                            <td>
                              <StatusBadge status={outcome} />
                            </td>
                            <td className="tabular-nums" style={{ fontSize: 12, color: 'var(--muted)' }}>
                              {fmtRelTime(run.started_at)}
                            </td>
                            <td className="tabular-nums" style={{ textAlign: 'right', fontSize: 12 }}>
                              {fmtDuration(run.started_at, run.finished_at)}
                            </td>
                            <td className="tabular-nums" style={{ textAlign: 'right' }}>{fmtNum(run.records_in)}</td>
                            <td className="tabular-nums" style={{ textAlign: 'right' }}>{fmtNum(run.records_out)}</td>
                            <td className="tabular-nums" style={{ textAlign: 'right' }}>{fmtNum(run.records_skipped)}</td>
                            <td className="tabular-nums" style={{ textAlign: 'right' }}>{fmtNum(run.records_failed ?? 0)}</td>
                            <td className="tabular-nums" style={{ textAlign: 'right' }}>{fmtNum(run.dlq_count)}</td>
                            <td className="tabular-nums" style={{ textAlign: 'right', fontSize: 12 }}>
                              {fmtBytes((run.bytes_in || 0) + (run.bytes_out || 0))}
                            </td>
                            <td className="mono" style={{ fontSize: 12, color: 'var(--muted)' }}>
                              {run.node || '—'}
                            </td>
                          </tr>
                          {expanded && (
                            <tr style={{ backgroundColor: 'var(--bg-2)', borderBottom: '1px solid var(--border)' }}>
                              <td colSpan={12} style={{ padding: '10px 14px', fontSize: 12 }}>
                                <div style={{ display: 'flex', flexDirection: 'column', gap: 6 }}>
                                  <div>
                                    <strong>Full Run ID:</strong> <span className="mono">{run.run_id}</span>
                                  </div>
                                  {run.error && (
                                    <div style={{ color: 'var(--danger)' }}>
                                      <strong>Error:</strong> {run.error}
                                    </div>
                                  )}
                                  {Array.isArray(run.errors) && run.errors.length > 0 && (
                                    <div>
                                      <strong>Messages ({run.errors.length}):</strong> {run.errors.slice(0, 3).join(' · ')}
                                    </div>
                                  )}
                                </div>
                              </td>
                            </tr>
                          )}
                        </Fragment>
                      )
                    })
                  )}
                </tbody>
              </table>
            </div>
          </section>
        </Tabs.Content>

        {/* TAB 2: Operations (5-col table with state & op_kind SQL filters) */}
        <Tabs.Content value="operations">
          <section className="tui-card" style={{ padding: 16 }} data-testid="detail-panel-operations">
            <div
              style={{
                display: 'flex',
                alignItems: 'center',
                justifyContent: 'space-between',
                gap: 10,
                marginBottom: 12,
                flexWrap: 'wrap',
              }}
            >
              <h2 style={{ margin: 0, fontSize: 15, fontWeight: 600 }}>
                Lifecycle Operations{' '}
                <span style={{ fontSize: 12, color: 'var(--muted)', fontWeight: 500 }}>
                  ({operationsQuery.data?.length ?? 0})
                </span>
              </h2>
              <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap', alignItems: 'center' }}>
                <label style={{ display: 'flex', alignItems: 'center', gap: 6, fontSize: 12, color: 'var(--muted)' }}>
                  State
                  <select
                    className="tui-select"
                    value={opStateFilter}
                    onChange={(e) => setOpStateFilter(e.target.value)}
                    aria-label="Filter operation state"
                    data-testid="ops-state-filter"
                  >
                    {OP_STATES.map((s) => (
                      <option key={s || 'all'} value={s}>
                        {s || 'All states'}
                      </option>
                    ))}
                  </select>
                </label>
                <label style={{ display: 'flex', alignItems: 'center', gap: 6, fontSize: 12, color: 'var(--muted)' }}>
                  Kind
                  <select
                    className="tui-select"
                    value={opKindFilter}
                    onChange={(e) => setOpKindFilter(e.target.value)}
                    aria-label="Filter operation kind"
                    data-testid="ops-kind-filter"
                  >
                    {OP_KINDS.map((k) => (
                      <option key={k || 'all'} value={k}>
                        {k ? k.replace(/_/g, ' ') : 'All kinds'}
                      </option>
                    ))}
                  </select>
                </label>
                <button
                  type="button"
                  className="tui-btn tui-btn-sm"
                  onClick={() => void operationsQuery.refetch()}
                  aria-label="Refresh operations"
                >
                  <RefreshCw size={14} />
                </button>
              </div>
            </div>

            <div className="tui-table-scroll">
              <table className="tui-table" data-testid="detail-operations-table" aria-label="Lifecycle operations">
                <thead>
                  <tr>
                    <th>Time</th>
                    <th>Kind</th>
                    <th>State</th>
                    <th>Receipt</th>
                    <th>Detail</th>
                  </tr>
                </thead>
                <tbody>
                  {operationsQuery.isLoading ? (
                    <tr>
                      <td colSpan={5} style={{ padding: 20, textAlign: 'center', color: 'var(--muted)' }}>
                        Loading lifecycle operations…
                      </td>
                    </tr>
                  ) : !operationsQuery.data?.length ? (
                    <tr>
                      <td colSpan={5} style={{ padding: 20, textAlign: 'center', color: 'var(--muted)' }}>
                        No lifecycle operations recorded.
                      </td>
                    </tr>
                  ) : (
                    operationsQuery.data.map((op) => (
                      <tr key={op.operation_id} style={{ borderBottom: '1px solid var(--border)' }} data-testid="operation-row">
                        <td style={{ padding: '8px 10px', fontSize: 12, color: 'var(--muted)' }}>
                          <div>{fmtRelTime(op.created_at)}</div>
                          <div>Updated {fmtRelTime(op.updated_at)}</div>
                        </td>
                        <td style={{ padding: '8px 10px' }}>
                          <span className="tui-badge tui-badge-neutral">{(op.op_kind || '—').replace(/_/g, ' ')}</span>
                        </td>
                        <td style={{ padding: '8px 10px' }}>
                          <StatusBadge status={op.state} />
                        </td>
                        <td className="mono" style={{ padding: '8px 10px', fontSize: 12, color: 'var(--muted)' }} title={op.operation_id}>
                          {String(op.operation_id || '').slice(0, 8) || '—'}
                        </td>
                        <td style={{ padding: '8px 10px', color: 'var(--muted)' }}>{op.detail || '—'}</td>
                      </tr>
                    ))
                  )}
                </tbody>
              </table>
            </div>
          </section>
        </Tabs.Content>

        {/* TAB 3: Config (read-only CM6 YamlEditor with masked YAML) */}
        <Tabs.Content value="config">
          <section className="tui-card" style={{ padding: 16 }} data-testid="detail-panel-config">
            <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', marginBottom: 12, gap: 10 }}>
              <h2 style={{ margin: 0, fontSize: 15, fontWeight: 600 }}>Configuration (Secret-Masked YAML)</h2>
              <div style={{ display: 'flex', gap: 8 }}>
                <button
                  type="button"
                  className="tui-btn tui-btn-sm"
                  onClick={async () => {
                    const text = pipeline?.yaml || pipeline?.raw || ''
                    try {
                      await navigator.clipboard.writeText(text)
                      toast('YAML copied', 'success')
                    } catch {
                      toast('Copy failed', 'error')
                    }
                  }}
                >
                  <Copy size={14} /> Copy
                </button>
                <button type="button" className="tui-btn tui-btn-sm" onClick={() => void handleDownloadYaml()}>
                  <Download size={14} /> Download
                </button>
              </div>
            </div>
            <YamlEditor
              value={pipeline?.yaml || pipeline?.raw || '# No YAML available'}
              readOnly
              minHeight={360}
              ariaLabel={`Masked YAML configuration for ${name}`}
              testId="detail-config-editor"
            />
          </section>
        </Tabs.Content>

        {/* TAB 4: Versions (list + View + Compare Myers diff + confirmed Rollback) */}
        <Tabs.Content value="versions">
          <section className="tui-card" style={{ padding: 16 }} data-testid="detail-panel-versions">
            <h2 style={{ margin: '0 0 12px', fontSize: 15, fontWeight: 600 }}>
              Saved Versions{' '}
              <span style={{ fontSize: 12, color: 'var(--muted)', fontWeight: 500 }}>({versions.length})</span>
            </h2>
            <div className="tui-table-scroll">
              <table className="tui-table" data-testid="detail-versions-table" aria-label="Saved versions">
                <thead>
                  <tr>
                    <th>Version</th>
                    <th>Saved</th>
                    <th style={{ textAlign: 'right' }}>Actions</th>
                  </tr>
                </thead>
                <tbody>
                  {versionsQuery.isLoading ? (
                    <tr>
                      <td colSpan={3} style={{ padding: 20, textAlign: 'center', color: 'var(--muted)' }}>
                        Loading versions…
                      </td>
                    </tr>
                  ) : versions.length === 0 ? (
                    <tr>
                      <td colSpan={3} style={{ padding: 20, textAlign: 'center', color: 'var(--muted)' }}>
                        No versions saved.
                      </td>
                    </tr>
                  ) : (
                    versions.map((v) => (
                      <tr key={v.version} style={{ borderBottom: '1px solid var(--border)' }} data-testid={`version-row-${v.version}`}>
                        <td style={{ padding: '8px 10px' }}>
                          <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
                            <span className="mono" style={{ fontWeight: 600 }}>v{v.version}</span>
                            {v.is_active && <StatusBadge status="active" label="current" />}
                          </div>
                        </td>
                        <td style={{ padding: '8px 10px', fontSize: 12, color: 'var(--muted)' }}>
                          <div>{fmtUtcTimestamp(v.created_at)}</div>
                          <div>{fmtRelTime(v.created_at)}</div>
                        </td>
                        <td style={{ padding: '8px 10px', textAlign: 'right' }}>
                          <div style={{ display: 'inline-flex', gap: 6, flexWrap: 'wrap', justifyContent: 'flex-end' }}>
                            <button
                              type="button"
                              className="tui-btn tui-btn-sm"
                              onClick={() => void handleViewVersion(v.version)}
                              data-testid={`version-view-btn-${v.version}`}
                            >
                              <Eye size={14} /> View
                            </button>
                            <button
                              type="button"
                              className="tui-btn tui-btn-sm"
                              onClick={() => void handleOpenCompare(v.version)}
                              data-testid={`version-compare-btn-${v.version}`}
                            >
                              <FileDiff size={14} /> Compare
                            </button>
                            {canAdmin && (
                              <button
                                type="button"
                                className="tui-btn tui-btn-sm tui-btn-danger"
                                disabled={Boolean(v.is_active) || isStandby}
                                title={isStandby ? standbyReason : undefined}
                                onClick={() => setConfirmState({ kind: 'rollback', version: v.version })}
                                data-testid={`version-rollback-btn-${v.version}`}
                              >
                                <RotateCcw size={14} /> Rollback
                              </button>
                            )}
                          </div>
                        </td>
                      </tr>
                    ))
                  )}
                </tbody>
              </table>
            </div>
          </section>
        </Tabs.Content>

        {/* TAB 5: Alerts CRUD + Alert Evaluation History */}
        <Tabs.Content value="alerts">
          <div style={{ display: 'flex', flexDirection: 'column', gap: 16 }} data-testid="detail-panel-alerts">
            <section className="tui-card" style={{ padding: 16 }}>
              <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', marginBottom: 12, gap: 10 }}>
                <h2 style={{ margin: 0, fontSize: 15, fontWeight: 600, display: 'flex', alignItems: 'center', gap: 8 }}>
                  <Bell size={16} aria-hidden="true" />
                  Alert Rules{' '}
                  <span style={{ fontSize: 12, color: 'var(--muted)', fontWeight: 500 }}>
                    ({alertsQuery.data?.length ?? 0})
                  </span>
                </h2>
                {canAdmin && (
                  <button
                    type="button"
                    className="tui-btn tui-btn-sm tui-btn-primary"
                    disabled={isStandby}
                    title={isStandby ? standbyReason : undefined}
                    onClick={openAddAlert}
                    data-testid="add-alert-btn"
                  >
                    <Plus size={14} /> Add Rule
                  </button>
                )}
              </div>
              <div className="tui-table-scroll">
                <table className="tui-table" data-testid="detail-alerts-table" aria-label="Alert rules">
                  <thead>
                    <tr>
                      <th>Name</th>
                      <th>Condition</th>
                      <th>Action</th>
                      <th style={{ textAlign: 'right' }}>Cooldown</th>
                      <th style={{ textAlign: 'right' }}>Actions</th>
                    </tr>
                  </thead>
                  <tbody>
                    {alertsQuery.isLoading ? (
                      <tr>
                        <td colSpan={5} style={{ padding: 20, textAlign: 'center', color: 'var(--muted)' }}>
                          Loading alert rules…
                        </td>
                      </tr>
                    ) : !alertsQuery.data?.length ? (
                      <tr>
                        <td colSpan={5} style={{ padding: 20, textAlign: 'center', color: 'var(--muted)' }}>
                          No alert rules defined.
                        </td>
                      </tr>
                    ) : (
                      alertsQuery.data.map((rule, idx) => (
                        <tr key={rule.index ?? idx} style={{ borderBottom: '1px solid var(--border)' }} data-testid={`alert-row-${idx}`}>
                          <td style={{ padding: '8px 10px', fontWeight: 600 }}>{rule.name || '—'}</td>
                          <td className="mono" style={{ padding: '8px 10px', fontSize: 12 }}>{rule.condition}</td>
                          <td style={{ padding: '8px 10px', color: 'var(--muted)' }}>
                            {rule.action === 'email'
                              ? `email → ${rule.email_to || '?'}`
                              : `webhook${rule.webhook_url ? ' ✓' : ''}`}
                          </td>
                          <td className="tabular-nums" style={{ textAlign: 'right', color: 'var(--muted)' }}>
                            {rule.cooldown_seconds ?? 300}s
                          </td>
                          <td style={{ padding: '8px 10px', textAlign: 'right' }}>
                            {canAdmin && (
                              <div style={{ display: 'inline-flex', gap: 6 }}>
                                <button
                                  type="button"
                                  className="tui-btn tui-btn-sm"
                                  disabled={isStandby}
                                  title={isStandby ? standbyReason : undefined}
                                  onClick={() => openEditAlert(rule, rule.index ?? idx)}
                                  data-testid={`alert-edit-btn-${idx}`}
                                >
                                  <Pencil size={14} /> Edit
                                </button>
                                <button
                                  type="button"
                                  className="tui-btn tui-btn-sm tui-btn-danger"
                                  disabled={isStandby}
                                  title={isStandby ? standbyReason : undefined}
                                  onClick={() =>
                                    setConfirmState({
                                      kind: 'delete-alert',
                                      index: rule.index ?? idx,
                                      label: rule.name || `rule #${idx}`,
                                    })
                                  }
                                  data-testid={`alert-delete-btn-${idx}`}
                                >
                                  <Trash2 size={14} /> Delete
                                </button>
                              </div>
                            )}
                          </td>
                        </tr>
                      ))
                    )}
                  </tbody>
                </table>
              </div>
            </section>

            {/* Alert Evaluation History Sub-panel (U17: filter, export, error state) */}
            {(() => {
              const allHistory = alertHistoryQuery.data || []
              const filteredHistory = allHistory.filter((ev) => {
                if (alertHistoryFilter === 'fired') return Boolean(ev.fired)
                if (alertHistoryFilter === 'matched') return Boolean(ev.matched)
                if (alertHistoryFilter === 'no_match') return !ev.matched
                return true
              })
              const exportHistoryJson = () => {
                if (filteredHistory.length === 0) return
                const blob = new Blob([JSON.stringify(filteredHistory, null, 2)], { type: 'application/json;charset=utf-8' })
                triggerBrowserDownload(blob, `${name}-alert-history.json`)
              }
              const exportHistoryCsv = () => {
                if (filteredHistory.length === 0) return
                const esc = (v: unknown) => {
                  const str = v == null ? '' : String(v)
                  const safe = /^[=+\-@\t\r]/.test(str) ? `'${str}` : str
                  return `"${safe.replace(/"/g, '""')}"`
                }
                const header = ['evaluated_at', 'rule_name', 'trigger_type', 'matched', 'fired', 'details']
                const lines = [
                  header.join(','),
                  ...filteredHistory.map((ev) =>
                    [ev.evaluated_at, ev.rule_name ?? '', ev.trigger_type ?? '', ev.matched, ev.fired, ev.details ? JSON.stringify(ev.details) : '']
                      .map(esc)
                      .join(','),
                  ),
                ]
                const blob = new Blob([lines.join('\n')], { type: 'text/csv;charset=utf-8' })
                triggerBrowserDownload(blob, `${name}-alert-history.csv`)
              }
              return (
                <section className="tui-card" style={{ padding: 16 }} data-testid="detail-alert-history-panel">
                  <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', marginBottom: 12, gap: 8, flexWrap: 'wrap' }}>
                    <h3 style={{ margin: 0, fontSize: 14, fontWeight: 600 }}>
                      Alert Evaluation History{' '}
                      <span style={{ fontSize: 12, color: 'var(--muted)', fontWeight: 500 }}>
                        ({filteredHistory.length}{alertHistoryFilter !== 'all' ? ` of ${allHistory.length}` : ''})
                      </span>
                    </h3>
                    <div style={{ display: 'flex', alignItems: 'center', gap: 6, flexWrap: 'wrap' }}>
                      <select
                        className="tui-select"
                        value={alertHistoryFilter}
                        onChange={(e) => setAlertHistoryFilter(e.target.value as 'all' | 'fired' | 'matched' | 'no_match')}
                        aria-label="Filter alert evaluation history"
                        data-testid="alert-history-filter"
                        style={{ minHeight: 30, padding: '2px 8px' }}
                      >
                        <option value="all">All evaluations</option>
                        <option value="fired">Fired only</option>
                        <option value="matched">Matched only</option>
                        <option value="no_match">No match only</option>
                      </select>
                      <button
                        type="button"
                        className="tui-btn tui-btn-sm"
                        disabled={filteredHistory.length === 0}
                        onClick={exportHistoryCsv}
                        data-testid="alert-history-export-csv"
                      >
                        <Download size={13} /> CSV
                      </button>
                      <button
                        type="button"
                        className="tui-btn tui-btn-sm"
                        disabled={filteredHistory.length === 0}
                        onClick={exportHistoryJson}
                        data-testid="alert-history-export-json"
                      >
                        <Download size={13} /> JSON
                      </button>
                      <button
                        type="button"
                        className="tui-btn tui-btn-sm"
                        onClick={() => void alertHistoryQuery.refetch()}
                        aria-label="Refresh alert evaluation history"
                      >
                        <RefreshCw size={14} />
                      </button>
                    </div>
                  </div>
                  {alertHistoryQuery.isError && (
                    <div
                      role="alert"
                      data-testid="alert-history-error"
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
                      <span>
                        {alertHistoryQuery.error instanceof Error
                          ? alertHistoryQuery.error.message
                          : 'Failed to load alert evaluation history.'}
                      </span>
                      <button type="button" className="tui-btn tui-btn-sm" onClick={() => void alertHistoryQuery.refetch()}>
                        Retry
                      </button>
                    </div>
                  )}
                  <div className="tui-table-scroll">
                    <table className="tui-table" data-testid="detail-alert-history-table" aria-label="Alert evaluation history">
                      <thead>
                        <tr>
                          <th>Evaluated</th>
                          <th>Rule</th>
                          <th>Trigger</th>
                          <th>Matched</th>
                          <th>Fired</th>
                          <th>Details</th>
                        </tr>
                      </thead>
                      <tbody>
                        {alertHistoryQuery.isLoading ? (
                          <tr>
                            <td colSpan={6} style={{ padding: 20, textAlign: 'center', color: 'var(--muted)' }}>
                              Loading evaluation history…
                            </td>
                          </tr>
                        ) : filteredHistory.length === 0 ? (
                          <tr>
                            <td colSpan={6} style={{ padding: 20, textAlign: 'center', color: 'var(--muted)' }}>
                              {allHistory.length === 0
                                ? 'No alert evaluations recorded yet.'
                                : 'No alert evaluations match the selected filter.'}
                            </td>
                          </tr>
                        ) : (
                          filteredHistory.map((ev) => (
                            <tr key={String(ev.id)} style={{ borderBottom: '1px solid var(--border)' }} data-testid="alert-history-row">
                              <td className="tabular-nums" style={{ padding: '8px 10px', fontSize: 12, color: 'var(--muted)' }}>
                                {fmtUtcTimestamp(ev.evaluated_at)}
                              </td>
                              <td style={{ padding: '8px 10px', fontWeight: 600 }}>{ev.rule_name || '—'}</td>
                              <td style={{ padding: '8px 10px', color: 'var(--muted)' }}>{ev.trigger_type || '—'}</td>
                              <td style={{ padding: '8px 10px' }}>
                                <StatusBadge
                                  status={ev.matched ? 'warning' : 'neutral'}
                                  label={ev.matched ? 'Matched' : 'No match'}
                                />
                              </td>
                              <td style={{ padding: '8px 10px' }}>
                                <StatusBadge
                                  status={ev.fired ? 'danger' : 'neutral'}
                                  label={ev.fired ? 'Fired' : 'Suppressed'}
                                />
                              </td>
                              <td className="mono" style={{ padding: '8px 10px', fontSize: 12, color: 'var(--muted)' }}>
                                {ev.details ? JSON.stringify(ev.details) : '—'}
                              </td>
                            </tr>
                          ))
                        )}
                      </tbody>
                    </table>
                  </div>
                </section>
              )
            })()}
          </div>
        </Tabs.Content>
      </Tabs.Root>

      {/* View Version Modal */}
      <Dialog.Root open={viewVersion !== null} onOpenChange={(o) => { if (!o) setViewVersion(null) }}>
        <Dialog.Portal>
          <Dialog.Overlay className="tui-overlay" />
          <Dialog.Content className="tui-dialog" style={{ maxWidth: 760, width: '92vw' }} data-testid="version-view-modal">
            <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: 12 }}>
              <div>
                <Dialog.Title style={{ margin: 0, fontSize: 16, fontWeight: 600 }}>
                  Version v{viewVersion?.version}
                </Dialog.Title>
                <Dialog.Description style={{ margin: '2px 0 0', fontSize: 12, color: 'var(--muted)' }}>
                  Secret-masked YAML snapshot
                </Dialog.Description>
              </div>
              <Dialog.Close asChild>
                <button type="button" className="tui-btn tui-btn-ghost tui-btn-sm" aria-label="Close">
                  <X size={16} />
                </button>
              </Dialog.Close>
            </div>
            {viewVersion && (
              <>
                <YamlEditor value={viewVersion.yaml} readOnly minHeight={300} testId="version-view-editor" />
                <div style={{ display: 'flex', justifyContent: 'flex-end', gap: 8, marginTop: 12 }}>
                  <button
                    type="button"
                    className="tui-btn tui-btn-sm"
                    onClick={async () => {
                      try {
                        await navigator.clipboard.writeText(viewVersion.yaml)
                        toast(`Version v${viewVersion.version} copied`, 'success')
                      } catch {
                        toast('Could not copy to clipboard', 'error')
                      }
                    }}
                  >
                    <Copy size={14} /> Copy
                  </button>
                  <button
                    type="button"
                    className="tui-btn tui-btn-sm"
                    onClick={() =>
                      triggerBrowserDownload(
                        new Blob([viewVersion.yaml], { type: 'text/yaml;charset=utf-8' }),
                        `${name}.v${viewVersion.version}.yaml`,
                      )
                    }
                  >
                    <Download size={14} /> Download
                  </button>
                </div>
              </>
            )}
          </Dialog.Content>
        </Dialog.Portal>
      </Dialog.Root>

      {/* Compare Versions Myers Diff Modal */}
      <Dialog.Root open={compareState !== null} onOpenChange={(o) => { if (!o) setCompareState(null) }}>
        <Dialog.Portal>
          <Dialog.Overlay className="tui-overlay" />
          <Dialog.Content className="tui-dialog" style={{ maxWidth: 960, width: '95vw' }} data-testid="version-compare-modal">
            <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: 12 }}>
              <div>
                <Dialog.Title style={{ margin: 0, fontSize: 16, fontWeight: 600 }}>
                  Compare Pipeline Versions
                </Dialog.Title>
                <Dialog.Description style={{ margin: '2px 0 0', fontSize: 12, color: 'var(--muted)' }}>
                  Synchronized side-by-side Myers diff
                </Dialog.Description>
              </div>
              <Dialog.Close asChild>
                <button type="button" className="tui-btn tui-btn-ghost tui-btn-sm" aria-label="Close">
                  <X size={16} />
                </button>
              </Dialog.Close>
            </div>
            {compareState && (
              <div style={{ display: 'flex', flexDirection: 'column', gap: 12 }}>
                <div style={{ display: 'flex', gap: 8, alignItems: 'center', flexWrap: 'wrap' }}>
                  <select
                    className="tui-select"
                    value={String(compareState.leftVersion)}
                    onChange={(e) => void handleUpdateCompare(Number(e.target.value), compareState.rightVersion)}
                    aria-label="Left version"
                    data-testid="diff-left-select"
                  >
                    {versions.map((v) => (
                      <option key={v.version} value={String(v.version)}>
                        {versionOptionLabel(v)}
                      </option>
                    ))}
                  </select>
                  <button
                    type="button"
                    className="tui-btn tui-btn-sm"
                    onClick={() => void handleUpdateCompare(compareState.rightVersion, compareState.leftVersion)}
                    aria-label="Swap compared versions"
                    data-testid="diff-swap-btn"
                  >
                    <ArrowLeftRight size={14} /> Swap
                  </button>
                  <select
                    className="tui-select"
                    value={String(compareState.rightVersion)}
                    onChange={(e) => void handleUpdateCompare(compareState.leftVersion, Number(e.target.value))}
                    aria-label="Right version"
                    data-testid="diff-right-select"
                  >
                    {versions.map((v) => (
                      <option key={v.version} value={String(v.version)}>
                        {versionOptionLabel(v)}
                      </option>
                    ))}
                  </select>
                </div>
                {compareState.loading ? (
                  <div style={{ padding: 20, textAlign: 'center', color: 'var(--muted)', fontSize: 13 }}>
                    Loading diff…
                  </div>
                ) : (
                  <YamlDiff
                    oldYaml={compareState.leftYaml}
                    newYaml={compareState.rightYaml}
                    title={`v${compareState.leftVersion} → v${compareState.rightVersion}`}
                    leftLabel={`v${compareState.leftVersion}`}
                    rightLabel={`v${compareState.rightVersion}`}
                    maxHeight={380}
                    testId="version-yaml-diff"
                  />
                )}
              </div>
            )}
          </Dialog.Content>
        </Dialog.Portal>
      </Dialog.Root>

      {/* Alert CRUD Modal */}
      <Dialog.Root open={alertModal !== null} onOpenChange={(o) => { if (!o) setAlertModal(null) }}>
        <Dialog.Portal>
          <Dialog.Overlay className="tui-overlay" />
          <Dialog.Content className="tui-dialog" style={{ maxWidth: 540, width: '92vw' }} data-testid="alert-crud-modal">
            <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: 12 }}>
              <div>
                <Dialog.Title style={{ margin: 0, fontSize: 16, fontWeight: 600 }}>
                  {alertModal?.index !== null ? 'Edit Alert Rule' : 'Add Alert Rule'}
                </Dialog.Title>
                <Dialog.Description style={{ margin: '2px 0 0', fontSize: 12, color: 'var(--muted)' }}>
                  Saved directly into the pipeline YAML configuration
                </Dialog.Description>
              </div>
              <Dialog.Close asChild>
                <button type="button" className="tui-btn tui-btn-ghost tui-btn-sm" aria-label="Close">
                  <X size={16} />
                </button>
              </Dialog.Close>
            </div>
            {alertModal && (
              <form
                onSubmit={(e) => {
                  e.preventDefault()
                  void handleSaveAlert()
                }}
                style={{ display: 'flex', flexDirection: 'column', gap: 12 }}
              >
                <label style={{ display: 'flex', flexDirection: 'column', gap: 4, fontSize: 12 }}>
                  Rule Name
                  <input
                    type="text"
                    className="tui-input"
                    value={alertModal.name}
                    onChange={(e) => setAlertModal({ ...alertModal, name: e.target.value })}
                    placeholder="e.g. high-error-rate"
                    data-testid="alert-name-input"
                  />
                </label>
                <label style={{ display: 'flex', flexDirection: 'column', gap: 4, fontSize: 12 }}>
                  Condition *
                  <input
                    type="text"
                    className="tui-input mono"
                    required
                    value={alertModal.condition}
                    onChange={(e) => setAlertModal({ ...alertModal, condition: e.target.value })}
                    placeholder="records_failed > 10"
                    data-testid="alert-condition-input"
                  />
                </label>
                <fieldset style={{ border: 'none', padding: 0, margin: 0, display: 'flex', gap: 16, fontSize: 13 }}>
                  <legend style={{ fontSize: 12, color: 'var(--muted)', marginBottom: 4 }}>Action</legend>
                  <label style={{ display: 'inline-flex', alignItems: 'center', gap: 6 }}>
                    <input
                      type="radio"
                      name="alert-action"
                      value="webhook"
                      checked={alertModal.action === 'webhook'}
                      onChange={() => setAlertModal({ ...alertModal, action: 'webhook' })}
                    />
                    Webhook
                  </label>
                  <label style={{ display: 'inline-flex', alignItems: 'center', gap: 6 }}>
                    <input
                      type="radio"
                      name="alert-action"
                      value="email"
                      checked={alertModal.action === 'email'}
                      onChange={() => setAlertModal({ ...alertModal, action: 'email' })}
                    />
                    Email
                  </label>
                </fieldset>
                {alertModal.action === 'webhook' ? (
                  <label style={{ display: 'flex', flexDirection: 'column', gap: 4, fontSize: 12 }}>
                    Webhook URL
                    <input
                      type="url"
                      className="tui-input"
                      value={alertModal.webhook_url}
                      onChange={(e) => setAlertModal({ ...alertModal, webhook_url: e.target.value })}
                      placeholder="https://hooks.example.com/alerts"
                      data-testid="alert-webhook-input"
                    />
                  </label>
                ) : (
                  <>
                    <label style={{ display: 'flex', flexDirection: 'column', gap: 4, fontSize: 12 }}>
                      Email To
                      <input
                        type="email"
                        className="tui-input"
                        value={alertModal.email_to}
                        onChange={(e) => setAlertModal({ ...alertModal, email_to: e.target.value })}
                        placeholder="ops@example.com"
                        data-testid="alert-email-input"
                      />
                    </label>
                    <label style={{ display: 'flex', flexDirection: 'column', gap: 4, fontSize: 12 }}>
                      Subject
                      <input
                        type="text"
                        className="tui-input"
                        value={alertModal.subject}
                        onChange={(e) => setAlertModal({ ...alertModal, subject: e.target.value })}
                        placeholder="TRAM Alert"
                      />
                    </label>
                  </>
                )}
                <label style={{ display: 'flex', flexDirection: 'column', gap: 4, fontSize: 12 }}>
                  Cooldown (seconds)
                  <input
                    type="number"
                    min={0}
                    className="tui-input"
                    value={alertModal.cooldown_seconds}
                    onChange={(e) => setAlertModal({ ...alertModal, cooldown_seconds: e.target.value })}
                    data-testid="alert-cooldown-input"
                  />
                </label>
                <div style={{ display: 'grid', gridTemplateColumns: '1fr 1fr', gap: 10 }}>
                  <label style={{ display: 'flex', flexDirection: 'column', gap: 4, fontSize: 12 }}>
                    Cron schedule (optional)
                    <input
                      type="text"
                      className="tui-input mono"
                      value={alertModal.cron}
                      onChange={(e) => setAlertModal({ ...alertModal, cron: e.target.value })}
                      placeholder="e.g. 0 * * * *"
                      data-testid="alert-cron-input"
                    />
                  </label>
                  <label style={{ display: 'flex', flexDirection: 'column', gap: 4, fontSize: 12 }}>
                    Timezone (optional)
                    <input
                      type="text"
                      className="tui-input mono"
                      value={alertModal.timezone}
                      onChange={(e) => setAlertModal({ ...alertModal, timezone: e.target.value })}
                      placeholder="e.g. UTC"
                      data-testid="alert-timezone-input"
                    />
                  </label>
                </div>
                <div style={{ display: 'flex', justifyContent: 'flex-end', gap: 8, marginTop: 6 }}>
                  <button type="button" className="tui-btn" onClick={() => setAlertModal(null)}>
                    Cancel
                  </button>
                  <button
                    type="submit"
                    className="tui-btn tui-btn-primary"
                    disabled={alertSaving}
                    data-testid="alert-save-btn"
                  >
                    {alertSaving ? 'Saving…' : 'Save Rule'}
                  </button>
                </div>
              </form>
            )}
          </Dialog.Content>
        </Dialog.Portal>
      </Dialog.Root>

      {/* Confirmed Destructive Actions (ALL danger: true -> Cancel focused by default) */}
      <ConfirmDialog
        open={confirmState !== null}
        onOpenChange={(o) => { if (!o) setConfirmState(null) }}
        title={confirmDialogConfig?.title || 'Confirm'}
        description={confirmDialogConfig?.description || ''}
        confirmLabel={confirmDialogConfig?.confirmLabel || 'Confirm'}
        danger
        loading={actionBusy !== null}
        onConfirm={handleConfirmAction}
      />

      {/* Live Log Drawer */}
      <LiveLogDrawer open={logsOpen} onOpenChange={setLogsOpen} pipeline={name} />
    </div>
  )
}
