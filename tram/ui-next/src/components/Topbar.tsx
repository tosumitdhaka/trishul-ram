import { ArrowLeft, LogOut, Menu, Moon, Search, Sun } from 'lucide-react'
import { useNavigate } from 'react-router-dom'
import type { MetaResponse, ReadyResponse } from '../api/types'
import { useAuth } from '../context/AuthContext'
import { useTheme } from '../context/ThemeContext'
import { HealthPopover } from './HealthPopover'
import { StatusBadge } from './StatusBadge'

export interface TopbarProps {
  onOpenMobileNav: () => void
  onOpenPalette: () => void
  ready?: ReadyResponse
  meta?: MetaResponse
  readyError: boolean
  readyLoading: boolean
}

export function Topbar({
  onOpenMobileNav,
  onOpenPalette,
  ready,
  meta,
  readyError,
  readyLoading,
}: TopbarProps) {
  const { theme, toggleTheme } = useTheme()
  const { session, logout } = useAuth()
  const navigate = useNavigate()

  const handleLogout = async () => {
    await logout()
    navigate('/login')
  }

  return (
    <header
      style={{
        height: 'var(--tui-topbar-height)',
        backgroundColor: 'var(--surface)',
        borderBottom: '1px solid var(--border)',
        display: 'flex',
        alignItems: 'center',
        justifyContent: 'space-between',
        padding: '0 16px',
        gap: 10,
        flexShrink: 0,
      }}
    >
      <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
        <button
          type="button"
          className="tui-btn tui-btn-ghost tui-btn-sm lg:hidden"
          onClick={onOpenMobileNav}
          aria-label="Open navigation menu"
          data-testid="mobile-nav-trigger"
        >
          <Menu size={18} />
        </button>

        <button
          type="button"
          className="tui-btn tui-btn-sm"
          onClick={onOpenPalette}
          aria-label="Open command palette"
          data-testid="command-palette-trigger"
          style={{ color: 'var(--muted)', minWidth: 160, justifyContent: 'space-between' }}
        >
          <span style={{ display: 'inline-flex', alignItems: 'center', gap: 6 }}>
            <Search size={14} aria-hidden="true" />
            Jump to…
          </span>
          <kbd
            style={{
              fontSize: 12,
              padding: '1px 5px',
              borderRadius: 4,
              border: '1px solid var(--border)',
              color: 'var(--muted)',
            }}
          >
            ⌘K
          </kbd>
        </button>
      </div>

      <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
        <a
          href="/ui-legacy/"
          className="tui-btn tui-btn-ghost tui-btn-sm"
          style={{ color: 'var(--muted)' }}
          data-testid="classic-ui-link"
        >
          <ArrowLeft size={14} aria-hidden="true" />
          Classic UI
        </a>

        <HealthPopover
          ready={ready}
          meta={meta}
          isError={readyError}
          isLoading={readyLoading}
        />

        <button
          type="button"
          className="tui-btn tui-btn-sm"
          onClick={toggleTheme}
          aria-label={`Switch to ${theme === 'dark' ? 'light' : 'dark'} theme`}
          data-testid="theme-toggle-btn"
        >
          {theme === 'dark' ? <Sun size={15} /> : <Moon size={15} />}
          <span className="hidden sm:inline">{theme === 'dark' ? 'Light' : 'Dark'}</span>
        </button>

        {session && (
          <div style={{ display: 'inline-flex', alignItems: 'center', gap: 6 }} data-testid="session-badge">
            <StatusBadge
              status={session.role}
              label={`${session.username || session.actor} (${session.role})`}
            />
            {session.authenticated && session.auth_mode === 'bearer' && (
              <button
                type="button"
                className="tui-btn tui-btn-ghost tui-btn-sm"
                onClick={() => void handleLogout()}
                aria-label="Sign out"
                data-testid="logout-btn"
              >
                <LogOut size={14} />
              </button>
            )}
          </div>
        )}
      </div>
    </header>
  )
}
