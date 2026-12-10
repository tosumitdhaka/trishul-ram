export function fmtNum(value: number | null | undefined): string {
  if (value === null || value === undefined || Number.isNaN(value)) return '0'
  return new Intl.NumberFormat().format(value)
}

export function fmtBytes(bytes: number | null | undefined): string {
  if (bytes === null || bytes === undefined || Number.isNaN(bytes)) return '0 B'
  const abs = Math.abs(bytes)
  if (abs < 1024) return `${bytes} B`
  const units = ['KB', 'MB', 'GB', 'TB']
  let val = abs / 1024
  let idx = 0
  while (val >= 1024 && idx < units.length - 1) {
    val /= 1024
    idx += 1
  }
  const sign = bytes < 0 ? '-' : ''
  return `${sign}${val >= 100 ? val.toFixed(0) : val >= 10 ? val.toFixed(1) : val.toFixed(2)} ${units[idx]}`
}

export function fmtRate(value: number | null | undefined): string {
  const n = Number(value || 0)
  if (!Number.isFinite(n) || n <= 0) return '0/s'
  if (n < 10) return `${n.toFixed(1)}/s`
  return `${fmtNum(Math.round(n))}/s`
}

export function fmtBytesRate(value: number | null | undefined): string {
  const n = Number(value || 0)
  if (!Number.isFinite(n) || n <= 0) return '0 B/s'
  return `${fmtBytes(Math.round(n))}/s`
}

export function fmtDuration(startIso?: string | null, endIso?: string | null): string {
  if (!startIso) return '—'
  const start = new Date(startIso).getTime()
  if (Number.isNaN(start)) return '—'
  const end = endIso ? new Date(endIso).getTime() : Date.now()
  if (Number.isNaN(end)) return '—'
  const ms = Math.max(0, end - start)
  if (ms < 1000) return `${ms}ms`
  const sec = ms / 1000
  if (sec < 60) return `${sec.toFixed(1)}s`
  const mins = Math.floor(sec / 60)
  const remSec = Math.round(sec % 60)
  if (mins < 60) return `${mins}m ${remSec}s`
  const hrs = Math.floor(mins / 60)
  const remMin = mins % 60
  return `${hrs}h ${remMin}m`
}

export function fmtDurationSeconds(seconds: number | null | undefined): string {
  if (seconds === null || seconds === undefined || Number.isNaN(seconds)) return '—'
  if (seconds < 1) return `${Math.round(seconds * 1000)}ms`
  if (seconds < 60) return `${seconds.toFixed(2)}s`
  const m = Math.floor(seconds / 60)
  const s = Math.round(seconds % 60)
  return `${m}m ${s}s`
}

export function fmtRelTime(iso?: string | null): string {
  if (!iso) return '—'
  const ts = new Date(iso).getTime()
  if (Number.isNaN(ts)) return String(iso)
  const diffSec = Math.round((Date.now() - ts) / 1000)
  if (Math.abs(diffSec) < 5) return 'just now'
  if (diffSec > 0) {
    if (diffSec < 60) return `${diffSec}s ago`
    const m = Math.floor(diffSec / 60)
    if (m < 60) return `${m}m ago`
    const h = Math.floor(m / 60)
    if (h < 24) return `${h}h ago`
    const d = Math.floor(h / 24)
    return `${d}d ago`
  }
  const ahead = Math.abs(diffSec)
  if (ahead < 60) return `in ${ahead}s`
  const m = Math.floor(ahead / 60)
  if (m < 60) return `in ${m}m`
  const h = Math.floor(m / 60)
  return `in ${h}h`
}

export function fmtLocalTime(iso?: string | null): string {
  if (!iso) return '—'
  const dt = new Date(iso)
  return Number.isNaN(dt.getTime()) ? String(iso) : dt.toLocaleString()
}

export function fmtUtcTimestamp(iso?: string | null): string {
  if (!iso) return '—'
  const dt = new Date(iso)
  if (Number.isNaN(dt.getTime())) return String(iso)
  const pad = (n: number) => String(n).padStart(2, '0')
  return `${dt.getUTCFullYear()}-${pad(dt.getUTCMonth() + 1)}-${pad(dt.getUTCDate())} ${pad(dt.getUTCHours())}:${pad(dt.getUTCMinutes())} UTC`
}

export function groupDuplicateMessages(messages: string[] | null | undefined): Array<{ text: string; count: number }> {
  if (!messages || !messages.length) return []
  const map = new Map<string, number>()
  for (const raw of messages) {
    const text = String(raw || '').trim()
    if (!text) continue
    map.set(text, (map.get(text) || 0) + 1)
  }
  return Array.from(map.entries()).map(([text, count]) => ({ text, count }))
}

export function triggerBrowserDownload(blob: Blob, filename: string): void {
  const url = URL.createObjectURL(blob)
  const a = document.createElement('a')
  a.href = url
  a.download = filename
  document.body.appendChild(a)
  a.click()
  a.remove()
  setTimeout(() => URL.revokeObjectURL(url), 1000)
}
