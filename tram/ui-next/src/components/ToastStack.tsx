import { AlertTriangle, CheckCircle2, Info, X, XCircle } from 'lucide-react'
import type { ReactNode } from 'react'
import { useToast, type ToastTone } from '../context/ToastContext'

const TONE_BORDER: Record<ToastTone, string> = {
  info: 'var(--info-border)',
  success: 'var(--success-border)',
  warning: 'var(--warning-border)',
  error: 'var(--danger-border)',
}

const TONE_ACCENT: Record<ToastTone, string> = {
  info: 'var(--info)',
  success: 'var(--success)',
  warning: 'var(--warning)',
  error: 'var(--danger)',
}

const TONE_ICON: Record<ToastTone, ReactNode> = {
  info: <Info size={16} aria-hidden="true" />,
  success: <CheckCircle2 size={16} aria-hidden="true" />,
  warning: <AlertTriangle size={16} aria-hidden="true" />,
  error: <XCircle size={16} aria-hidden="true" />,
}

function ToastItem({
  item,
  dismiss,
  pause,
  resume,
}: {
  item: ReturnType<typeof useToast>['toasts'][number]
  dismiss: (id: string) => void
  pause: (id: string) => void
  resume: (id: string) => void
}) {
  return (
    <div
      className="tui-toast"
      onMouseEnter={() => pause(item.id)}
      onMouseLeave={() => resume(item.id)}
      onFocus={() => pause(item.id)}
      onBlur={() => resume(item.id)}
      style={{
        pointerEvents: 'auto',
        display: 'flex',
        alignItems: 'center',
        gap: 10,
        padding: '10px 12px',
        borderRadius: 'var(--tui-radius-md)',
        backgroundColor: 'var(--surface)',
        border: `1px solid ${TONE_BORDER[item.tone]}`,
        borderLeft: `4px solid ${TONE_ACCENT[item.tone]}`,
        boxShadow: 'var(--tui-shadow-md)',
        color: 'var(--text)',
        fontSize: 13,
      }}
    >
      <span
        style={{
          display: 'inline-flex',
          flexShrink: 0,
          color: TONE_ACCENT[item.tone],
        }}
      >
        {TONE_ICON[item.tone]}
      </span>
      <span style={{ flex: 1, wordBreak: 'break-word' }}>
        {item.message}
        {item.count > 1 && (
          <span
            className="tabular-nums"
            style={{
              marginLeft: 6,
              padding: '1px 6px',
              borderRadius: 9999,
              backgroundColor: 'var(--bg-2)',
              color: 'var(--muted)',
              fontSize: 12,
              fontWeight: 600,
            }}
          >
            ×{item.count}
          </span>
        )}
      </span>
      <button
        type="button"
        className="tui-btn tui-btn-ghost tui-btn-sm"
        aria-label="Dismiss notification"
        onClick={() => dismiss(item.id)}
        style={{ padding: 4 }}
      >
        <X size={14} />
      </button>
    </div>
  )
}

export function ToastStack() {
  const { toasts, dismiss, pause, resume } = useToast()
  const assertiveToasts = toasts.filter((t) => t.tone === 'error')
  const politeToasts = toasts.filter((t) => t.tone !== 'error')

  return (
    <div
      data-testid="toast-stack"
      style={{
        position: 'fixed',
        top: 68,
        right: 20,
        bottom: 'auto',
        zIndex: 90,
        display: 'flex',
        flexDirection: 'column',
        gap: 8,
        maxWidth: 'min(400px, calc(100vw - 32px))',
        pointerEvents: 'none',
      }}
    >
      <div
        aria-live="assertive"
        aria-atomic="false"
        style={{ display: 'flex', flexDirection: 'column', gap: 8 }}
      >
        {assertiveToasts.map((item) => (
          <ToastItem key={item.id} item={item} dismiss={dismiss} pause={pause} resume={resume} />
        ))}
      </div>
      <div
        aria-live="polite"
        aria-atomic="false"
        style={{ display: 'flex', flexDirection: 'column', gap: 8 }}
      >
        {politeToasts.map((item) => (
          <ToastItem key={item.id} item={item} dismiss={dismiss} pause={pause} resume={resume} />
        ))}
      </div>
    </div>
  )
}
