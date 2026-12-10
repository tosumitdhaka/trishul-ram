import type { ReactNode } from 'react'

export interface KpiItem {
  id: string
  label: string
  value: ReactNode
  sub?: ReactNode
  tone?: 'default' | 'success' | 'warning' | 'danger' | 'info'
}

const TONE_COLOR: Record<NonNullable<KpiItem['tone']>, string> = {
  default: 'var(--text)',
  success: 'var(--success)',
  warning: 'var(--warning)',
  danger: 'var(--danger)',
  info: 'var(--info)',
}

export function KpiGrid({ items, columns }: { items: KpiItem[]; columns?: number }) {
  return (
    <div
      style={{
        display: 'grid',
        gap: 12,
        gridTemplateColumns: columns
          ? `repeat(${columns}, minmax(0, 1fr))`
          : 'repeat(auto-fit, minmax(150px, 1fr))',
      }}
    >
      {items.map((item) => (
        <div
          key={item.id}
          className="tui-card"
          style={{ padding: '12px 14px' }}
          data-testid={`kpi-${item.id}`}
        >
          <div style={{ fontSize: 12, color: 'var(--muted)', fontWeight: 500, marginBottom: 4 }}>
            {item.label}
          </div>
          <div
            className="tabular-nums"
            style={{
              fontSize: 22,
              fontWeight: 700,
              lineHeight: 1.2,
              color: TONE_COLOR[item.tone ?? 'default'],
            }}
          >
            {item.value}
          </div>
          {item.sub && (
            <div className="tabular-nums" style={{ fontSize: 12, color: 'var(--muted)', marginTop: 4 }}>
              {item.sub}
            </div>
          )}
        </div>
      ))}
    </div>
  )
}
