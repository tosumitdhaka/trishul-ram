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

const RESPONSIVE_COL_CLASS: Record<number, string> = {
  2: 'grid grid-cols-1 sm:grid-cols-2 gap-3',
  3: 'grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 gap-3',
  4: 'grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-3',
  5: 'grid grid-cols-1 sm:grid-cols-2 md:grid-cols-3 lg:grid-cols-5 gap-3',
  6: 'grid grid-cols-1 sm:grid-cols-2 md:grid-cols-3 lg:grid-cols-6 gap-3',
}

export function KpiGrid({
  items,
  columns,
  loading = false,
  skeletonCount,
}: {
  items: KpiItem[]
  columns?: number
  loading?: boolean
  skeletonCount?: number
}) {
  const responsiveClass = columns ? RESPONSIVE_COL_CLASS[columns] : undefined
  const gridStyle = responsiveClass
    ? undefined
    : {
        display: 'grid',
        gap: 12,
        gridTemplateColumns: 'repeat(auto-fit, minmax(min(100%, 150px), 1fr))',
      }

  if (loading) {
    const count = skeletonCount ?? Math.max(items.length, columns ?? 4)
    return (
      <div className={responsiveClass} style={gridStyle} aria-busy="true" aria-label="Loading metrics">
        {Array.from({ length: count }).map((_, idx) => (
          <div key={idx} className="tui-card" style={{ padding: '12px 14px' }}>
            <span className="tui-skeleton" style={{ width: '55%', height: 12, marginBottom: 8 }} />
            <span className="tui-skeleton" style={{ width: '40%', height: 24, marginBottom: 6 }} />
            <span className="tui-skeleton" style={{ width: '72%', height: 12 }} />
          </div>
        ))}
      </div>
    )
  }

  return (
    <div className={responsiveClass} style={gridStyle}>
      {items.map((item) => (
        <div
          key={item.id}
          className="tui-card"
          style={{ padding: '12px 14px', minWidth: 0 }}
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
