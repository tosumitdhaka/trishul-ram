import { createContext, useCallback, useContext, useEffect, useRef, useState, type ReactNode } from 'react'

export type ToastTone = 'info' | 'success' | 'warning' | 'error'

export interface ToastItem {
  id: string
  message: string
  tone: ToastTone
  count: number
  createdAt: number
  updatedAt: number
}

interface ToastContextValue {
  toasts: ToastItem[]
  toast: (message: string, tone?: ToastTone) => void
  dismiss: (id: string) => void
  pause: (id: string) => void
  resume: (id: string) => void
}

const DEDUP_WINDOW_MS = 8_000
const DEFAULT_TOAST_TTL_MS = 4_000
const ERROR_TOAST_TTL_MS = 7_000
const MIN_RESUME_TTL_MS = 1_500

interface TimerMeta {
  handle: number | null
  startedAt: number
  remainingMs: number
}

const ToastContext = createContext<ToastContextValue | null>(null)

function ttlForTone(tone: ToastTone): number {
  return tone === 'error' ? ERROR_TOAST_TTL_MS : DEFAULT_TOAST_TTL_MS
}

export function ToastProvider({ children }: { children: ReactNode }) {
  const [toasts, setToasts] = useState<ToastItem[]>([])
  const toastsRef = useRef<ToastItem[]>([])
  const timersRef = useRef<Map<string, TimerMeta>>(new Map())

  const updateToasts = useCallback((next: ToastItem[]) => {
    toastsRef.current = next
    setToasts(next)
  }, [])

  const clearTimer = useCallback((id: string) => {
    const meta = timersRef.current.get(id)
    if (meta && meta.handle !== null) {
      window.clearTimeout(meta.handle)
    }
    timersRef.current.delete(id)
  }, [])

  const dismiss = useCallback(
    (id: string) => {
      clearTimer(id)
      updateToasts(toastsRef.current.filter((t) => t.id !== id))
    },
    [clearTimer, updateToasts],
  )

  const scheduleRemove = useCallback(
    (id: string, durationMs: number) => {
      const existing = timersRef.current.get(id)
      if (existing && existing.handle !== null) {
        window.clearTimeout(existing.handle)
      }
      const handle = window.setTimeout(() => {
        timersRef.current.delete(id)
        updateToasts(toastsRef.current.filter((t) => t.id !== id))
      }, durationMs)
      timersRef.current.set(id, {
        handle,
        startedAt: Date.now(),
        remainingMs: durationMs,
      })
    },
    [updateToasts],
  )

  const pause = useCallback((id: string) => {
    const meta = timersRef.current.get(id)
    if (!meta || meta.handle === null) return
    window.clearTimeout(meta.handle)
    const elapsed = Date.now() - meta.startedAt
    const remaining = Math.max(MIN_RESUME_TTL_MS, meta.remainingMs - elapsed)
    timersRef.current.set(id, {
      handle: null,
      startedAt: Date.now(),
      remainingMs: remaining,
    })
  }, [])

  const resume = useCallback(
    (id: string) => {
      const meta = timersRef.current.get(id)
      if (!meta || meta.handle !== null) return
      scheduleRemove(id, Math.max(MIN_RESUME_TTL_MS, meta.remainingMs))
    },
    [scheduleRemove],
  )

  const toast = useCallback(
    (message: string, tone: ToastTone = 'info') => {
      const clean = String(message || '').trim()
      if (!clean) return
      const now = Date.now()
      const current = toastsRef.current
      const match = current.find(
        (item) =>
          item.message === clean &&
          item.tone === tone &&
          now - item.updatedAt <= DEDUP_WINDOW_MS,
      )
      const targetId = match ? match.id : `${now}-${Math.random().toString(36).slice(2, 8)}`
      const next = match
        ? current.map((item) =>
            item.id === match.id
              ? { ...item, count: item.count + 1, updatedAt: now }
              : item,
          )
        : [...current.slice(-4), { id: targetId, message: clean, tone, count: 1, createdAt: now, updatedAt: now }]
      updateToasts(next)
      scheduleRemove(targetId, ttlForTone(tone))
    },
    [scheduleRemove, updateToasts],
  )

  useEffect(() => {
    const timers = timersRef.current
    return () => {
      for (const meta of timers.values()) {
        if (meta.handle !== null) window.clearTimeout(meta.handle)
      }
      timers.clear()
    }
  }, [])

  return (
    <ToastContext.Provider value={{ toasts, toast, dismiss, pause, resume }}>
      {children}
    </ToastContext.Provider>
  )
}

export function useToast(): ToastContextValue {
  const ctx = useContext(ToastContext)
  if (!ctx) throw new Error('useToast must be used within ToastProvider')
  return ctx
}
