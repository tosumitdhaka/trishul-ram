import { useQuery } from '@tanstack/react-query'
import { AlertTriangle, Download, RefreshCw, ShieldAlert } from 'lucide-react'
import { useEffect, useMemo, useState } from 'react'
import { api } from '../api/client'
import { queryKeys } from '../api/queries'
import type { AuditLogItem } from '../api/types'
import { DataTable, type DataTableColumn } from '../components/DataTable'
import { EmptyState } from '../components/EmptyState'
import { StatusBadge } from '../components/StatusBadge'
import { useAuth } from '../context/AuthContext'
import { useToast } from '../context/ToastContext'
import { fmtLocalTime, fmtNum, fmtRelTime, triggerBrowserDownload } from '../lib/format'

function csvEscape(val: unknown): string {
  const s = val == null ? '' : String(val)
  const safe = /^[=+\-@\t\r]/.test(s) ? `'${s}` : s
  return `"${safe.replace(/"/g, '""')}"`
}

export function AuditPage() {
  const { hasRole } = useAuth()
  const { toast } = useToast()
  const isAdmin = hasRole('admin')

  const [actor, setActor] = useState('')
  const [resourceType, setResourceType] = useState('')
  const [resourceId, setResourceId] = useState('')
  const [method, setMethod] = useState('')
  const [since, setSince] = useState('')
  const [until, setUntil] = useState('')
  const [offset, setOffset] = useState(0)
  const limit = 100

  // Debounced text filters (250ms) so rapid typing does not flood the API
  const [debouncedFilters, setDebouncedFilters] = useState({
    actor: '',
    resourceType: '',
    resourceId: '',
    since: '',
    until: '',
  })

  useEffect(() => {
    const timer = window.setTimeout(() => {
      setDebouncedFilters({
        actor: actor.trim(),
        resourceType: resourceType.trim(),
        resourceId: resourceId.trim(),
        since: since.trim(),
        until: until.trim(),
      })
    }, 250)
    return () => window.clearTimeout(timer)
  }, [actor, resourceType, resourceId, since, until])

  const params = useMemo(
    () => ({
      actor: debouncedFilters.actor || undefined,
      resource_type: debouncedFilters.resourceType || undefined,
      resource_id: debouncedFilters.resourceId || undefined,
      method: method || undefined,
      since: debouncedFilters.since || undefined,
      until: debouncedFilters.until || undefined,
      limit,
      offset,
    }),
    [debouncedFilters, method, offset],
  )

  const auditQuery = useQuery({
    queryKey: queryKeys.audit(params),
    queryFn: () => api.audit.list(params),
    enabled: isAdmin,
  })

  if (!isAdmin) {
    return (
      <div style={{ display: 'flex', flexDirection: 'column', gap: 16 }}>
        <h1 style={{ margin: 0, fontSize: 22, fontWeight: 700 }}>Audit Log</h1>
        <EmptyState
          icon={<ShieldAlert size={28} />}
          title="Administrator access required"
          description="Only admin roles can inspect immutable audit log records."
        />
      </div>
    )
  }

  const items = auditQuery.data?.items || []
  const total = auditQuery.data?.total ?? items.length
  const hasFilters = Boolean(actor || resourceType || resourceId || method || since || until)
  const rangeStart = items.length > 0 ? offset + 1 : 0
  const rangeEnd = items.length > 0 ? offset + items.length : 0

  const clearAllFilters = () => {
    setActor('')
    setResourceType('')
    setResourceId('')
    setMethod('')
    setSince('')
    setUntil('')
    setOffset(0)
  }

  const handleExportJson = () => {
    if (items.length === 0) return
    const stamp = new Date().toISOString().slice(0, 19).replace(/[:T]/g, '-')
    const blob = new Blob([JSON.stringify(items, null, 2)], { type: 'application/json;charset=utf-8' })
    triggerBrowserDownload(blob, `tram-audit-${stamp}.json`)
    toast(`Exported ${items.length} audit events (JSON)`, 'success')
  }

  const handleExportCsv = () => {
    if (items.length === 0) return
    const header = ['id', 'timestamp', 'actor', 'role', 'method', 'path', 'resource_type', 'resource_id', 'status_code', 'request_id']
    const lines = [
      header.join(','),
      ...items.map((a) =>
        [
          a.id,
          a.timestamp,
          a.actor,
          a.role,
          a.method,
          a.path,
          a.resource_type ?? '',
          a.resource_id ?? '',
          a.status_code,
          a.request_id ?? '',
        ]
          .map(csvEscape)
          .join(','),
      ),
    ]
    const stamp = new Date().toISOString().slice(0, 19).replace(/[:T]/g, '-')
    const blob = new Blob([lines.join('\n')], { type: 'text/csv;charset=utf-8' })
    triggerBrowserDownload(blob, `tram-audit-${stamp}.csv`)
    toast(`Exported ${items.length} audit events (CSV)`, 'success')
  }

  const columns: DataTableColumn<AuditLogItem>[] = [
    {
      key: 'timestamp',
      header: 'Timestamp',
      render: (a) => (
        <span className="tabular-nums" title={fmtLocalTime(a.timestamp)} style={{ color: 'var(--muted)' }}>
          {fmtRelTime(a.timestamp)}
        </span>
      ),
    },
    {
      key: 'actor',
      header: 'Actor',
      render: (a) => (
        <div style={{ display: 'flex', alignItems: 'center', gap: 6 }}>
          <span className="mono" style={{ fontSize: 12.5 }}>{a.actor}</span>
          <StatusBadge status={a.role} />
        </div>
      ),
    },
    {
      key: 'method',
      header: 'Method',
      render: (a) => (
        <StatusBadge
          status={a.method}
          tone={a.method === 'DELETE' ? 'danger' : a.method === 'POST' || a.method === 'PUT' ? 'warning' : 'info'}
        />
      ),
    },
    {
      key: 'path',
      header: 'Path',
      render: (a) => <span className="mono" style={{ fontSize: 12.5 }}>{a.path}</span>,
    },
    {
      key: 'resource',
      header: 'Resource',
      render: (a) => (
        <span className="mono" style={{ fontSize: 12, color: 'var(--muted)' }}>
          {[a.resource_type, a.resource_id].filter(Boolean).join(' / ') || '—'}
        </span>
      ),
    },
    {
      key: 'status',
      header: 'Status',
      align: 'right',
      render: (a) => (
        <StatusBadge
          status={String(a.status_code)}
          tone={a.status_code >= 500 ? 'danger' : a.status_code >= 400 ? 'warning' : 'success'}
        />
      ),
    },
  ]

  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 16 }}>
      <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 12, flexWrap: 'wrap' }}>
        <div>
          <h1 style={{ margin: 0, fontSize: 22, fontWeight: 700 }}>Audit Log</h1>
          <div
            aria-live="polite"
            className="tabular-nums"
            style={{ fontSize: 12, color: 'var(--muted)', marginTop: 2 }}
            data-testid="audit-range-summary"
          >
            {items.length > 0
              ? `Showing ${fmtNum(rangeStart)}–${fmtNum(rangeEnd)} of ${fmtNum(total)} audit events`
              : `Showing 0 of ${fmtNum(total)} audit events`}
          </div>
        </div>
        <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
          <button
            type="button"
            className="tui-btn tui-btn-sm"
            disabled={items.length === 0}
            onClick={handleExportCsv}
            data-testid="audit-export-csv-btn"
          >
            <Download size={14} /> Export CSV
          </button>
          <button
            type="button"
            className="tui-btn tui-btn-sm"
            disabled={items.length === 0}
            onClick={handleExportJson}
            data-testid="audit-export-json-btn"
          >
            <Download size={14} /> Export JSON
          </button>
          <button type="button" className="tui-btn tui-btn-sm" onClick={() => void auditQuery.refetch()}>
            <RefreshCw size={14} /> Refresh
          </button>
        </div>
      </div>

      {auditQuery.isError && (
        <div
          role="alert"
          data-testid="audit-error-banner"
          className="tui-card"
          style={{
            padding: '10px 14px',
            backgroundColor: 'var(--danger-bg)',
            borderColor: 'var(--danger-border)',
            color: 'var(--danger)',
            display: 'flex',
            alignItems: 'center',
            justifyContent: 'space-between',
            gap: 12,
            flexWrap: 'wrap',
            fontSize: 13,
          }}
        >
          <span style={{ display: 'inline-flex', alignItems: 'center', gap: 8 }}>
            <AlertTriangle size={15} aria-hidden="true" />
            {auditQuery.error instanceof Error ? auditQuery.error.message : 'Failed to load audit log events.'}
          </span>
          <button
            type="button"
            className="tui-btn tui-btn-sm"
            onClick={() => void auditQuery.refetch()}
            data-testid="audit-retry-btn"
          >
            <RefreshCw size={13} /> Retry
          </button>
        </div>
      )}

      <section className="tui-card" style={{ padding: 14 }}>
        <h2 className="sr-only">Audit Log Filters</h2>
        <div style={{ display: 'flex', gap: 12, flexWrap: 'wrap', alignItems: 'flex-end' }}>
          <label style={{ display: 'flex', flexDirection: 'column', gap: 4, fontSize: 12, color: 'var(--muted)' }}>
            Actor
            <input
              type="text"
              className="tui-input mono"
              placeholder="user:admin or key:ci-operator"
              value={actor}
              onChange={(e) => { setActor(e.target.value); setOffset(0) }}
              data-testid="audit-filter-actor"
            />
          </label>
          <label style={{ display: 'flex', flexDirection: 'column', gap: 4, fontSize: 12, color: 'var(--muted)' }}>
            Resource Type
            <input
              type="text"
              className="tui-input mono"
              placeholder="pipelines, keys, mibs"
              value={resourceType}
              onChange={(e) => { setResourceType(e.target.value); setOffset(0) }}
              data-testid="audit-filter-resource"
            />
          </label>
          <label style={{ display: 'flex', flexDirection: 'column', gap: 4, fontSize: 12, color: 'var(--muted)' }}>
            Resource ID
            <input
              type="text"
              className="tui-input mono"
              placeholder="pipeline-name or key-id"
              value={resourceId}
              onChange={(e) => { setResourceId(e.target.value); setOffset(0) }}
              data-testid="audit-filter-resource-id"
            />
          </label>
          <label style={{ display: 'flex', flexDirection: 'column', gap: 4, fontSize: 12, color: 'var(--muted)' }}>
            Method
            <select
              className="tui-select"
              value={method}
              onChange={(e) => { setMethod(e.target.value); setOffset(0) }}
              data-testid="audit-filter-method"
            >
              <option value="">All</option>
              <option value="POST">POST</option>
              <option value="PUT">PUT</option>
              <option value="DELETE">DELETE</option>
              <option value="GET">GET</option>
            </select>
          </label>
          <label style={{ display: 'flex', flexDirection: 'column', gap: 4, fontSize: 12, color: 'var(--muted)' }}>
            Since (ISO)
            <input
              type="text"
              className="tui-input mono"
              placeholder="2026-09-01T00:00:00Z"
              value={since}
              onChange={(e) => { setSince(e.target.value); setOffset(0) }}
              data-testid="audit-filter-since"
            />
          </label>
          <label style={{ display: 'flex', flexDirection: 'column', gap: 4, fontSize: 12, color: 'var(--muted)' }}>
            Until (ISO)
            <input
              type="text"
              className="tui-input mono"
              placeholder="2026-09-30T23:59:59Z"
              value={until}
              onChange={(e) => { setUntil(e.target.value); setOffset(0) }}
              data-testid="audit-filter-until"
            />
          </label>
          {hasFilters && (
            <button
              type="button"
              className="tui-btn tui-btn-sm"
              onClick={clearAllFilters}
            >
              Clear filters
            </button>
          )}
        </div>
      </section>

      <DataTable
        columns={columns}
        rows={items}
        getRowKey={(a) => a.id}
        loading={auditQuery.isLoading}
        ariaLabel="Audit log events"
        emptyMessage="No audit events match your filters."
        emptyAction={
          hasFilters ? (
            <button
              type="button"
              className="tui-btn tui-btn-sm"
              onClick={clearAllFilters}
            >
              Clear filters
            </button>
          ) : undefined
        }
      />

      {total > limit && (
        <div
          style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}
          data-testid="audit-pagination"
        >
          <span className="tabular-nums" style={{ fontSize: 12, color: 'var(--muted)' }}>
            Showing {fmtNum(rangeStart)}–{fmtNum(rangeEnd)} of {fmtNum(total)}
          </span>
          <div style={{ display: 'flex', gap: 8 }}>
            <button
              type="button"
              className="tui-btn tui-btn-sm"
              disabled={offset === 0}
              onClick={() => setOffset(Math.max(0, offset - limit))}
            >
              Previous
            </button>
            <button
              type="button"
              className="tui-btn tui-btn-sm"
              disabled={offset + limit >= total}
              onClick={() => setOffset(offset + limit)}
            >
              Next
            </button>
          </div>
        </div>
      )}
    </div>
  )
}
