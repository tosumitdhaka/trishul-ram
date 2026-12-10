import * as Dialog from '@radix-ui/react-dialog'
import {
  Activity,
  Blocks,
  Cpu,
  FileCode2,
  GitBranch,
  History,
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
import { useEffect, useRef, type ReactNode } from 'react'
import { NavLink } from 'react-router-dom'
import { useAuth } from '../context/AuthContext'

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
      { to: '/graph', label: 'Graph', icon: <GitBranch size={17} /> },
    ],
  },
  {
    title: 'Authoring',
    items: [
      { to: '/create', label: 'Wizard', icon: <Wand2 size={17} /> },
      { to: '/editor', label: 'Editor', icon: <FileCode2 size={17} /> },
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
}: {
  collapsed: boolean
  onNavigate?: () => void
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
                    onClick={onNavigate}
                    title={collapsed ? item.label : undefined}
                    style={({ isActive }) => ({
                      display: 'flex',
                      alignItems: 'center',
                      justifyContent: collapsed ? 'center' : 'flex-start',
                      gap: 10,
                      padding: collapsed ? '8px' : '8px 10px',
                      borderRadius: 'var(--tui-radius-sm)',
                      textDecoration: 'none',
                      fontSize: 13,
                      fontWeight: isActive ? 600 : 500,
                      color: isActive ? 'var(--accent)' : 'var(--text)',
                      backgroundColor: isActive ? 'var(--surface-hover)' : 'transparent',
                      borderLeft: isActive && !collapsed ? '3px solid var(--accent)' : '3px solid transparent',
                    })}
                  >
                    <span aria-hidden="true" style={{ display: 'inline-flex', flexShrink: 0 }}>
                      {item.icon}
                    </span>
                    {!collapsed && <span>{item.label}</span>}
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
          display: 'flex',
          flexDirection: 'column',
          transition: 'width 0.15s ease',
        }}
        className="hidden lg:flex"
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
            {collapsed ? <PanelLeftOpen size={16} /> : <PanelLeftClose size={16} />}
          </button>
        </div>

        <NavList collapsed={collapsed} />
      </aside>

      {/* Mobile off-canvas drawer (< 992px / lg) using Radix Dialog for native focus trap */}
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
                  <X size={16} />
                </button>
              </Dialog.Close>
            </div>
            <NavList collapsed={false} onNavigate={() => onMobileOpenChange(false)} />
          </Dialog.Content>
        </Dialog.Portal>
      </Dialog.Root>
    </>
  )
}
