import { FileDiff, X } from 'lucide-react'
import { useMemo, useRef } from 'react'
import { buildSideBySideDiff, type SideDiffCellType } from '../lib/myersDiff'

export interface YamlDiffProps {
  oldYaml: string
  newYaml: string
  title?: string
  leftLabel?: string
  rightLabel?: string
  maxHeight?: number
  onClose?: () => void
  testId?: string
}

function cellBg(type: SideDiffCellType): string {
  if (type === 'insert') return 'var(--success-bg)'
  if (type === 'delete') return 'var(--danger-bg)'
  if (type === 'gap') return 'var(--bg-2)'
  return 'transparent'
}

function cellColor(type: SideDiffCellType): string {
  if (type === 'insert') return 'var(--success)'
  if (type === 'delete') return 'var(--danger)'
  return 'var(--text)'
}

function cellPrefix(type: SideDiffCellType): string {
  if (type === 'insert') return '+ '
  if (type === 'delete') return '- '
  if (type === 'gap') return ''
  return '  '
}

/** Synchronized dual-pane Myers diff view (zero innerHTML). */
export function YamlDiff({
  oldYaml,
  newYaml,
  title = 'Changes',
  leftLabel = 'Before',
  rightLabel = 'After',
  maxHeight = 320,
  onClose,
  testId = 'yaml-diff',
}: YamlDiffProps) {
  const leftRef = useRef<HTMLDivElement | null>(null)
  const rightRef = useRef<HTMLDivElement | null>(null)
  const syncingRef = useRef(false)

  const { rows, adds, dels } = useMemo(
    () => buildSideBySideDiff(oldYaml, newYaml),
    [oldYaml, newYaml],
  )

  const handleScroll = (source: 'left' | 'right') => {
    if (syncingRef.current) return
    const src = source === 'left' ? leftRef.current : rightRef.current
    const dst = source === 'left' ? rightRef.current : leftRef.current
    if (!src || !dst) return
    syncingRef.current = true
    dst.scrollTop = src.scrollTop
    syncingRef.current = false
  }

  return (
    <div className="tui-card" data-testid={testId} style={{ overflow: 'hidden' }}>
      <div
        style={{
          display: 'flex',
          alignItems: 'center',
          justifyContent: 'space-between',
          padding: '8px 12px',
          borderBottom: '1px solid var(--border)',
          backgroundColor: 'var(--bg-2)',
          gap: 10,
        }}
      >
        <div style={{ display: 'flex', alignItems: 'center', gap: 8, minWidth: 0 }}>
          <FileDiff size={15} style={{ color: 'var(--muted)', flexShrink: 0 }} />
          <span style={{ fontWeight: 600, fontSize: 13, color: 'var(--text)' }}>{title}</span>
          <span data-testid={`${testId}-stats`} style={{ fontSize: 12, display: 'inline-flex', gap: 6 }}>
            {adds === 0 && dels === 0 ? (
              <span style={{ color: 'var(--muted)' }}>No changes</span>
            ) : (
              <>
                <span style={{ color: 'var(--success)', fontWeight: 600 }}>+{adds}</span>
                <span style={{ color: 'var(--danger)', fontWeight: 600 }}>-{dels}</span>
              </>
            )}
          </span>
        </div>
        {onClose ? (
          <button
            type="button"
            className="tui-btn tui-btn-ghost tui-btn-sm"
            onClick={onClose}
            aria-label="Close diff"
            data-testid={`${testId}-close`}
          >
            <X size={14} />
          </button>
        ) : null}
      </div>

      <div
        style={{
          display: 'grid',
          gridTemplateColumns: '1fr 1fr',
          borderBottom: '1px solid var(--border)',
          backgroundColor: 'var(--bg-2)',
          fontSize: 12,
          fontWeight: 600,
          color: 'var(--muted)',
        }}
      >
        <div style={{ padding: '6px 10px', borderRight: '1px solid var(--border)' }}>{leftLabel}</div>
        <div style={{ padding: '6px 10px' }}>{rightLabel}</div>
      </div>

      <div style={{ display: 'grid', gridTemplateColumns: '1fr 1fr' }}>
        <div
          ref={leftRef}
          onScroll={() => handleScroll('left')}
          data-testid={`${testId}-left`}
          className="mono"
          style={{
            maxHeight,
            overflowY: 'auto',
            overflowX: 'auto',
            borderRight: '1px solid var(--border)',
            backgroundColor: 'var(--tui-bg-terminal)',
            fontSize: 12,
            lineHeight: 1.5,
          }}
        >
          {rows.map((row, idx) => (
            <div
              key={`l-${idx}`}
              data-diff-type={row.leftType}
              style={{
                display: 'flex',
                backgroundColor: cellBg(row.leftType),
                color: cellColor(row.leftType),
                minHeight: 20,
              }}
            >
              <span
                className="tabular-nums"
                style={{
                  width: 36,
                  flexShrink: 0,
                  textAlign: 'right',
                  padding: '0 6px',
                  color: 'var(--cm-gutter-fg)',
                  userSelect: 'none',
                  borderRight: '1px solid var(--border)',
                }}
              >
                {row.leftLineNo ?? ''}
              </span>
              <span style={{ padding: '0 8px', whiteSpace: 'pre' }}>
                {row.leftType === 'gap' ? '\u00A0' : `${cellPrefix(row.leftType)}${row.leftText}`}
              </span>
            </div>
          ))}
        </div>

        <div
          ref={rightRef}
          onScroll={() => handleScroll('right')}
          data-testid={`${testId}-right`}
          className="mono"
          style={{
            maxHeight,
            overflowY: 'auto',
            overflowX: 'auto',
            backgroundColor: 'var(--tui-bg-terminal)',
            fontSize: 12,
            lineHeight: 1.5,
          }}
        >
          {rows.map((row, idx) => (
            <div
              key={`r-${idx}`}
              data-diff-type={row.rightType}
              style={{
                display: 'flex',
                backgroundColor: cellBg(row.rightType),
                color: cellColor(row.rightType),
                minHeight: 20,
              }}
            >
              <span
                className="tabular-nums"
                style={{
                  width: 36,
                  flexShrink: 0,
                  textAlign: 'right',
                  padding: '0 6px',
                  color: 'var(--cm-gutter-fg)',
                  userSelect: 'none',
                  borderRight: '1px solid var(--border)',
                }}
              >
                {row.rightLineNo ?? ''}
              </span>
              <span style={{ padding: '0 8px', whiteSpace: 'pre' }}>
                {row.rightType === 'gap' ? '\u00A0' : `${cellPrefix(row.rightType)}${row.rightText}`}
              </span>
            </div>
          ))}
        </div>
      </div>
    </div>
  )
}
