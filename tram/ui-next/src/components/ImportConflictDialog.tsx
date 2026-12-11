import * as Dialog from '@radix-ui/react-dialog'
import { X } from 'lucide-react'
import { useEffect, useState } from 'react'
import { api } from '../api/client'
import { useToast } from '../context/ToastContext'
import { patchYamlPipelineName } from '../lib/yamlQuote'
import { YamlDiff } from './YamlDiff'

export interface ImportConflictDialogProps {
  open: boolean
  onOpenChange: (open: boolean) => void
  pipelineName: string
  uploadedYaml: string
  onResolved: () => Promise<void> | void
}

export function ImportConflictDialog({
  open,
  onOpenChange,
  pipelineName,
  uploadedYaml,
  onResolved,
}: ImportConflictDialogProps) {
  const { toast } = useToast()
  const [currentYaml, setCurrentYaml] = useState<string | null>(null)
  const [loadingDiff, setLoadingDiff] = useState(false)
  const [diffError, setDiffError] = useState<string | null>(null)
  const [newName, setNewName] = useState('')
  const [busy, setBusy] = useState(false)

  useEffect(() => {
    if (!open || !pipelineName) return
    let active = true
    setNewName(`${pipelineName}-imported`)
    setLoadingDiff(true)
    setDiffError(null)
    setCurrentYaml(null)

    api.pipelines
      .get(pipelineName)
      .then((detail) => {
        if (!active) return
        setCurrentYaml(detail.yaml || detail.raw || '')
      })
      .catch(() => {
        if (!active) return
        setDiffError('Could not load the current YAML — diff preview is unavailable.')
      })
      .finally(() => {
        if (active) setLoadingDiff(false)
      })

    return () => {
      active = false
    }
  }, [open, pipelineName])

  const handleReplace = async () => {
    if (!pipelineName || !uploadedYaml) return
    setBusy(true)
    try {
      await api.pipelines.update(pipelineName, uploadedYaml)
      toast(`Updated ${pipelineName}`, 'success')
      onOpenChange(false)
      await onResolved()
    } catch (err) {
      toast((err as Error).message, 'error')
    } finally {
      setBusy(false)
    }
  }

  const handleRenameImport = async () => {
    const trimmed = newName.trim()
    if (!trimmed) {
      toast('Enter a new pipeline name', 'error')
      return
    }
    if (!/^[a-zA-Z0-9_-]+$/.test(trimmed)) {
      toast('Name must be alphanumeric with hyphens or underscores', 'error')
      return
    }
    setBusy(true)
    try {
      const patched = patchYamlPipelineName(uploadedYaml, trimmed)
      await api.pipelines.create(patched)
      toast(`Imported as ${trimmed}`, 'success')
      onOpenChange(false)
      await onResolved()
    } catch (err) {
      toast((err as Error).message, 'error')
    } finally {
      setBusy(false)
    }
  }

  return (
    <Dialog.Root open={open} onOpenChange={onOpenChange}>
      <Dialog.Portal>
        <Dialog.Overlay className="tui-overlay" />
        <Dialog.Content
          className="tui-dialog"
          data-testid="import-conflict-dialog"
          style={{ width: 'min(920px, calc(100vw - 32px))' }}
        >
          <div style={{ display: 'flex', alignItems: 'flex-start', justifyContent: 'space-between', gap: 12, marginBottom: 12 }}>
            <div>
              <Dialog.Title style={{ margin: 0, fontSize: 16, fontWeight: 600, color: 'var(--text)' }}>
                Pipeline already exists: <span className="mono">{pipelineName}</span>
              </Dialog.Title>
              <Dialog.Description style={{ margin: '4px 0 0', fontSize: 13, color: 'var(--muted)' }}>
                Review the differences below, then replace the existing pipeline or import under a new name.
              </Dialog.Description>
            </div>
            <Dialog.Close asChild>
              <button type="button" className="tui-btn tui-btn-ghost tui-btn-sm" aria-label="Close dialog">
                <X size={14} />
              </button>
            </Dialog.Close>
          </div>

          <div style={{ marginBottom: 16 }}>
            {loadingDiff ? (
              <div
                className="tui-card"
                aria-busy="true"
                aria-label="Loading YAML diff"
                style={{ padding: 16, display: 'flex', flexDirection: 'column', gap: 8 }}
              >
                <span className="tui-skeleton" style={{ height: 14, width: '35%' }} />
                <span className="tui-skeleton" style={{ height: 12, width: '90%' }} />
                <span className="tui-skeleton" style={{ height: 12, width: '76%' }} />
                <span className="tui-skeleton" style={{ height: 12, width: '84%' }} />
                <span className="tui-skeleton" style={{ height: 12, width: '60%' }} />
              </div>
            ) : diffError ? (
              <div className="tui-card" style={{ padding: 16, color: 'var(--muted)', fontSize: 13 }}>
                {diffError}
              </div>
            ) : (
              <YamlDiff
                oldYaml={currentYaml ?? ''}
                newYaml={uploadedYaml}
                title="Current vs Uploaded YAML"
                leftLabel="Current (saved)"
                rightLabel="Uploaded file"
                maxHeight={280}
                testId="import-conflict-diff"
              />
            )}
          </div>

          <div
            style={{
              display: 'flex',
              flexWrap: 'wrap',
              alignItems: 'flex-end',
              justifyContent: 'space-between',
              gap: 12,
              paddingTop: 12,
              borderTop: '1px solid var(--border)',
            }}
          >
            <div style={{ display: 'flex', alignItems: 'flex-end', gap: 8, flex: '1 1 300px' }}>
              <div style={{ flex: 1 }}>
                <label
                  htmlFor="import-conflict-new-name"
                  style={{ display: 'block', fontSize: 12, fontWeight: 600, color: 'var(--muted)', marginBottom: 4 }}
                >
                  New pipeline name
                </label>
                <input
                  id="import-conflict-new-name"
                  type="text"
                  className="tui-input mono"
                  style={{ width: '100%' }}
                  value={newName}
                  onChange={(e) => setNewName(e.target.value)}
                  disabled={busy}
                  data-testid="import-conflict-new-name"
                />
              </div>
              <button
                type="button"
                className="tui-btn tui-btn-primary"
                disabled={busy}
                onClick={() => void handleRenameImport()}
                data-testid="import-conflict-rename-btn"
              >
                Rename &amp; Import
              </button>
            </div>

            <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
              <Dialog.Close asChild>
                <button type="button" className="tui-btn" disabled={busy}>
                  Cancel
                </button>
              </Dialog.Close>
              <button
                type="button"
                className="tui-btn tui-btn-danger"
                disabled={busy}
                onClick={() => void handleReplace()}
                data-testid="import-conflict-replace-btn"
              >
                Replace current YAML
              </button>
            </div>
          </div>
        </Dialog.Content>
      </Dialog.Portal>
    </Dialog.Root>
  )
}
