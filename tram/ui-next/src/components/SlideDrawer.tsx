import * as Dialog from '@radix-ui/react-dialog'
import { X } from 'lucide-react'
import type { ReactNode } from 'react'

export interface SlideDrawerProps {
  open: boolean
  onOpenChange: (open: boolean) => void
  title: string
  description?: string
  side?: 'left' | 'right'
  children: ReactNode
}

export function SlideDrawer({
  open,
  onOpenChange,
  title,
  description,
  side = 'right',
  children,
}: SlideDrawerProps) {
  return (
    <Dialog.Root open={open} onOpenChange={onOpenChange}>
      <Dialog.Portal>
        <Dialog.Overlay className="tui-overlay" />
        <Dialog.Content
          className={`tui-drawer ${side === 'left' ? 'tui-drawer-left' : ''}`.trim()}
        >
          <div
            style={{
              display: 'flex',
              alignItems: 'center',
              justifyContent: 'space-between',
              padding: '14px 16px',
              borderBottom: '1px solid var(--border)',
              gap: 12,
            }}
          >
            <div>
              <Dialog.Title style={{ margin: 0, fontSize: 15, fontWeight: 600, color: 'var(--text)' }}>
                {title}
              </Dialog.Title>
              {description ? (
                <Dialog.Description style={{ margin: '2px 0 0', fontSize: 12, color: 'var(--muted)' }}>
                  {description}
                </Dialog.Description>
              ) : (
                <Dialog.Description className="sr-only">{title}</Dialog.Description>
              )}
            </div>
            <Dialog.Close asChild>
              <button
                type="button"
                className="tui-btn tui-btn-ghost tui-btn-sm"
                aria-label="Close drawer"
              >
                <X size={16} />
              </button>
            </Dialog.Close>
          </div>
          <div style={{ flex: 1, overflowY: 'auto', padding: 16 }}>{children}</div>
        </Dialog.Content>
      </Dialog.Portal>
    </Dialog.Root>
  )
}
