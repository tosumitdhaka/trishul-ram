import { Play, RotateCw, Square, Trash2, X } from 'lucide-react'
import { useState } from 'react'
import type { BulkPipelineAction } from '../api/types'
import { useAuth } from '../context/AuthContext'
import { ConfirmDialog } from './ConfirmDialog'

export interface BulkActionBarProps {
  selectedNames: string[]
  busy?: boolean
  onClear: () => void
  onExecute: (action: BulkPipelineAction, names: string[]) => Promise<void>
}

export function BulkActionBar({
  selectedNames,
  busy = false,
  onClear,
  onExecute,
}: BulkActionBarProps) {
  const { hasRole } = useAuth()
  const [confirmDeleteOpen, setConfirmDeleteOpen] = useState(false)

  if (!selectedNames.length) return null

  const canOperate = hasRole('operator')
  const canDelete = hasRole('admin')

  return (
    <>
      <div
        className="tui-card"
        data-testid="bulk-action-bar"
        role="region"
        aria-label="Bulk pipeline actions"
        style={{
          display: 'flex',
          alignItems: 'center',
          justifyContent: 'space-between',
          flexWrap: 'wrap',
          gap: 10,
          padding: '10px 14px',
          borderColor: 'var(--accent)',
          backgroundColor: 'var(--bg-2)',
        }}
      >
        <div style={{ display: 'flex', alignItems: 'center', gap: 10 }}>
          <span className="tui-badge tui-badge-info tabular-nums" data-testid="bulk-selected-count">
            {selectedNames.length} selected
          </span>
          <button
            type="button"
            className="tui-btn tui-btn-ghost tui-btn-sm"
            onClick={onClear}
            disabled={busy}
            data-testid="bulk-clear-btn"
          >
            <X size={14} /> Clear
          </button>
        </div>

        <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
          {canOperate ? (
            <>
              <button
                type="button"
                className="tui-btn tui-btn-sm"
                disabled={busy}
                data-testid="bulk-start-btn"
                onClick={() => void onExecute('start', selectedNames)}
              >
                <Play size={14} /> Start
              </button>
              <button
                type="button"
                className="tui-btn tui-btn-sm"
                disabled={busy}
                data-testid="bulk-stop-btn"
                onClick={() => void onExecute('stop', selectedNames)}
              >
                <Square size={14} /> Stop
              </button>
              <button
                type="button"
                className="tui-btn tui-btn-sm"
                disabled={busy}
                data-testid="bulk-restart-btn"
                onClick={() => void onExecute('restart', selectedNames)}
              >
                <RotateCw size={14} /> Restart
              </button>
            </>
          ) : null}

          {canDelete ? (
            <button
              type="button"
              className="tui-btn tui-btn-danger tui-btn-sm"
              disabled={busy}
              data-testid="bulk-delete-btn"
              onClick={() => setConfirmDeleteOpen(true)}
            >
              <Trash2 size={14} /> Delete
            </button>
          ) : null}
        </div>
      </div>

      <ConfirmDialog
        open={confirmDeleteOpen}
        onOpenChange={setConfirmDeleteOpen}
        title={`Delete ${selectedNames.length} pipeline${selectedNames.length === 1 ? '' : 's'}?`}
        description={`Permanently delete ${selectedNames.join(', ')}? This cannot be undone.`}
        confirmLabel="Delete"
        danger
        loading={busy}
        onConfirm={async () => {
          setConfirmDeleteOpen(false)
          await onExecute('delete', selectedNames)
        }}
      />
    </>
  )
}
