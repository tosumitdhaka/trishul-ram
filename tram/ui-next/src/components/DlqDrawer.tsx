import { useQuery } from '@tanstack/react-query'
import { Check, Copy, Download, RotateCcw, Trash2 } from 'lucide-react'
import { useState } from 'react'
import { api } from '../api/client'
import type { DlqEnvelopeSummary } from '../api/types'
import { useAuth } from '../context/AuthContext'
import { useClusterRole } from '../context/ClusterRoleContext'
import { useToast } from '../context/ToastContext'
import { fmtBytes, fmtUtcTimestamp, triggerBrowserDownload } from '../lib/format'
import { ConfirmDialog } from './ConfirmDialog'
import { SlideDrawer } from './SlideDrawer'

export interface DlqDrawerProps {
  envelope: DlqEnvelopeSummary | null
  onClose: () => void
  onMutated: () => void
}

export function DlqDrawer({ envelope, onClose, onMutated }: DlqDrawerProps) {
  const { toast } = useToast()
  const { hasRole, allowsPipeline } = useAuth()
  const { isStandby, standbyReason } = useClusterRole()
  const [copied, setCopied] = useState(false)
  const [confirmAction, setConfirmAction] = useState<'replay' | 'delete' | null>(null)
  const [busy, setBusy] = useState(false)

  const open = envelope !== null
  const envelopeId = envelope?.id || ''

  const detailQuery = useQuery({
    queryKey: ['dlq-detail', envelopeId],
    queryFn: () => api.dlq.get(envelopeId),
    enabled: open && Boolean(envelopeId),
    retry: false,
  })

  const formattedJson = detailQuery.data
    ? JSON.stringify(detailQuery.data.envelope, null, 2)
    : ''

  const handleCopy = async () => {
    if (!formattedJson) return
    try {
      await navigator.clipboard.writeText(formattedJson)
      setCopied(true)
      toast('DLQ envelope JSON copied', 'success')
      window.setTimeout(() => setCopied(false), 1800)
    } catch {
      toast('Copy failed — select JSON manually', 'error')
    }
  }

  const handleDownload = () => {
    if (!formattedJson || !envelopeId) return
    const blob = new Blob([formattedJson], { type: 'application/json;charset=utf-8' })
    triggerBrowserDownload(blob, envelopeId)
  }

  const handleConfirm = async () => {
    if (!envelopeId || !confirmAction) return
    setBusy(true)
    try {
      if (confirmAction === 'replay') {
        await api.dlq.replay(envelopeId)
        toast(`Replayed DLQ envelope ${envelopeId}`, 'success')
      } else {
        await api.dlq.delete(envelopeId)
        toast(`Deleted DLQ envelope ${envelopeId}`, 'success')
      }
      setConfirmAction(null)
      onMutated()
      onClose()
    } catch (err) {
      toast(err instanceof Error ? err.message : `DLQ ${confirmAction} failed`, 'error')
    } finally {
      setBusy(false)
    }
  }

  return (
    <>
      <SlideDrawer
        open={open}
        onOpenChange={(next) => {
          if (!next) onClose()
        }}
        title={envelope ? `DLQ Envelope · ${envelope.id}` : 'DLQ Envelope'}
        description="Failed record payload with sensitive fields masked"
      >
        {envelope && (
          <div style={{ display: 'flex', flexDirection: 'column', gap: 14 }} data-testid="dlq-drawer">
            <div
              style={{
                display: 'grid',
                gridTemplateColumns: 'repeat(2, minmax(0, 1fr))',
                gap: 10,
                padding: 12,
                borderRadius: 'var(--tui-radius-sm)',
                backgroundColor: 'var(--bg-2)',
                border: '1px solid var(--border)',
                fontSize: 12,
              }}
            >
              <div>
                <div style={{ color: 'var(--muted)' }}>Pipeline</div>
                <div style={{ fontWeight: 600, color: 'var(--text)' }}>{envelope.pipeline || '—'}</div>
              </div>
              <div>
                <div style={{ color: 'var(--muted)' }}>Stage</div>
                <div className="mono" style={{ color: 'var(--text)' }}>{envelope.stage || '—'}</div>
              </div>
              <div>
                <div style={{ color: 'var(--muted)' }}>Run ID</div>
                <div className="mono" title={envelope.run_id || undefined} style={{ color: 'var(--text)', overflow: 'hidden', textOverflow: 'ellipsis' }}>
                  {envelope.run_id || '—'}
                </div>
              </div>
              <div>
                <div style={{ color: 'var(--muted)' }}>Size / Time</div>
                <div className="tabular-nums" style={{ color: 'var(--text)' }}>
                  {fmtBytes(detailQuery.data?.size_bytes ?? envelope.size_bytes)} · {fmtUtcTimestamp(envelope.timestamp)}
                </div>
              </div>
            </div>

            {(envelope.error || envelope.dlq_sink_error) && (
              <div
                title={envelope.error || envelope.dlq_sink_error || undefined}
                style={{
                  padding: '8px 12px',
                  borderRadius: 'var(--tui-radius-sm)',
                  backgroundColor: 'var(--danger-bg)',
                  border: '1px solid var(--danger-border)',
                  color: 'var(--danger)',
                  fontSize: 12,
                }}
              >
                {envelope.error || envelope.dlq_sink_error}
              </div>
            )}

            <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap', alignItems: 'center' }}>
              <button
                type="button"
                className="tui-btn tui-btn-sm"
                onClick={() => void handleCopy()}
                disabled={!formattedJson}
                data-testid="dlq-drawer-copy-btn"
              >
                {copied ? <Check size={14} /> : <Copy size={14} />}
                Copy JSON
              </button>
              <button
                type="button"
                className="tui-btn tui-btn-sm"
                onClick={handleDownload}
                disabled={!formattedJson}
                data-testid="dlq-drawer-download-btn"
              >
                <Download size={14} />
                Download
              </button>
              {hasRole('operator') && (!envelope.pipeline || allowsPipeline(envelope.pipeline)) && (
                <button
                  type="button"
                  className="tui-btn tui-btn-sm tui-btn-primary"
                  disabled={isStandby || busy}
                  title={isStandby ? standbyReason : undefined}
                  onClick={() => setConfirmAction('replay')}
                  data-testid="dlq-drawer-replay-btn"
                >
                  <RotateCcw size={14} />
                  Replay
                </button>
              )}
              {hasRole('admin') && (!envelope.pipeline || allowsPipeline(envelope.pipeline)) && (
                <button
                  type="button"
                  className="tui-btn tui-btn-sm tui-btn-danger"
                  disabled={isStandby || busy}
                  title={isStandby ? standbyReason : undefined}
                  onClick={() => setConfirmAction('delete')}
                  data-testid="dlq-drawer-delete-btn"
                >
                  <Trash2 size={14} />
                  Delete
                </button>
              )}
            </div>

            <div>
              <h3 style={{ margin: '0 0 8px', fontSize: 13, fontWeight: 600 }}>Envelope Payload</h3>
              {detailQuery.isLoading ? (
                <div
                  className="tui-terminal"
                  aria-busy="true"
                  aria-label="Loading envelope JSON"
                  style={{ padding: 12, display: 'flex', flexDirection: 'column', gap: 8 }}
                >
                  <span className="tui-skeleton" style={{ height: 12, width: '42%' }} />
                  <span className="tui-skeleton" style={{ height: 12, width: '78%' }} />
                  <span className="tui-skeleton" style={{ height: 12, width: '64%' }} />
                  <span className="tui-skeleton" style={{ height: 12, width: '85%' }} />
                  <span className="tui-skeleton" style={{ height: 12, width: '50%' }} />
                </div>
              ) : detailQuery.isError ? (
                <div style={{ fontSize: 13, color: 'var(--danger)' }}>
                  {detailQuery.error instanceof Error ? detailQuery.error.message : 'Failed to load envelope'}
                </div>
              ) : (
                <pre
                  className="tui-terminal"
                  data-testid="dlq-drawer-json"
                  style={{
                    margin: 0,
                    padding: 12,
                    maxHeight: 'calc(100vh - 360px)',
                    overflowY: 'auto',
                    whiteSpace: 'pre-wrap',
                    wordBreak: 'break-word',
                  }}
                >
                  {formattedJson}
                </pre>
              )}
            </div>
          </div>
        )}
      </SlideDrawer>

      <ConfirmDialog
        open={confirmAction !== null}
        onOpenChange={(next) => {
          if (!next) setConfirmAction(null)
        }}
        title={confirmAction === 'delete' ? 'Delete dead-letter record' : 'Replay dead-letter record'}
        description={
          confirmAction === 'delete'
            ? `Permanently delete dead-letter record "${envelopeId}"? This cannot be undone.`
            : `Replay dead-letter record "${envelopeId}" to pipeline "${envelope?.pipeline || ''}"?`
        }
        confirmLabel={confirmAction === 'delete' ? 'Delete' : 'Replay'}
        danger={confirmAction === 'delete'}
        loading={busy}
        onConfirm={handleConfirm}
      />
    </>
  )
}
