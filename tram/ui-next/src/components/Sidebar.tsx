import * as Dialog from '@radix-ui/react-dialog'
import {
  Activity,
  Blocks,
  Cpu,
  FileCode2,
  GitBranch,
  History,
  Inbox,
  LayoutDashboard,
  Network,
  PanelLeftClose,
  PanelLeftOpen,
  Radio,
  ScrollText,
  Settings,
  ShieldCheck,
  Wand2,
  X,
} from 'lucide-react'
import { useQuery } from '@tanstack/react-query'
import { useEffect, useRef, type ReactNode } from 'react'
import { NavLink } from 'react-router-dom'
import { api } from '../api/client'
import { queryKeys } from '../api/queries'
import { useAuth } from '../context/AuthContext'
import { getPollIntervalMs } from '../lib/storage'

interface NavItem {
  to: string
  label: string
  icon: ReactNode
  adminOnly?: boolean
}

const NAV_GROUPS: Array<{ title: string; items: NavItem[] }> = [
  {
    title: 'Operations',
    items: [
      { to: '/dashboard', label: 'Dashboard', icon: <LayoutDashboard size={17} /> },
      { to: '/pipelines', label: 'Pipelines', icon: <Activity size={17} /> },
      { to: '/runs', label: 'Runs', icon: <History size={17} /> },
      { to: '/cluster', label: 'Cluster', icon: <Cpu size={17} /> },
      { to: '/cluster?section=dlq', label: 'DLQ', icon: <Inbox size={17} /> },
      { to: '/graph', label: 'Graph', icon: <GitBranch size={17} /> },
    ],
  },
  {
    title: 'Authoring',
    items: [
      { to: '/create', label: 'Wizard', icon: <Wand2 size={17} />, adminOnly: true },
      { to: '/editor', label: 'Editor', icon: <FileCode2 size={17} />, adminOnly: true },
    ],
  },
  {
    title: 'Assets & System',
    items: [
      { to: '/schemas', label: 'Schemas', icon: <ScrollText size={17} /> },
      { to: '/mibs', label: 'MIBs', icon: <Radio size={17} /> },
      { to: '/plugins', label: 'Plugins', icon: <Blocks size={17} /> },
      { to: '/settings', label: 'Settings', icon: <Settings size={17} /> },
      { to: '/audit', label: 'Audit Log', icon: <ShieldCheck size={17} />, adminOnly: true },
    ],
  },
]

export interface SidebarProps {
  collapsed: boolean
  onToggleCollapse: () => void
  mobileOpen: boolean
  onMobileOpenChange: (open: boolean) => void
  version?: string
}

function NavList({
  collapsed,
  onNavigate,
  dlqCount,
}: {
  collapsed: boolean
  onNavigate?: () => void
  dlqCount: number
}) {
  const { hasRole } = useAuth()

  return (
    <nav aria-label="Primary" style={{ flex: 1, overflowY: 'auto', padding: '10px 8px' }}>
      {NAV_GROUPS.map((group) => {
        const visibleItems = group.items.filter((i) => !i.adminOnly || hasRole('admin'))
        if (visibleItems.length === 0) return null
        return (
          <div key={group.title} style={{ marginBottom: 14 }}>
            {!collapsed && (
              <div
                style={{
                  fontSize: 12,
                  fontWeight: 600,
                  color: 'var(--muted)',
                  padding: '4px 10px 6px',
                  letterSpacing: '0.02em',
                }}
              >
                {group.title}
              </div>
            )}
            <ul style={{ listStyle: 'none', margin: 0, padding: 0, display: 'flex', flexDirection: 'column', gap: 2 }}>
              {visibleItems.map((item) => (
                <li key={item.to}>
                  <NavLink
                    to={item.to}
                    end={item.to === '/cluster'}
                    onClick={onNavigate}
                    aria-label={collapsed ? item.label : undefined}
                    title={collapsed ? item.label : undefined}
                    data-testid={item.to === '/cluster?section=dlq' ? 'sidebar-dlq-link' : undefined}
                    className={({ isActive }) =>
                      [
                        'tui-nav-link',
                        isActive && item.to !== '/cluster?section=dlq' ? 'tui-nav-link-active' : '',
                        collapsed ? 'tui-nav-link-collapsed' : '',
                      ]
                        .filter(Boolean)
                        .join(' ')
                    }
                  >
                    <span aria-hidden="true" style={{ display: 'inline-flex', flexShrink: 0 }}>
                      {item.icon}
                    </span>
                    {!collapsed && (
                      <span style={{ display: 'inline-flex', alignItems: 'center', justifyContent: 'space-between', flex: 1, gap: 6 }}>
                        <span>{item.label}</span>
                        {item.to === '/cluster?section=dlq' && dlqCount > 0 && (
                          <span
                            className="tabular-nums"
                            data-testid="sidebar-dlq-badge"
                            style={{
                              fontSize: 12,
                              fontWeight: 600,
                              padding: '0 6px',
                              borderRadius: 999,
                              backgroundColor: 'var(--danger-bg)',
                              color: 'var(--danger)',
                              border: '1px solid var(--danger-border)',
                            }}
                          >
                            {dlqCount}
                          </span>
                        )}
                      </span>
                    )}
                  </NavLink>
                </li>
              ))}
            </ul>
          </div>
        )
      })}
    </nav>
  )
}

export function Sidebar({
  collapsed,
  onToggleCollapse,
  mobileOpen,
  onMobileOpenChange,
  version,
}: SidebarProps) {
  const wasMobileOpen = useRef(false)
  const dlqQuery = useQuery({
    queryKey: queryKeys.dlq({ limit: 500 }),
    queryFn: () => api.dlq.list({ limit: 500 }),
    refetchInterval: () => getPollIntervalMs(),
    retry: false,
  })
  const dlqCount = dlqQuery.data?.items?.length ?? 0

  useEffect(() => {
    if (wasMobileOpen.current && !mobileOpen) {
      const id = window.requestAnimationFrame(() => {
        document.querySelector<HTMLElement>('[data-testid="mobile-nav-trigger"]')?.focus()
      })
      wasMobileOpen.current = false
      return () => window.cancelAnimationFrame(id)
    }
    wasMobileOpen.current = mobileOpen
    return undefined
  }, [mobileOpen])

  return (
    <>
      {/* Desktop rail */}
      <aside
        data-testid="sidebar-rail"
        style={{
          width: collapsed ? 'var(--tui-rail-collapsed)' : 'var(--tui-rail-expanded)',
          flexShrink: 0,
          backgroundColor: 'var(--bg-2)',
          borderRight: '1px solid var(--border)',
          transition: 'width 0.15s ease',
        }}
        className="hidden lg:flex flex-col"
      >
        <div
          style={{
            height: 'var(--tui-topbar-height)',
            display: 'flex',
            alignItems: 'center',
            justifyContent: collapsed ? 'center' : 'space-between',
            padding: collapsed ? '0 8px' : '0 14px',
            borderBottom: '1px solid var(--border)',
          }}
        >
          {!collapsed && (
            <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
              <Network size={18} style={{ color: 'var(--accent)' }} aria-hidden="true" />
              <span style={{ fontWeight: 700, fontSize: 15, letterSpacing: '0.02em' }}>TRAM</span>
              {version && (
                <span className="mono" style={{ fontSize: 12, color: 'var(--muted)' }} data-testid="sidebar-version">
                  v{version}
                </span>
              )}
            </div>
          )}
          <button
            type="button"
            className="tui-btn tui-btn-ghost tui-btn-sm"
            onClick={onToggleCollapse}
            aria-label={collapsed ? 'Expand sidebar ([)' : 'Collapse sidebar ([)'}
            title="Toggle sidebar ([)"
            data-testid="sidebar-collapse-btn"
          >
            {collapsed ? <PanelLeftOpen size={14} /> : <PanelLeftClose size={14} />}
          </button>
        </div>

        <NavList collapsed={collapsed} dlqCount={dlqCount} />
      </aside>

      {/* Mobile off-canvas drawer (< 1024px / lg) using Radix Dialog for native focus trap */}
      <Dialog.Root open={mobileOpen} onOpenChange={onMobileOpenChange}>
        <Dialog.Portal>
          <Dialog.Overlay className="tui-overlay" />
          <Dialog.Content
            className="tui-drawer tui-drawer-left"
            data-testid="mobile-nav-drawer"
            onCloseAutoFocus={(e) => {
              e.preventDefault()
              window.requestAnimationFrame(() => {
                document.querySelector<HTMLElement>('[data-testid="mobile-nav-trigger"]')?.focus()
              })
            }}
          >
            <div
              style={{
                height: 'var(--tui-topbar-height)',
                display: 'flex',
                alignItems: 'center',
                justifyContent: 'space-between',
                padding: '0 14px',
                borderBottom: '1px solid var(--border)',
              }}
            >
              <Dialog.Title style={{ margin: 0, fontSize: 15, fontWeight: 700, display: 'flex', alignItems: 'center', gap: 8 }}>
                <Network size={18} style={{ color: 'var(--accent)' }} aria-hidden="true" />
                TRAM {version ? `v${version}` : ''}
              </Dialog.Title>
              <Dialog.Description className="sr-only">Primary navigation menu</Dialog.Description>
              <Dialog.Close asChild>
                <button
                  type="button"
                  className="tui-btn tui-btn-ghost tui-btn-sm"
                  aria-label="Close navigation menu"
                >
                  <X size={14} />
                </button>
              </Dialog.Close>
            </div>
            <NavList collapsed={false} onNavigate={() => onMobileOpenChange(false)} dlqCount={dlqCount} />
          </Dialog.Content>
        </Dialog.Portal>
      </Dialog.Root>
    </>
  )
}
