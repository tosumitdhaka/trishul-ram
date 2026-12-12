import { useQuery, useQueryClient } from '@tanstack/react-query'
import {
  Activity,
  ArrowRight,
  Cpu,
  Eye,
  Inbox,
  PauseCircle,
  PlayCircle,
  RefreshCw,
  RotateCcw,
  Shield,
  Trash2,
} from 'lucide-react'
import { useEffect, useMemo, useRef, useState } from 'react'
import { Link, useSearchParams } from 'react-router-dom'
import { api } from '../api/client'
import { queryKeys, useReadyQuery } from '../api/queries'
import type { ClusterWorker, DlqEnvelopeSummary } from '../api/types'
import { ConfirmDialog } from '../components/ConfirmDialog'
import { DlqDrawer } from '../components/DlqDrawer'
import { KpiGrid } from '../components/KpiGrid'
import { StatusBadge } from '../components/StatusBadge'
import { useAuth } from '../context/AuthContext'
import { useClusterRole } from '../context/ClusterRoleContext'
import { useToast } from '../context/ToastContext'
import {
  resolveWorkerId,
  runBoundedWithRetry,
  shortNodeLabel,
  summarizeStreams,
  summarizeWorkerLoad,
  workerAdmissionDisplay,
} from '../lib/clusterHelpers'
import { fmtBytes, fmtBytesRate, fmtNum, fmtRate } from '../lib/format'
import { getPollIntervalMs } from '../lib/storage'

const DLQ_PAGE_SIZE = 20

export function ClusterPage() {
  const qc = useQueryClient()
  const { toast } = useToast()
  const { hasRole, allowsPipeline } = useAuth()
  const { isStandby, standbyReason } = useClusterRole()
  const [searchParams] = useSearchParams()
  const dlqSectionRef = useRef<HTMLElement | null>(null)

  const canOperate = hasRole('operator')
  const canAdmin = hasRole('admin')

  const readyQuery = useReadyQuery(true)
  const nodesQuery = useQuery({
    queryKey: queryKeys.clusterNodes,
    queryFn: () => api.cluster.nodes(),
    refetchInterval: () => getPollIntervalMs(),
  })
  const streamsQuery = useQuery({
    queryKey: queryKeys.clusterStreams,
    queryFn: () => api.cluster.streams(),
    refetchInterval: () => getPollIntervalMs(),
  })
  const statsQuery = useQuery({
    queryKey: queryKeys.stats({ period: '1h', granularity: '15m' }),
    queryFn: () => api.stats.get({ period: '1h', granularity: '15m' }),
    refetchInterval: () => getPollIntervalMs(),
  })
  const dlqQuery = useQuery({
    queryKey: queryKeys.dlq({ limit: 500 }),
    queryFn: () => api.dlq.list({ limit: 500 }),
    refetchInterval: () => getPollIntervalMs(),
  })

  // Worker action confirm dialog
  const [workerAction, setWorkerAction] = useState<{
    kind: 'drain' | 'resume'
    worker: ClusterWorker
  } | null>(null)
  const [workerBusy, setWorkerBusy] = useState(false)

  // DLQ filter, pagination, selection, drawer, bulk confirm
  const [dlqPipelineFilter, setDlqPipelineFilter] = useState('')
  const [dlqErrorFilter, setDlqErrorFilter] = useState('')
  const [dlqPage, setDlqPage] = useState(1)
  const [selectedDlq, setSelectedDlq] = useState<Set<string>>(() => new Set())
  const [inspectEnvelope, setInspectEnvelope] = useState<DlqEnvelopeSummary | null>(null)
  const [dlqConfirm, setDlqConfirm] = useState<
    | { kind: 'replay-one'; id: string; pipeline?: string }
    | { kind: 'delete-one'; id: string }
    | { kind: 'bulk-replay'; ids: string[] }
    | { kind: 'bulk-delete'; ids: string[] }
    | null
  >(null)
  const [dlqBusy, setDlqBusy] = useState(false)

  const ready = readyQuery.data
  const nodesData = nodesQuery.data
  const mode = nodesData?.mode || (String(ready?.cluster || '').startsWith('manager') ? 'manager' : 'standalone')
  const workers = useMemo(() => nodesData?.workers || [], [nodesData])
  const streams = useMemo(() => streamsQuery.data?.streams || [], [streamsQuery.data])
  const stats = statsQuery.data
  const dlqItems = useMemo(() => dlqQuery.data?.items || [], [dlqQuery.data])

  const haRole = nodesData?.role ?? ready?.role
  const leaderId = nodesData?.leader_id ?? ready?.leader_id ?? null
  const fencingEpoch = nodesData?.fencing_epoch ?? ready?.fencing_epoch

  const streamTotals = useMemo(() => summarizeStreams(streams), [streams])
  const onlineWorkers = useMemo(() => workers.filter((w) => w.ok).length, [workers])
  const activeRuns = useMemo(() => workers.reduce((sum, w) => sum + (w.active_runs || 0), 0), [workers])
  const liveRunningPipelines = useMemo(
    () =>
      new Set([
        ...workers.flatMap((w) => w.running_pipelines || []),
        ...streams.map((s) => s.pipeline_name),
      ]).size,
    [workers, streams],
  )
  const anyAdmission = useMemo(() => workers.some((w) => Boolean(w.admission_state)), [workers])

  // DLQ filtering & pagination
  const dlqPipelines = useMemo(() => {
    const set = new Set<string>()
    for (const item of dlqItems) {
      if (item.pipeline) set.add(item.pipeline)
    }
    return Array.from(set).sort()
  }, [dlqItems])

  const filteredDlq = useMemo(() => {
    const q = dlqErrorFilter.trim().toLowerCase()
    return dlqItems.filter((item) => {
      if (dlqPipelineFilter && item.pipeline !== dlqPipelineFilter) return false
      if (q) {
        const hay = `${item.id} ${item.pipeline} ${item.stage} ${item.error} ${item.dlq_sink_error}`.toLowerCase()
        if (!hay.includes(q)) return false
      }
      return true
    })
  }, [dlqItems, dlqPipelineFilter, dlqErrorFilter])

  const totalDlqPages = Math.max(1, Math.ceil(filteredDlq.length / DLQ_PAGE_SIZE))
  const safeDlqPage = Math.min(dlqPage, totalDlqPages)
  const pagedDlq = useMemo(() => {
    const start = (safeDlqPage - 1) * DLQ_PAGE_SIZE
    return filteredDlq.slice(start, start + DLQ_PAGE_SIZE)
  }, [filteredDlq, safeDlqPage])

  useEffect(() => {
    if (searchParams.get('section') === 'dlq' && dlqSectionRef.current) {
      dlqSectionRef.current.scrollIntoView({ behavior: 'smooth', block: 'start' })
    }
  }, [searchParams])

  useEffect(() => {
    const validIds = new Set(filteredDlq.map((item) => item.id))
    setSelectedDlq((prev) => {
      if (prev.size === 0) return prev
      let changed = false
      const next = new Set<string>()
      for (const id of prev) {
        if (validIds.has(id)) next.add(id)
        else changed = true
      }
      return changed ? next : prev
    })
  }, [filteredDlq])

  const pipelineWorkersMap = useMemo(() => {
    const map = new Map<string, string[]>()
    const add = (pipe: string, wId: string) => {
      if (!pipe || !wId) return
      const arr = map.get(pipe) || []
      if (!arr.includes(wId)) arr.push(wId)
      map.set(pipe, arr)
    }
    for (const w of workers) {
      const wId = resolveWorkerId(w)
      for (const pName of w.running_pipelines || []) add(pName, wId)
      for (const pName of w.assigned_pipelines || []) add(pName, wId)
    }
    return map
  }, [workers])

  const refreshAll = async () => {
    await Promise.all([
      qc.invalidateQueries({ queryKey: queryKeys.ready }),
      qc.invalidateQueries({ queryKey: queryKeys.clusterNodes }),
      qc.invalidateQueries({ queryKey: queryKeys.clusterStreams }),
      qc.invalidateQueries({ queryKey: queryKeys.dlq({ limit: 500 }) }),
    ])
  }

  const handleWorkerActionConfirm = async () => {
    if (!workerAction?.worker.url) return
    setWorkerBusy(true)
    const url = workerAction.worker.url
    try {
      if (workerAction.kind === 'drain') {
        await api.cluster.drainWorker(url)
        toast(`Drain initiated for ${resolveWorkerId(workerAction.worker)}`, 'success')
      } else {
        await api.cluster.resumeWorker(url)
        toast(`Resumed admission on ${resolveWorkerId(workerAction.worker)}`, 'success')
      }
      setWorkerAction(null)
      await refreshAll()
    } catch (err) {
      toast(err instanceof Error ? err.message : `Worker ${workerAction.kind} failed`, 'error')
    } finally {
      setWorkerBusy(false)
    }
  }

  const handleDlqConfirm = async () => {
    if (!dlqConfirm) return
    setDlqBusy(true)
    try {
      if (dlqConfirm.kind === 'replay-one') {
        await api.dlq.replay(dlqConfirm.id)
        toast(`Replayed DLQ envelope ${dlqConfirm.id}`, 'success')
        setSelectedDlq((prev) => {
          const next = new Set(prev)
          next.delete(dlqConfirm.id)
          return next
        })
      } else if (dlqConfirm.kind === 'delete-one') {
        await api.dlq.delete(dlqConfirm.id)
        toast(`Deleted DLQ envelope ${dlqConfirm.id}`, 'success')
        setSelectedDlq((prev) => {
          const next = new Set(prev)
          next.delete(dlqConfirm.id)
          return next
        })
      } else if (dlqConfirm.kind === 'bulk-replay') {
        const res = await runBoundedWithRetry(dlqConfirm.ids, (id) => api.dlq.replay(id).then(() => undefined))
        toast(
          `Bulk replay finished: ${res.succeeded} succeeded${res.failed ? `, ${res.failed} failed` : ''}`,
          res.failed > 0 ? 'warning' : 'success',
        )
        setSelectedDlq(new Set())
      } else {
        const res = await runBoundedWithRetry(dlqConfirm.ids, (id) => api.dlq.delete(id).then(() => undefined))
        toast(
          `Bulk delete finished: ${res.succeeded} deleted${res.failed ? `, ${res.failed} failed` : ''}`,
          res.failed > 0 ? 'warning' : 'success',
        )
        setSelectedDlq(new Set())
      }
      setDlqConfirm(null)
      await qc.invalidateQueries({ queryKey: queryKeys.dlq({ limit: 500 }) })
    } catch (err) {
      toast(err instanceof Error ? err.message : 'DLQ action failed', 'error')
    } finally {
      setDlqBusy(false)
    }
  }

  const selectablePagedDlq = useMemo(
    () => pagedDlq.filter((item) => !item.pipeline || allowsPipeline(item.pipeline)),
    [pagedDlq, allowsPipeline],
  )
  const allPagedSelected =
    selectablePagedDlq.length > 0 && selectablePagedDlq.every((item) => selectedDlq.has(item.id))
  const toggleSelectAllPaged = () => {
    setSelectedDlq((prev) => {
      const next = new Set(prev)
      if (allPagedSelected) {
        for (const item of selectablePagedDlq) next.delete(item.id)
      } else {
        for (const item of selectablePagedDlq) next.add(item.id)
      }
      return next
    })
  }

  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 18 }} data-testid="cluster-page">
      {/* Header + HA Leader/Standby Badge */}
      <div style={{ display: 'flex', alignItems: 'flex-start', justifyContent: 'space-between', gap: 12, flexWrap: 'wrap' }}>
        <div style={{ display: 'flex', flexDirection: 'column', gap: 6 }}>
          <div style={{ display: 'flex', alignItems: 'center', gap: 10, flexWrap: 'wrap' }}>
            <h1 style={{ margin: 0, fontSize: 22, fontWeight: 700 }}>Cluster &amp; Workers</h1>
            {haRole && (
              <StatusBadge
                status={haRole}
                label={haRole === 'leader' ? 'HA Leader' : 'HA Standby'}
                data-testid="cluster-ha-badge"
              />
            )}
          </div>
          <div style={{ fontSize: 13, color: 'var(--muted)', display: 'flex', gap: 10, flexWrap: 'wrap', alignItems: 'center' }}>
            <span>
              {mode === 'manager'
                ? `Manager mode · ${onlineWorkers}/${workers.length} workers online · ${activeRuns} active run${activeRuns === 1 ? '' : 's'}`
                : `Standalone mode · local daemon runtime · ${streams.length} active pipeline${streams.length === 1 ? '' : 's'}`}
            </span>
            {(leaderId || fencingEpoch !== undefined) && (
              <span
                data-testid="cluster-ha-meta"
                style={{ display: 'inline-flex', alignItems: 'center', gap: 6 }}
              >
                <Shield size={14} aria-hidden="true" />
                <span>Leader: <strong className="mono">{leaderId || '—'}</strong></span>
                <span className="tabular-nums">· Epoch <strong className="mono">{fencingEpoch ?? 0}</strong></span>
              </span>
            )}
          </div>
        </div>
        <button
          type="button"
          className="tui-btn tui-btn-sm"
          onClick={() => void refreshAll()}
          data-testid="cluster-refresh-btn"
        >
          <RefreshCw size={14} /> Refresh
        </button>
      </div>

      {/* 4 Runtime Cards */}
      <section aria-label="Runtime status">
        <h2 className="sr-only">Runtime Status</h2>
        <KpiGrid
          columns={4}
          items={[
            {
              id: 'runtime-mode',
              label: 'Runtime Mode',
              value: mode === 'manager' ? 'Manager' : 'Standalone',
              sub: ready?.cluster || 'Local daemon runtime',
            },
            {
              id: 'runtime-db',
              label: 'Database Engine',
              value: ready?.db_engine || 'SQLite',
              sub: ready?.db === 'ok' ? 'Connected' : (ready?.detail || ready?.db || 'Unavailable'),
            },
            {
              id: 'runtime-scheduler',
              label: 'Scheduler',
              value: ready?.scheduler || '—',
              sub: `${fmtNum(ready?.pipelines_loaded ?? 0)} pipelines loaded`,
            },
            {
              id: 'runtime-uptime',
              label: 'Manager Uptime',
              value: ready?.uptime || '—',
              sub: haRole ? `HA ${haRole} · epoch ${fencingEpoch ?? 0}` : 'Single-node daemon',
            },
          ]}
        />
      </section>

      {/* 5 Stat Cards */}
      <section aria-label="Cluster throughput metrics">
        <h2 className="sr-only">Cluster Metrics</h2>
        <div
          style={{
            display: 'grid',
            gridTemplateColumns: 'repeat(auto-fit, minmax(180px, 1fr))',
            gap: 12,
          }}
        >
          <div className="tui-card" style={{ padding: '12px 14px' }}>
            <div style={{ fontSize: 12, color: 'var(--muted)' }}>Workers</div>
            <div className="tabular-nums" style={{ fontSize: 20, fontWeight: 700, marginTop: 4 }}>
              {mode === 'manager' ? `${onlineWorkers}/${workers.length}` : 'Local'}
            </div>
            <div style={{ fontSize: 12, color: 'var(--muted)', marginTop: 2 }}>
              {mode === 'manager'
                ? `${fmtNum(activeRuns)} active runs`
                : `${fmtNum(stats?.runs_last_hour ?? 0)} runs last hour`}
            </div>
          </div>
          <div className="tui-card" style={{ padding: '12px 14px' }}>
            <div style={{ fontSize: 12, color: 'var(--muted)' }}>Active Streams</div>
            <div className="tabular-nums" style={{ fontSize: 20, fontWeight: 700, marginTop: 4 }}>
              {fmtNum(streams.length)}
            </div>
            <div style={{ fontSize: 12, color: 'var(--muted)', marginTop: 2 }}>
              {fmtNum(streamTotals.activeSlots)} active slot{streamTotals.activeSlots === 1 ? '' : 's'}
            </div>
          </div>
          <div className="tui-card" style={{ padding: '12px 14px' }}>
            <div style={{ fontSize: 12, color: 'var(--muted)' }}>Running Pipelines</div>
            <div className="tabular-nums" style={{ fontSize: 20, fontWeight: 700, marginTop: 4 }}>
              {fmtNum(mode === 'manager' ? liveRunningPipelines : (stats?.pipelines_running ?? liveRunningPipelines))}
            </div>
            <div style={{ fontSize: 12, color: 'var(--muted)', marginTop: 2 }}>
              {fmtNum(stats?.pipelines_scheduled ?? 0)} scheduled
            </div>
          </div>
          <div className="tui-card" style={{ padding: '12px 14px' }}>
            <div style={{ fontSize: 12, color: 'var(--muted)' }}>Input / Output Rate</div>
            <div className="tabular-nums" style={{ fontSize: 18, fontWeight: 700, marginTop: 4 }}>
              {fmtRate(streamTotals.recordsInPerSec)} → {fmtRate(streamTotals.recordsOutPerSec)}
            </div>
            <div style={{ fontSize: 12, color: 'var(--muted)', marginTop: 2 }}>
              {fmtBytesRate(streamTotals.bytesOutPerSec)} out
            </div>
          </div>
          <div className="tui-card" style={{ padding: '12px 14px' }}>
            <div style={{ fontSize: 12, color: 'var(--muted)' }}>Errors</div>
            <div className="tabular-nums" style={{ fontSize: 20, fontWeight: 700, marginTop: 4 }}>
              {fmtNum(stats?.pipelines_error ?? streamTotals.errors ?? 0)}
            </div>
            <div style={{ fontSize: 12, color: 'var(--muted)', marginTop: 2 }}>
              {fmtNum(stats?.errors_last_15m ?? 0)} in last 15m
            </div>
          </div>
        </div>
      </section>

      {/* 8-col Active Pipelines Table */}
      <section className="tui-card" style={{ padding: 16 }} data-testid="cluster-streams-section">
        <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', marginBottom: 12 }}>
          <h2 style={{ margin: 0, fontSize: 15, fontWeight: 600, display: 'flex', alignItems: 'center', gap: 8 }}>
            <Activity size={16} aria-hidden="true" />
            Active Pipelines{' '}
            <span style={{ fontSize: 12, color: 'var(--muted)', fontWeight: 500 }}>({streams.length})</span>
          </h2>
        </div>
        {streams.length === 0 ? (
          <div style={{ padding: 16, textAlign: 'center', color: 'var(--muted)', fontSize: 13 }}>
            {mode === 'manager' ? 'No active pipelines at the moment.' : 'No active pipelines in the local runtime.'}
          </div>
        ) : (
          <div className="tui-table-scroll">
            <table className="tui-table" data-testid="cluster-streams-table" aria-label="Active pipelines">
              <thead>
                <tr>
                  <th>Pipeline</th>
                  <th>Status</th>
                  {mode === 'manager' && <th>Placement</th>}
                  <th style={{ textAlign: 'right' }}>Slots</th>
                  <th style={{ textAlign: 'right' }}>In/s</th>
                  <th style={{ textAlign: 'right' }}>Out/s</th>
                  <th style={{ textAlign: 'right' }}>Bytes In/s</th>
                  <th style={{ textAlign: 'right' }}>Bytes Out/s</th>
                  <th style={{ textAlign: 'right' }}>Errors</th>
                </tr>
              </thead>
              <tbody>
                {streams.map((stream) => {
                  const slots = Array.isArray(stream.slots) ? stream.slots : []
                  const healthy = slots.filter((s) => !s.stats?.stale).length
                  const stale = slots.filter((s) => s.stats?.stale).length
                  return (
                    <tr key={stream.pipeline_name}>
                      <td style={{ fontWeight: 600 }}>
                        <Link
                          to={`/pipelines/${encodeURIComponent(stream.pipeline_name)}`}
                          style={{ color: 'var(--accent)', textDecoration: 'none' }}
                        >
                          {stream.pipeline_name}
                        </Link>
                      </td>
                      <td>
                        <StatusBadge status={stream.status} />
                      </td>
                      {mode === 'manager' && (
                        <td data-testid={`stream-placement-${stream.pipeline_name}`}>
                          {(() => {
                            const slotWorkers = (slots || [])
                              .map((sl) => (sl as { worker_id?: string; node_id?: string }).worker_id || (sl as { node_id?: string }).node_id)
                              .filter((v): v is string => Boolean(v))
                            const placed = Array.from(
                              new Set([...slotWorkers, ...(pipelineWorkersMap.get(stream.pipeline_name) || [])]),
                            )
                            if (placed.length === 0) {
                              return <span style={{ fontSize: 12, color: 'var(--muted)' }}>—</span>
                            }
                            return (
                              <div style={{ display: 'flex', flexWrap: 'wrap', gap: 4 }}>
                                {placed.map((wId) => (
                                  <Link
                                    key={wId}
                                    to={`/cluster/nodes/${encodeURIComponent(wId)}`}
                                    className="mono"
                                    style={{
                                      fontSize: 12,
                                      padding: '1px 6px',
                                      borderRadius: 999,
                                      backgroundColor: 'var(--bg-2)',
                                      border: '1px solid var(--border)',
                                      color: 'var(--accent)',
                                      textDecoration: 'none',
                                    }}
                                  >
                                    {wId}
                                  </Link>
                                ))}
                              </div>
                            )
                          })()}
                        </td>
                      )}
                      <td className="tabular-nums" style={{ textAlign: 'right', color: 'var(--muted)' }}>
                        {healthy}/{stream.slot_count}
                        {stale > 0 ? ` · ${stale} stale` : ''}
                      </td>
                      <td className="tabular-nums" style={{ textAlign: 'right' }}>{fmtRate(stream.records_in_per_sec)}</td>
                      <td className="tabular-nums" style={{ textAlign: 'right' }}>{fmtRate(stream.records_out_per_sec)}</td>
                      <td className="tabular-nums" style={{ textAlign: 'right' }}>{fmtBytesRate(stream.bytes_in_per_sec)}</td>
                      <td className="tabular-nums" style={{ textAlign: 'right' }}>{fmtBytesRate(stream.bytes_out_per_sec)}</td>
                      <td className="tabular-nums" style={{ textAlign: 'right' }}>{fmtNum(stream.error_count ?? 0)}</td>
                    </tr>
                  )
                })}
              </tbody>
            </table>
          </div>
        )}
      </section>

      {/* Workers Table (with conditional Admission column & click-through to NodeDetailPage) */}
      <section className="tui-card" style={{ padding: 16 }} data-testid="cluster-workers-section">
        <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', marginBottom: 12 }}>
          <h2 style={{ margin: 0, fontSize: 15, fontWeight: 600, display: 'flex', alignItems: 'center', gap: 8 }}>
            <Cpu size={16} aria-hidden="true" />
            Workers{' '}
            <span style={{ fontSize: 12, color: 'var(--muted)', fontWeight: 500 }}>
              ({mode === 'manager' ? `${workers.length} worker${workers.length === 1 ? '' : 's'}` : 'local runtime'})
            </span>
          </h2>
        </div>

        {mode !== 'manager' ? (
          <div style={{ fontSize: 13, color: 'var(--muted)' }}>
            Standalone mode runs all pipelines inside the local daemon process (no external worker pool configured).
          </div>
        ) : workers.length === 0 ? (
          <div style={{ fontSize: 13, color: 'var(--muted)', textAlign: 'center', padding: 16 }}>
            Manager mode is enabled, but no workers are currently configured.
          </div>
        ) : (
          <div className="tui-table-scroll">
            <table className="tui-table" data-testid="cluster-workers-table" aria-label="Cluster workers">
              <thead>
                <tr>
                  <th>Worker</th>
                  <th>Status</th>
                  {anyAdmission && <th data-testid="cluster-admission-col">Admission</th>}
                  <th style={{ textAlign: 'right' }}>Active Runs</th>
                  <th style={{ textAlign: 'right' }}>Active Streams</th>
                  <th style={{ textAlign: 'right' }}>Processed</th>
                  <th style={{ textAlign: 'right' }}>Assigned</th>
                  <th style={{ textAlign: 'right' }}>Actions</th>
                </tr>
              </thead>
              <tbody>
                {workers.map((worker) => {
                  const workerId = resolveWorkerId(worker)
                  const load = summarizeWorkerLoad(worker)
                  const admission = workerAdmissionDisplay(worker)
                  const isDraining = worker.admission_state === 'draining' || worker.admission_state === 'drained' || worker.admission_state === 'expired'
                  return (
                    <tr key={worker.url || workerId} style={{ borderBottom: '1px solid var(--border)' }} data-testid={`worker-row-${workerId}`}>
                      <td style={{ padding: '8px 10px' }}>
                        <Link
                          to={`/cluster/nodes/${encodeURIComponent(workerId)}`}
                          style={{ fontWeight: 600, color: 'var(--accent)', textDecoration: 'none', display: 'inline-flex', alignItems: 'center', gap: 4 }}
                          data-testid={`worker-link-${workerId}`}
                        >
                          {workerId || shortNodeLabel(worker.url)}
                          <ArrowRight size={14} aria-hidden="true" />
                        </Link>
                        <div className="mono" style={{ fontSize: 12, color: 'var(--muted)' }}>
                          {worker.url || '—'}
                        </div>
                      </td>
                      <td style={{ padding: '8px 10px' }}>
                        <StatusBadge status={worker.ok ? 'online' : 'offline'} />
                      </td>
                      {anyAdmission && (
                        <td style={{ padding: '8px 10px' }} data-testid={`worker-admission-${workerId}`}>
                          <div style={{ display: 'flex', flexDirection: 'column', gap: 4, alignItems: 'flex-start' }}>
                            <StatusBadge status={admission.status} label={admission.label} />
                            {admission.note && (
                              <span
                                style={{
                                  fontSize: 12,
                                  color:
                                    admission.noteTone === 'success'
                                      ? 'var(--success)'
                                      : admission.noteTone === 'danger'
                                        ? 'var(--danger)'
                                        : 'var(--muted)',
                                }}
                              >
                                {admission.note}
                              </span>
                            )}
                          </div>
                        </td>
                      )}
                      <td className="tabular-nums" style={{ textAlign: 'right' }}>{fmtNum(worker.active_runs ?? 0)}</td>
                      <td className="tabular-nums" style={{ textAlign: 'right' }}>
                        {fmtNum(worker.active_streams ?? load.activeStreams)}
                      </td>
                      <td className="tabular-nums" style={{ textAlign: 'right', fontSize: 12, color: 'var(--muted)' }}>
                        {fmtNum(load.recordsProcessed)} rec · {fmtBytes(load.bytesProcessed)}
                      </td>
                      <td style={{ padding: '8px 10px' }} data-testid={`worker-assigned-${workerId}`}>
                        {(worker.assigned_pipelines || []).length === 0 ? (
                          <span style={{ fontSize: 12, color: 'var(--muted)' }}>0</span>
                        ) : (
                          <div style={{ display: 'flex', flexWrap: 'wrap', gap: 4, justifyContent: 'flex-end' }}>
                            {(worker.assigned_pipelines || []).map((pipeName) => (
                              <Link
                                key={pipeName}
                                to={`/pipelines/${encodeURIComponent(pipeName)}`}
                                className="mono"
                                style={{
                                  fontSize: 12,
                                  padding: '1px 6px',
                                  borderRadius: 999,
                                  backgroundColor: 'var(--bg-2)',
                                  border: '1px solid var(--border)',
                                  color: 'var(--accent)',
                                  textDecoration: 'none',
                                }}
                              >
                                {pipeName}
                              </Link>
                            ))}
                          </div>
                        )}
                      </td>
                      <td style={{ padding: '8px 10px', textAlign: 'right' }}>
                        {canAdmin && worker.url && (
                          isDraining ? (
                            <button
                              type="button"
                              className="tui-btn tui-btn-sm"
                              disabled={isStandby}
                              title={isStandby ? standbyReason : undefined}
                              onClick={() => setWorkerAction({ kind: 'resume', worker })}
                              data-testid={`worker-resume-btn-${workerId}`}
                            >
                              <PlayCircle size={14} /> Resume
                            </button>
                          ) : (
                            <button
                              type="button"
                              className="tui-btn tui-btn-sm tui-btn-danger"
                              disabled={isStandby}
                              title={isStandby ? standbyReason : undefined}
                              onClick={() => setWorkerAction({ kind: 'drain', worker })}
                              data-testid={`worker-drain-btn-${workerId}`}
                            >
                              <PauseCircle size={14} /> Drain
                            </button>
                          )
                        )}
                      </td>
                    </tr>
                  )
                })}
              </tbody>
            </table>
          </div>
        )}
      </section>

      {/* Upgraded DLQ Browser */}
      <section ref={dlqSectionRef} id="cluster-dlq-section" className="tui-card" style={{ padding: 16 }} data-testid="cluster-dlq-section">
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
          <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
            <h2 style={{ margin: 0, fontSize: 15, fontWeight: 600, display: 'flex', alignItems: 'center', gap: 8 }}>
              <Inbox size={16} aria-hidden="true" />
              Dead Letter Queue (DLQ){' '}
              <span style={{ fontSize: 12, color: 'var(--muted)', fontWeight: 500 }} data-testid="dlq-count-label">
                ({filteredDlq.length} of {dlqItems.length})
              </span>
            </h2>
            {dlqItems.length >= 500 && (
              <StatusBadge status="warning" label="Showing newest 500 cap" />
            )}
          </div>

          <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap', alignItems: 'center' }}>
            <select
              className="tui-select"
              value={dlqPipelineFilter}
              onChange={(e) => {
                setDlqPipelineFilter(e.target.value)
                setDlqPage(1)
              }}
              aria-label="Filter DLQ by pipeline"
              data-testid="dlq-pipeline-filter"
            >
              <option value="">All pipelines</option>
              {dlqPipelines.map((p) => (
                <option key={p} value={p}>
                  {p}
                </option>
              ))}
            </select>
            <input
              type="search"
              className="tui-input"
              value={dlqErrorFilter}
              onChange={(e) => {
                setDlqErrorFilter(e.target.value)
                setDlqPage(1)
              }}
              placeholder="Filter error / stage / ID…"
              aria-label="Filter DLQ by error text"
              data-testid="dlq-error-filter"
              style={{ minWidth: 200 }}
            />
          </div>
        </div>

        {/* Bulk Action Bar */}
        {selectedDlq.size > 0 && (
          <div
            data-testid="dlq-bulk-bar"
            style={{
              display: 'flex',
              alignItems: 'center',
              justifyContent: 'space-between',
              gap: 10,
              padding: '8px 12px',
              marginBottom: 12,
              borderRadius: 'var(--tui-radius-sm)',
              backgroundColor: 'var(--bg-2)',
              border: '1px solid var(--border)',
              flexWrap: 'wrap',
            }}
          >
            <span style={{ fontSize: 13, fontWeight: 600 }}>
              {selectedDlq.size} envelope{selectedDlq.size === 1 ? '' : 's'} selected
            </span>
            <div style={{ display: 'flex', gap: 8 }}>
              {canOperate && (
                <button
                  type="button"
                  className="tui-btn tui-btn-sm tui-btn-primary"
                  disabled={dlqBusy || isStandby}
                  title={isStandby ? standbyReason : undefined}
                  onClick={() => setDlqConfirm({ kind: 'bulk-replay', ids: Array.from(selectedDlq) })}
                  data-testid="dlq-bulk-replay-btn"
                >
                  <RotateCcw size={14} /> Replay Selected
                </button>
              )}
              {canAdmin && (
                <button
                  type="button"
                  className="tui-btn tui-btn-sm tui-btn-danger"
                  disabled={dlqBusy || isStandby}
                  title={isStandby ? standbyReason : undefined}
                  onClick={() => setDlqConfirm({ kind: 'bulk-delete', ids: Array.from(selectedDlq) })}
                  data-testid="dlq-bulk-delete-btn"
                >
                  <Trash2 size={14} /> Delete Selected
                </button>
              )}
              <button
                type="button"
                className="tui-btn tui-btn-sm"
                onClick={() => setSelectedDlq(new Set())}
              >
                Clear
              </button>
            </div>
          </div>
        )}

        {filteredDlq.length === 0 ? (
          <div
            style={{
              padding: 20,
              textAlign: 'center',
              color: 'var(--muted)',
              fontSize: 13,
              display: 'flex',
              flexDirection: 'column',
              alignItems: 'center',
              gap: 10,
            }}
          >
            <span>
              {dlqItems.length === 0
                ? 'No failed dead-letter records.'
                : 'No dead-letter records match your filters.'}
            </span>
            {dlqItems.length > 0 && (dlqPipelineFilter || dlqErrorFilter) && (
              <button
                type="button"
                className="tui-btn tui-btn-sm"
                onClick={() => {
                  setDlqPipelineFilter('')
                  setDlqErrorFilter('')
                  setDlqPage(1)
                }}
                data-testid="dlq-clear-filters-btn"
              >
                Clear filters
              </button>
            )}
          </div>
        ) : (
          <>
            <div className="tui-table-scroll">
              <table className="tui-table" data-testid="cluster-dlq-table" aria-label="Dead letter queue records">
                <thead>
                  <tr>
                    {canOperate && (
                      <th style={{ width: 32 }}>
                        <input
                          type="checkbox"
                          checked={allPagedSelected}
                          onChange={toggleSelectAllPaged}
                          aria-label="Select all DLQ envelopes on this page"
                          data-testid="dlq-select-all"
                        />
                      </th>
                    )}
                    <th>Envelope</th>
                    <th>Pipeline</th>
                    <th>Stage</th>
                    <th>Error</th>
                    <th style={{ textAlign: 'right' }}>Size</th>
                    {canOperate && <th style={{ textAlign: 'right' }}>Actions</th>}
                  </tr>
                </thead>
                <tbody>
                  {pagedDlq.map((item) => {
                    const checked = selectedDlq.has(item.id)
                    const rowPipelineAllowed = !item.pipeline || allowsPipeline(item.pipeline)
                    return (
                      <tr key={item.id} style={{ borderBottom: '1px solid var(--border)' }} data-testid={`dlq-row-${item.id}`}>
                        {canOperate && (
                          <td style={{ padding: '8px 8px' }}>
                            <input
                              type="checkbox"
                              checked={checked}
                              disabled={!rowPipelineAllowed}
                              onChange={() =>
                                setSelectedDlq((prev) => {
                                  const next = new Set(prev)
                                  if (next.has(item.id)) next.delete(item.id)
                                  else next.add(item.id)
                                  return next
                                })
                              }
                              aria-label={`Select ${item.id}`}
                              data-testid={`dlq-checkbox-${item.id}`}
                            />
                          </td>
                        )}
                        <td className="mono" style={{ padding: '8px 10px', fontSize: 12 }}>
                          {!canOperate ? (
                            <button
                              type="button"
                              className="tui-btn tui-btn-ghost tui-btn-sm mono"
                              style={{ padding: '2px 4px', fontSize: 12 }}
                              onClick={() => setInspectEnvelope(item)}
                              data-testid={`dlq-inspect-btn-${item.id}`}
                            >
                              {item.id}
                            </button>
                          ) : (
                            item.id
                          )}
                        </td>
                        <td style={{ padding: '8px 10px', fontWeight: 600 }}>
                          {item.pipeline ? (
                            <Link
                              to={`/pipelines/${encodeURIComponent(item.pipeline)}`}
                              style={{ color: 'var(--accent)', textDecoration: 'none' }}
                            >
                              {item.pipeline}
                            </Link>
                          ) : (
                            '—'
                          )}
                        </td>
                        <td className="mono" style={{ padding: '8px 10px', fontSize: 12, color: 'var(--muted)' }}>
                          {item.stage || '—'}
                        </td>
                        <td
                          title={item.error || item.dlq_sink_error || undefined}
                          style={{
                            fontSize: 12,
                            color: 'var(--muted)',
                            maxWidth: 320,
                            overflow: 'hidden',
                            textOverflow: 'ellipsis',
                            whiteSpace: 'nowrap',
                          }}
                        >
                          {(item.error || item.dlq_sink_error || '—').slice(0, 140)}
                        </td>
                        <td className="tabular-nums" style={{ textAlign: 'right', fontSize: 12, color: 'var(--muted)' }}>
                          {fmtBytes(item.size_bytes)}
                        </td>
                        {canOperate && (
                          <td style={{ padding: '8px 10px', textAlign: 'right' }}>
                            <div style={{ display: 'inline-flex', gap: 6 }}>
                              <button
                                type="button"
                                className="tui-btn tui-btn-sm"
                                onClick={() => setInspectEnvelope(item)}
                                data-testid={`dlq-inspect-btn-${item.id}`}
                              >
                                <Eye size={14} /> Inspect
                              </button>
                              <button
                                type="button"
                                className="tui-btn tui-btn-sm"
                                disabled={dlqBusy || isStandby || !rowPipelineAllowed}
                                title={
                                  isStandby
                                    ? standbyReason
                                    : !rowPipelineAllowed
                                      ? `Pipeline "${item.pipeline}" is outside your allowed scope`
                                      : undefined
                                }
                                onClick={() =>
                                  setDlqConfirm({ kind: 'replay-one', id: item.id, pipeline: item.pipeline || undefined })
                                }
                                data-testid={`dlq-replay-btn-${item.id}`}
                              >
                                <RotateCcw size={14} /> Replay
                              </button>
                              {canAdmin && (
                                <button
                                  type="button"
                                  className="tui-btn tui-btn-sm tui-btn-danger"
                                  disabled={dlqBusy || isStandby || !rowPipelineAllowed}
                                  title={
                                    isStandby
                                      ? standbyReason
                                      : !rowPipelineAllowed
                                        ? `Pipeline "${item.pipeline}" is outside your allowed scope`
                                        : undefined
                                  }
                                  onClick={() => setDlqConfirm({ kind: 'delete-one', id: item.id })}
                                  data-testid={`dlq-delete-btn-${item.id}`}
                                >
                                  <Trash2 size={14} /> Delete
                                </button>
                              )}
                            </div>
                          </td>
                        )}
                      </tr>
                    )
                  })}
                </tbody>
              </table>
            </div>

            {totalDlqPages > 1 && (
              <div
                style={{
                  display: 'flex',
                  alignItems: 'center',
                  justifyContent: 'space-between',
                  marginTop: 12,
                  fontSize: 12,
                  color: 'var(--muted)',
                }}
              >
                <span>
                  Page {safeDlqPage} of {totalDlqPages}
                </span>
                <div style={{ display: 'flex', gap: 6 }}>
                  <button
                    type="button"
                    className="tui-btn tui-btn-sm"
                    disabled={safeDlqPage <= 1}
                    onClick={() => setDlqPage((p) => Math.max(1, p - 1))}
                  >
                    Previous
                  </button>
                  <button
                    type="button"
                    className="tui-btn tui-btn-sm"
                    disabled={safeDlqPage >= totalDlqPages}
                    onClick={() => setDlqPage((p) => Math.min(totalDlqPages, p + 1))}
                  >
                    Next
                  </button>
                </div>
              </div>
            )}
          </>
        )}
      </section>

      {/* Worker Drain / Resume ConfirmDialog */}
      <ConfirmDialog
        open={workerAction !== null}
        onOpenChange={(o) => { if (!o) setWorkerAction(null) }}
        title={workerAction?.kind === 'drain' ? 'Drain worker' : 'Resume worker admission'}
        description={
          workerAction?.kind === 'drain'
            ? `Initiate graceful drain on worker "${resolveWorkerId(workerAction.worker)}"? New dispatches will pause while in-flight runs finish.`
            : `Resume admission on worker "${workerAction ? resolveWorkerId(workerAction.worker) : ''}" so it accepts new dispatches again?`
        }
        confirmLabel={workerAction?.kind === 'drain' ? 'Drain' : 'Resume'}
        danger={workerAction?.kind === 'drain'}
        loading={workerBusy}
        onConfirm={handleWorkerActionConfirm}
      />

      {/* DLQ ConfirmDialog */}
      <ConfirmDialog
        open={dlqConfirm !== null}
        onOpenChange={(o) => { if (!o) setDlqConfirm(null) }}
        title={
          dlqConfirm?.kind === 'replay-one'
            ? 'Replay DLQ envelope'
            : dlqConfirm?.kind === 'bulk-replay'
              ? `Replay ${dlqConfirm.ids.length} DLQ envelopes`
              : dlqConfirm?.kind === 'bulk-delete'
                ? `Delete ${dlqConfirm.ids.length} DLQ envelopes`
                : 'Delete DLQ envelope'
        }
        description={
          dlqConfirm?.kind === 'replay-one'
            ? `Replay dead-letter record "${dlqConfirm.id}"${dlqConfirm.pipeline ? ` to pipeline "${dlqConfirm.pipeline}"` : ''}?`
            : dlqConfirm?.kind === 'bulk-replay'
              ? `Replay ${dlqConfirm.ids.length} selected dead-letter records to their pipelines?`
              : dlqConfirm?.kind === 'bulk-delete'
                ? `Delete ${dlqConfirm.ids.length} selected dead-letter records permanently? This cannot be undone.`
                : `Delete dead-letter record "${dlqConfirm?.kind === 'delete-one' ? dlqConfirm.id : ''}" permanently? This cannot be undone.`
        }
        confirmLabel={dlqConfirm?.kind === 'bulk-replay' || dlqConfirm?.kind === 'replay-one' ? 'Replay' : 'Delete'}
        danger={dlqConfirm?.kind !== 'bulk-replay' && dlqConfirm?.kind !== 'replay-one'}
        loading={dlqBusy}
        onConfirm={handleDlqConfirm}
      />

      {/* DLQ SlideDrawer Inspector */}
      <DlqDrawer
        envelope={inspectEnvelope}
        onClose={() => setInspectEnvelope(null)}
        onMutated={() => void qc.invalidateQueries({ queryKey: queryKeys.dlq({ limit: 500 }) })}
      />
    </div>
  )
}
