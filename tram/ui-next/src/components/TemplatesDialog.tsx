import * as Dialog from '@radix-ui/react-dialog'
import { ArrowLeft, Eye, Rocket, X } from 'lucide-react'
import { useEffect, useMemo, useState } from 'react'
import { api } from '../api/client'
import type { PipelineTemplate } from '../api/types'
import { useAuth } from '../context/AuthContext'
import { useToast } from '../context/ToastContext'
import { StatusBadge } from './StatusBadge'

export interface TemplatesDialogProps {
  open: boolean
  onOpenChange: (open: boolean) => void
  onDeploy: (template: PipelineTemplate) => void
}

function normalizeTemplates(raw: PipelineTemplate[]): PipelineTemplate[] {
  const seen = new Set<string>()
  return (raw || []).filter((tpl) => {
    if (!tpl?.source_type) return false
    if (seen.has(tpl.name)) return false
    seen.add(tpl.name)
    return true
  })
}

export function TemplatesDialog({ open, onOpenChange, onDeploy }: TemplatesDialogProps) {
  const { toast } = useToast()
  const { hasRole } = useAuth()
  const canDeploy = hasRole('admin')
  const [templates, setTemplates] = useState<PipelineTemplate[]>([])
  const [loading, setLoading] = useState(false)
  const [query, setQuery] = useState('')
  const [sourceFilter, setSourceFilter] = useState('')
  const [sinkFilter, setSinkFilter] = useState('')
  const [scheduleFilter, setScheduleFilter] = useState('')
  const [viewing, setViewing] = useState<PipelineTemplate | null>(null)

  useEffect(() => {
    if (!open) return
    let active = true
    setViewing(null)
    setQuery('')
    setSourceFilter('')
    setSinkFilter('')
    setScheduleFilter('')
    setLoading(true)

    api.templates
      .list()
      .then((list) => {
        if (active) setTemplates(normalizeTemplates(Array.isArray(list) ? list : []))
      })
      .catch((err) => {
        if (active) toast((err as Error).message, 'error')
      })
      .finally(() => {
        if (active) setLoading(false)
      })

    return () => {
      active = false
    }
  }, [open, toast])

  const sources = useMemo(
    () => [...new Set(templates.map((t) => t.source_type).filter(Boolean))].sort(),
    [templates],
  )
  const sinks = useMemo(
    () => [...new Set(templates.flatMap((t) => t.sink_types || []).filter(Boolean))].sort(),
    [templates],
  )

  const filtered = useMemo(() => {
    const q = query.trim().toLowerCase()
    return templates.filter(
      (t) =>
        (!q || t.name.toLowerCase().includes(q) || (t.description || '').toLowerCase().includes(q)) &&
        (!sourceFilter || t.source_type === sourceFilter) &&
        (!sinkFilter || (t.sink_types || []).includes(sinkFilter)) &&
        (!scheduleFilter || t.schedule_type === scheduleFilter),
    )
  }, [templates, query, sourceFilter, sinkFilter, scheduleFilter])

  return (
    <Dialog.Root open={open} onOpenChange={onOpenChange}>
      <Dialog.Portal>
        <Dialog.Overlay className="tui-overlay" />
        <Dialog.Content
          className="tui-dialog"
          data-testid="templates-dialog"
          style={{ width: 'min(920px, calc(100vw - 32px))' }}
        >
          <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 12, marginBottom: 14 }}>
            <div style={{ display: 'flex', alignItems: 'center', gap: 10 }}>
              {viewing ? (
                <button
                  type="button"
                  className="tui-btn tui-btn-ghost tui-btn-sm"
                  onClick={() => setViewing(null)}
                  data-testid="templates-back-btn"
                >
                  <ArrowLeft size={14} /> Back
                </button>
              ) : null}
              <div>
                <Dialog.Title style={{ margin: 0, fontSize: 16, fontWeight: 600, color: 'var(--text)' }}>
                  {viewing ? viewing.name : 'Pipeline Templates'}
                </Dialog.Title>
                <Dialog.Description style={{ margin: '2px 0 0', fontSize: 12, color: 'var(--muted)' }}>
                  {viewing
                    ? viewing.description || 'Review template YAML before deploying to the editor.'
                    : 'Choose a starter pipeline template to customize in the YAML editor.'}
                </Dialog.Description>
              </div>
            </div>
            <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
              {viewing && canDeploy ? (
                <button
                  type="button"
                  className="tui-btn tui-btn-primary tui-btn-sm"
                  onClick={() => onDeploy(viewing)}
                  data-testid="templates-deploy-view-btn"
                >
                  <Rocket size={14} /> Deploy
                </button>
              ) : null}
              <Dialog.Close asChild>
                <button
                  type="button"
                  className="tui-btn tui-btn-ghost tui-btn-sm"
                  aria-label="Close templates dialog"
                  data-testid="templates-close-btn"
                >
                  <X size={16} />
                </button>
              </Dialog.Close>
            </div>
          </div>

          {viewing ? (
            <pre
              className="tui-terminal"
              data-testid="templates-yaml-view"
              style={{ margin: 0, padding: 14, maxHeight: 420, overflowY: 'auto', whiteSpace: 'pre' }}
            >
              {viewing.yaml || ''}
            </pre>
          ) : (
            <>
              <div
                style={{
                  display: 'flex',
                  flexWrap: 'wrap',
                  alignItems: 'center',
                  gap: 8,
                  marginBottom: 12,
                }}
              >
                <input
                  type="search"
                  className="tui-input"
                  placeholder="Search templates…"
                  value={query}
                  onChange={(e) => setQuery(e.target.value)}
                  style={{ flex: '1 1 200px' }}
                  aria-label="Search templates"
                  data-testid="templates-search"
                />
                <select
                  className="tui-select"
                  value={sourceFilter}
                  onChange={(e) => setSourceFilter(e.target.value)}
                  aria-label="Filter templates by source"
                  data-testid="templates-source-filter"
                >
                  <option value="">All sources</option>
                  {sources.map((s) => (
                    <option key={s} value={s}>
                      {s}
                    </option>
                  ))}
                </select>
                <select
                  className="tui-select"
                  value={sinkFilter}
                  onChange={(e) => setSinkFilter(e.target.value)}
                  aria-label="Filter templates by sink"
                  data-testid="templates-sink-filter"
                >
                  <option value="">All sinks</option>
                  {sinks.map((s) => (
                    <option key={s} value={s}>
                      {s}
                    </option>
                  ))}
                </select>
                <select
                  className="tui-select"
                  value={scheduleFilter}
                  onChange={(e) => setScheduleFilter(e.target.value)}
                  aria-label="Filter templates by schedule"
                  data-testid="templates-schedule-filter"
                >
                  <option value="">All schedules</option>
                  <option value="stream">stream</option>
                  <option value="interval">interval</option>
                  <option value="cron">cron</option>
                  <option value="manual">manual</option>
                </select>
                <span
                  style={{ fontSize: 12, color: 'var(--muted)', marginLeft: 'auto' }}
                  aria-live="polite"
                  data-testid="templates-count"
                >
                  {filtered.length} template{filtered.length === 1 ? '' : 's'}
                </span>
              </div>

              <div className="tui-card" style={{ overflowX: 'auto', maxHeight: 380, overflowY: 'auto' }}>
                <table className="tui-table">
                  <thead>
                    <tr>
                      <th>Name</th>
                      <th>Flow</th>
                      <th>Schedule</th>
                      <th>Description</th>
                      <th style={{ textAlign: 'right' }}>Actions</th>
                    </tr>
                  </thead>
                  <tbody>
                    {loading ? (
                      <tr>
                        <td colSpan={5} style={{ textAlign: 'center', color: 'var(--muted)', padding: 24 }}>
                          Loading templates…
                        </td>
                      </tr>
                    ) : filtered.length === 0 ? (
                      <tr>
                        <td colSpan={5} style={{ textAlign: 'center', color: 'var(--muted)', padding: 24 }}>
                          No templates match
                        </td>
                      </tr>
                    ) : (
                      filtered.map((tpl) => (
                        <tr key={tpl.id || tpl.name} data-testid={`template-row-${tpl.name}`}>
                          <td style={{ fontWeight: 600 }}>{tpl.name}</td>
                          <td className="mono" style={{ fontSize: 12, color: 'var(--muted)' }}>
                            {tpl.sink_types?.length
                              ? `${tpl.source_type} -> ${tpl.sink_types.join(', ')}`
                              : tpl.source_type}
                          </td>
                          <td>
                            <StatusBadge status={tpl.schedule_type || 'interval'} />
                          </td>
                          <td style={{ color: 'var(--muted)', maxWidth: 240 }}>{tpl.description || '—'}</td>
                          <td style={{ textAlign: 'right', whiteSpace: 'nowrap' }}>
                            <div style={{ display: 'inline-flex', gap: 6 }}>
                              <button
                                type="button"
                                className="tui-btn tui-btn-sm"
                                onClick={() => setViewing(tpl)}
                                data-testid={`template-view-${tpl.name}`}
                              >
                                <Eye size={13} /> View
                              </button>
                              {canDeploy ? (
                                <button
                                  type="button"
                                  className="tui-btn tui-btn-primary tui-btn-sm"
                                  onClick={() => onDeploy(tpl)}
                                  data-testid={`template-deploy-${tpl.name}`}
                                >
                                  <Rocket size={13} /> Deploy
                                </button>
                              ) : null}
                            </div>
                          </td>
                        </tr>
                      ))
                    )}
                  </tbody>
                </table>
              </div>
            </>
          )}
        </Dialog.Content>
      </Dialog.Portal>
    </Dialog.Root>
  )
}
