import type { ReactNode } from 'react'

export type BadgeTone = 'success' | 'warning' | 'danger' | 'info' | 'neutral'

const STATUS_TONE: Record<string, BadgeTone> = {
  running: 'success',
  active: 'success',
  ready: 'success',
  ok: 'success',
  online: 'success',
  success: 'success',
  complete: 'success',
  delivered: 'success',
  leader: 'success',
  admitting: 'success',
  drained: 'success',
  enabled: 'success',
  compiled: 'success',

  partial: 'warning',
  aborted: 'warning',
  queued: 'warning',
  pending: 'warning',
  draining: 'warning',
  stopping: 'warning',
  standby: 'warning',
  dlq: 'warning',
  warning: 'warning',
  degraded: 'warning',

  failed: 'danger',
  error: 'danger',
  offline: 'danger',
  revoked: 'danger',
  expired: 'danger',
  unreachable: 'danger',

  scheduled: 'info',
  stream: 'info',
  interval: 'info',
  cron: 'info',
  info: 'info',
  admin: 'info',
  operator: 'warning',
  viewer: 'neutral',
}

export interface StatusBadgeProps {
  status: string
  tone?: BadgeTone
  label?: ReactNode
  className?: string
  'data-testid'?: string
}

export function StatusBadge({
  status,
  tone,
  label,
  className = '',
  'data-testid': testId,
}: StatusBadgeProps) {
  const normalized = String(status || 'unknown').toLowerCase()
  const resolvedTone = tone ?? STATUS_TONE[normalized] ?? 'neutral'
  return (
    <span
      className={`tui-badge tui-badge-${resolvedTone} ${className}`.trim()}
      data-testid={testId}
    >
      <span
        aria-hidden="true"
        style={{
          width: 6,
          height: 6,
          borderRadius: '9999px',
          backgroundColor: 'currentColor',
          flexShrink: 0,
        }}
      />
      {label ?? status}
    </span>
  )
}
