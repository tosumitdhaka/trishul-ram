import * as Dialog from '@radix-ui/react-dialog'
import { Search } from 'lucide-react'
import { useEffect, useMemo, useRef, useState } from 'react'
import { useNavigate } from 'react-router-dom'
import { useAuth } from '../context/AuthContext'

interface PaletteItem {
  id: string
  label: string
  group: string
  path: string
  keywords?: string
  adminOnly?: boolean
}

const ITEMS: PaletteItem[] = [
  { id: 'dashboard', label: 'Dashboard', group: 'Navigate', path: '/dashboard', keywords: 'home overview kpi' },
  { id: 'pipelines', label: 'Pipelines', group: 'Navigate', path: '/pipelines', keywords: 'list manage' },
  { id: 'create', label: 'Create Pipeline (Wizard)', group: 'Navigate', path: '/create', keywords: 'new wizard', adminOnly: true },
  { id: 'editor', label: 'YAML Editor', group: 'Navigate', path: '/editor', keywords: 'code yaml edit', adminOnly: true },
  { id: 'runs', label: 'Run History', group: 'Navigate', path: '/runs', keywords: 'executions logs history' },
  { id: 'graph', label: 'Dependency Graph', group: 'Navigate', path: '/graph', keywords: 'dag topology' },
  { id: 'cluster', label: 'Cluster & Workers', group: 'Navigate', path: '/cluster', keywords: 'nodes dlq ha' },
  { id: 'schemas', label: 'Schemas', group: 'Assets', path: '/schemas', keywords: 'proto avro asn1 xsd' },
  { id: 'mibs', label: 'MIB Modules', group: 'Assets', path: '/mibs', keywords: 'snmp pysnmp compile' },
  { id: 'plugins', label: 'Plugins Catalog', group: 'Assets', path: '/plugins', keywords: 'sources sinks transforms' },
  { id: 'settings', label: 'Settings', group: 'System', path: '/settings', keywords: 'connection ai api keys password' },
  { id: 'audit', label: 'Audit Log', group: 'System', path: '/audit', keywords: 'security compliance', adminOnly: true },
]

export interface CommandPaletteProps {
  open: boolean
  onOpenChange: (open: boolean) => void
}

export function CommandPalette({ open, onOpenChange }: CommandPaletteProps) {
  const [query, setQuery] = useState('')
  const [activeIndex, setActiveIndex] = useState(0)
  const itemRefs = useRef<Array<HTMLButtonElement | null>>([])
  const navigate = useNavigate()
  const { hasRole } = useAuth()

  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === 'k') {
        e.preventDefault()
        onOpenChange(!open)
      }
    }
    window.addEventListener('keydown', onKeyDown)
    return () => window.removeEventListener('keydown', onKeyDown)
  }, [open, onOpenChange])

  useEffect(() => {
    if (!open) {
      setQuery('')
      setActiveIndex(0)
    }
  }, [open])

  const filtered = useMemo(() => {
    const q = query.trim().toLowerCase()
    return ITEMS.filter((item) => {
      if (item.adminOnly && !hasRole('admin')) return false
      if (!q) return true
      return `${item.label} ${item.group} ${item.keywords || ''}`.toLowerCase().includes(q)
    })
  }, [query, hasRole])

  useEffect(() => {
    setActiveIndex(0)
  }, [query, filtered.length])

  useEffect(() => {
    if (!open || filtered.length === 0) return
    const el = itemRefs.current[activeIndex]
    el?.scrollIntoView({ block: 'nearest' })
  }, [activeIndex, open, filtered.length])

  const selectItem = (path: string) => {
    onOpenChange(false)
    navigate(path)
  }

  const activeItem = filtered[activeIndex] ?? null
  const activeOptionId = activeItem ? `command-palette-option-${activeItem.id}` : undefined

  return (
    <Dialog.Root open={open} onOpenChange={onOpenChange}>
      <Dialog.Portal>
        <Dialog.Overlay className="tui-overlay" />
        <Dialog.Content
          className="tui-dialog"
          style={{ padding: 0, overflow: 'hidden', top: '22%', transform: 'translate(-50%, 0)' }}
          data-testid="command-palette"
        >
          <Dialog.Title className="sr-only">Command Palette</Dialog.Title>
          <Dialog.Description className="sr-only">
            Search and navigate to TRAM pages and actions.
          </Dialog.Description>
          <div
            style={{
              display: 'flex',
              alignItems: 'center',
              gap: 8,
              padding: '12px 14px',
              borderBottom: '1px solid var(--border)',
            }}
          >
            <Search size={16} aria-hidden="true" style={{ color: 'var(--muted)' }} />
            <input
              type="text"
              role="combobox"
              aria-expanded={open}
              aria-controls="command-palette-listbox"
              aria-activedescendant={activeOptionId}
              aria-autocomplete="list"
              value={query}
              onChange={(e) => setQuery(e.target.value)}
              placeholder="Jump to page…"
              aria-label="Jump to page"
              autoFocus
              style={{
                flex: 1,
                border: 'none',
                outline: 'none',
                background: 'transparent',
                color: 'var(--text)',
                fontSize: 14,
              }}
              onKeyDown={(e) => {
                if (filtered.length === 0) return
                if (e.key === 'ArrowDown') {
                  e.preventDefault()
                  setActiveIndex((prev) => (prev + 1) % filtered.length)
                } else if (e.key === 'ArrowUp') {
                  e.preventDefault()
                  setActiveIndex((prev) => (prev - 1 + filtered.length) % filtered.length)
                } else if (e.key === 'Home') {
                  e.preventDefault()
                  setActiveIndex(0)
                } else if (e.key === 'End') {
                  e.preventDefault()
                  setActiveIndex(filtered.length - 1)
                } else if (e.key === 'Enter') {
                  e.preventDefault()
                  const target = filtered[activeIndex] ?? filtered[0]
                  if (target) selectItem(target.path)
                }
              }}
            />
            <kbd className="tui-kbd">Esc</kbd>
          </div>

          <div
            id="command-palette-listbox"
            role="listbox"
            aria-label="Available pages"
            style={{ maxHeight: 320, overflowY: 'auto', padding: 8 }}
          >
            {filtered.length === 0 ? (
              <div style={{ padding: 16, textAlign: 'center', color: 'var(--muted)', fontSize: 13 }}>
                No matching pages.
              </div>
            ) : (
              filtered.map((item, idx) => {
                const isActive = idx === activeIndex
                return (
                  <button
                    key={item.id}
                    ref={(el) => {
                      itemRefs.current[idx] = el
                    }}
                    id={`command-palette-option-${item.id}`}
                    type="button"
                    role="option"
                    aria-selected={isActive}
                    className="tui-btn tui-btn-ghost"
                    onMouseEnter={() => setActiveIndex(idx)}
                    onClick={() => selectItem(item.path)}
                    style={{
                      width: '100%',
                      justifyContent: 'space-between',
                      padding: '8px 10px',
                      marginBottom: 2,
                      backgroundColor: isActive ? 'var(--nav-active-bg)' : undefined,
                      color: isActive ? 'var(--accent)' : 'var(--text)',
                      fontWeight: isActive ? 600 : 500,
                      borderLeft: isActive ? '3px solid var(--accent)' : '3px solid transparent',
                    }}
                  >
                    <span>{item.label}</span>
                    <span style={{ fontSize: 12, color: 'var(--muted)' }}>{item.group}</span>
                  </button>
                )
              })
            )}
          </div>
        </Dialog.Content>
      </Dialog.Portal>
    </Dialog.Root>
  )
}
