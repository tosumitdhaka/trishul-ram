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
}

const DEDUP_WINDOW_MS = 8_000
const TOAST_TTL_MS = 4_000

const ToastContext = createContext<ToastContextValue | null>(null)

export function ToastProvider({ children }: { children: ReactNode }) {
  const [toasts, setToasts] = useState<ToastItem[]>([])
  const toastsRef = useRef<ToastItem[]>([])
  const timersRef = useRef<Map<string, number>>(new Map())

  const updateToasts = useCallback((next: ToastItem[]) => {
    toastsRef.current = next
    setToasts(next)
  }, [])

  const dismiss = useCallback(
    (id: string) => {
      const timer = timersRef.current.get(id)
      if (timer !== undefined) {
        window.clearTimeout(timer)
        timersRef.current.delete(id)
      }
      updateToasts(toastsRef.current.filter((t) => t.id !== id))
    },
    [updateToasts],
  )

  const scheduleRemove = useCallback(
    (id: string) => {
      const existing = timersRef.current.get(id)
      if (existing !== undefined) window.clearTimeout(existing)
      const handle = window.setTimeout(() => {
        timersRef.current.delete(id)
        updateToasts(toastsRef.current.filter((t) => t.id !== id))
      }, TOAST_TTL_MS)
      timersRef.current.set(id, handle)
    },
    [updateToasts],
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
      scheduleRemove(targetId)
    },
    [scheduleRemove, updateToasts],
  )

  useEffect(() => {
    const timers = timersRef.current
    return () => {
      for (const t of timers.values()) window.clearTimeout(t)
      timers.clear()
    }
  }, [])

  return (
    <ToastContext.Provider value={{ toasts, toast, dismiss }}>
      {children}
    </ToastContext.Provider>
  )
}

export function useToast(): ToastContextValue {
  const ctx = useContext(ToastContext)
  if (!ctx) throw new Error('useToast must be used within ToastProvider')
  return ctx
}
