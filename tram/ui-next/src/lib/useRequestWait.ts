import { useEffect, useRef } from 'react'

// A slow provider may continue working on the server after the browser stops
// waiting. Don't let a late result reset a newer request or an unmounted view.
export function useRequestWait() {
  const active = useRef<AbortController | null>(null)
  useEffect(() => () => {
    active.current?.abort()
    active.current = null
  }, [])
  return {
    start() {
      active.current?.abort()
      const controller = new AbortController()
      active.current = controller
      return controller
    },
    stop() { active.current?.abort() },
    finish(controller: AbortController) {
      if (active.current !== controller) return false
      active.current = null
      return true
    },
  }
}
