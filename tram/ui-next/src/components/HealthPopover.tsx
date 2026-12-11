import { Activity, ChevronDown, Server } from 'lucide-react'
import { useEffect, useRef, useState } from 'react'
import { useLocation } from 'react-router-dom'
import type { MetaResponse, ReadyResponse } from '../api/types'
import { StatusBadge } from './StatusBadge'

export interface HealthPopoverProps {
  ready?: ReadyResponse
  meta?: MetaResponse
  isError: boolean
  isLoading: boolean
}

export function HealthPopover({ ready, meta, isError, isLoading }: HealthPopoverProps) {
  const { pathname } = useLocation()
  const [open, setOpen] = useState(false)
  const containerRef = useRef<HTMLDivElement | null>(null)

  useEffect(() => {
    setOpen(false)
  }, [pathname])

  useEffect(() => {
    if (!open) return
    const onDocClick = (e: MouseEvent) => {
      if (containerRef.current && !containerRef.current.contains(e.target as Node)) {
        setOpen(false)
      }
    }
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') setOpen(false)
    }
    document.addEventListener('mousedown', onDocClick)
    document.addEventListener('keydown', onKey)
    return () => {
      document.removeEventListener('mousedown', onDocClick)
      document.removeEventListener('keydown', onKey)
    }
  }, [open])

  const statusLabel = isError
    ? 'Offline'
    : isLoading
      ? 'Checking…'
      : ready?.role === 'standby'
        ? 'Standby'
        : ready?.status === 'ready'
          ? 'Ready'
          : ready?.status || 'Unknown'

  const tone = isError
    ? 'danger'
    : ready?.role === 'standby'
      ? 'warning'
      : ready?.status === 'ready'
        ? 'success'
        : 'neutral'

  return (
    <div ref={containerRef} style={{ position: 'relative' }}>
      <button
        type="button"
        className="tui-btn tui-btn-sm"
        aria-expanded={open}
        aria-haspopup="dialog"
        data-testid="health-popover-btn"
        onClick={() => setOpen((prev) => !prev)}
      >
        <Activity size={14} aria-hidden="true" />
        <StatusBadge status={statusLabel} tone={tone} />
        <ChevronDown size={14} aria-hidden="true" />
      </button>

      {open && (
        <div
          role="dialog"
          aria-label="System health details"
          className="tui-card"
          data-testid="health-popover-panel"
          style={{
            position: 'absolute',
            right: 0,
            top: 'calc(100% + 6px)',
            width: 'min(300px, calc(100vw - 24px))',
            padding: 14,
            zIndex: 55,
            boxShadow: 'var(--tui-shadow-md)',
          }}
        >
          <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', marginBottom: 10 }}>
            <span style={{ fontSize: 13, fontWeight: 600, display: 'inline-flex', alignItems: 'center', gap: 6 }}>
              <Server size={14} aria-hidden="true" />
              System Health
            </span>
            {meta?.version && (
              <span className="mono" style={{ fontSize: 12, color: 'var(--muted)' }} data-testid="meta-version">
                v{meta.version}
              </span>
            )}
          </div>

          {isError ? (
            <div style={{ fontSize: 13, color: 'var(--danger)' }}>
              Unable to reach TRAM API. Check connection settings.
            </div>
          ) : (
            <dl
              style={{
                display: 'grid',
                gridTemplateColumns: 'auto 1fr',
                gap: '6px 12px',
                margin: 0,
                fontSize: 12,
              }}
            >
              <dt style={{ color: 'var(--muted)' }}>Status</dt>
              <dd style={{ margin: 0, textAlign: 'right' }}>
                <StatusBadge status={ready?.status || 'unknown'} />
              </dd>

              {ready?.role && (
                <>
                  <dt style={{ color: 'var(--muted)' }}>HA Role</dt>
                  <dd style={{ margin: 0, textAlign: 'right' }}>
                    <StatusBadge status={ready.role} />
                  </dd>
                </>
              )}

              {ready?.leader_id && (
                <>
                  <dt style={{ color: 'var(--muted)' }}>Leader ID</dt>
                  <dd className="mono" style={{ margin: 0, textAlign: 'right', wordBreak: 'break-all' }}>
                    {ready.leader_id}
                  </dd>
                </>
              )}

              {ready?.fencing_epoch !== undefined && (
                <>
                  <dt style={{ color: 'var(--muted)' }}>Fencing Epoch</dt>
                  <dd className="mono tabular-nums" style={{ margin: 0, textAlign: 'right' }}>
                    {ready.fencing_epoch}
                  </dd>
                </>
              )}

              <dt style={{ color: 'var(--muted)' }}>Cluster</dt>
              <dd style={{ margin: 0, textAlign: 'right' }}>{ready?.cluster || 'standalone'}</dd>

              <dt style={{ color: 'var(--muted)' }}>Database</dt>
              <dd style={{ margin: 0, textAlign: 'right' }}>
                {ready?.db || '—'} {ready?.db_engine ? `(${ready.db_engine})` : ''}
              </dd>

              <dt style={{ color: 'var(--muted)' }}>Scheduler</dt>
              <dd style={{ margin: 0, textAlign: 'right' }}>{ready?.scheduler || '—'}</dd>

              <dt style={{ color: 'var(--muted)' }}>Pipelines</dt>
              <dd className="tabular-nums" style={{ margin: 0, textAlign: 'right' }}>
                {ready?.pipelines_loaded ?? '—'}
              </dd>

              <dt style={{ color: 'var(--muted)' }}>Uptime</dt>
              <dd className="tabular-nums" style={{ margin: 0, textAlign: 'right' }}>
                {ready?.uptime || '—'}
              </dd>
            </dl>
          )}
        </div>
      )}
    </div>
  )
}
