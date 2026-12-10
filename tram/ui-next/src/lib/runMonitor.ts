import { api, ApiError } from '../api/client'
import type { PipelineRunReceipt, RunRecord } from '../api/types'
import type { ToastTone } from '../context/ToastContext'

const TERMINAL_RUN_STATUSES = new Set(['success', 'partial', 'failed', 'aborted'])

function wait(ms: number): Promise<void> {
  return new Promise((resolve) => window.setTimeout(resolve, ms))
}

export interface MonitorRunOptions {
  isActive?: () => boolean
  pollMs?: number
  timeoutMs?: number
}

/**
 * Poll a triggered run until it reaches a terminal status (success/partial/failed/aborted).
 * Extends the deadline while status is `queued` so queued manual runs never time out prematurely.
 */
export async function monitorTriggeredRun(
  runId: string,
  { isActive = () => true, pollMs = 1500, timeoutMs = 120_000 }: MonitorRunOptions = {},
): Promise<RunRecord | null> {
  let deadline = Date.now() + timeoutMs

  while (isActive()) {
    if (Date.now() > deadline) return null
    await wait(pollMs)
    if (!isActive()) return null

    try {
      const run = await api.runs.get(runId)
      const status = run?.outcome || run?.status
      if (status && TERMINAL_RUN_STATUSES.has(status)) {
        return run
      }
      if (run?.status === 'queued') {
        deadline = Date.now() + timeoutMs
      }
    } catch (err) {
      if (!(err instanceof ApiError) || err.status !== 404) {
        throw err
      }
    }
  }

  return null
}

export interface RunToastFeedback {
  message: string
  tone: ToastTone
}

export function runOutcomeToast(
  run: RunRecord | null,
  { name = '', genericLabel = 'Run' }: { name?: string; genericLabel?: string } = {},
): RunToastFeedback | null {
  if (!run) return null
  const prefix = name ? `${name}: ` : `${genericLabel} `
  const status = run.outcome || run.status
  if (status === 'success') {
    return { message: `${prefix}success`, tone: 'success' }
  }
  if (status === 'partial') {
    return { message: `${prefix}completed with losses (partial)`, tone: 'warning' }
  }
  if (run.error) {
    return { message: `${prefix}${run.error}`, tone: 'error' }
  }
  return {
    message: `${prefix}${status}`,
    tone: status === 'aborted' ? 'warning' : 'error',
  }
}

export function pipelineStartFeedback(
  name: string,
  result?: PipelineRunReceipt | null,
): RunToastFeedback {
  const status = result?.status
  const detail = result?.detail
  if (status === 'disabled') {
    return { message: detail || `${name} is disabled — enable it in YAML before starting`, tone: 'error' }
  }
  if (status === 'manual') {
    return { message: detail || `${name} is a manual pipeline — use Run now to trigger a run`, tone: 'info' }
  }
  if (status === 'already_running') {
    return { message: detail || `${name} is already running`, tone: 'info' }
  }
  if (status === 'scheduled') {
    return { message: detail || `Started ${name} (scheduled)`, tone: 'success' }
  }
  if (status === 'queued') {
    return { message: detail || `Queued ${name}`, tone: 'info' }
  }
  return { message: detail || `Started ${name}`, tone: 'success' }
}

export function isPipelineTransition(status?: string | null): boolean {
  return status === 'stopping' || status === 'draining'
}
