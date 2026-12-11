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
  const { session, logout, hasRole } = useAuth()
  const navigate = useNavigate()

  const handleLogout = async () => {
    await logout()
    navigate('/login')
  }

  const sessionLabel = session ? `${session.username || session.actor} (${session.role})` : ''

  return (
    <header
      className="px-3 md:px-4 py-1.5"
      style={{
        minHeight: 'var(--tui-topbar-height)',
        backgroundColor: 'var(--surface)',
        borderBottom: '1px solid var(--border)',
        display: 'flex',
        alignItems: 'center',
        justifyContent: 'space-between',
        flexWrap: 'wrap',
        gap: 8,
        flexShrink: 0,
      }}
    >
      <div style={{ display: 'flex', alignItems: 'center', gap: 8, minWidth: 0 }}>
        <button
          type="button"
          className="tui-btn tui-btn-ghost tui-btn-sm lg:hidden"
          onClick={onOpenMobileNav}
          aria-label="Open navigation menu"
          data-testid="mobile-nav-trigger"
        >
          <Menu size={16} />
        </button>

        <button
          type="button"
          className="tui-btn tui-btn-sm sm:min-w-[160px]"
          onClick={onOpenPalette}
          aria-label="Open command palette"
          data-testid="command-palette-trigger"
          style={{ color: 'var(--muted)', justifyContent: 'space-between' }}
        >
          <span style={{ display: 'inline-flex', alignItems: 'center', gap: 6 }}>
            <Search size={14} aria-hidden="true" />
            <span className="hidden sm:inline">Jump to…</span>
          </span>
          <kbd className="tui-kbd hidden sm:inline-flex">⌘K</kbd>
        </button>
      </div>

      <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap', minWidth: 0 }}>
        {meta?.legacy_ui_enabled === true && hasRole('admin') && (
          <a
            href="/ui-legacy/"
            className="tui-btn tui-btn-ghost tui-btn-sm hidden md:inline-flex"
            style={{ color: 'var(--muted)' }}
            data-testid="classic-ui-link"
          >
            <ArrowLeft size={14} aria-hidden="true" />
            Classic UI
          </a>
        )}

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
          {theme === 'dark' ? <Sun size={14} /> : <Moon size={14} />}
          <span className="hidden sm:inline">{theme === 'dark' ? 'Light' : 'Dark'}</span>
        </button>

        {session && (
          <div
            style={{ display: 'inline-flex', alignItems: 'center', gap: 6, minWidth: 0, maxWidth: '100%' }}
            data-testid="session-badge"
          >
            <span
              title={sessionLabel}
              style={{
                display: 'inline-flex',
                maxWidth: 180,
                overflow: 'hidden',
                textOverflow: 'ellipsis',
              }}
            >
              <StatusBadge
                status={session.role}
                label={sessionLabel}
                style={{
                  maxWidth: 180,
                  overflow: 'hidden',
                  textOverflow: 'ellipsis',
                }}
              />
            </span>
            {session.authenticated && session.auth_mode === 'bearer' && (
              <button
                type="button"
                className="tui-btn tui-btn-ghost tui-btn-sm"
                onClick={() => void handleLogout()}
                aria-label="Sign out"
                title="Sign out"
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
