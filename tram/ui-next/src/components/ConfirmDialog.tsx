import * as AlertDialog from '@radix-ui/react-alert-dialog'
import { useRef } from 'react'

export interface ConfirmDialogProps {
  open: boolean
  onOpenChange: (open: boolean) => void
  title: string
  description: string
  confirmLabel?: string
  cancelLabel?: string
  danger?: boolean
  loading?: boolean
  onConfirm: () => void | Promise<void>
}

/** Accessible confirmation dialog. When danger is true, Cancel receives initial focus. */
export function ConfirmDialog({
  open,
  onOpenChange,
  title,
  description,
  confirmLabel = 'Confirm',
  cancelLabel = 'Cancel',
  danger = false,
  loading = false,
  onConfirm,
}: ConfirmDialogProps) {
  const cancelRef = useRef<HTMLButtonElement | null>(null)
  const confirmRef = useRef<HTMLButtonElement | null>(null)

  return (
    <AlertDialog.Root open={open} onOpenChange={onOpenChange}>
      <AlertDialog.Portal>
        <AlertDialog.Overlay className="tui-overlay" />
        <AlertDialog.Content
          className="tui-dialog"
          onOpenAutoFocus={(event) => {
            event.preventDefault()
            if (danger) {
              cancelRef.current?.focus()
            } else {
              confirmRef.current?.focus()
            }
          }}
        >
          <AlertDialog.Title style={{ margin: '0 0 8px', fontSize: 16, fontWeight: 600, color: 'var(--text)' }}>
            {title}
          </AlertDialog.Title>
          <AlertDialog.Description style={{ margin: '0 0 18px', fontSize: 13, color: 'var(--muted)' }}>
            {description}
          </AlertDialog.Description>
          <div style={{ display: 'flex', justifyContent: 'flex-end', gap: 8 }}>
            <AlertDialog.Cancel asChild>
              <button
                ref={cancelRef}
                type="button"
                className="tui-btn"
                disabled={loading}
                data-testid="confirm-cancel-btn"
              >
                {cancelLabel}
              </button>
            </AlertDialog.Cancel>
            <AlertDialog.Action asChild>
              <button
                ref={confirmRef}
                type="button"
                className={`tui-btn ${danger ? 'tui-btn-danger' : 'tui-btn-primary'}`}
                disabled={loading}
                data-testid="confirm-ok-btn"
                onClick={(e) => {
                  e.preventDefault()
                  void onConfirm()
                }}
              >
                {loading ? 'Working…' : confirmLabel}
              </button>
            </AlertDialog.Action>
          </div>
        </AlertDialog.Content>
      </AlertDialog.Portal>
    </AlertDialog.Root>
  )
}
