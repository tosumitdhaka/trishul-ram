import type { ReactNode } from 'react'

export interface EmptyStateProps {
  icon?: ReactNode
  title: string
  description?: string
  action?: ReactNode
}

export function EmptyState({ icon, title, description, action }: EmptyStateProps) {
  return (
    <div
      className="tui-card flex flex-col items-center justify-center text-center gap-2"
      style={{ padding: '32px 20px' }}
    >
      {icon && (
        <div aria-hidden="true" style={{ color: 'var(--muted)' }}>
          {icon}
        </div>
      )}
      <div style={{ fontSize: 14, fontWeight: 600, color: 'var(--text)' }}>{title}</div>
      {description && (
        <p style={{ margin: 0, fontSize: 13, color: 'var(--muted)', maxWidth: 420 }}>{description}</p>
      )}
      {action && <div style={{ marginTop: 8 }}>{action}</div>}
    </div>
  )
}
