import { X } from 'lucide-react'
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

export function ToastStack() {
  const { toasts, dismiss } = useToast()

  return (
    <div
      aria-live="polite"
      aria-atomic="false"
      data-testid="toast-stack"
      style={{
        position: 'fixed',
        right: 16,
        bottom: 16,
        zIndex: 90,
        display: 'flex',
        flexDirection: 'column',
        gap: 8,
        maxWidth: 'min(400px, calc(100vw - 32px))',
        pointerEvents: 'none',
      }}
    >
      {toasts.map((item) => (
        <div
          key={item.id}
          role="status"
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
            style={{ minHeight: 24, padding: 4 }}
          >
            <X size={14} />
          </button>
        </div>
      ))}
    </div>
  )
}
