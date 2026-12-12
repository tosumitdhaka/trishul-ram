import { useQuery } from '@tanstack/react-query'
import { AlertTriangle, ArrowLeft, RefreshCw, Sparkles, Square, Terminal } from 'lucide-react'
import { useEffect, useRef, useState } from 'react'
import { Link, useParams } from 'react-router-dom'
import { api, ApiError } from '../api/client'
import { queryKeys, useAiStatusQuery } from '../api/queries'
import type { SinkDisposition } from '../api/types'
import { EmptyState } from '../components/EmptyState'
import { KpiGrid } from '../components/KpiGrid'
import { LiveLogDrawer } from '../components/LiveLogDrawer'
import { RbacGuard } from '../components/RbacGuard'
import { StatusBadge } from '../components/StatusBadge'
import { useToast } from '../context/ToastContext'
import { fmtBytes, fmtDuration, fmtLocalTime, fmtNum, fmtRelTime, groupDuplicateMessages } from '../lib/format'

export function RunDetailPage() {
  const { runId = '' } = useParams()
  const { toast } = useToast()

  const runQuery = useQuery({
    queryKey: queryKeys.run(runId),
    queryFn: () => api.runs.get(runId),
    enabled: Boolean(runId),
    retry: false,
  })

  const aiStatusQuery = useAiStatusQuery(true)

  const [logsOpen, setLogsOpen] = useState(false)
  const [streaming, setStreaming] = useState(false)
  const [aiStatusText, setAiStatusText] = useState('')
  const [aiExplanation, setAiExplanation] = useState('')
  const [aiError, setAiError] = useState('')
  const abortRef = useRef<AbortController | null>(null)

  // Abort active triage stream and reset state on runId change or unmount (U5)
  useEffect(() => {
    abortRef.current?.abort()
    abortRef.current = null
    setStreaming(false)
    setAiStatusText('')
    setAiExplanation('')
    setAiError('')
    return () => {
      abortRef.current?.abort()
      abortRef.current = null
    }
  }, [runId])

  const run = runQuery.data
  const outcome = run?.outcome || run?.status || 'unknown'

  const startTriage = async () => {
    if (!runId) return
    abortRef.current?.abort()
    const ctrl = new AbortController()
    abortRef.current = ctrl
    setStreaming(true)
    setAiError('')
    setAiStatusText('Starting AI triage…')
    setAiExplanation('')

    try {
      const result = await api.ai.suggestStream(
        { mode: 'triage', run_id: runId },
        {
          signal: ctrl.signal,
          onStatus: (s) => {
            if (s && typeof s === 'object') {
              const rec = s as { message?: unknown; phase?: unknown }
              const text =
                typeof rec.message === 'string'
                  ? rec.message
                  : typeof rec.phase === 'string'
                    ? rec.phase
                    : ''
              if (text) setAiStatusText(text)
            }
          },
          onChunk: (chunk) => {
            setAiExplanation((prev) => prev + chunk)
          },
        },
      )
      if (result?.explanation) {
        setAiExplanation(result.explanation)
      }
      setAiStatusText('')
    } catch (err) {
      if (ctrl.signal.aborted) {
        setAiStatusText('Triage cancelled.')
        return
      }
      const msg = err instanceof Error ? err.message : 'AI triage failed'
      setAiError(msg)
      setAiStatusText('')
      toast(`AI triage error: ${msg}`, 'error')
    } finally {
      if (abortRef.current === ctrl) {
        setStreaming(false)
        abortRef.current = null
      }
    }
  }

  const cancelTriage = () => {
    abortRef.current?.abort()
    setStreaming(false)
    setAiStatusText('Triage cancelled.')
  }

  const backHref = run?.pipeline
    ? `/runs?pipeline=${encodeURIComponent(run.pipeline)}`
    : '/runs'

  if (runQuery.isError) {
    const is404 = runQuery.error instanceof ApiError && runQuery.error.status === 404
    return (
      <div style={{ display: 'flex', flexDirection: 'column', gap: 16 }}>
        <h1 style={{ margin: 0, fontSize: 22, fontWeight: 700 }}>Run Detail</h1>
        <EmptyState
          title={is404 ? `Run ${runId} not found` : 'Could not load run'}
          description={
            is404
              ? 'This run may have been trimmed from history.'
              : (runQuery.error instanceof Error ? runQuery.error.message : 'Unexpected error')
          }
          action={
            <Link to="/runs" className="tui-btn tui-btn-sm">
              <ArrowLeft size={14} /> Back to Run History
            </Link>
          }
        />
      </div>
    )
  }

  const groupedErrors = groupDuplicateMessages(run?.errors)
  const rawDisp = run?.disposition && typeof run.disposition === 'object' ? run.disposition : null
  const perSinkMap: Record<string, SinkDisposition | number | string> | null =
    rawDisp && 'per_sink' in rawDisp && rawDisp.per_sink && typeof rawDisp.per_sink === 'object'
      ? (rawDisp.per_sink as Record<string, SinkDisposition>)
      : (rawDisp as Record<string, SinkDisposition | number | string> | null)
  const dispositionEntries = perSinkMap ? Object.entries(perSinkMap) : []

  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 18 }}>
      <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 12, flexWrap: 'wrap' }}>
        <div>
          <div style={{ marginBottom: 6 }}>
            <Link
              to={backHref}
              style={{ display: 'inline-flex', alignItems: 'center', gap: 4, fontSize: 13, color: 'var(--accent)', textDecoration: 'none' }}
              data-testid="run-detail-back-link"
            >
              <ArrowLeft size={14} /> Back to Runs{run?.pipeline ? ` (${run.pipeline})` : ''}
            </Link>
          </div>
          <h1 style={{ margin: 0, fontSize: 22, fontWeight: 700 }}>
            Run <span className="mono">{runId.slice(0, 12)}</span>
          </h1>
        </div>
        <div style={{ display: 'flex', gap: 8, alignItems: 'center' }}>
          {run?.pipeline && (
            <button
              type="button"
              className="tui-btn tui-btn-sm"
              onClick={() => setLogsOpen(true)}
              data-testid="run-detail-live-logs-btn"
            >
              <Terminal size={14} /> Live Logs
            </button>
          )}
          <button type="button" className="tui-btn tui-btn-sm" onClick={() => void runQuery.refetch()}>
            <RefreshCw size={14} /> Refresh
          </button>
        </div>
      </div>

      {run && (outcome === 'partial' || outcome === 'aborted' || outcome === 'failed') && (
        <div
          role="alert"
          data-testid={`run-outcome-banner-${outcome}`}
          style={{
            display: 'flex',
            alignItems: 'center',
            gap: 10,
            padding: '10px 14px',
            borderRadius: 'var(--tui-radius-md)',
            backgroundColor: outcome === 'failed' ? 'var(--danger-bg)' : 'var(--warning-bg)',
            border: `1px solid ${outcome === 'failed' ? 'var(--danger-border)' : 'var(--warning-border)'}`,
            color: outcome === 'failed' ? 'var(--danger)' : 'var(--warning)',
            fontSize: 13,
            fontWeight: 500,
          }}
        >
          <AlertTriangle size={16} aria-hidden="true" />
          <span>
            {outcome === 'partial' && 'Completed with losses — some records were skipped or failed under continue-on-error.'}
            {outcome === 'aborted' && (run.error || 'Run was aborted before completion.')}
            {outcome === 'failed' && (run.error || 'Run failed.')}
          </span>
        </div>
      )}

      {run && (
        <>
          <KpiGrid
            columns={4}
            items={[
              {
                id: 'run-id',
                label: 'Run',
                value: <span className="mono" style={{ fontSize: 14 }}>{run.run_id}</span>,
                sub: run.started_at ? `Started ${fmtLocalTime(run.started_at)} (${fmtRelTime(run.started_at)})` : '—',
              },
              {
                id: 'run-pipeline',
                label: 'Pipeline',
                value: (
                  <Link
                    to={`/pipelines/${encodeURIComponent(run.pipeline)}?tab=runs`}
                    style={{ color: 'var(--accent)', textDecoration: 'none', fontSize: 16 }}
                  >
                    {run.pipeline}
                  </Link>
                ),
                sub: `Node: ${run.node || '—'}`,
              },
              {
                id: 'run-outcome',
                label: 'Outcome',
                value: <StatusBadge status={outcome} />,
                sub: `${fmtDuration(run.started_at, run.finished_at)}${run.finished_at ? ` · finished ${fmtRelTime(run.finished_at)}` : ''}`,
              },
              {
                id: 'run-records',
                label: 'Records & Volume',
                value: `${fmtNum(run.records_in)} → ${fmtNum(run.records_out)}`,
                sub: `${fmtNum(run.records_skipped)} skipped · ${fmtNum(run.dlq_count)} DLQ · ${fmtBytes((run.bytes_in || 0) + (run.bytes_out || 0))}`,
              },
            ]}
          />

          {dispositionEntries.length > 0 && (
            <section className="tui-card" style={{ padding: 16 }} data-testid="run-disposition-section">
              <h2 style={{ margin: '0 0 12px', fontSize: 15, fontWeight: 600 }}>Per-Sink Disposition</h2>
              <div style={{ display: 'flex', flexWrap: 'wrap', gap: 10 }}>
                {dispositionEntries.map(([sinkName, value]) => {
                  if (value && typeof value === 'object') {
                    return (
                      <div
                        key={sinkName}
                        style={{
                          padding: '10px 12px',
                          borderRadius: 'var(--tui-radius-sm)',
                          backgroundColor: 'var(--bg-2)',
                          border: '1px solid var(--border)',
                          display: 'flex',
                          flexDirection: 'column',
                          gap: 6,
                        }}
                      >
                        <h3 className="mono" style={{ margin: 0, fontSize: 13, fontWeight: 600 }}>{sinkName}</h3>
                        <div style={{ display: 'flex', gap: 6, flexWrap: 'wrap' }}>
                          {value.delivered !== undefined && (
                            <StatusBadge status="delivered" label={`delivered: ${fmtNum(Number(value.delivered))}`} />
                          )}
                          {value.failed !== undefined && (
                            <StatusBadge status="failed" label={`failed: ${fmtNum(Number(value.failed))}`} />
                          )}
                          {value.dlq !== undefined && (
                            <StatusBadge status="dlq" label={`dlq: ${fmtNum(Number(value.dlq))}`} />
                          )}
                        </div>
                      </div>
                    )
                  }
                  return (
                    <StatusBadge
                      key={sinkName}
                      status={sinkName}
                      label={`${sinkName}: ${String(value)}`}
                    />
                  )
                })}
              </div>
            </section>
          )}

          <section className="tui-card" style={{ padding: 16 }}>
            <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 12, flexWrap: 'wrap', marginBottom: 12 }}>
              <h2 style={{ margin: 0, fontSize: 15, fontWeight: 600 }}>Issues &amp; AI Triage</h2>
              <RbacGuard minRole="operator" pipeline={run.pipeline}>
                <div style={{ display: 'flex', gap: 8 }}>
                  {streaming ? (
                    <button
                      type="button"
                      className="tui-btn tui-btn-danger tui-btn-sm"
                      onClick={cancelTriage}
                      data-testid="ai-triage-cancel-btn"
                    >
                      <Square size={13} /> Cancel Triage
                    </button>
                  ) : (
                    <button
                      type="button"
                      className="tui-btn tui-btn-primary tui-btn-sm"
                      disabled={!aiStatusQuery.data?.enabled}
                      onClick={() => void startTriage()}
                      data-testid="ai-triage-btn"
                    >
                      <Sparkles size={14} /> Explain this run
                    </button>
                  )}
                </div>
              </RbacGuard>
            </div>

            {aiStatusQuery.data && !aiStatusQuery.data.enabled && (
              <div
                style={{
                  marginBottom: 12,
                  padding: '8px 12px',
                  borderRadius: 'var(--tui-radius-sm)',
                  backgroundColor: 'var(--bg-2)',
                  fontSize: 13,
                  color: 'var(--muted)',
                }}
              >
                AI Assist is not configured.{' '}
                <Link to="/settings" style={{ color: 'var(--accent)' }}>Open Settings</Link> to add an AI provider key.
              </div>
            )}

            {aiStatusText && (
              <div style={{ fontSize: 13, color: 'var(--info)', marginBottom: 8 }} data-testid="ai-triage-status">
                {aiStatusText}
              </div>
            )}

            {aiError && (
              <div role="alert" style={{ fontSize: 13, color: 'var(--danger)', marginBottom: 8 }}>
                {aiError}
              </div>
            )}

            {aiExplanation && (
              <div className="tui-terminal" style={{ padding: 12, marginBottom: 14, whiteSpace: 'pre-wrap' }} data-testid="ai-triage-output">
                {aiExplanation}
              </div>
            )}

            {run.error && (
              <div style={{ marginBottom: 12 }}>
                <h3 style={{ margin: '0 0 4px', fontSize: 13, fontWeight: 600, color: 'var(--danger)' }}>
                  Error Summary
                </h3>
                <div className="tui-terminal" style={{ padding: 10, whiteSpace: 'pre-wrap' }}>
                  {run.error}
                </div>
              </div>
            )}

            <div>
              <h3 style={{ margin: '0 0 6px', fontSize: 13, fontWeight: 600 }}>Grouped Skip &amp; Warning Reasons</h3>
              {groupedErrors.length === 0 ? (
                <p style={{ margin: 0, fontSize: 13, color: 'var(--muted)' }}>
                  No skip or error messages were recorded for this run.
                </p>
              ) : (
                <ul style={{ margin: 0, paddingLeft: 18, display: 'flex', flexDirection: 'column', gap: 4 }}>
                  {groupedErrors.map((item, idx) => (
                    <li key={idx} style={{ fontSize: 13 }}>
                      <strong className="tabular-nums">{item.count}×</strong> {item.text}
                    </li>
                  ))}
                </ul>
              )}
            </div>
          </section>
        </>
      )}

      {run?.pipeline && (
        <LiveLogDrawer
          open={logsOpen}
          onOpenChange={setLogsOpen}
          pipeline={run.pipeline}
          initialRunId={run.run_id}
        />
      )}
    </div>
  )
}
