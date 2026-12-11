import { useQuery, useQueryClient } from '@tanstack/react-query'
import {
  AlertTriangle,
  ArrowLeft,
  CheckCircle2,
  Hourglass,
  PauseCircle,
  PlayCircle,
  RefreshCw,
  Shield,
  Terminal,
} from 'lucide-react'
import { useMemo, useState } from 'react'
import { Link, useParams } from 'react-router-dom'
import { api } from '../api/client'
import { queryKeys, useReadyQuery } from '../api/queries'
import { ConfirmDialog } from '../components/ConfirmDialog'
import { EmptyState } from '../components/EmptyState'
import { KpiGrid } from '../components/KpiGrid'
import { LiveLogDrawer } from '../components/LiveLogDrawer'
import { StatusBadge } from '../components/StatusBadge'
import { useAuth } from '../context/AuthContext'
import { useClusterRole } from '../context/ClusterRoleContext'
import { useToast } from '../context/ToastContext'
import {
  resolveWorkerId,
  shortNodeLabel,
  summarizeWorkerLoad,
  workerAdmissionDisplay,
} from '../lib/clusterHelpers'
import { fmtBytes, fmtBytesRate, fmtNum, fmtRate, fmtUtcTimestamp } from '../lib/format'
import { getPollIntervalMs } from '../lib/storage'

export function NodeDetailPage() {
  const { workerId: rawWorkerId = '' } = useParams()
  const workerId = useMemo(() => {
    try {
      return decodeURIComponent(rawWorkerId)
    } catch {
      return rawWorkerId
    }
  }, [rawWorkerId])

  const qc = useQueryClient()
  const { toast } = useToast()
  const { hasRole } = useAuth()
  const { isStandby, standbyReason } = useClusterRole()
  const canAdmin = hasRole('admin')

  const readyQuery = useReadyQuery(true)
  const nodesQuery = useQuery({
    queryKey: queryKeys.clusterNodes,
    queryFn: () => api.cluster.nodes(),
    refetchInterval: () => getPollIntervalMs(),
  })

  const [confirmKind, setConfirmKind] = useState<'drain' | 'resume' | null>(null)
  const [busy, setBusy] = useState(false)
  const [logsOpen, setLogsOpen] = useState(false)
  const [selectedLogPipeline, setSelectedLogPipeline] = useState<string>('')

  const nodesData = nodesQuery.data
  const worker = useMemo(() => {
    const list = nodesData?.workers || []
    return (
      list.find(
        (w) =>
          w.worker_id === workerId ||
          resolveWorkerId(w) === workerId ||
          shortNodeLabel(w.url) === workerId ||
          w.url === workerId,
      ) || null
    )
  }, [nodesData, workerId])

  const haRole = nodesData?.role ?? readyQuery.data?.role
  const leaderId = nodesData?.leader_id ?? readyQuery.data?.leader_id ?? null
  const fencingEpoch = nodesData?.fencing_epoch ?? readyQuery.data?.fencing_epoch

  const assignedPipelines = useMemo(() => worker?.assigned_pipelines || [], [worker])
  const runningPipelines = useMemo(() => worker?.running_pipelines || [], [worker])
  const logPipelineOptions = useMemo(
    () => Array.from(new Set([...assignedPipelines, ...runningPipelines])).sort(),
    [assignedPipelines, runningPipelines],
  )
  const effectiveLogPipeline = selectedLogPipeline || logPipelineOptions[0] || ''

  const handleConfirm = async () => {
    if (!worker?.url || !confirmKind) return
    setBusy(true)
    try {
      if (confirmKind === 'drain') {
        await api.cluster.drainWorker(worker.url)
        toast(`Drain initiated for ${resolveWorkerId(worker)}`, 'success')
      } else {
        await api.cluster.resumeWorker(worker.url)
        toast(`Resumed admission on ${resolveWorkerId(worker)}`, 'success')
      }
      setConfirmKind(null)
      await qc.invalidateQueries({ queryKey: queryKeys.clusterNodes })
    } catch (err) {
      toast(err instanceof Error ? err.message : `Worker ${confirmKind} failed`, 'error')
    } finally {
      setBusy(false)
    }
  }

  if (nodesQuery.isLoading) {
    return (
      <div style={{ display: 'flex', flexDirection: 'column', gap: 16 }}>
        <h1 style={{ margin: 0, fontSize: 22, fontWeight: 700 }}>Node {workerId}</h1>
        <div style={{ fontSize: 13, color: 'var(--muted)' }}>Loading worker node details…</div>
      </div>
    )
  }

  if (!worker) {
    return (
      <div style={{ display: 'flex', flexDirection: 'column', gap: 16 }}>
        <h1 style={{ margin: 0, fontSize: 22, fontWeight: 700 }}>Node {workerId}</h1>
        <EmptyState
          title={`Worker "${workerId}" not found`}
          description="This worker is not currently registered in the manager worker pool."
          action={
            <Link to="/cluster" className="tui-btn tui-btn-sm">
              <ArrowLeft size={14} /> Back to Cluster
            </Link>
          }
        />
      </div>
    )
  }

  const load = summarizeWorkerLoad(worker)
  const admission = workerAdmissionDisplay(worker)
  const drain = worker.drain || null
  const isDraining = worker.admission_state === 'draining' || worker.admission_state === 'drained' || worker.admission_state === 'expired'

  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 18 }} data-testid="node-detail-page">
      {/* Header */}
      <div style={{ display: 'flex', alignItems: 'flex-start', justifyContent: 'space-between', gap: 12, flexWrap: 'wrap' }}>
        <div style={{ display: 'flex', flexDirection: 'column', gap: 6 }}>
          <Link
            to="/cluster"
            style={{ display: 'inline-flex', alignItems: 'center', gap: 4, fontSize: 13, color: 'var(--accent)', textDecoration: 'none' }}
            data-testid="node-back-link"
          >
            <ArrowLeft size={14} /> Back to Cluster
          </Link>
          <div style={{ display: 'flex', alignItems: 'center', gap: 10, flexWrap: 'wrap' }}>
            <h1 style={{ margin: 0, fontSize: 22, fontWeight: 700 }} data-testid="node-detail-title">
              {resolveWorkerId(worker)}
            </h1>
            <StatusBadge status={worker.ok ? 'online' : 'offline'} />
            {worker.admission_state && <StatusBadge status={admission.status} label={admission.label} />}
          </div>
          <div className="mono" style={{ fontSize: 12, color: 'var(--muted)' }}>
            {worker.url || '—'}
          </div>
        </div>

        <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap', alignItems: 'center' }}>
          {logPipelineOptions.length > 1 && (
            <select
              className="tui-select"
              value={effectiveLogPipeline}
              onChange={(e) => setSelectedLogPipeline(e.target.value)}
              aria-label="Select assigned pipeline for manager logs"
              data-testid="node-log-pipeline-select"
            >
              {logPipelineOptions.map((p) => (
                <option key={p} value={p}>
                  {p}
                </option>
              ))}
            </select>
          )}
          <button
            type="button"
            className="tui-btn tui-btn-sm"
            disabled={!effectiveLogPipeline}
            onClick={() => setLogsOpen(true)}
            title={
              effectiveLogPipeline
                ? `Stream manager LogBufferHub logs for ${effectiveLogPipeline}`
                : 'No assigned pipelines on this worker'
            }
            data-testid="node-manager-logs-btn"
          >
            <Terminal size={14} /> Manager Logs
          </button>

          {canAdmin && worker.url && (
            isDraining ? (
              <button
                type="button"
                className="tui-btn tui-btn-sm"
                disabled={isStandby}
                title={isStandby ? standbyReason : undefined}
                onClick={() => setConfirmKind('resume')}
                data-testid="node-resume-btn"
              >
                <PlayCircle size={14} /> Resume
              </button>
            ) : (
              <button
                type="button"
                className="tui-btn tui-btn-sm tui-btn-danger"
                disabled={isStandby}
                title={isStandby ? standbyReason : undefined}
                onClick={() => setConfirmKind('drain')}
                data-testid="node-drain-btn"
              >
                <PauseCircle size={14} /> Drain
              </button>
            )
          )}

          <button
            type="button"
            className="tui-btn tui-btn-sm"
            onClick={() => void qc.invalidateQueries({ queryKey: queryKeys.clusterNodes })}
            aria-label="Refresh worker details"
          >
            <RefreshCw size={14} />
          </button>
        </div>
      </div>

      {/* Explicit note about Manager LogBufferHub */}
      <div
        role="note"
        data-testid="node-log-scope-note"
        style={{
          padding: '8px 12px',
          borderRadius: 'var(--tui-radius-sm)',
          backgroundColor: 'var(--info-bg)',
          border: '1px solid var(--info-border)',
          color: 'var(--info)',
          fontSize: 12,
        }}
      >
        Manager Logs stream from the manager&apos;s process-local <span className="mono">LogBufferHub</span> filtered to an assigned pipeline; remote worker pod stdout is not streamed through the manager.
      </div>

      {/* HA Lease & Load Metrics */}
      <section aria-label="Worker lease and load">
        <h2 className="sr-only">Lease and Load Metrics</h2>
        <KpiGrid
          columns={4}
          items={[
            {
              id: 'node-ha-lease',
              label: 'Manager HA Lease',
              value: haRole ? haRole.toUpperCase() : 'Manager',
              sub: `Leader: ${leaderId || '—'} · Epoch ${fencingEpoch ?? 0}`,
            },
            {
              id: 'node-active',
              label: 'Active Runs / Streams',
              value: `${fmtNum(worker.active_runs ?? 0)} / ${fmtNum(worker.active_streams ?? load.activeStreams)}`,
              sub: `${fmtNum(load.errors)} live errors`,
            },
            {
              id: 'node-processed',
              label: 'Records & Bytes Processed',
              value: fmtNum(load.recordsProcessed),
              sub: fmtBytes(load.bytesProcessed),
            },
            {
              id: 'node-throughput',
              label: 'Throughput (In → Out)',
              value: `${fmtRate(load.recordsInPerSec)} → ${fmtRate(load.recordsOutPerSec)}`,
              sub: `${fmtBytesRate(load.bytesInPerSec)} in · ${fmtBytesRate(load.bytesOutPerSec)} out`,
            },
          ]}
        />
      </section>

      {/* Drain Progress & Restart Runbook */}
      <section className="tui-card" style={{ padding: 16 }} data-testid="node-drain-runbook">
        <h2 style={{ margin: '0 0 10px', fontSize: 15, fontWeight: 600, display: 'flex', alignItems: 'center', gap: 8 }}>
          <Shield size={16} aria-hidden="true" />
          Admission &amp; Restart Runbook
        </h2>
        {isDraining ? (
          <div style={{ display: 'flex', flexDirection: 'column', gap: 10 }}>
            <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap' }}>
              <StatusBadge status="draining" label="draining" />
              {drain?.deadline_expired && <StatusBadge status="failed" label="deadline expired" />}
              {drain?.idle && <StatusBadge status="neutral" label="no active runs" />}
              {drain?.drained && <StatusBadge status="success" label="drained" />}
            </div>
            {drain?.started_at && (
              <div style={{ fontSize: 12, color: 'var(--muted)' }}>
                Drain started: {fmtUtcTimestamp(drain.started_at)}
              </div>
            )}
            <div
              style={{
                display: 'flex',
                alignItems: 'center',
                gap: 8,
                fontSize: 13,
                color: drain?.drained
                  ? 'var(--success)'
                  : drain?.deadline_expired
                    ? 'var(--danger)'
                    : 'var(--warning)',
                fontWeight: 500,
              }}
            >
              {drain?.drained ? (
                <>
                  <CheckCircle2 size={16} aria-hidden="true" />
                  Safe to restart — in-flight work has finished (or the drain deadline passed).
                </>
              ) : drain?.deadline_expired ? (
                <>
                  <AlertTriangle size={16} aria-hidden="true" />
                  Drain deadline expired with runs still active — inspect in-flight attempts before restarting.
                </>
              ) : (
                <>
                  <Hourglass size={16} aria-hidden="true" />
                  Not safe to restart yet — in-flight runs are still finishing.
                </>
              )}
            </div>
          </div>
        ) : (
          <div style={{ fontSize: 13, color: 'var(--muted)' }}>
            Worker is currently <strong>admitting</strong> new pipeline dispatches. Use <strong>Drain</strong> before rolling restarts to let in-flight runs finish cleanly.
          </div>
        )}
      </section>

      {/* Assigned & Running Pipelines */}
      <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(300px, 1fr))', gap: 16 }}>
        <section className="tui-card" style={{ padding: 16 }}>
          <h2 style={{ margin: '0 0 10px', fontSize: 15, fontWeight: 600 }}>
            Assigned Pipelines ({assignedPipelines.length})
          </h2>
          {assignedPipelines.length === 0 ? (
            <div style={{ fontSize: 13, color: 'var(--muted)' }}>No pipelines currently assigned.</div>
          ) : (
            <div style={{ display: 'flex', flexWrap: 'wrap', gap: 8 }}>
              {assignedPipelines.map((p) => (
                <Link
                  key={p}
                  to={`/pipelines/${encodeURIComponent(p)}`}
                  className="tui-btn tui-btn-sm"
                  style={{ color: 'var(--accent)' }}
                >
                  {p}
                </Link>
              ))}
            </div>
          )}
        </section>

        <section className="tui-card" style={{ padding: 16 }}>
          <h2 style={{ margin: '0 0 10px', fontSize: 15, fontWeight: 600 }}>
            Running Pipelines ({runningPipelines.length})
          </h2>
          {runningPipelines.length === 0 ? (
            <div style={{ fontSize: 13, color: 'var(--muted)' }}>No pipelines currently running on this node.</div>
          ) : (
            <div style={{ display: 'flex', flexWrap: 'wrap', gap: 8 }}>
              {runningPipelines.map((p) => (
                <Link
                  key={p}
                  to={`/pipelines/${encodeURIComponent(p)}`}
                  className="tui-btn tui-btn-sm"
                  style={{ color: 'var(--success)' }}
                >
                  {p}
                </Link>
              ))}
            </div>
          )}
        </section>
      </div>

      {/* Confirm Drain / Resume */}
      <ConfirmDialog
        open={confirmKind !== null}
        onOpenChange={(o) => { if (!o) setConfirmKind(null) }}
        title={confirmKind === 'drain' ? 'Drain worker' : 'Resume worker admission'}
        description={
          confirmKind === 'drain'
            ? `Initiate graceful drain on "${resolveWorkerId(worker)}"? New dispatches will stop while in-flight runs finish.`
            : `Resume admission on "${resolveWorkerId(worker)}" so it accepts new dispatches?`
        }
        confirmLabel={confirmKind === 'drain' ? 'Drain' : 'Resume'}
        danger={confirmKind === 'drain'}
        loading={busy}
        onConfirm={handleConfirm}
      />

      {/* Manager Logs Drawer */}
      <LiveLogDrawer
        open={logsOpen}
        onOpenChange={setLogsOpen}
        pipeline={effectiveLogPipeline}
        notice={`Streaming manager process-local LogBufferHub for "${effectiveLogPipeline}" (remote worker pod stdout is not streamed through the manager).`}
      />
    </div>
  )
}
