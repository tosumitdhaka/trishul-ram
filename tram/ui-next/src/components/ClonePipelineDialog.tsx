import * as Dialog from '@radix-ui/react-dialog'
import { Copy, X } from 'lucide-react'
import { useEffect, useState } from 'react'
import { api } from '../api/client'
import { useToast } from '../context/ToastContext'
import { patchYamlPipelineName } from '../lib/yamlQuote'

export interface ClonePipelineDialogProps {
  open: boolean
  onOpenChange: (open: boolean) => void
  sourceName: string | null
  onCloned: (newName: string) => Promise<void> | void
}

export function ClonePipelineDialog({
  open,
  onOpenChange,
  sourceName,
  onCloned,
}: ClonePipelineDialogProps) {
  const { toast } = useToast()
  const [targetName, setTargetName] = useState('')
  const [busy, setBusy] = useState(false)

  useEffect(() => {
    if (open && sourceName) {
      setTargetName(`${sourceName}-copy`)
    }
  }, [open, sourceName])

  const handleClone = async () => {
    if (!sourceName) return
    const cleaned = targetName.trim()
    if (!cleaned) {
      toast('Enter a name for the cloned pipeline', 'error')
      return
    }
    if (!/^[a-zA-Z0-9_-]+$/.test(cleaned)) {
      toast('Name must be alphanumeric with hyphens or underscores', 'error')
      return
    }
    setBusy(true)
    try {
      const detail = await api.pipelines.get(sourceName, { revealSecrets: true })
      const sourceYaml = detail.yaml || detail.raw || ''
      if (!sourceYaml.trim()) {
        throw new Error(`Could not load YAML for '${sourceName}'`)
      }
      const clonedYaml = patchYamlPipelineName(sourceYaml, cleaned)
      await api.pipelines.create(clonedYaml)
      toast(`Cloned ${sourceName} as ${cleaned}`, 'success')
      onOpenChange(false)
      await onCloned(cleaned)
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
        <Dialog.Content className="tui-dialog" data-testid="clone-pipeline-dialog">
          <div style={{ display: 'flex', alignItems: 'flex-start', justifyContent: 'space-between', gap: 12, marginBottom: 12 }}>
            <div>
              <Dialog.Title style={{ margin: 0, fontSize: 16, fontWeight: 600, color: 'var(--text)' }}>
                Clone pipeline
              </Dialog.Title>
              <Dialog.Description style={{ margin: '4px 0 0', fontSize: 13, color: 'var(--muted)' }}>
                Create a copy of <span className="mono">{sourceName}</span> with a new pipeline name.
              </Dialog.Description>
            </div>
            <Dialog.Close asChild>
              <button type="button" className="tui-btn tui-btn-ghost tui-btn-sm" aria-label="Close clone dialog">
                <X size={16} />
              </button>
            </Dialog.Close>
          </div>

          <form
            onSubmit={(e) => {
              e.preventDefault()
              void handleClone()
            }}
          >
            <div style={{ marginBottom: 16 }}>
              <label
                htmlFor="clone-target-name"
                style={{ display: 'block', fontSize: 12, fontWeight: 600, color: 'var(--muted)', marginBottom: 6 }}
              >
                New pipeline name
              </label>
              <input
                id="clone-target-name"
                type="text"
                className="tui-input mono"
                style={{ width: '100%' }}
                value={targetName}
                onChange={(e) => setTargetName(e.target.value)}
                disabled={busy}
                autoFocus
                data-testid="clone-name-input"
              />
            </div>

            <div style={{ display: 'flex', justifyContent: 'flex-end', gap: 8 }}>
              <Dialog.Close asChild>
                <button type="button" className="tui-btn" disabled={busy}>
                  Cancel
                </button>
              </Dialog.Close>
              <button
                type="submit"
                className="tui-btn tui-btn-primary"
                disabled={busy}
                data-testid="clone-confirm-btn"
              >
                <Copy size={14} /> {busy ? 'Cloning…' : 'Clone pipeline'}
              </button>
            </div>
          </form>
        </Dialog.Content>
      </Dialog.Portal>
    </Dialog.Root>
  )
}
