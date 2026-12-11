import { useQuery } from '@tanstack/react-query'
import { RefreshCw, ShieldAlert } from 'lucide-react'
import { useMemo, useState } from 'react'
import { api } from '../api/client'
import { queryKeys } from '../api/queries'
import type { AuditLogItem } from '../api/types'
import { DataTable, type DataTableColumn } from '../components/DataTable'
import { EmptyState } from '../components/EmptyState'
import { StatusBadge } from '../components/StatusBadge'
import { useAuth } from '../context/AuthContext'
import { fmtLocalTime, fmtNum, fmtRelTime } from '../lib/format'

export function AuditPage() {
  const { hasRole } = useAuth()
  const isAdmin = hasRole('admin')

  const [actor, setActor] = useState('')
  const [resourceType, setResourceType] = useState('')
  const [method, setMethod] = useState('')
  const [offset, setOffset] = useState(0)
  const limit = 100

  const params = useMemo(
    () => ({
      actor: actor.trim() || undefined,
      resource_type: resourceType.trim() || undefined,
      method: method || undefined,
      limit,
      offset,
    }),
    [actor, resourceType, method, offset],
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
  const hasFilters = Boolean(actor || resourceType || method)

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
          <div aria-live="polite" className="tabular-nums" style={{ fontSize: 12, color: 'var(--muted)', marginTop: 2 }}>
            Showing {fmtNum(items.length)} of {fmtNum(total)} audit events
          </div>
        </div>
        <button type="button" className="tui-btn" onClick={() => void auditQuery.refetch()}>
          <RefreshCw size={14} /> Refresh
        </button>
      </div>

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
          {hasFilters && (
            <button
              type="button"
              className="tui-btn tui-btn-sm"
              onClick={() => { setActor(''); setResourceType(''); setMethod(''); setOffset(0) }}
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
              onClick={() => { setActor(''); setResourceType(''); setMethod(''); setOffset(0) }}
            >
              Clear filters
            </button>
          ) : undefined
        }
      />

      {total > limit && (
        <div style={{ display: 'flex', justifyContent: 'center', gap: 8 }}>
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
      )}
    </div>
  )
}
