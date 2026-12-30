import { useQueryClient } from '@tanstack/react-query'
import {
  Copy,
  Download,
  FileCode2,
  GitBranch,
  Hourglass,
  LayoutTemplate,
  Pencil,
  Play,
  Plus,
  RefreshCw,
  RotateCcw,
  Square,
  Trash2,
  Upload,
  Wand2,
} from 'lucide-react'
import { useCallback, useEffect, useMemo, useRef, useState, type ChangeEvent } from 'react'
import { Link, useLocation, useNavigate } from 'react-router-dom'
import { api, ApiError } from '../api/client'
import { queryKeys, usePipelinesQuery } from '../api/queries'
import type { BulkPipelineAction, PipelineSummary, PipelineTemplate } from '../api/types'
import { BulkActionBar } from '../components/BulkActionBar'
import { ClonePipelineDialog } from '../components/ClonePipelineDialog'
import { ConfirmDialog } from '../components/ConfirmDialog'
import { EmptyState } from '../components/EmptyState'
import { ImportConflictDialog } from '../components/ImportConflictDialog'
import { StatusBadge } from '../components/StatusBadge'
import { TemplatesDialog } from '../components/TemplatesDialog'
import { useAuth } from '../context/AuthContext'
import { useClusterRole } from '../context/ClusterRoleContext'
import { useToast } from '../context/ToastContext'
import { fmtRelTime, triggerBrowserDownload } from '../lib/format'
import {
  isPipelineTransition,
  monitorTriggeredRun,
  pipelineStartFeedback,
  runOutcomeToast,
} from '../lib/runMonitor'
import { extractYamlPipelineName } from '../lib/yamlQuote'

function formatScheduleLabel(p: PipelineSummary): string {
  const type = p.schedule_type || 'manual'
  if (type === 'interval' && p.interval_seconds) {
    const s = p.interval_seconds
    if (s < 60) return `every ${s}s`
    if (s < 3600) return `every ${Math.round(s / 60)}m`
    return `every ${Math.round(s / 3600)}h`
  }
  return type
}

export function PipelinesPage() {
  const navigate = useNavigate()
  const location = useLocation()
  const qc = useQueryClient()
  const { toast } = useToast()
  const { hasRole, allowsPipeline } = useAuth()
  const { isStandby, standbyReason } = useClusterRole()

  const pipelinesQuery = usePipelinesQuery(true)
  const fileInputRef = useRef<HTMLInputElement | null>(null)
  const mountedRef = useRef(true)
  const activeRunMonitorsRef = useRef<Set<string>>(new Set())

  const [search, setSearch] = useState('')
  const [statusFilter, setStatusFilter] = useState('')
  const [typeFilter, setTypeFilter] = useState('')
  const [selected, setSelected] = useState<Set<string>>(() => new Set())
  const [uncertainBulk, setUncertainBulk] = useState('')
  const [bulkBusy, setBulkBusy] = useState(false)
  const [reloading, setReloading] = useState(false)

  // Dialog states
  const [templatesOpen, setTemplatesOpen] = useState(() => location.pathname === '/pipelines/templates')
  const [reloadConfirmOpen, setReloadConfirmOpen] = useState(false)
  const [stopTarget, setStopTarget] = useState<string | null>(null)
  const [deleteTarget, setDeleteTarget] = useState<string | null>(null)
  const [cloneTarget, setCloneTarget] = useState<string | null>(null)
  const [importConflict, setImportConflict] = useState<{ name: string; yaml: string } | null>(null)

  useEffect(() => {
    mountedRef.current = true
    const monitors = activeRunMonitorsRef.current
    return () => {
      mountedRef.current = false
      monitors.clear()
    }
  }, [])

  // Deep-link support: sync TemplatesDialog with #/pipelines/templates route transitions
  useEffect(() => {
    setTemplatesOpen(location.pathname === '/pipelines/templates')
  }, [location.pathname])

  const handleTemplatesOpenChange = useCallback(
    (nextOpen: boolean) => {
      setTemplatesOpen(nextOpen)
      if (!nextOpen && location.pathname === '/pipelines/templates') {
        navigate('/pipelines', { replace: true })
      }
    },
    [location.pathname, navigate],
  )

  const pipelines = useMemo(() => pipelinesQuery.data || [], [pipelinesQuery.data])

  const filtered = useMemo(() => {
    const q = search.trim().toLowerCase()
    return pipelines.filter(
      (p) =>
        (!q || p.name.toLowerCase().includes(q) || (p.description || '').toLowerCase().includes(q)) &&
        (!statusFilter || p.status === statusFilter) &&
        (!typeFilter || p.schedule_type === typeFilter),
    )
  }, [pipelines, search, statusFilter, typeFilter])

  // Drop stale selections when pipelines list changes
  useEffect(() => {
    const existing = new Set(pipelines.map((p) => p.name))
    setSelected((prev) => {
      let changed = false
      const next = new Set<string>()
      for (const name of prev) {
        if (existing.has(name)) next.add(name)
        else changed = true
      }
      return changed ? next : prev
    })
  }, [pipelines])

  const refreshList = useCallback(async () => {
    await qc.invalidateQueries({ queryKey: queryKeys.pipelines })
    await pipelinesQuery.refetch()
  }, [qc, pipelinesQuery])

  const canOperate = hasRole('operator')
  const canAdmin = hasRole('admin')

  const selectableFiltered = useMemo(
    () => filtered.filter((p) => allowsPipeline(p.name)),
    [filtered, allowsPipeline],
  )

  const allVisibleSelected =
    selectableFiltered.length > 0 && selectableFiltered.every((p) => selected.has(p.name))

  const toggleSelectAll = () => {
    if (allVisibleSelected) {
      setSelected((prev) => {
        const next = new Set(prev)
        for (const p of selectableFiltered) next.delete(p.name)
        return next
      })
    } else {
      setSelected((prev) => {
        const next = new Set(prev)
        for (const p of selectableFiltered) next.add(p.name)
        return next
      })
    }
  }

  const toggleSelectOne = (name: string) => {
    setSelected((prev) => {
      const next = new Set(prev)
      if (next.has(name)) next.delete(name)
      else next.add(name)
      return next
    })
  }

  const handleStart = async (name: string) => {
    try {
      const result = await api.pipelines.start(name)
      const fb = pipelineStartFeedback(name, result)
      toast(fb.message, fb.tone)
      await refreshList()
    } catch (err) {
      toast((err as Error).message, 'error')
    }
  }

  const handleStopConfirm = async () => {
    if (!stopTarget) return
    const name = stopTarget
    setStopTarget(null)
    try {
      await api.pipelines.stop(name)
      toast(`Stopped ${name}`, 'success')
      await refreshList()
    } catch (err) {
      toast((err as Error).message, 'error')
    }
  }

  const handleRun = async (name: string) => {
    try {
      const result = await api.pipelines.run(name)
      if (result?.operation_id) {
        toast(`Run triggered for ${name} — receipt ${String(result.operation_id).slice(0, 8)}`, 'info')
      } else {
        toast(`Run triggered for ${name}`, 'info')
      }
      await refreshList()
      if (result?.run_id) {
        const runId = String(result.run_id)
        if (!activeRunMonitorsRef.current.has(runId)) {
          activeRunMonitorsRef.current.add(runId)
          void monitorTriggeredRun(runId, {
            isActive: () => mountedRef.current && activeRunMonitorsRef.current.has(runId),
            pollMs: 1200,
          })
            .then(async (run) => {
              activeRunMonitorsRef.current.delete(runId)
              if (!mountedRef.current) return
              await refreshList()
              const feedback = runOutcomeToast(run, { name })
              if (feedback) toast(feedback.message, feedback.tone)
            })
            .catch((err) => {
              activeRunMonitorsRef.current.delete(runId)
              if (mountedRef.current) toast(`Run monitor error: ${(err as Error).message}`, 'error')
            })
        }
      }
    } catch (err) {
      toast((err as Error).message, 'error')
    }
  }

  const handleDeleteConfirm = async () => {
    if (!deleteTarget) return
    const name = deleteTarget
    setDeleteTarget(null)
    try {
      await api.pipelines.delete(name)
      toast(`Deleted ${name}`, 'success')
      setSelected((prev) => {
        const next = new Set(prev)
        next.delete(name)
        return next
      })
      await refreshList()
    } catch (err) {
      toast((err as Error).message, 'error')
    }
  }

  const handleDownload = async (name: string) => {
    try {
      const detail = await api.pipelines.download(name)
      const yaml = detail.yaml || detail.raw || JSON.stringify(detail, null, 2)
      triggerBrowserDownload(new Blob([yaml], { type: 'text/yaml;charset=utf-8' }), `${name}.yaml`)
    } catch (err) {
      toast((err as Error).message, 'error')
    }
  }

  const handleReloadConfirm = async () => {
    setReloadConfirmOpen(false)
    setReloading(true)
    try {
      await api.pipelines.reload()
      toast('Pipelines reloaded', 'success')
      await refreshList()
    } catch (err) {
      toast((err as Error).message, 'error')
    } finally {
      setReloading(false)
    }
  }

  const handleImportFile = async (e: ChangeEvent<HTMLInputElement>) => {
    const file = e.target.files?.[0]
    e.target.value = ''
    if (!file) return
    const yaml = await file.text()
    const name = extractYamlPipelineName(yaml) || 'unknown'
    const exists = pipelines.some((p) => p.name === name)
    if (!exists) {
      try {
        await api.pipelines.create(yaml)
        toast(`Imported ${name}`, 'success')
        await refreshList()
      } catch (err) {
        toast((err as Error).message, 'error')
      }
      return
    }
    setImportConflict({ name, yaml })
  }

  const handleBulkExecute = async (action: BulkPipelineAction, names: string[]) => {
    if (bulkBusy || uncertainBulk || !names.length) return
    setBulkBusy(true)
    try {
      const res = await api.pipelines.bulk(action, names)
      if (res.failed === 0) {
        toast(`Bulk ${action}: ${res.succeeded} succeeded`, 'success')
      } else {
        toast(`Bulk ${action}: ${res.succeeded} succeeded, ${res.failed} failed`, 'warning')
      }
      setSelected(new Set())
      await refreshList()
    } catch (err) {
      if (err instanceof ApiError && err.status >= 400 && err.status < 500 && err.status !== 408) {
        toast(err.message, 'error')
      } else {
        setSelected(new Set())
        setUncertainBulk(`No receipt for bulk ${action} on ${names.join(', ')}. The server may still be working. Check pipeline status and operations before sending another action.`)
        await pipelinesQuery.refetch()
      }
    } finally {
      setBulkBusy(false)
    }
  }

  const handleTemplateDeploy = (template: PipelineTemplate) => {
    setTemplatesOpen(false)
    navigate(`/editor?template=${encodeURIComponent(template.name)}&return=pipelines`)
  }

  const selectedNames = useMemo(() => Array.from(selected), [selected])

  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 16 }}>
      {/* Header */}
      <div
        style={{
          display: 'flex',
          alignItems: 'center',
          justifyContent: 'space-between',
          flexWrap: 'wrap',
          gap: 12,
        }}
      >
        <div>
          <h1 style={{ margin: 0, fontSize: 22, fontWeight: 700, color: 'var(--text)' }}>Pipelines</h1>
          <p style={{ margin: '2px 0 0', fontSize: 13, color: 'var(--muted)' }}>
            Manage streaming, scheduled, and manual data pipelines.
          </p>
        </div>

        <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
          {canAdmin ? (
            <>
              <button
                type="button"
                className="tui-btn tui-btn-primary"
                onClick={() => navigate('/editor?return=pipelines')}
                data-testid="pl-new-btn"
              >
                <Plus size={15} /> New Pipeline
              </button>
              <button
                type="button"
                className="tui-btn"
                onClick={() => navigate('/create?return=pipelines')}
                data-testid="pl-wizard-btn"
              >
                <Wand2 size={15} /> Pipeline Wizard
              </button>
              <button
                type="button"
                className="tui-btn"
                disabled={isStandby}
                title={isStandby ? standbyReason : undefined}
                onClick={() => fileInputRef.current?.click()}
                data-testid="pl-import-btn"
              >
                <Upload size={15} /> Import YAML
              </button>
              <input
                ref={fileInputRef}
                type="file"
                accept=".yaml,.yml"
                style={{ display: 'none' }}
                onChange={(e) => void handleImportFile(e)}
                data-testid="pl-import-input"
              />
            </>
          ) : null}

          <button
            type="button"
            className="tui-btn"
            onClick={() => setTemplatesOpen(true)}
            data-testid="pl-templates-btn"
          >
            <LayoutTemplate size={15} /> Templates
          </button>

          <Link to="/graph" className="tui-btn" data-testid="pl-graph-btn">
            <GitBranch size={15} /> Graph
          </Link>

          {canAdmin ? (
            <button
              type="button"
              className="tui-btn"
              disabled={reloading || isStandby}
              title={isStandby ? standbyReason : undefined}
              onClick={() => setReloadConfirmOpen(true)}
              data-testid="pl-reload-btn"
            >
              <RotateCcw size={15} /> Reload
            </button>
          ) : null}

          <button
            type="button"
            className="tui-btn"
            onClick={() => void refreshList()}
            disabled={pipelinesQuery.isFetching}
            aria-label="Refresh pipelines"
            data-testid="pl-refresh-btn"
          >
            <RefreshCw size={15} />
          </button>
        </div>
      </div>

      {/* Filters */}
      <div
        className="tui-card"
        style={{
          padding: 12,
          display: 'flex',
          alignItems: 'center',
          flexWrap: 'wrap',
          gap: 10,
        }}
      >
        <input
          type="search"
          className="tui-input"
          placeholder="Filter pipelines by name…"
          value={search}
          onChange={(e) => setSearch(e.target.value)}
          style={{ flex: '1 1 220px' }}
          aria-label="Search pipelines"
          data-testid="pl-search"
        />
        <select
          className="tui-select"
          value={statusFilter}
          onChange={(e) => setStatusFilter(e.target.value)}
          aria-label="Filter by status"
          data-testid="pl-status-filter"
        >
          <option value="">All statuses</option>
          <option value="running">running</option>
          <option value="scheduled">scheduled</option>
          <option value="stopped">stopped</option>
          <option value="error">error</option>
          <option value="stopping">stopping</option>
          <option value="draining">draining</option>
          <option value="degraded">degraded</option>
        </select>
        <select
          className="tui-select"
          value={typeFilter}
          onChange={(e) => setTypeFilter(e.target.value)}
          aria-label="Filter by schedule type"
          data-testid="pl-type-filter"
        >
          <option value="">All schedules</option>
          <option value="stream">stream</option>
          <option value="interval">interval</option>
          <option value="cron">cron</option>
          <option value="manual">manual</option>
        </select>
        <span style={{ fontSize: 12, color: 'var(--muted)', marginLeft: 'auto' }} aria-live="polite">
          {filtered.length} of {pipelines.length} pipeline{pipelines.length === 1 ? '' : 's'}
        </span>
      </div>

      {/* Bulk action bar */}
      {uncertainBulk && <div role="alert" className="tui-card" data-testid="bulk-uncertain">
        <p>{uncertainBulk}</p>
        <button type="button" className="tui-btn" disabled={bulkBusy} onClick={async () => {
          const current = await pipelinesQuery.refetch()
          if (current.isSuccess) { setSelected(new Set()); setUncertainBulk('') }
          else toast('Could not refresh pipeline state. No action was resent.', 'error')
        }}>Refresh and clear selection</button>
      </div>}
      <BulkActionBar
        selectedNames={selectedNames}
        busy={bulkBusy || Boolean(uncertainBulk)}
        onClear={() => setSelected(new Set())}
        onExecute={handleBulkExecute}
      />

      {/* Pipelines Table */}
      <div className="tui-card tui-table-scroll" aria-busy={pipelinesQuery.isLoading}>
        {pipelinesQuery.isLoading ? (
          <table className="tui-table" aria-label="Loading pipelines">
            <thead>
              <tr>
                {canOperate ? <th style={{ width: 36 }} /> : null}
                <th>Name</th>
                <th>Source</th>
                <th>Sinks</th>
                <th>Schedule</th>
                <th>Status</th>
                <th>Last Run</th>
                <th>Last Status</th>
                <th style={{ textAlign: 'right' }}>Actions</th>
              </tr>
            </thead>
            <tbody>
              {Array.from({ length: 5 }).map((_, idx) => (
                <tr key={`pl-sk-${idx}`}>
                  {canOperate ? (
                    <td><span className="tui-skeleton" style={{ height: 14, width: 14 }} /></td>
                  ) : null}
                  <td><span className="tui-skeleton" style={{ height: 14, width: '72%' }} /></td>
                  <td><span className="tui-skeleton" style={{ height: 14, width: '58%' }} /></td>
                  <td><span className="tui-skeleton" style={{ height: 14, width: '64%' }} /></td>
                  <td><span className="tui-skeleton" style={{ height: 18, width: 64, borderRadius: 9999 }} /></td>
                  <td><span className="tui-skeleton" style={{ height: 18, width: 68, borderRadius: 9999 }} /></td>
                  <td><span className="tui-skeleton" style={{ height: 14, width: '55%' }} /></td>
                  <td><span className="tui-skeleton" style={{ height: 18, width: 60, borderRadius: 9999 }} /></td>
                  <td><span className="tui-skeleton" style={{ height: 22, width: 72, marginLeft: 'auto' }} /></td>
                </tr>
              ))}
            </tbody>
          </table>
        ) : filtered.length === 0 ? (
          <EmptyState
            icon={<FileCode2 size={28} />}
            title="No pipelines found"
            description={
              pipelines.length === 0
                ? 'Create a pipeline with the 5-step wizard, YAML editor, or starter templates.'
                : 'Adjust your search or filter criteria.'
            }
          />
        ) : (
          <table className="tui-table" data-testid="pipelines-table">
            <thead>
              <tr>
                {canOperate ? (
                  <th style={{ width: 36 }}>
                    <input
                      type="checkbox"
                      checked={allVisibleSelected}
                      onChange={toggleSelectAll}
                      aria-label="Select all visible pipelines"
                      data-testid="pl-select-all"
                    />
                  </th>
                ) : null}
                <th>Name</th>
                <th>Source</th>
                <th>Sinks</th>
                <th>Schedule</th>
                <th>Status</th>
                <th>Last Run</th>
                <th>Last Status</th>
                <th style={{ textAlign: 'right' }}>Actions</th>
              </tr>
            </thead>
            <tbody>
              {filtered.map((p) => {
                const allowed = allowsPipeline(p.name)
                const isActive = p.status === 'running' || p.status === 'scheduled'
                const isTransition = isPipelineTransition(p.status)
                const isManual = p.schedule_type === 'manual'
                const sinkList = Array.isArray(p.sinks)
                  ? p.sinks.map((s) => s.type || String(s)).join(', ')
                  : '—'

                return (
                  <tr key={p.name} data-pipeline-name={p.name} data-testid={`pl-row-${p.name}`}>
                    {canOperate ? (
                      <td>
                        <input
                          type="checkbox"
                          checked={selected.has(p.name)}
                          disabled={!allowed}
                          onChange={() => toggleSelectOne(p.name)}
                          aria-label={`Select pipeline ${p.name}`}
                          data-testid={`pl-select-${p.name}`}
                        />
                      </td>
                    ) : null}
                    <td style={{ fontWeight: 600 }}>
                      <Link
                        to={`/pipelines/${encodeURIComponent(p.name)}`}
                        style={{ color: 'var(--text)', textDecoration: 'none' }}
                      >
                        {p.name}
                      </Link>
                    </td>
                    <td className="mono" style={{ color: 'var(--muted)', fontSize: 12 }}>
                      {p.source?.type || '—'}
                    </td>
                    <td className="mono" style={{ color: 'var(--muted)', fontSize: 12 }}>
                      {sinkList || '—'}
                    </td>
                    <td>
                      <StatusBadge status={formatScheduleLabel(p)} />
                    </td>
                    <td>
                      <StatusBadge status={p.status} />
                    </td>
                    <td className="tabular-nums" style={{ color: 'var(--muted)', fontSize: 12 }}>
                      {p.last_run ? fmtRelTime(p.last_run) : '—'}
                    </td>
                    <td>{p.last_run_status ? <StatusBadge status={p.last_run_status} /> : '—'}</td>
                    <td style={{ textAlign: 'right', whiteSpace: 'nowrap' }}>
                      <div style={{ display: 'inline-flex', alignItems: 'center', gap: 4 }}>
                        {canOperate && allowed ? (
                          isTransition ? (
                            <button
                              type="button"
                              className="tui-btn tui-btn-sm"
                              disabled
                              title={
                                p.status === 'draining'
                                  ? 'Draining — finishing in-flight runs'
                                  : 'Stopping — waiting for in-flight work to finish'
                              }
                              aria-label={`${p.name} is ${p.status}`}
                            >
                              <Hourglass size={14} />
                            </button>
                          ) : isActive ? (
                            <button
                              type="button"
                              className="tui-btn tui-btn-danger tui-btn-sm"
                              disabled={isStandby}
                              title={isStandby ? standbyReason : 'Stop'}
                              aria-label={`Stop ${p.name}`}
                              data-testid={`pl-stop-${p.name}`}
                              onClick={() => setStopTarget(p.name)}
                            >
                              <Square size={14} />
                            </button>
                          ) : isManual ? (
                            <button
                              type="button"
                              className="tui-btn tui-btn-primary tui-btn-sm"
                              disabled={isStandby}
                              title={isStandby ? standbyReason : 'Run now'}
                              aria-label={`Run ${p.name} now`}
                              data-testid={`pl-run-${p.name}`}
                              onClick={() => void handleRun(p.name)}
                            >
                              <Play size={14} />
                            </button>
                          ) : (
                            <button
                              type="button"
                              className="tui-btn tui-btn-primary tui-btn-sm"
                              disabled={isStandby}
                              title={isStandby ? standbyReason : 'Start'}
                              aria-label={`Start ${p.name}`}
                              data-testid={`pl-start-${p.name}`}
                              onClick={() => void handleStart(p.name)}
                            >
                              <Play size={14} />
                            </button>
                          )
                        ) : null}

                        {canAdmin && allowed ? (
                          <>
                            <button
                              type="button"
                              className="tui-btn tui-btn-sm"
                              title="Edit YAML"
                              aria-label={`Edit ${p.name}`}
                              data-testid={`pl-edit-${p.name}`}
                              onClick={() =>
                                navigate(`/editor/${encodeURIComponent(p.name)}?return=pipelines`)
                              }
                            >
                              <Pencil size={14} />
                            </button>
                            <button
                              type="button"
                              className="tui-btn tui-btn-sm"
                              disabled={isStandby}
                              title={isStandby ? standbyReason : 'Clone pipeline'}
                              aria-label={`Clone ${p.name}`}
                              data-testid={`pl-clone-${p.name}`}
                              onClick={() => setCloneTarget(p.name)}
                            >
                              <Copy size={14} />
                            </button>
                          </>
                        ) : null}

                        <button
                          type="button"
                          className="tui-btn tui-btn-sm"
                          title="Export YAML"
                          aria-label={`Export YAML for ${p.name}`}
                          data-testid={`pl-download-${p.name}`}
                          onClick={() => void handleDownload(p.name)}
                        >
                          <Download size={14} />
                        </button>

                        {canAdmin && allowed ? (
                          <button
                            type="button"
                            className="tui-btn tui-btn-danger tui-btn-sm"
                            disabled={isStandby}
                            title={isStandby ? standbyReason : 'Delete pipeline'}
                            aria-label={`Delete ${p.name}`}
                            data-testid={`pl-delete-${p.name}`}
                            onClick={() => setDeleteTarget(p.name)}
                          >
                            <Trash2 size={14} />
                          </button>
                        ) : null}
                      </div>
                    </td>
                  </tr>
                )
              })}
            </tbody>
          </table>
        )}
      </div>

      {/* Modals */}
      <TemplatesDialog
        open={templatesOpen}
        onOpenChange={handleTemplatesOpenChange}
        onDeploy={handleTemplateDeploy}
      />

      <ClonePipelineDialog
        open={Boolean(cloneTarget)}
        onOpenChange={(open) => {
          if (!open) setCloneTarget(null)
        }}
        sourceName={cloneTarget}
        onCloned={() => refreshList()}
      />

      <ImportConflictDialog
        open={Boolean(importConflict)}
        onOpenChange={(open) => {
          if (!open) setImportConflict(null)
        }}
        pipelineName={importConflict?.name ?? ''}
        uploadedYaml={importConflict?.yaml ?? ''}
        onResolved={() => refreshList()}
      />

      <ConfirmDialog
        open={reloadConfirmOpen}
        onOpenChange={setReloadConfirmOpen}
        title="Reload pipelines"
        description="Re-scans the pipelines directory and re-syncs all pipelines from disk. Pipelines created or edited only in this UI are kept; running streams restart."
        confirmLabel="Reload"
        danger
        loading={reloading}
        onConfirm={handleReloadConfirm}
      />

      <ConfirmDialog
        open={Boolean(stopTarget)}
        onOpenChange={(open) => {
          if (!open) setStopTarget(null)
        }}
        title="Stop pipeline"
        description={`Stop "${stopTarget ?? ''}"? Active execution stops and the pipeline stays stopped until you start it again. Queued manual runs are cancelled.`}
        confirmLabel="Stop"
        danger
        onConfirm={handleStopConfirm}
      />

      <ConfirmDialog
        open={Boolean(deleteTarget)}
        onOpenChange={(open) => {
          if (!open) setDeleteTarget(null)
        }}
        title="Delete pipeline"
        description={`Delete pipeline "${deleteTarget ?? ''}"? This cannot be undone.`}
        confirmLabel="Delete"
        danger
        onConfirm={handleDeleteConfirm}
      />
    </div>
  )
}
