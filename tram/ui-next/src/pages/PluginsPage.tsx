import { ChevronDown, ChevronRight, Copy, Search } from 'lucide-react'
import { Fragment, useMemo, useState } from 'react'
import { usePluginsQuery } from '../api/queries'
import type { PluginDetail, PluginFieldSchema, PluginsResponse } from '../api/types'
import { KpiGrid } from '../components/KpiGrid'
import { StatusBadge } from '../components/StatusBadge'
import { useToast } from '../context/ToastContext'

type CategoryKey = 'sources' | 'sinks' | 'serializers' | 'transforms'

const CATEGORIES: Array<{ key: CategoryKey; title: string }> = [
  { key: 'sources', title: 'Sources' },
  { key: 'sinks', title: 'Sinks' },
  { key: 'serializers', title: 'Serializers' },
  { key: 'transforms', title: 'Transforms' },
]

function normalizeDetails(data?: PluginsResponse): Record<CategoryKey, PluginDetail[]> {
  const result: Record<CategoryKey, PluginDetail[]> = {
    sources: [],
    sinks: [],
    serializers: [],
    transforms: [],
  }
  if (!data) return result
  for (const { key } of CATEGORIES) {
    const detailed = data.details?.[key]
    if (Array.isArray(detailed) && detailed.length > 0) {
      result[key] = detailed
    } else {
      result[key] = (data[key] || []).map((name) => ({
        name,
        class_name: '',
        summary: name,
        description: '',
        required_fields: [],
        common_optional_fields: [],
        fields: [],
        field_count: 0,
      }))
    }
  }
  return result
}

function buildSampleYaml(category: CategoryKey, item: PluginDetail): string {
  const indent = category === 'sinks' || category === 'transforms' ? '    ' : '  '
  const lines: string[] = []
  if (category === 'sources') {
    lines.push('source:', `  type: ${item.name}`)
  } else if (category === 'sinks') {
    lines.push('sinks:', `  - type: ${item.name}`)
  } else if (category === 'transforms') {
    lines.push('transforms:', `  - type: ${item.name}`)
  } else {
    lines.push('serializer_out:', `  type: ${item.name}`)
  }

  const fields: PluginFieldSchema[] = item.fields || []
  for (const f of fields) {
    if (f.secret) {
      lines.push(`${indent}${f.name}: "••••••"`)
      continue
    }
    const d = f.default
    if (d === null || d === undefined || d === '') {
      lines.push(`${indent}${f.name}:  # ${f.required ? 'required' : 'optional'}`)
    } else if (typeof d === 'string') {
      lines.push(`${indent}${f.name}: "${d}"`)
    } else if (typeof d === 'object') {
      lines.push(`${indent}${f.name}: ${JSON.stringify(d)}`)
    } else {
      lines.push(`${indent}${f.name}: ${String(d)}`)
    }
  }
  return lines.join('\n')
}

export function PluginsPage() {
  const pluginsQuery = usePluginsQuery(true)
  const { toast } = useToast()

  const [search, setSearch] = useState('')
  const [openCategories, setOpenCategories] = useState<Record<CategoryKey, boolean>>({
    sources: true,
    sinks: false,
    serializers: false,
    transforms: false,
  })
  const [openRows, setOpenRows] = useState<Record<string, boolean>>({})

  const normalized = useMemo(() => normalizeDetails(pluginsQuery.data), [pluginsQuery.data])

  const filteredByCategory = useMemo(() => {
    const q = search.trim().toLowerCase()
    const out: Record<CategoryKey, PluginDetail[]> = {
      sources: [],
      sinks: [],
      serializers: [],
      transforms: [],
    }
    for (const { key } of CATEGORIES) {
      out[key] = normalized[key].filter((item) => {
        if (!q) return true
        const hay = [
          item.name,
          item.class_name,
          item.summary,
          item.description,
          ...(item.required_fields || []),
          ...(item.common_optional_fields || []),
          ...(item.fields || []).map((f) => f.name),
        ]
          .filter(Boolean)
          .join(' ')
          .toLowerCase()
        return hay.includes(q)
      })
    }
    return out
  }, [normalized, search])

  const totalVisible = CATEGORIES.reduce((acc, c) => acc + filteredByCategory[c.key].length, 0)

  const copyYaml = async (yaml: string) => {
    try {
      await navigator.clipboard.writeText(yaml)
      toast('Sample YAML copied', 'success')
    } catch {
      toast('Could not copy to clipboard', 'warning')
    }
  }

  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 18 }}>
      <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 12, flexWrap: 'wrap' }}>
        <div>
          <h1 style={{ margin: 0, fontSize: 22, fontWeight: 700 }}>Plugins</h1>
          <div aria-live="polite" style={{ fontSize: 12, color: 'var(--muted)', marginTop: 2 }}>
            {totalVisible} visible
          </div>
        </div>
        <div style={{ position: 'relative', minWidth: 280 }}>
          <Search
            size={14}
            aria-hidden="true"
            style={{ position: 'absolute', left: 10, top: '50%', transform: 'translateY(-50%)', color: 'var(--muted)' }}
          />
          <input
            type="search"
            className="tui-input"
            style={{ paddingLeft: 32, width: '100%' }}
            placeholder="Search plugins or field names…"
            aria-label="Search plugins"
            value={search}
            onChange={(e) => setSearch(e.target.value)}
            data-testid="plugins-search-input"
          />
        </div>
      </div>

      <KpiGrid
        columns={4}
        items={CATEGORIES.map((c) => ({
          id: `plugins-${c.key}`,
          label: c.title,
          value: normalized[c.key].length,
        }))}
      />

      <div style={{ display: 'flex', flexDirection: 'column', gap: 12 }}>
        {CATEGORIES.map((cat) => {
          const items = filteredByCategory[cat.key]
          const isOpen = openCategories[cat.key] || Boolean(search.trim())
          return (
            <section key={cat.key} className="tui-card" style={{ overflow: 'hidden' }}>
              <h2 style={{ margin: 0, fontSize: 15, fontWeight: 600 }}>
                <button
                  type="button"
                  className="tui-btn tui-btn-ghost"
                  aria-expanded={isOpen}
                  onClick={() =>
                    setOpenCategories((prev) => ({ ...prev, [cat.key]: !prev[cat.key] }))
                  }
                  data-testid={`plugins-category-${cat.key}`}
                  style={{
                    width: '100%',
                    justifyContent: 'space-between',
                    padding: '12px 16px',
                    borderRadius: isOpen ? 'var(--tui-radius-md) var(--tui-radius-md) 0 0' : 'var(--tui-radius-md)',
                    fontSize: 'inherit',
                    fontWeight: 'inherit',
                    borderBottom: isOpen ? '1px solid var(--border)' : 'none',
                  }}
                >
                  <span style={{ display: 'inline-flex', alignItems: 'center', gap: 8 }}>
                    <span>{cat.title}</span>
                    <StatusBadge status={String(items.length)} tone="neutral" />
                  </span>
                  {isOpen ? <ChevronDown size={16} /> : <ChevronRight size={16} />}
                </button>
              </h2>

              {isOpen && (
                <div style={{ overflowX: 'auto' }}>
                  {items.length === 0 ? (
                    <div style={{ padding: 18, textAlign: 'center', color: 'var(--muted)', fontSize: 13 }}>
                      No plugins in this category match the filter.
                    </div>
                  ) : (
                    <table className="tui-table" aria-label={`${cat.title} plugins`}>
                      <thead>
                        <tr>
                          <th>Plugin</th>
                          <th>Summary</th>
                          <th>Required Fields</th>
                          <th style={{ textAlign: 'right' }}>Details</th>
                        </tr>
                      </thead>
                      <tbody>
                        {items.map((item) => {
                          const rowKey = `${cat.key}:${item.name}`
                          const expanded = Boolean(openRows[rowKey])
                          const sampleYaml = buildSampleYaml(cat.key, item)
                          return (
                            <Fragment key={rowKey}>
                              <tr>
                                <td>
                                  <span className="mono" style={{ fontWeight: 600, fontSize: 13 }}>{item.name}</span>
                                  {item.class_name && (
                                    <div className="mono" style={{ fontSize: 12, color: 'var(--muted)' }}>
                                      {item.class_name}
                                    </div>
                                  )}
                                </td>
                                <td>{item.summary || item.description || '—'}</td>
                                <td>
                                  {(item.required_fields || []).length > 0 ? (
                                    <div style={{ display: 'flex', gap: 4, flexWrap: 'wrap' }}>
                                      {item.required_fields!.map((rf) => (
                                        <StatusBadge key={rf} status={rf} tone="info" />
                                      ))}
                                    </div>
                                  ) : (
                                    <span style={{ color: 'var(--muted)' }}>None</span>
                                  )}
                                </td>
                                <td style={{ textAlign: 'right' }}>
                                  <button
                                    type="button"
                                    className="tui-btn tui-btn-sm"
                                    aria-expanded={expanded}
                                    onClick={() =>
                                      setOpenRows((prev) => ({ ...prev, [rowKey]: !prev[rowKey] }))
                                    }
                                    data-testid={`plugin-expand-${cat.key}-${item.name}`}
                                  >
                                    {expanded ? 'Hide Schema' : 'Inspect Schema'}
                                  </button>
                                </td>
                              </tr>
                              {expanded && (
                                <tr>
                                  <td colSpan={4} style={{ backgroundColor: 'var(--bg-2)', padding: 16 }}>
                                    <div style={{ display: 'flex', flexDirection: 'column', gap: 14 }}>
                                      <div>
                                        <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', marginBottom: 6 }}>
                                          <h3 style={{ margin: 0, fontSize: 13, fontWeight: 600 }}>Sample YAML</h3>
                                          <button
                                            type="button"
                                            className="tui-btn tui-btn-sm"
                                            onClick={() => void copyYaml(sampleYaml)}
                                            data-testid={`plugin-copy-${cat.key}-${item.name}`}
                                          >
                                            <Copy size={13} /> Copy YAML
                                          </button>
                                        </div>
                                        <pre className="tui-terminal" style={{ margin: 0, padding: 12 }}>
                                          <code>{sampleYaml}</code>
                                        </pre>
                                      </div>

                                      <div>
                                        <h3 style={{ margin: '0 0 6px', fontSize: 13, fontWeight: 600 }}>Schema Fields</h3>
                                        {(item.fields || []).length === 0 ? (
                                          <div style={{ fontSize: 12.5, color: 'var(--muted)' }}>
                                            No field metadata declared for this plugin.
                                          </div>
                                        ) : (
                                          <table className="tui-table" aria-label={`${item.name} schema fields`}>
                                            <thead>
                                              <tr>
                                                <th>Field</th>
                                                <th>Type</th>
                                                <th>Flags</th>
                                                <th>Default</th>
                                                <th>Description</th>
                                              </tr>
                                            </thead>
                                            <tbody>
                                              {item.fields!.map((f) => (
                                                <tr key={f.name}>
                                                  <td className="mono">{f.name}</td>
                                                  <td className="mono" style={{ color: 'var(--muted)' }}>{f.type || 'string'}</td>
                                                  <td>
                                                    <div style={{ display: 'flex', gap: 4, flexWrap: 'wrap' }}>
                                                      {f.required && <StatusBadge status="required" tone="warning" />}
                                                      {f.secret && <StatusBadge status="secret" tone="danger" />}
                                                      {f.multiline && <StatusBadge status="multiline" tone="info" />}
                                                      {f.choices?.length ? (
                                                        <StatusBadge status={`choices (${f.choices.length})`} tone="neutral" />
                                                      ) : null}
                                                    </div>
                                                  </td>
                                                  <td className="mono" style={{ fontSize: 12 }}>
                                                    {f.secret
                                                      ? '••••••'
                                                      : f.default === undefined || f.default === null
                                                        ? '—'
                                                        : typeof f.default === 'object'
                                                          ? JSON.stringify(f.default)
                                                          : String(f.default)}
                                                  </td>
                                                  <td style={{ color: 'var(--muted)' }}>{f.description || '—'}</td>
                                                </tr>
                                              ))}
                                            </tbody>
                                          </table>
                                        )}
                                      </div>
                                    </div>
                                  </td>
                                </tr>
                              )}
                            </Fragment>
                          )
                        })}
                      </tbody>
                    </table>
                  )}
                </div>
              )}
            </section>
          )
        })}
      </div>
    </div>
  )
}
