import { useQuery, useQueryClient } from '@tanstack/react-query'
import { CloudDownload, Download, RefreshCw, Search, Trash2, Upload } from 'lucide-react'
import { useMemo, useRef, useState, type DragEvent } from 'react'
import { api } from '../api/client'
import { queryKeys } from '../api/queries'
import type { MibItem, MibUploadResult } from '../api/types'
import { ConfirmDialog } from '../components/ConfirmDialog'
import { DataTable, type DataTableColumn } from '../components/DataTable'
import { RbacGuard } from '../components/RbacGuard'
import { StatusBadge } from '../components/StatusBadge'
import { useAuth } from '../context/AuthContext'
import { useClusterRole } from '../context/ClusterRoleContext'
import { useToast } from '../context/ToastContext'
import { fmtBytes, triggerBrowserDownload } from '../lib/format'

export function MibsPage() {
  const { toast } = useToast()
  const { hasRole } = useAuth()
  const { isStandby, standbyReason } = useClusterRole()
  const isAdmin = hasRole('admin')
  const qc = useQueryClient()
  const fileInputRef = useRef<HTMLInputElement | null>(null)

  const [search, setSearch] = useState('')
  const [dragging, setDragging] = useState(false)
  const [resolveMissing, setResolveMissing] = useState(false)
  const [uploading, setUploading] = useState(false)
  const [uploadResults, setUploadResults] = useState<Array<{ file: string; ok: boolean; summary: string }>>([])

  const [remoteNames, setRemoteNames] = useState('')
  const [downloadingRemote, setDownloadingRemote] = useState(false)
  const [remoteSummary, setRemoteSummary] = useState<string | null>(null)

  const [deleteTarget, setDeleteTarget] = useState<string | null>(null)
  const [deleting, setDeleting] = useState(false)

  const mibsQuery = useQuery({
    queryKey: queryKeys.mibs,
    queryFn: () => api.mibs.list(),
  })

  const filtered = useMemo(() => {
    const q = search.trim().toLowerCase()
    const list = mibsQuery.data || []
    if (!q) return list
    return list.filter((m) =>
      [m.name, m.raw_file, m.compiled_file, m.raw_origin]
        .filter(Boolean)
        .join(' ')
        .toLowerCase()
        .includes(q),
    )
  }, [mibsQuery.data, search])

  const formatUploadSummary = (filename: string, res: MibUploadResult): string => {
    const parts: string[] = []
    const compiledCount = Array.isArray(res.compiled) ? res.compiled.length : 0
    if (res.target_status === 'compiled') parts.push(`${compiledCount || 1} compiled`)
    else if (res.target_status === 'builtin_available') parts.push('already available in bundled MIBs')
    else if (res.target_status === 'already_available') parts.push('already available locally')
    else if (res.target_status === 'unresolved_dependencies') parts.push('unresolved dependencies')
    else if (res.target_status === 'compile_failed') parts.push('compile failed')
    if (res.builtin_imports?.length) parts.push(`${res.builtin_imports.length} builtin`)
    if (res.local_imports?.length) parts.push(`${res.local_imports.length} local`)
    if (res.resolved_imports?.length) parts.push(`${res.resolved_imports.length} resolved`)
    if (res.unresolved_imports?.length) parts.push(`unresolved: ${res.unresolved_imports.join(', ')}`)
    if (res.resolve_missing) parts.push('remote dependency lookup enabled')
    return parts.length ? `${filename}: ${parts.join(' · ')}` : `${filename}: upload completed`
  }

  const uploadFiles = async (files: FileList | File[]) => {
    const arr = Array.from(files)
    if (arr.length === 0) return
    setUploading(true)
    const results: Array<{ file: string; ok: boolean; summary: string }> = []
    for (const file of arr) {
      try {
        const res = await api.mibs.upload(file, resolveMissing)
        const isOk = res.target_status !== 'compile_failed' && res.target_status !== 'unresolved_dependencies'
        results.push({ file: file.name, ok: isOk, summary: formatUploadSummary(file.name, res) })
      } catch (err) {
        results.push({
          file: file.name,
          ok: false,
          summary: `${file.name}: ${err instanceof Error ? err.message : 'upload failed'}`,
        })
      }
    }
    setUploadResults(results)
    setUploading(false)
    const okCount = results.filter((r) => r.ok).length
    toast(`Processed ${results.length} MIB file(s): ${okCount} succeeded`, okCount === results.length ? 'success' : 'warning')
    await qc.invalidateQueries({ queryKey: queryKeys.mibs })
  }

  const handleDrop = (e: DragEvent<HTMLDivElement>) => {
    e.preventDefault()
    setDragging(false)
    if (e.dataTransfer.files?.length) {
      void uploadFiles(e.dataTransfer.files)
    }
  }

  const handleRemoteDownload = async () => {
    const names = remoteNames
      .split(/[\s,]+/)
      .map((s) => s.trim())
      .filter(Boolean)
    if (names.length === 0) {
      toast('Enter at least one MIB module name', 'warning')
      return
    }
    setDownloadingRemote(true)
    setRemoteSummary(null)
    try {
      const res = await api.mibs.download(names)
      const compiledCount =
        res.compiled?.length ??
        (res.results
          ? Object.values(res.results).filter((st) => st === 'compiled' || st === 'untouched').length
          : names.length)
      const summary = `Fetched ${compiledCount} of ${names.length} MIB module(s) from mibs.pysnmp.com`
      setRemoteSummary(summary)
      toast(summary, 'success')
      setRemoteNames('')
      await qc.invalidateQueries({ queryKey: queryKeys.mibs })
    } catch (err) {
      const msg = err instanceof Error ? err.message : 'Remote MIB fetch failed'
      setRemoteSummary(msg)
      toast(msg, 'error')
    } finally {
      setDownloadingRemote(false)
    }
  }

  const downloadRaw = async (m: MibItem) => {
    try {
      const text = await api.mibs.getSource(m.name)
      triggerBrowserDownload(new Blob([text], { type: 'text/plain;charset=utf-8' }), m.raw_file || `${m.name}.mib`)
    } catch (err) {
      toast(err instanceof Error ? err.message : 'Failed to download raw MIB', 'error')
    }
  }

  const downloadCompiled = async (m: MibItem) => {
    try {
      const text = await api.mibs.getCompiled(m.name)
      triggerBrowserDownload(new Blob([text], { type: 'text/x-python;charset=utf-8' }), m.compiled_file || `${m.name}.py`)
    } catch (err) {
      toast(err instanceof Error ? err.message : 'Failed to download compiled MIB', 'error')
    }
  }

  const handleDelete = async () => {
    if (!deleteTarget) return
    setDeleting(true)
    try {
      await api.mibs.delete(deleteTarget)
      toast(`Deleted MIB ${deleteTarget}`, 'success')
      setDeleteTarget(null)
      await qc.invalidateQueries({ queryKey: queryKeys.mibs })
    } catch (err) {
      toast(err instanceof Error ? err.message : 'Delete failed', 'error')
    } finally {
      setDeleting(false)
    }
  }

  const isReadOnlyMib = (m: MibItem) => Boolean(m.bundled || m.readonly || m.raw_origin === 'bundled')
  const hasDeletableMibs = isAdmin && filtered.some((m) => !isReadOnlyMib(m))

  const columns: DataTableColumn<MibItem>[] = [
    {
      key: 'name',
      header: 'Module',
      render: (m) => <span className="mono" style={{ fontWeight: 600, fontSize: 12.5 }}>{m.name}</span>,
    },
    {
      key: 'raw',
      header: 'Raw Source',
      render: (m) =>
        m.raw_available ? (
          <div style={{ display: 'inline-flex', alignItems: 'center', gap: 6, flexWrap: 'wrap' }}>
            <button type="button" className="tui-btn tui-btn-ghost tui-btn-sm mono" onClick={() => void downloadRaw(m)}>
              <Download size={12} /> {m.raw_file || m.name}
            </button>
            {m.raw_origin && <StatusBadge status={m.raw_origin} tone="neutral" />}
            {m.raw_size_bytes != null && (
              <span className="tabular-nums" style={{ fontSize: 12, color: 'var(--muted)' }}>
                {fmtBytes(m.raw_size_bytes)}
              </span>
            )}
          </div>
        ) : (
          <span style={{ color: 'var(--muted)' }}>—</span>
        ),
    },
    {
      key: 'compiled',
      header: 'Compiled (.py)',
      render: (m) =>
        m.compiled_available ? (
          <div style={{ display: 'inline-flex', alignItems: 'center', gap: 6 }}>
            <button type="button" className="tui-btn tui-btn-ghost tui-btn-sm mono" onClick={() => void downloadCompiled(m)}>
              <Download size={12} /> {m.compiled_file || `${m.name}.py`}
            </button>
            {m.compiled_size_bytes != null && (
              <span className="tabular-nums" style={{ fontSize: 12, color: 'var(--muted)' }}>
                {fmtBytes(m.compiled_size_bytes)}
              </span>
            )}
          </div>
        ) : (
          <StatusBadge status="uncompiled" tone="warning" />
        ),
    },
    ...(hasDeletableMibs
      ? [
          {
            key: 'actions',
            header: 'Actions',
            align: 'right' as const,
            render: (m: MibItem) =>
              isReadOnlyMib(m) ? (
                <span style={{ fontSize: 12, color: 'var(--muted)' }} data-testid={`mib-bundled-${m.name}`}>
                  Bundled
                </span>
              ) : (
                <RbacGuard minRole="admin">
                  <button
                    type="button"
                    className="tui-btn tui-btn-danger tui-btn-sm"
                    disabled={isStandby}
                    title={isStandby ? standbyReason : `Delete ${m.name}`}
                    onClick={() => setDeleteTarget(m.name)}
                    aria-label={`Delete ${m.name}`}
                    data-testid={`mib-delete-${m.name}`}
                  >
                    <Trash2 size={13} /> Delete
                  </button>
                </RbacGuard>
              ),
          },
        ]
      : []),
  ]

  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 18 }}>
      <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 12, flexWrap: 'wrap' }}>
        <div>
          <h1 style={{ margin: 0, fontSize: 22, fontWeight: 700 }}>MIB Modules</h1>
          <div aria-live="polite" style={{ fontSize: 12, color: 'var(--muted)', marginTop: 2 }}>
            {filtered.length} MIB module{filtered.length === 1 ? '' : 's'}
          </div>
        </div>
        <button type="button" className="tui-btn" onClick={() => void mibsQuery.refetch()}>
          <RefreshCw size={14} /> Refresh
        </button>
      </div>

      <RbacGuard minRole="admin">
        <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(min(100%, 340px), 1fr))', gap: 16 }}>
          <section className="tui-card" style={{ padding: 16 }}>
            <h2 style={{ margin: '0 0 10px', fontSize: 15, fontWeight: 600 }}>Upload &amp; Compile MIBs</h2>
            <label style={{ display: 'inline-flex', alignItems: 'center', gap: 8, fontSize: 13, marginBottom: 12, cursor: 'pointer' }}>
              <input
                type="checkbox"
                checked={resolveMissing}
                onChange={(e) => setResolveMissing(e.target.checked)}
                data-testid="mib-resolve-missing-toggle"
              />
              Try remote dependency fetch (resolve_missing)
            </label>
            <div
              onDragOver={(e) => { e.preventDefault(); setDragging(true) }}
              onDragLeave={() => setDragging(false)}
              onDrop={handleDrop}
              style={{
                border: `2px dashed ${dragging ? 'var(--accent)' : 'var(--border-control)'}`,
                borderRadius: 'var(--tui-radius-md)',
                padding: '18px 14px',
                textAlign: 'center',
                backgroundColor: dragging ? 'var(--surface-hover)' : 'var(--bg-2)',
              }}
            >
              <input
                ref={fileInputRef}
                type="file"
                multiple
                style={{ display: 'none' }}
                data-testid="mib-file-input"
                onChange={(e) => {
                  if (e.target.files?.length) void uploadFiles(e.target.files)
                  e.target.value = ''
                }}
              />
              <p style={{ margin: '0 0 8px', fontSize: 13 }}>Drop .mib / .my / .txt files to compile</p>
              <button
                type="button"
                className="tui-btn tui-btn-primary tui-btn-sm"
                disabled={uploading || isStandby}
                title={isStandby ? standbyReason : undefined}
                onClick={() => fileInputRef.current?.click()}
              >
                <Upload size={14} /> {uploading ? 'Compiling…' : 'Choose MIB Files'}
              </button>
            </div>
            {uploadResults.length > 0 && (
              <ul style={{ margin: '12px 0 0', paddingLeft: 18, fontSize: 12.5 }} data-testid="mib-upload-results">
                {uploadResults.map((r, i) => (
                  <li key={i} style={{ color: r.ok ? 'var(--success)' : 'var(--danger)' }}>
                    {r.summary}
                  </li>
                ))}
              </ul>
            )}
          </section>

          <section className="tui-card" style={{ padding: 16 }}>
            <h2 style={{ margin: '0 0 8px', fontSize: 15, fontWeight: 600 }}>Download from mibs.pysnmp.com</h2>
            <p style={{ margin: '0 0 10px', fontSize: 12, color: 'var(--muted)' }}>
              Enter one or more MIB module names separated by spaces, commas, or newlines.
            </p>
            <textarea
              className="tui-textarea"
              style={{ width: '100%', minHeight: 84, marginBottom: 10 }}
              placeholder={'IF-MIB\nHOST-RESOURCES-MIB'}
              aria-label="MIB module names to download"
              value={remoteNames}
              onChange={(e) => setRemoteNames(e.target.value)}
              data-testid="mib-remote-textarea"
            />
            <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 10, flexWrap: 'wrap' }}>
              <button
                type="button"
                className="tui-btn tui-btn-primary tui-btn-sm"
                disabled={downloadingRemote || isStandby} title={isStandby ? standbyReason : undefined}
                onClick={() => void handleRemoteDownload()}
                data-testid="mib-remote-download-btn"
              >
                <CloudDownload size={14} /> {downloadingRemote ? 'Fetching…' : 'Fetch & Compile'}
              </button>
              {remoteSummary && (
                <span style={{ fontSize: 12, color: 'var(--muted)' }} data-testid="mib-remote-summary">
                  {remoteSummary}
                </span>
              )}
            </div>
          </section>
        </div>
      </RbacGuard>

      <section style={{ display: 'flex', flexDirection: 'column', gap: 12 }}>
        <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 12, flexWrap: 'wrap' }}>
          <h2 style={{ margin: 0, fontSize: 15, fontWeight: 600 }}>Installed Modules</h2>
          <div style={{ position: 'relative', minWidth: 260 }}>
            <Search
              size={14}
              aria-hidden="true"
              style={{ position: 'absolute', left: 10, top: '50%', transform: 'translateY(-50%)', color: 'var(--muted)' }}
            />
            <input
              type="search"
              className="tui-input"
              style={{ paddingLeft: 32, width: '100%' }}
              placeholder="Search name, file, or origin…"
              aria-label="Search MIB modules"
              value={search}
              onChange={(e) => setSearch(e.target.value)}
              data-testid="mibs-search-input"
            />
          </div>
        </div>

        <DataTable
          columns={columns}
          rows={filtered}
          getRowKey={(m) => m.name}
          ariaLabel="MIB modules"
          emptyMessage={mibsQuery.isLoading ? 'Loading MIB modules…' : 'No MIB modules match your search.'}
        />
      </section>

      <ConfirmDialog
        open={deleteTarget !== null}
        onOpenChange={(open) => { if (!open) setDeleteTarget(null) }}
        title={`Delete MIB "${deleteTarget || ''}"?`}
        description="Removes the local compiled and raw MIB files. Bundled MIBs cannot be permanently removed."
        confirmLabel="Delete MIB"
        danger
        loading={deleting}
        onConfirm={handleDelete}
      />
    </div>
  )
}
