import { Fragment, type ReactNode } from 'react'

export interface DataTableColumn<T> {
  key: string
  header: ReactNode
  align?: 'left' | 'right' | 'center'
  width?: string | number
  render: (row: T) => ReactNode
}

export interface DataTableProps<T> {
  columns: DataTableColumn<T>[]
  rows: T[]
  getRowKey: (row: T) => string
  expandedKeys?: Set<string>
  renderExpanded?: (row: T) => ReactNode
  emptyMessage?: string
  ariaLabel?: string
}

export function DataTable<T>({
  columns,
  rows,
  getRowKey,
  expandedKeys,
  renderExpanded,
  emptyMessage = 'No records found.',
  ariaLabel,
}: DataTableProps<T>) {
  return (
    <div className="tui-card" style={{ overflowX: 'auto' }}>
      <table className="tui-table" aria-label={ariaLabel}>
        <thead>
          <tr>
            {columns.map((col) => (
              <th
                key={col.key}
                style={{
                  textAlign: col.align ?? 'left',
                  width: col.width,
                }}
              >
                {col.header}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {rows.length === 0 ? (
            <tr>
              <td
                colSpan={columns.length}
                style={{ textAlign: 'center', color: 'var(--muted)', padding: '24px 12px' }}
              >
                {emptyMessage}
              </td>
            </tr>
          ) : (
            rows.map((row) => {
              const key = getRowKey(row)
              const isExpanded = Boolean(expandedKeys?.has(key) && renderExpanded)
              return (
                <Fragment key={key}>
                  <tr>
                    {columns.map((col) => (
                      <td key={col.key} style={{ textAlign: col.align ?? 'left' }}>
                        {col.render(row)}
                      </td>
                    ))}
                  </tr>
                  {isExpanded && renderExpanded && (
                    <tr>
                      <td
                        colSpan={columns.length}
                        style={{ backgroundColor: 'var(--bg-2)', padding: '12px 16px' }}
                      >
                        {renderExpanded(row)}
                      </td>
                    </tr>
                  )}
                </Fragment>
              )
            })
          )}
        </tbody>
      </table>
    </div>
  )
}
