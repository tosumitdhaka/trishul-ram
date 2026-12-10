import { ApiError } from '../api/client'
import type { ClusterWorker, PipelinePlacement } from '../api/types'

export function shortNodeLabel(url?: string | null): string {
  if (!url) return 'Worker'
  try {
    return new URL(url).hostname.split('.')[0] || url
  } catch {
    return url
  }
}

export function resolveWorkerId(worker: ClusterWorker): string {
  return worker.worker_id || shortNodeLabel(worker.url)
}

function rateFromLiveItem(total: unknown, uptimeSeconds: unknown): number {
  const uptime = Number(uptimeSeconds || 0)
  if (!Number.isFinite(uptime) || uptime <= 0) return 0
  return Number(total || 0) / uptime
}

export interface WorkerLoadSummary {
  activeStreams: number
  recordsProcessed: number
  bytesProcessed: number
  recordsInPerSec: number
  recordsOutPerSec: number
  bytesInPerSec: number
  bytesOutPerSec: number
  errors: number
}

export function summarizeWorkerLoad(worker: ClusterWorker): WorkerLoadSummary {
  const running = Array.isArray(worker.running) ? worker.running : []
  const streams = Array.isArray(worker.streams) ? worker.streams : []
  return [...running, ...streams].reduce<WorkerLoadSummary>(
    (summary, item) => {
      const stats = item?.stats || {}
      const uptimeSeconds = Number(item?.uptime_seconds || 0)
      summary.activeStreams = streams.length
      summary.recordsProcessed += Number(stats.records_in || 0) + Number(stats.records_out || 0)
      summary.bytesProcessed += Number(stats.bytes_in || 0) + Number(stats.bytes_out || 0)
      summary.recordsInPerSec += rateFromLiveItem(stats.records_in, uptimeSeconds)
      summary.recordsOutPerSec += rateFromLiveItem(stats.records_out, uptimeSeconds)
      summary.bytesInPerSec += rateFromLiveItem(stats.bytes_in, uptimeSeconds)
      summary.bytesOutPerSec += rateFromLiveItem(stats.bytes_out, uptimeSeconds)
      summary.errors += Number(stats.error_count || 0)
      return summary
    },
    {
      activeStreams: streams.length,
      recordsProcessed: 0,
      bytesProcessed: 0,
      recordsInPerSec: 0,
      recordsOutPerSec: 0,
      bytesInPerSec: 0,
      bytesOutPerSec: 0,
      errors: 0,
    },
  )
}

export interface StreamsSummary {
  activeSlots: number
  recordsIn: number
  recordsOut: number
  bytesIn: number
  bytesOut: number
  recordsInPerSec: number
  recordsOutPerSec: number
  bytesInPerSec: number
  bytesOutPerSec: number
  errors: number
}

export function summarizeStreams(streams: PipelinePlacement[]): StreamsSummary {
  return streams.reduce<StreamsSummary>(
    (summary, stream) => {
      summary.activeSlots += stream.active_slots || 0
      summary.recordsIn += stream.records_in || 0
      summary.recordsOut += stream.records_out || 0
      summary.bytesIn += stream.bytes_in || 0
      summary.bytesOut += stream.bytes_out || 0
      summary.recordsInPerSec += stream.records_in_per_sec || 0
      summary.recordsOutPerSec += stream.records_out_per_sec || 0
      summary.bytesInPerSec += stream.bytes_in_per_sec || 0
      summary.bytesOutPerSec += stream.bytes_out_per_sec || 0
      summary.errors += stream.error_count || 0
      return summary
    },
    {
      activeSlots: 0,
      recordsIn: 0,
      recordsOut: 0,
      bytesIn: 0,
      bytesOut: 0,
      recordsInPerSec: 0,
      recordsOutPerSec: 0,
      bytesInPerSec: 0,
      bytesOutPerSec: 0,
      errors: 0,
    },
  )
}

export function workerAdmissionDisplay(worker: ClusterWorker): {
  status: string
  label: string
  note: string | null
  noteTone: 'success' | 'danger' | 'muted'
} {
  const state = worker.admission_state
  if (!state) {
    return { status: 'neutral', label: '—', note: null, noteTone: 'muted' }
  }
  const drain = worker.drain || {}
  if (state === 'drained' || (state === 'draining' && drain.drained)) {
    return {
      status: 'drained',
      label: state === 'drained' ? 'drained' : 'draining',
      note: 'drained — safe to restart',
      noteTone: 'success',
    }
  }
  if (state === 'expired' || (state === 'draining' && drain.deadline_expired)) {
    return {
      status: 'expired',
      label: state === 'expired' ? 'expired' : 'draining',
      note: 'drain deadline expired',
      noteTone: 'danger',
    }
  }
  if (state === 'draining') {
    return {
      status: 'draining',
      label: 'draining',
      note: 'in-flight runs finishing',
      noteTone: 'muted',
    }
  }
  return {
    status: state,
    label: state,
    note: null,
    noteTone: 'muted',
  }
}

function sleep(ms: number): Promise<void> {
  return new Promise((resolve) => window.setTimeout(resolve, ms))
}

/**
 * Execute an async operation across items with bounded concurrency and 429 Retry-After backoff.
 */
export async function runBoundedWithRetry<T>(
  items: T[],
  workerFn: (item: T) => Promise<void>,
  { concurrency = 3, maxRetries = 3 }: { concurrency?: number; maxRetries?: number } = {},
): Promise<{ succeeded: number; failed: number; errors: string[] }> {
  let cursor = 0
  let succeeded = 0
  let failed = 0
  const errors: string[] = []

  const runOne = async (item: T) => {
    let attempt = 0
    while (true) {
      try {
        await workerFn(item)
        succeeded += 1
        return
      } catch (err) {
        if (err instanceof ApiError && err.status === 429 && attempt < maxRetries) {
          attempt += 1
          const delaySec = err.retryAfterSeconds ?? Math.min(8, Math.pow(2, attempt))
          await sleep(Math.max(100, delaySec * 1000))
          continue
        }
        failed += 1
        errors.push(err instanceof Error ? err.message : String(err))
        return
      }
    }
  }

  const workers = Array.from({ length: Math.min(concurrency, items.length) }, async () => {
    while (cursor < items.length) {
      const idx = cursor
      cursor += 1
      await runOne(items[idx])
    }
  })

  await Promise.all(workers)
  return { succeeded, failed, errors }
}
