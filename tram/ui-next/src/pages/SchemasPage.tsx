import { useQuery, useQueryClient } from '@tanstack/react-query'
import { Download, RefreshCw, Search, Trash2, Upload } from 'lucide-react'
import { useMemo, useRef, useState, type DragEvent } from 'react'
import { api } from '../api/client'
import { queryKeys } from '../api/queries'
import type { SchemaItem } from '../api/types'
import { ConfirmDialog } from '../components/ConfirmDialog'
import { DataTable, type DataTableColumn } from '../components/DataTable'
import { RbacGuard } from '../components/RbacGuard'
import { StatusBadge } from '../components/StatusBadge'
import { useClusterRole } from '../context/ClusterRoleContext'
import { useToast } from '../context/ToastContext'
import { fmtBytes, triggerBrowserDownload } from '../lib/format'

const ACCEPT_EXT = '.proto,.avsc,.json,.xsd,.yaml,.yml,.asn,.asn1'

export function SchemasPage() {
  const { toast } = useToast()
  const { isStandby, standbyReason } = useClusterRole()
  const qc = useQueryClient()
  const fileInputRef = useRef<HTMLInputElement | null>(null)

  const [search, setSearch] = useState('')
  const [subdir, setSubdir] = useState('')
  const [dragging, setDragging] = useState(false)
  const [uploading, setUploading] = useState(false)
  const [deleteTarget, setDeleteTarget] = useState<string | null>(null)
  const [deleting, setDeleting] = useState(false)

  const schemasQuery = useQuery({
    queryKey: queryKeys.schemas,
    queryFn: () => api.schemas.list(),
  })

  const filtered = useMemo(() => {
    const q = search.trim().toLowerCase()
    const list = schemasQuery.data || []
    if (!q) return list
    return list.filter(
      (s) => s.path.toLowerCase().includes(q) || s.type.toLowerCase().includes(q),
    )
  }, [schemasQuery.data, search])

  const uploadFiles = async (files: FileList | File[]) => {
    if (isStandby) {
      toast(standbyReason, 'warning')
      return
    }
    const arr = Array.from(files)
    if (arr.length === 0) return
    setUploading(true)
    let okCount = 0
    for (const file of arr) {
      try {
        await api.schemas.upload(file, subdir.trim() || undefined)
        okCount += 1
      } catch (err) {
        toast(`Failed to upload ${file.name}: ${err instanceof Error ? err.message : 'error'}`, 'error')
      }
    }
    setUploading(false)
    if (okCount > 0) {
      toast(`Uploaded ${okCount} schema file${okCount === 1 ? '' : 's'}`, 'success')
      await qc.invalidateQueries({ queryKey: queryKeys.schemas })
    }
  }

  const handleDrop = (e: DragEvent<HTMLDivElement>) => {
    e.preventDefault()
    setDragging(false)
    if (isStandby) return
    if (e.dataTransfer.files?.length) {
      void uploadFiles(e.dataTransfer.files)
    }
  }

  const handleDownload = async (filepath: string) => {
    try {
      const content = await api.schemas.get(filepath)
      const filename = filepath.split('/').pop() || 'schema.txt'
      triggerBrowserDownload(new Blob([content], { type: 'text/plain;charset=utf-8' }), filename)
    } catch (err) {
      toast(err instanceof Error ? err.message : 'Download failed', 'error')
    }
  }

  const handleDelete = async () => {
    if (!deleteTarget || isStandby) return
    setDeleting(true)
    try {
      await api.schemas.delete(deleteTarget)
      toast(`Deleted schema ${deleteTarget}`, 'success')
      setDeleteTarget(null)
      await qc.invalidateQueries({ queryKey: queryKeys.schemas })
    } catch (err) {
      toast(err instanceof Error ? err.message : 'Delete failed', 'error')
    } finally {
      setDeleting(false)
    }
  }

  const columns: DataTableColumn<SchemaItem>[] = [
    {
      key: 'path',
      header: 'Path',
      render: (s) => <span className="mono" style={{ fontSize: 12.5 }}>{s.path}</span>,
    },
    {
      key: 'type',
      header: 'Format',
      render: (s) => <StatusBadge status={s.type} tone="info" />,
    },
    {
      key: 'size',
      header: 'Size',
      align: 'right',
      render: (s) => <span className="tabular-nums">{fmtBytes(s.size_bytes)}</span>,
    },
    {
      key: 'actions',
      header: 'Actions',
      align: 'right',
      render: (s) => (
        <div style={{ display: 'inline-flex', gap: 6 }}>
          <button
            type="button"
            className="tui-btn tui-btn-sm"
            onClick={() => void handleDownload(s.path)}
            aria-label={`Download ${s.path}`}
          >
            <Download size={13} /> Download
          </button>
          <RbacGuard minRole="admin">
            <button
              type="button"
              className="tui-btn tui-btn-danger tui-btn-sm"
              disabled={isStandby}
              title={isStandby ? standbyReason : undefined}
              onClick={() => setDeleteTarget(s.path)}
              aria-label={`Delete ${s.path}`}
              data-testid={`schema-delete-${s.path}`}
            >
              <Trash2 size={13} /> Delete
            </button>
          </RbacGuard>
        </div>
      ),
    },
  ]

  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 18 }}>
      <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 12, flexWrap: 'wrap' }}>
        <div>
          <h1 style={{ margin: 0, fontSize: 22, fontWeight: 700 }}>Schemas</h1>
          <div aria-live="polite" style={{ fontSize: 12, color: 'var(--muted)', marginTop: 2 }}>
            {filtered.length} schema file{filtered.length === 1 ? '' : 's'}
          </div>
        </div>
        <button type="button" className="tui-btn tui-btn-sm" onClick={() => void schemasQuery.refetch()}>
          <RefreshCw size={14} /> Refresh
        </button>
      </div>

      <RbacGuard minRole="admin">
        <section className="tui-card" style={{ padding: 16 }}>
          <h2 style={{ margin: '0 0 10px', fontSize: 15, fontWeight: 600 }}>Upload Schemas</h2>
          <div style={{ display: 'flex', gap: 12, flexWrap: 'wrap', alignItems: 'flex-end', marginBottom: 12 }}>
            <label style={{ display: 'flex', flexDirection: 'column', gap: 4, fontSize: 12, color: 'var(--muted)', minWidth: 220 }}>
              Subdirectory (optional)
              <input
                type="text"
                className="tui-input mono"
                placeholder="e.g. asn1/ericsson"
                value={subdir}
                onChange={(e) => setSubdir(e.target.value)}
                data-testid="schema-subdir-input"
              />
            </label>
          </div>
          <div
            onDragOver={(e) => {
              e.preventDefault()
              if (!isStandby) setDragging(true)
            }}
            onDragLeave={() => setDragging(false)}
            onDrop={handleDrop}
            title={isStandby ? standbyReason : undefined}
            aria-disabled={isStandby || undefined}
            style={{
              border: `2px dashed ${dragging && !isStandby ? 'var(--accent)' : 'var(--border-control)'}`,
              borderRadius: 'var(--tui-radius-md)',
              padding: '20px 16px',
              textAlign: 'center',
              backgroundColor: dragging && !isStandby ? 'var(--surface-hover)' : 'var(--bg-2)',
              opacity: isStandby ? 0.6 : 1,
            }}
          >
            <input
              ref={fileInputRef}
              type="file"
              multiple
              disabled={isStandby}
              accept={ACCEPT_EXT}
              style={{ display: 'none' }}
              data-testid="schema-file-input"
              onChange={(e) => {
                if (e.target.files?.length) void uploadFiles(e.target.files)
                e.target.value = ''
              }}
            />
            <p style={{ margin: '0 0 8px', fontSize: 13 }}>
              Drag and drop schema files here ({ACCEPT_EXT})
            </p>
            <button
              type="button"
              className="tui-btn tui-btn-primary tui-btn-sm"
              disabled={uploading || isStandby}
              title={isStandby ? standbyReason : undefined}
              onClick={() => fileInputRef.current?.click()}
            >
              <Upload size={14} /> {uploading ? 'Uploading…' : 'Choose Schema Files'}
            </button>
          </div>
        </section>
      </RbacGuard>

      <section style={{ display: 'flex', flexDirection: 'column', gap: 12 }}>
        <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 12, flexWrap: 'wrap' }}>
          <h2 style={{ margin: 0, fontSize: 15, fontWeight: 600 }}>Registered Schemas</h2>
          <div style={{ position: 'relative', minWidth: 240 }}>
            <Search
              size={14}
              aria-hidden="true"
              style={{ position: 'absolute', left: 10, top: '50%', transform: 'translateY(-50%)', color: 'var(--muted)' }}
            />
            <input
              type="search"
              className="tui-input"
              style={{ paddingLeft: 32, width: '100%' }}
              placeholder="Filter schemas…"
              aria-label="Filter schemas"
              value={search}
              onChange={(e) => setSearch(e.target.value)}
              data-testid="schemas-search-input"
            />
          </div>
        </div>

        <DataTable
          columns={columns}
          rows={filtered}
          getRowKey={(s) => s.path}
          ariaLabel="Registered schemas"
          emptyMessage={schemasQuery.isLoading ? 'Loading schemas…' : 'No schemas match your filter.'}
        />
      </section>

      <ConfirmDialog
        open={deleteTarget !== null}
        onOpenChange={(open) => { if (!open) setDeleteTarget(null) }}
        title={`Delete schema "${deleteTarget || ''}"?`}
        description="Pipelines referencing this schema path will fail validation until re-uploaded."
        confirmLabel="Delete Schema"
        danger
        loading={deleting}
        onConfirm={handleDelete}
      />
    </div>
  )
}
