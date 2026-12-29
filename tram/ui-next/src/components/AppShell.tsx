import { AlertTriangle, WifiOff } from 'lucide-react'
import { useEffect, useState, type ReactNode } from 'react'
import { useLocation } from 'react-router-dom'
import { useMetaQuery, useReadyQuery } from '../api/queries'
import { ClusterRoleProvider, STANDBY_REASON } from '../context/ClusterRoleContext'
import { getSidebarCollapsed, setSidebarCollapsed } from '../lib/storage'
import { CommandPalette } from './CommandPalette'
import { Sidebar } from './Sidebar'
import { ToastStack } from './ToastStack'
import { Topbar } from './Topbar'

export function AppShell({ children }: { children: ReactNode }) {
  const { pathname } = useLocation()
  const [collapsed, setCollapsed] = useState<boolean>(() => getSidebarCollapsed())
  const [mobileOpen, setMobileOpen] = useState(false)
  const [paletteOpen, setPaletteOpen] = useState(false)

  const metaQuery = useMetaQuery()
  const readyQuery = useReadyQuery(true)

  useEffect(() => {
    setMobileOpen(false)
    setPaletteOpen(false)
  }, [pathname])

  const toggleCollapse = () => {
    setCollapsed((prev) => {
      const next = !prev
      setSidebarCollapsed(next)
      return next
    })
  }

  // `[` hotkey toggles sidebar rail when not typing in an input/textarea
  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key !== '[' || e.metaKey || e.ctrlKey || e.altKey) return
      const tag = (e.target as HTMLElement | null)?.tagName?.toLowerCase()
      if (tag === 'input' || tag === 'textarea' || tag === 'select' || (e.target as HTMLElement | null)?.isContentEditable) {
        return
      }
      e.preventDefault()
      setCollapsed((prev) => {
        const next = !prev
        setSidebarCollapsed(next)
        return next
      })
    }
    window.addEventListener('keydown', onKeyDown)
    return () => window.removeEventListener('keydown', onKeyDown)
  }, [])

  const isStandby = readyQuery.data?.role === 'standby'
  const isOffline = readyQuery.isError

  return (
    <ClusterRoleProvider
      value={{
        isStandby,
        role: readyQuery.data?.role,
        leaderId: readyQuery.data?.leader_id,
        standbyReason: STANDBY_REASON,
      }}
    >
    <div style={{ display: 'flex', minHeight: '100vh', backgroundColor: 'var(--bg)', color: 'var(--text)' }}>
      <a href="#main-content" onClick={(event) => {
        event.preventDefault()
        document.getElementById('main-content')?.focus()
      }} className="skip-link" data-testid="skip-link">
        Skip to main content
      </a>

      <Sidebar
        collapsed={collapsed}
        onToggleCollapse={toggleCollapse}
        mobileOpen={mobileOpen}
        onMobileOpenChange={setMobileOpen}
        version={metaQuery.data?.version}
      />

      <div style={{ flex: 1, minWidth: 0, display: 'flex', flexDirection: 'column' }}>
        <Topbar
          onOpenMobileNav={() => setMobileOpen(true)}
          onOpenPalette={() => setPaletteOpen(true)}
          ready={readyQuery.data}
          meta={metaQuery.data}
          readyError={readyQuery.isError}
          readyLoading={readyQuery.isLoading}
        />

        {isOffline && (
          <div
            role="alert"
            data-testid="offline-banner"
            style={{
              display: 'flex',
              alignItems: 'center',
              gap: 8,
              padding: '8px 16px',
              backgroundColor: 'var(--danger-bg)',
              borderBottom: '1px solid var(--danger-border)',
              color: 'var(--danger)',
              fontSize: 13,
              fontWeight: 500,
            }}
          >
            <WifiOff size={15} aria-hidden="true" />
            <span>TRAM API is unreachable. Showing cached data where available.</span>
          </div>
        )}

        {!isOffline && isStandby && (
          <div
            role="status"
            data-testid="ha-standby-banner"
            style={{
              display: 'flex',
              alignItems: 'center',
              gap: 8,
              padding: '8px 16px',
              backgroundColor: 'var(--warning-bg)',
              borderBottom: '1px solid var(--warning-border)',
              color: 'var(--warning)',
              fontSize: 13,
              fontWeight: 500,
            }}
          >
            <AlertTriangle size={15} aria-hidden="true" />
            <span>
              HA Standby Node (read-only) — active leader:{' '}
              <strong className="mono">{readyQuery.data?.leader_id || 'unknown'}</strong>
              {readyQuery.data?.fencing_epoch !== undefined
                ? ` · epoch ${readyQuery.data.fencing_epoch}`
                : ''}
            </span>
          </div>
        )}

        <main
          id="main-content"
          tabIndex={-1}
          className="p-4 md:px-6 md:py-5"
          style={{ flex: 1, maxWidth: 1440, width: '100%', margin: '0 auto' }}
        >
          {children}
        </main>
      </div>

      <CommandPalette open={paletteOpen} onOpenChange={setPaletteOpen} />
      <ToastStack />
    </div>
    </ClusterRoleProvider>
  )
}
