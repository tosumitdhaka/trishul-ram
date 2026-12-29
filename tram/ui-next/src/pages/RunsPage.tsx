import { useQuery } from '@tanstack/react-query'
import { ChevronDown, ChevronRight, Download, Pause, Play, RefreshCw } from 'lucide-react'
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react'
import { Link, useSearchParams } from 'react-router-dom'
import { api } from '../api/client'
import { queryKeys, usePipelinesQuery } from '../api/queries'
import type { RunRecord } from '../api/types'
import { DataTable, type DataTableColumn } from '../components/DataTable'
import { StatusBadge } from '../components/StatusBadge'
import { useToast } from '../context/ToastContext'
import {
  fmtBytes,
  fmtDuration,
  fmtLocalTime,
  fmtNum,
  fmtRelTime,
  groupDuplicateMessages,
  triggerBrowserDownload,
} from '../lib/format'
import { getPollIntervalMs } from '../lib/storage'

const PAGE_LIMIT = 200
const CSV_LIMIT = 1000

function normalizeFromDt(raw: string): string | undefined {
  const trimmed = raw.trim()
  if (!trimmed) return undefined
  if (/^\d{4}-\d{2}-\d{2}$/.test(trimmed)) {
    return `${trimmed}T00:00:00Z`
  }
  return trimmed
}

export function RunsPage() {
  const [searchParams, setSearchParams] = useSearchParams()
  const { toast } = useToast()

  const pipelineFilter = searchParams.get('pipeline') || ''
  const statusFilter = searchParams.get('status') || ''
  const fromFilter = searchParams.get('from') || ''

  const [autoRefreshEnabled, setAutoRefreshEnabled] = useState(true)
  const [fromInput, setFromInput] = useState(fromFilter)
  const [extraRows, setExtraRows] = useState<RunRecord[]>([])
  const [offset, setOffset] = useState(0)
  const [lastPageCount, setLastPageCount] = useState<number | null>(null)
  const [loadingMore, setLoadingMore] = useState(false)
  const [exporting, setExporting] = useState(false)
  const [expandedIds, setExpandedIds] = useState<Set<string>>(() => new Set())

  const isPaginatedBeyondPage1 = offset > 0
  const hasFilters = Boolean(pipelineFilter || statusFilter || fromFilter)

  useEffect(() => {
    setFromInput(fromFilter)
  }, [fromFilter])

  useEffect(() => {
    if (fromInput === fromFilter) return
    const timer = window.setTimeout(() => {
      const next = new URLSearchParams(searchParams)
      if (fromInput.trim()) next.set('from', fromInput.trim())
      else next.delete('from')
      setSearchParams(next, { replace: true })
    }, 200)
    return () => window.clearTimeout(timer)
  }, [fromInput, fromFilter, searchParams, setSearchParams])

  const pageVersion = useRef(0)
  useLayoutEffect(() => {
    pageVersion.current++
    setLoadingMore(false)
    setExpandedIds(new Set())
    setExtraRows([])
    setOffset(0)
    setLastPageCount(null)
    return () => { pageVersion.current++ }
  }, [pipelineFilter, statusFilter, fromFilter])

  const pipelinesQuery = usePipelinesQuery(true)

  const filterParams = useMemo(
    () => ({
      pipeline: pipelineFilter || undefined,
      status: statusFilter || undefined,
      from_dt: normalizeFromDt(fromFilter),
    }),
    [pipelineFilter, statusFilter, fromFilter],
  )

  const runsQuery = useQuery({
    queryKey: queryKeys.runs({ ...filterParams, limit: PAGE_LIMIT, offset: 0 }),
    queryFn: () => api.runs.list({ ...filterParams, limit: PAGE_LIMIT, offset: 0 }),
    refetchInterval: () => (autoRefreshEnabled && !isPaginatedBeyondPage1 ? getPollIntervalMs() : false),
  })

  const countQuery = useQuery({
    queryKey: queryKeys.runsCount(filterParams),
    queryFn: () => api.runs.count(filterParams),
    refetchInterval: () => (autoRefreshEnabled && !isPaginatedBeyondPage1 ? getPollIntervalMs() : false),
  })

  const rows = useMemo(() => {
    const firstPage = runsQuery.data || []
    if (extraRows.length === 0) return firstPage
    const seen = new Set(firstPage.map((r) => r.run_id))
    return [...firstPage, ...extraRows.filter((r) => !seen.has(r.run_id))]
  }, [runsQuery.data, extraRows])

  const serverTotal = countQuery.data?.total ?? null
  const lastFetchedCount = offset === 0 ? (runsQuery.data?.length ?? 0) : (lastPageCount ?? 0)
  const canLoadMore =
    serverTotal !== null
      ? rows.length < serverTotal && lastFetchedCount >= PAGE_LIMIT
      : lastFetchedCount === PAGE_LIMIT

  const setFilter = (key: 'pipeline' | 'status' | 'from', value: string) => {
    const next = new URLSearchParams(searchParams)
    if (value) next.set(key, value)
    else next.delete(key)
    setSearchParams(next, { replace: true })
  }

  const clearFilters = () => setSearchParams({}, { replace: true })

  const toggleExpand = useCallback((runId: string) => {
    setExpandedIds((prev) => {
      const next = new Set(prev)
      if (next.has(runId)) next.delete(runId)
      else next.add(runId)
      return next
    })
  }, [])

  const handleLoadMore = async () => {
    const version = pageVersion.current
    setLoadingMore(true)
    try {
      const nextOffset = offset + PAGE_LIMIT
      const more = await api.runs.list({ ...filterParams, limit: PAGE_LIMIT, offset: nextOffset })
      if (version !== pageVersion.current) return
      setOffset(nextOffset)
      setLastPageCount(more.length)
      setExtraRows((prev) => [...prev, ...more])
      if (autoRefreshEnabled && offset === 0) {
        toast('Auto-refresh paused while browsing older pages — click Resume to return to page 1', 'info')
      }
    } catch (err) {
      if (version === pageVersion.current) toast(err instanceof Error ? err.message : 'Failed to load more runs', 'error')
    } finally {
      if (version === pageVersion.current) setLoadingMore(false)
    }
  }

  const handleExportCsv = async () => {
    setExporting(true)
    try {
      if (serverTotal !== null && serverTotal > CSV_LIMIT) {
        toast(`Export capped at ${CSV_LIMIT} most recent matching runs (out of ${fmtNum(serverTotal)})`, 'warning')
      }
      const blob = await api.runs.exportCsv({ ...filterParams, limit: CSV_LIMIT })
      const stamp = new Date().toISOString().slice(0, 19).replace(/[:T]/g, '-')
      triggerBrowserDownload(blob, `tram-runs-${stamp}.csv`)
      toast('CSV exported', 'success')
    } catch (err) {
      toast(err instanceof Error ? err.message : 'CSV export failed', 'error')
    } finally {
      setExporting(false)
    }
  }

  const columns: DataTableColumn<RunRecord>[] = [
    {
      key: 'expand',
      header: '',
      width: 36,
      render: (r) => {
        const isOpen = expandedIds.has(r.run_id)
        return (
          <button
            type="button"
            className="tui-btn tui-btn-ghost tui-btn-sm"
            aria-expanded={isOpen}
            aria-label={isOpen ? `Collapse run ${r.run_id}` : `Expand run ${r.run_id}`}
            onClick={() => toggleExpand(r.run_id)}
            style={{ minHeight: 26, padding: 4 }}
          >
            {isOpen ? <ChevronDown size={14} /> : <ChevronRight size={14} />}
          </button>
        )
      },
    },
    {
      key: 'run_id',
      header: 'Run ID',
      render: (r) => (
        <Link
          to={`/runs/${encodeURIComponent(r.run_id)}`}
          className="mono"
          title={r.run_id}
          style={{ color: 'var(--accent)', textDecoration: 'none', fontSize: 12 }}
        >
          {r.run_id.slice(0, 8)}
        </Link>
      ),
    },
    {
      key: 'pipeline',
      header: 'Pipeline',
      render: (r) => (
        <Link
          to={`/pipelines/${encodeURIComponent(r.pipeline)}?tab=runs`}
          style={{ color: 'var(--text)', textDecoration: 'none', fontWeight: 500 }}
        >
          {r.pipeline}
        </Link>
      ),
    },
    {
      key: 'outcome',
      header: 'Outcome',
      render: (r) => <StatusBadge status={r.outcome || r.status} />,
    },
    {
      key: 'started',
      header: 'Started',
      render: (r) => (
        <span className="tabular-nums" title={fmtLocalTime(r.started_at)} style={{ color: 'var(--muted)' }}>
          {fmtRelTime(r.started_at)}
        </span>
      ),
    },
    {
      key: 'duration',
      header: 'Duration',
      align: 'right',
      render: (r) => <span className="tabular-nums">{fmtDuration(r.started_at, r.finished_at)}</span>,
    },
    {
      key: 'records_in',
      header: 'In',
      align: 'right',
      render: (r) => <span className="tabular-nums">{fmtNum(r.records_in)}</span>,
    },
    {
      key: 'records_out',
      header: 'Out',
      align: 'right',
      render: (r) => <span className="tabular-nums">{fmtNum(r.records_out)}</span>,
    },
    {
      key: 'skipped',
      header: 'Skipped',
      align: 'right',
      render: (r) => (
        <span className="tabular-nums" style={{ color: r.records_skipped > 0 ? 'var(--warning)' : 'var(--muted)' }}>
          {fmtNum(r.records_skipped)}
        </span>
      ),
    },
    {
      key: 'dlq',
      header: 'DLQ',
      align: 'right',
      render: (r) => (
        <span className="tabular-nums" style={{ color: r.dlq_count > 0 ? 'var(--danger)' : 'var(--muted)' }}>
          {fmtNum(r.dlq_count)}
        </span>
      ),
    },
    {
      key: 'bytes',
      header: 'Volume',
      align: 'right',
      render: (r) => <span className="tabular-nums">{fmtBytes((r.bytes_in || 0) + (r.bytes_out || 0))}</span>,
    },
    {
      key: 'node',
      header: 'Node',
      render: (r) => <span className="mono" style={{ fontSize: 12, color: 'var(--muted)' }}>{r.node || '—'}</span>,
    },
  ]

  const isAutoRefreshActive = autoRefreshEnabled && !isPaginatedBeyondPage1
  const handleToggleAutoRefresh = () => {
    if (isPaginatedBeyondPage1) {
      pageVersion.current++
      setLoadingMore(false)
      setExtraRows([])
      setOffset(0)
      setLastPageCount(null)
      setAutoRefreshEnabled(true)
      void runsQuery.refetch()
      void countQuery.refetch()
      return
    }
    setAutoRefreshEnabled((prev) => !prev)
  }

  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 16 }}>
      <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 12, flexWrap: 'wrap' }}>
        <div>
          <h1 style={{ margin: 0, fontSize: 22, fontWeight: 700 }}>Run History</h1>
          <div
            aria-live="polite"
            className="tabular-nums"
            style={{ fontSize: 12, color: 'var(--muted)', marginTop: 2 }}
            data-testid="runs-count-summary"
          >
            {runsQuery.isError && !runsQuery.data ? 'Run history unavailable' : serverTotal !== null ? `Showing ${fmtNum(rows.length)} of ${fmtNum(serverTotal)} runs` : `Showing ${fmtNum(rows.length)} runs${canLoadMore ? ' (more available)' : ''}`}
          </div>
        </div>
        <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
          <button
            type="button"
            aria-pressed={isAutoRefreshActive}
            className="tui-btn"
            style={
              isAutoRefreshActive
                ? { borderColor: 'var(--accent)', color: 'var(--accent)', backgroundColor: 'var(--nav-active-bg)' }
                : undefined
            }
            onClick={handleToggleAutoRefresh}
            data-testid="runs-autorefresh-btn"
          >
            {isAutoRefreshActive ? <Pause size={14} /> : <Play size={14} />}
            {isAutoRefreshActive ? 'Auto-refresh On' : isPaginatedBeyondPage1 ? 'Auto-refresh Paused (Page 2+)' : 'Auto-refresh Paused'}
          </button>
          <button
            type="button"
            className="tui-btn"
            onClick={() => { void runsQuery.refetch(); void countQuery.refetch() }}
          >
            <RefreshCw size={14} />
            Refresh
          </button>
          <button
            type="button"
            className="tui-btn"
            onClick={() => void handleExportCsv()}
            disabled={exporting}
            data-testid="runs-export-csv-btn"
          >
            <Download size={14} />
            {exporting ? 'Exporting…' : 'Export CSV'}
          </button>
        </div>
      </div>

      <section className="tui-card" style={{ padding: 14 }}>
        <h2 className="sr-only">Filters</h2>
        <div style={{ display: 'flex', gap: 12, flexWrap: 'wrap', alignItems: 'flex-end' }}>
          <label style={{ display: 'flex', flexDirection: 'column', gap: 4, fontSize: 12, color: 'var(--muted)' }}>
            Pipeline
            <select
              className="tui-select"
              value={pipelineFilter}
              onChange={(e) => setFilter('pipeline', e.target.value)}
              data-testid="runs-filter-pipeline"
            >
              <option value="">All pipelines</option>
              {(pipelinesQuery.data || []).map((p) => (
                <option key={p.name} value={p.name}>{p.name}</option>
              ))}
            </select>
          </label>

          <label style={{ display: 'flex', flexDirection: 'column', gap: 4, fontSize: 12, color: 'var(--muted)' }}>
            Status
            <select
              className="tui-select"
              value={statusFilter}
              onChange={(e) => setFilter('status', e.target.value)}
              data-testid="runs-filter-status"
            >
              <option value="">All statuses</option>
              <option value="success">Success</option>
              <option value="partial">Partial</option>
              <option value="failed">Failed</option>
              <option value="aborted">Aborted</option>
              <option value="running">Running</option>
              <option value="queued">Queued</option>
            </select>
          </label>

          <label style={{ display: 'flex', flexDirection: 'column', gap: 4, fontSize: 12, color: 'var(--muted)' }}>
            Started after
            <input
              type="text"
              className="tui-input"
              placeholder="YYYY-MM-DD or ISO timestamp"
              value={fromInput}
              onChange={(e) => setFromInput(e.target.value)}
              data-testid="runs-filter-from"
            />
          </label>

          {hasFilters && (
            <button
              type="button"
              className="tui-btn tui-btn-sm"
              onClick={clearFilters}
            >
              Clear filters
            </button>
          )}
        </div>
      </section>

      {runsQuery.isError && <div role="alert" className="tui-card">
        Could not load run history. {runsQuery.error.message}{' '}
        <button type="button" className="tui-btn" onClick={() => void runsQuery.refetch()}>Retry</button>
      </div>}
      {(!runsQuery.isError || rows.length > 0) && <DataTable
        columns={columns}
        rows={rows}
        getRowKey={(r) => r.run_id}
        expandedKeys={expandedIds}
        loading={runsQuery.isLoading}
        ariaLabel="Run history"
        emptyMessage={hasFilters ? 'No runs match the current filters.' : 'No pipeline runs recorded yet.'}
        emptyAction={
          hasFilters ? (
            <button
              type="button"
              className="tui-btn tui-btn-sm"
              onClick={clearFilters}
              data-testid="runs-empty-clear-filters"
            >
              Clear filters
            </button>
          ) : undefined
        }
        renderExpanded={(r) => {
          const grouped = groupDuplicateMessages(r.errors)
          return (
            <div style={{ display: 'flex', flexDirection: 'column', gap: 8, fontSize: 13 }}>
              <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', flexWrap: 'wrap', gap: 8 }}>
                <span className="mono" style={{ fontSize: 12 }}>Run ID: {r.run_id}</span>
                <Link to={`/runs/${encodeURIComponent(r.run_id)}`} className="tui-btn tui-btn-sm">
                  Open full run detail →
                </Link>
              </div>
              {r.error && (
                <div style={{ color: 'var(--danger)' }}>
                  <strong>Failure:</strong> {r.error}
                </div>
              )}
              {grouped.length > 0 && (
                <ul style={{ margin: 0, paddingLeft: 18 }}>
                  {grouped.map((g, idx) => (
                    <li key={idx}>
                      {g.count > 1 && <strong className="tabular-nums">{g.count}× </strong>}
                      {g.text}
                    </li>
                  ))}
                </ul>
              )}
              {!r.error && grouped.length === 0 && (
                <div style={{ color: 'var(--muted)' }}>No errors or skip warnings recorded for this run.</div>
              )}
            </div>
          )
        }}
      />}

      {canLoadMore && (
        <div style={{ display: 'flex', justifyContent: 'center' }}>
          <button
            type="button"
            className="tui-btn"
            disabled={loadingMore}
            onClick={() => void handleLoadMore()}
            data-testid="runs-load-more-btn"
          >
            {loadingMore ? 'Loading…' : `Load more (${PAGE_LIMIT})`}
          </button>
        </div>
      )}
    </div>
  )
}
