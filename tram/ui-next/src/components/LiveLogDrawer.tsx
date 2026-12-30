import {
  ArrowDownToLine,
  Check,
  Copy,
  Download,
  HeartPulse,
  Pause,
  Play,
  RefreshCw,
  Trash2,
} from 'lucide-react'
import { useCallback, useEffect, useRef, useState } from 'react'
import { useLocation } from 'react-router-dom'
import { ApiError, api, buildWebSocketUrl } from '../api/client'
import { useToast } from '../context/ToastContext'
import { fmtRelTime, triggerBrowserDownload } from '../lib/format'
import { SlideDrawer } from './SlideDrawer'
import { StatusBadge } from './StatusBadge'

export interface LogEntry {
  id: number
  timestamp: string
  level: string
  logger: string
  message: string
  pipeline?: string
  run_id?: string
  raw: string
}

export interface LiveLogDrawerProps {
  open: boolean
  onOpenChange: (open: boolean) => void
  pipeline: string
  initialRunId?: string
  notice?: string
}

const LOG_LEVELS = ['', 'DEBUG', 'INFO', 'WARNING', 'ERROR'] as const
const MAX_LINES = 2000
const FLUSH_INTERVAL_MS = 250
const BACKOFF_BASE_MS = 1000
const BACKOFF_MAX_MS = 15_000

function computeReconnectDelay(attempt: number): number {
  const expDelay = Math.min(BACKOFF_MAX_MS, BACKOFF_BASE_MS * Math.pow(2, Math.max(0, attempt - 1)))
  // Randomized jitter (50%–100% of exponential backoff) prevents thundering-herd reconnects
  return Math.round(expDelay * (0.5 + Math.random() * 0.5))
}

function levelColor(level: string): string {
  const up = level.toUpperCase()
  if (up === 'ERROR' || up === 'CRITICAL') return 'var(--danger)'
  if (up === 'WARNING' || up === 'WARN') return 'var(--warning)'
  if (up === 'INFO') return 'var(--info)'
  return 'var(--muted)'
}

function formatLogLine(entry: LogEntry): string {
  const parts = [
    entry.timestamp || '',
    entry.level ? `[${entry.level.toUpperCase()}]` : '',
    entry.logger ? `${entry.logger}:` : '',
    entry.message || entry.raw,
  ].filter(Boolean)
  return parts.join(' ')
}

export function LiveLogDrawer({
  open,
  onOpenChange,
  pipeline,
  initialRunId = '',
  notice,
}: LiveLogDrawerProps) {
  const { toast } = useToast()
  const location = useLocation()

  const [level, setLevel] = useState<string>('')
  const [runIdFilter, setRunIdFilter] = useState<string>(initialRunId)
  const [debouncedRunId, setDebouncedRunId] = useState<string>(initialRunId)
  const [tail, setTail] = useState<number>(100)
  const [paused, setPaused] = useState<boolean>(false)
  const [autoScroll, setAutoScroll] = useState<boolean>(true)
  const [lines, setLines] = useState<LogEntry[]>([])
  const [bufferedCount, setBufferedCount] = useState<number>(0)
  const [connState, setConnState] = useState<'idle' | 'connecting' | 'connected' | 'reconnecting' | 'error'>('idle')
  const [errorDetail, setErrorDetail] = useState<string>('')
  const [heartbeatCount, setHeartbeatCount] = useState<number>(0)
  const [lastHeartbeatIso, setLastHeartbeatIso] = useState<string | null>(null)
  const [copied, setCopied] = useState<boolean>(false)
  const [reconnectSeq, setReconnectSeq] = useState<number>(0)

  const wsRef = useRef<WebSocket | null>(null)
  const reconnectTimerRef = useRef<number | null>(null)
  const flushTimerRef = useRef<number | null>(null)
  const attemptRef = useRef<number>(0)
  const seqRef = useRef<number>(0)
  const pausedRef = useRef<boolean>(false)
  const bufferedRef = useRef<LogEntry[]>([])
  const pendingRef = useRef<LogEntry[]>([])
  const scrollRef = useRef<HTMLDivElement | null>(null)
  const prevPathRef = useRef<string>(location.pathname)

  pausedRef.current = paused

  useEffect(() => {
    setRunIdFilter(initialRunId)
    setDebouncedRunId(initialRunId)
  }, [initialRunId])

  useEffect(() => {
    const timer = window.setTimeout(() => {
      setDebouncedRunId(runIdFilter)
    }, 375)
    return () => window.clearTimeout(timer)
  }, [runIdFilter])

  // Close drawer cleanly on route change
  useEffect(() => {
    if (prevPathRef.current !== location.pathname) {
      prevPathRef.current = location.pathname
      if (open) {
        onOpenChange(false)
      }
    }
  }, [location.pathname, open, onOpenChange])

  const flushPending = useCallback(() => {
    if (flushTimerRef.current !== null) {
      window.clearTimeout(flushTimerRef.current)
      flushTimerRef.current = null
    }
    if (pendingRef.current.length === 0) return
    const batch = pendingRef.current.splice(0)
    setLines((prev) => {
      const merged = [...prev, ...batch]
      return merged.length > MAX_LINES ? merged.slice(merged.length - MAX_LINES) : merged
    })
  }, [])

  const closeSocket = useCallback((code = 1000, reason = 'client closed') => {
    if (reconnectTimerRef.current !== null) {
      window.clearTimeout(reconnectTimerRef.current)
      reconnectTimerRef.current = null
    }
    if (flushTimerRef.current !== null) {
      window.clearTimeout(flushTimerRef.current)
      flushTimerRef.current = null
    }
    const ws = wsRef.current
    wsRef.current = null
    if (ws) {
      ws.onopen = null
      ws.onmessage = null
      ws.onerror = null
      ws.onclose = null
      if (ws.readyState === WebSocket.OPEN || ws.readyState === WebSocket.CONNECTING) {
        try {
          ws.close(code, reason)
        } catch {
          /* ignore close error */
        }
      }
    }
  }, [])

  // Connect & maintain WS stream while open
  useEffect(() => {
    if (!open || !pipeline) {
      closeSocket(1000, 'drawer closed')
      pendingRef.current = []
      setConnState('idle')
      return
    }

    let cancelled = false
    const abortCtrl = new AbortController()
    attemptRef.current = 0
    bufferedRef.current = []
    pendingRef.current = []
    setBufferedCount(0)
    setLines([])
    setErrorDetail('')
    setHeartbeatCount(0)
    setLastHeartbeatIso(null)

    const connect = async () => {
      if (cancelled) return
      setConnState(attemptRef.current > 0 ? 'reconnecting' : 'connecting')
      setErrorDetail('')

      let ticket = ''
      try {
        const res = await api.auth.wsTicket(pipeline, abortCtrl.signal)
        ticket = res.ticket
      } catch (err) {
        if (cancelled || abortCtrl.signal.aborted) return
        const msg = err instanceof Error ? err.message : 'Failed to obtain WebSocket ticket'
        const isTerminal =
          err instanceof ApiError && (err.status === 401 || err.status === 403 || err.status === 404)
        if (isTerminal) {
          setErrorDetail(msg)
          setConnState('error')
          return
        }
        attemptRef.current += 1
        const delay = computeReconnectDelay(attemptRef.current)
        setConnState('reconnecting')
        setErrorDetail(`${msg} — retrying in ${Math.max(1, Math.round(delay / 1000))}s…`)
        reconnectTimerRef.current = window.setTimeout(() => {
          void connect()
        }, delay)
        return
      }

      if (cancelled) return

      const wsUrl = buildWebSocketUrl(`/api/pipelines/${encodeURIComponent(pipeline)}/logs/stream`, {
        ticket,
        tail,
        level: level || undefined,
        run_id: debouncedRunId.trim() || undefined,
      })

      let ws: WebSocket
      try {
        ws = new WebSocket(wsUrl)
      } catch (err) {
        setErrorDetail(err instanceof Error ? err.message : 'Could not open WebSocket')
        setConnState('error')
        return
      }
      wsRef.current = ws

      ws.onopen = () => {
        if (cancelled) {
          ws.close(1000, 'cancelled')
          return
        }
        attemptRef.current = 0
        setConnState('connected')
        setErrorDetail('')
      }

      ws.onmessage = (event) => {
        if (cancelled) return
        const raw = typeof event.data === 'string' ? event.data : String(event.data ?? '')
        let parsed: Record<string, unknown> | null = null
        try {
          parsed = JSON.parse(raw) as Record<string, unknown>
        } catch {
          parsed = null
        }

        if (parsed && parsed.type === 'heartbeat') {
          setHeartbeatCount((c) => c + 1)
          setLastHeartbeatIso(new Date().toISOString())
          return
        }

        const entry: LogEntry = {
          id: ++seqRef.current,
          timestamp: typeof parsed?.timestamp === 'string' ? parsed.timestamp : (typeof parsed?.ts === 'string' ? parsed.ts : ''),
          level: typeof parsed?.level === 'string' ? parsed.level : 'INFO',
          logger: typeof parsed?.logger === 'string' ? parsed.logger : '',
          message: typeof parsed?.message === 'string' ? parsed.message : (typeof parsed?.msg === 'string' ? parsed.msg : raw),
          pipeline: typeof parsed?.pipeline === 'string' ? parsed.pipeline : undefined,
          run_id: typeof parsed?.run_id === 'string' ? parsed.run_id : undefined,
          raw,
        }

        if (pausedRef.current) {
          bufferedRef.current.push(entry)
          if (bufferedRef.current.length > MAX_LINES) {
            bufferedRef.current.splice(0, bufferedRef.current.length - MAX_LINES)
          }
          setBufferedCount(bufferedRef.current.length)
          return
        }

        pendingRef.current.push(entry)
        if (pendingRef.current.length > MAX_LINES) {
          pendingRef.current.splice(0, pendingRef.current.length - MAX_LINES)
        }
        if (flushTimerRef.current === null) {
          flushTimerRef.current = window.setTimeout(() => {
            flushTimerRef.current = null
            if (!cancelled && !pausedRef.current) {
              flushPending()
            }
          }, FLUSH_INTERVAL_MS)
        }
      }

      ws.onerror = () => {
        if (cancelled) return
        setErrorDetail('WebSocket connection error')
      }

      ws.onclose = (ev) => {
        if (cancelled) return
        wsRef.current = null
        // 1000 = normal close, 1008 = policy violation (auth/forbidden/not found)
        if (ev.code === 1000) {
          setConnState('idle')
          return
        }
        if (ev.code === 1008) {
          setConnState('error')
          setErrorDetail(ev.reason || 'Stream closed (policy/auth)')
          return
        }
        // Exponential backoff reconnect with randomized jitter minting a fresh ticket
        attemptRef.current += 1
        const delay = computeReconnectDelay(attemptRef.current)
        setConnState('reconnecting')
        setErrorDetail(`Disconnected (${ev.code || 'network'}) — retrying in ${Math.max(1, Math.round(delay / 1000))}s…`)
        reconnectTimerRef.current = window.setTimeout(() => {
          void connect()
        }, delay)
      }
    }

    void connect()

    return () => {
      cancelled = true
      abortCtrl.abort()
      pendingRef.current = []
      closeSocket(1000, 'cleanup')
    }
  }, [open, pipeline, level, debouncedRunId, tail, reconnectSeq, closeSocket, flushPending])

  // Auto-scroll when locked & not paused
  useEffect(() => {
    if (!autoScroll || paused) return
    const el = scrollRef.current
    if (el) {
      el.scrollTop = el.scrollHeight
    }
  }, [lines, autoScroll, paused])

  const handleTogglePause = () => {
    const next = !pausedRef.current
    pausedRef.current = next
    setPaused(next)
    if (next) {
      flushPending()
    } else if (bufferedRef.current.length > 0 || pendingRef.current.length > 0) {
      const flushed = [...pendingRef.current.splice(0), ...bufferedRef.current.splice(0)]
      setBufferedCount(0)
      setLines((curr) => {
        const merged = [...curr, ...flushed]
        return merged.length > MAX_LINES ? merged.slice(merged.length - MAX_LINES) : merged
      })
    }
  }

  const handleCopy = async () => {
    const text = lines.map(formatLogLine).join('\n')
    try {
      await navigator.clipboard.writeText(text)
      setCopied(true)
      toast(`Copied ${lines.length} log line${lines.length === 1 ? '' : 's'}`, 'success')
      window.setTimeout(() => setCopied(false), 1800)
    } catch {
      toast('Copy failed — select text manually', 'error')
    }
  }

  const handleDownload = () => {
    const text = lines.map(formatLogLine).join('\n')
    const blob = new Blob([text], { type: 'text/plain;charset=utf-8' })
    triggerBrowserDownload(blob, `${pipeline || 'tram'}-logs.txt`)
  }

  const handleScroll = () => {
    const el = scrollRef.current
    if (!el) return
    const atBottom = el.scrollHeight - el.scrollTop - el.clientHeight < 28
    if (!atBottom && autoScroll) {
      setAutoScroll(false)
    } else if (atBottom && !autoScroll) {
      setAutoScroll(true)
    }
  }

  const statusTone =
    connState === 'connected'
      ? 'success'
      : connState === 'error'
        ? 'danger'
        : connState === 'reconnecting' || connState === 'connecting'
          ? 'warning'
          : 'neutral'

  return (
    <SlideDrawer
      open={open}
      onOpenChange={onOpenChange}
      title={`Live Logs · ${pipeline}`}
      description="Live log stream for this pipeline (refreshes automatically)"
    >
      <div style={{ display: 'flex', flexDirection: 'column', gap: 12, height: '100%' }} data-testid="live-log-drawer">
        {notice && (
          <div
            role="note"
            data-testid="live-log-notice"
            style={{
              padding: '8px 12px',
              borderRadius: 'var(--tui-radius-sm)',
              backgroundColor: 'var(--info-bg)',
              border: '1px solid var(--info-border)',
              color: 'var(--info)',
              fontSize: 12,
            }}
          >
            {notice}
          </div>
        )}

        {/* Status + Heartbeat bar */}
        <div
          style={{
            display: 'flex',
            alignItems: 'center',
            justifyContent: 'space-between',
            flexWrap: 'wrap',
            gap: 8,
          }}
        >
          <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
            <StatusBadge
              status={connState}
              tone={statusTone}
              label={
                connState === 'connected'
                  ? 'Connected'
                  : connState === 'connecting'
                    ? 'Connecting…'
                    : connState === 'reconnecting'
                      ? 'Reconnecting…'
                      : connState === 'error'
                        ? 'Disconnected'
                        : 'Idle'
              }
              data-testid="live-log-status"
            />
            <span
              data-testid="live-log-heartbeat"
              style={{
                display: 'inline-flex',
                alignItems: 'center',
                gap: 5,
                fontSize: 12,
                color: heartbeatCount > 0 ? 'var(--success)' : 'var(--muted)',
              }}
              title={lastHeartbeatIso ? `Last heartbeat: ${lastHeartbeatIso}` : 'Waiting for 15s heartbeat'}
            >
              <HeartPulse size={14} aria-hidden="true" />
              {heartbeatCount > 0
                ? `Heartbeat #${heartbeatCount} (${fmtRelTime(lastHeartbeatIso)})`
                : 'Heartbeat 15s'}
            </span>
          </div>
          <span className="tabular-nums" style={{ fontSize: 12, color: 'var(--muted)' }} data-testid="live-log-count">
            {lines.length} line{lines.length === 1 ? '' : 's'}
            {bufferedCount > 0 ? ` (+${bufferedCount} buffered)` : ''}
          </span>
        </div>

        {/* Filters */}
        <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap', alignItems: 'center' }}>
          <label style={{ display: 'flex', alignItems: 'center', gap: 6, fontSize: 12, color: 'var(--muted)' }}>
            Level
            <select
              className="tui-select"
              value={level}
              onChange={(e) => setLevel(e.target.value)}
              aria-label="Filter log level"
              data-testid="live-log-level-select"
            >
              {LOG_LEVELS.map((lvl) => (
                <option key={lvl || 'ALL'} value={lvl}>
                  {lvl || 'All levels'}
                </option>
              ))}
            </select>
          </label>

          <label style={{ display: 'flex', alignItems: 'center', gap: 6, fontSize: 12, color: 'var(--muted)', flex: '1 1 160px' }}>
            Run ID
            <input
              type="text"
              className="tui-input mono"
              value={runIdFilter}
              onChange={(e) => setRunIdFilter(e.target.value)}
              placeholder="Optional run_id…"
              aria-label="Filter by run ID"
              data-testid="live-log-run-input"
              style={{ width: '100%' }}
            />
          </label>

          <label style={{ display: 'flex', alignItems: 'center', gap: 6, fontSize: 12, color: 'var(--muted)' }}>
            Tail
            <select
              className="tui-select"
              value={String(tail)}
              onChange={(e) => setTail(Number(e.target.value) || 100)}
              aria-label="Initial tail lines"
              data-testid="live-log-tail-select"
            >
              <option value="50">50</option>
              <option value="100">100</option>
              <option value="250">250</option>
              <option value="500">500</option>
            </select>
          </label>
        </div>

        {/* Controls */}
        <div style={{ display: 'flex', gap: 6, flexWrap: 'wrap', alignItems: 'center' }}>
          <button
            type="button"
            className="tui-btn tui-btn-sm"
            onClick={handleTogglePause}
            data-testid="live-log-pause-btn"
          >
            {paused ? <Play size={14} /> : <Pause size={14} />}
            {paused ? `Resume${bufferedCount > 0 ? ` (+${bufferedCount})` : ''}` : 'Pause'}
          </button>
          <button
            type="button"
            className={`tui-btn tui-btn-sm ${autoScroll ? 'tui-btn-primary' : ''}`}
            onClick={() => setAutoScroll((v) => !v)}
            aria-pressed={autoScroll}
            data-testid="live-log-autoscroll-btn"
          >
            <ArrowDownToLine size={14} />
            Auto-scroll {autoScroll ? 'On' : 'Off'}
          </button>
          <button
            type="button"
            className="tui-btn tui-btn-sm"
            onClick={() => void handleCopy()}
            disabled={lines.length === 0}
            data-testid="live-log-copy-btn"
          >
            {copied ? <Check size={14} /> : <Copy size={14} />}
            Copy
          </button>
          <button
            type="button"
            className="tui-btn tui-btn-sm"
            onClick={handleDownload}
            disabled={lines.length === 0}
            data-testid="live-log-download-btn"
          >
            <Download size={14} />
            Download
          </button>
          <button
            type="button"
            className="tui-btn tui-btn-sm"
            onClick={() => {
              pendingRef.current = []
              if (flushTimerRef.current !== null) {
                window.clearTimeout(flushTimerRef.current)
                flushTimerRef.current = null
              }
              setLines([])
            }}
            disabled={lines.length === 0}
            data-testid="live-log-clear-btn"
          >
            <Trash2 size={14} />
            Clear
          </button>
          <button
            type="button"
            className="tui-btn tui-btn-sm"
            onClick={() => setReconnectSeq((n) => n + 1)}
            data-testid="live-log-reconnect-btn"
          >
            <RefreshCw size={14} />
            Reconnect
          </button>
        </div>

        {errorDetail && (
          <div
            role="alert"
            data-testid="live-log-error"
            style={{
              padding: '8px 12px',
              borderRadius: 'var(--tui-radius-sm)',
              backgroundColor: 'var(--danger-bg)',
              border: '1px solid var(--danger-border)',
              color: 'var(--danger)',
              fontSize: 12,
            }}
          >
            {errorDetail}
          </div>
        )}

        {/* Log Output */}
        <div
          ref={scrollRef}
          onScroll={handleScroll}
          className="tui-terminal"
          role="log"
          aria-live="off"
          aria-label="Live pipeline log output"
          data-testid="live-log-output"
          style={{
            flex: 1,
            minHeight: 320,
            maxHeight: 'calc(100vh - 290px)',
            overflowY: 'auto',
            padding: '10px 12px',
            whiteSpace: 'pre-wrap',
            wordBreak: 'break-word',
          }}
        >
          {lines.length === 0 ? (
            <div style={{ color: 'var(--muted)', fontSize: 12 }}>
              {connState === 'connected'
                ? 'Waiting for log entries…'
                : connState === 'connecting' || connState === 'reconnecting'
                  ? 'Connecting to log stream…'
                  : 'No log lines captured.'}
            </div>
          ) : (
            lines.map((entry) => (
              <div
                key={entry.id}
                data-testid="live-log-line"
                style={{
                  display: 'flex',
                  gap: 8,
                  padding: '2px 0',
                  borderBottom: '1px solid transparent',
                  fontSize: 12,
                  lineHeight: 1.5,
                }}
              >
                {entry.timestamp && (
                  <span className="tabular-nums" style={{ color: 'var(--muted)', flexShrink: 0 }}>
                    {entry.timestamp}
                  </span>
                )}
                <span style={{ color: levelColor(entry.level), fontWeight: 600, flexShrink: 0, minWidth: 58 }}>
                  {entry.level.toUpperCase()}
                </span>
                {entry.logger && (
                  <span style={{ color: 'var(--muted)', flexShrink: 0 }}>{entry.logger}</span>
                )}
                <span style={{ color: 'var(--text)', flex: 1 }}>{entry.message}</span>
              </div>
            ))
          )}
        </div>
      </div>
    </SlideDrawer>
  )
}
