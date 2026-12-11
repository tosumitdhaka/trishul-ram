import { useQuery } from '@tanstack/react-query'
import { ArrowRight, GitBranch, RefreshCw, Search } from 'lucide-react'
import { useMemo, useState } from 'react'
import { Link, useNavigate } from 'react-router-dom'
import { api } from '../api/client'
import { queryKeys } from '../api/queries'
import type { GraphEdge, GraphNode } from '../api/types'
import { EmptyState } from '../components/EmptyState'
import { StatusBadge } from '../components/StatusBadge'
import { getPollIntervalMs } from '../lib/storage'

interface LayoutNode {
  node: GraphNode
  x: number
  y: number
  width: number
  height: number
  layer: number
}

const NODE_W = 224
const NODE_H = 82
const COL_GAP = 160
const ROW_GAP = 36
const PAD_X = 32
const PAD_Y = 32

function statusStrokeVar(status: string): string {
  const s = (status || '').toLowerCase()
  if (s === 'running' || s === 'active' || s === 'ok') return 'var(--success)'
  if (s === 'scheduled') return 'var(--info)'
  if (s === 'queued' || s === 'stopping' || s === 'draining' || s === 'partial') return 'var(--warning)'
  if (s === 'error' || s === 'failed') return 'var(--danger)'
  return 'var(--border-control)'
}

function computeDagLayout(nodes: GraphNode[], edges: GraphEdge[]): {
  layoutNodes: LayoutNode[]
  byName: Map<string, LayoutNode>
  width: number
  height: number
} {
  if (nodes.length === 0) {
    return { layoutNodes: [], byName: new Map(), width: 640, height: 240 }
  }

  const names = new Set(nodes.map((n) => n.name))
  const inDegree = new Map<string, number>()
  const outgoing = new Map<string, string[]>()
  for (const n of nodes) {
    inDegree.set(n.name, 0)
    outgoing.set(n.name, [])
  }
  for (const e of edges) {
    if (!names.has(e.from) || !names.has(e.to) || e.from === e.to) continue
    outgoing.get(e.from)?.push(e.to)
    inDegree.set(e.to, (inDegree.get(e.to) || 0) + 1)
  }

  // Kahn-based longest-path layering (cycle-safe)
  const layerByName = new Map<string, number>()
  const queue: string[] = []
  for (const n of nodes) {
    if ((inDegree.get(n.name) || 0) === 0) {
      queue.push(n.name)
      layerByName.set(n.name, 0)
    }
  }
  const visited = new Set<string>()
  while (queue.length > 0) {
    const curr = queue.shift()!
    if (visited.has(curr)) continue
    visited.add(curr)
    const currLayer = layerByName.get(curr) || 0
    for (const next of outgoing.get(curr) || []) {
      const prevLayer = layerByName.get(next) || 0
      if (currLayer + 1 > prevLayer) {
        layerByName.set(next, currLayer + 1)
      }
      const nextIn = (inDegree.get(next) || 1) - 1
      inDegree.set(next, nextIn)
      if (nextIn <= 0) {
        queue.push(next)
      }
    }
  }
  // Any nodes in cycles get placed in layer 0
  for (const n of nodes) {
    if (!layerByName.has(n.name)) {
      layerByName.set(n.name, 0)
    }
  }

  const columns = new Map<number, GraphNode[]>()
  for (const n of nodes) {
    const col = layerByName.get(n.name) || 0
    const list = columns.get(col) || []
    list.push(n)
    columns.set(col, list)
  }

  const colIndices = Array.from(columns.keys()).sort((a, b) => a - b)
  const maxRows = Math.max(1, ...Array.from(columns.values()).map((c) => c.length))
  const totalHeight = PAD_Y * 2 + maxRows * NODE_H + (maxRows - 1) * ROW_GAP
  const totalWidth = Math.max(
    680,
    PAD_X * 2 + colIndices.length * NODE_W + Math.max(0, colIndices.length - 1) * COL_GAP,
  )

  const layoutNodes: LayoutNode[] = []
  const byName = new Map<string, LayoutNode>()

  colIndices.forEach((colIdx, visualCol) => {
    const colNodes = (columns.get(colIdx) || []).sort((a, b) => a.name.localeCompare(b.name))
    const colHeight = colNodes.length * NODE_H + (colNodes.length - 1) * ROW_GAP
    const startY = Math.max(PAD_Y, Math.round((totalHeight - colHeight) / 2))
    const x = PAD_X + visualCol * (NODE_W + COL_GAP)
    colNodes.forEach((node, rowIdx) => {
      const y = startY + rowIdx * (NODE_H + ROW_GAP)
      const item: LayoutNode = { node, x, y, width: NODE_W, height: NODE_H, layer: colIdx }
      layoutNodes.push(item)
      byName.set(node.name, item)
    })
  })

  return { layoutNodes, byName, width: totalWidth, height: totalHeight }
}

export function DependencyGraphPage() {
  const navigate = useNavigate()
  const [search, setSearch] = useState('')
  const [selectedNode, setSelectedNode] = useState<string | null>(null)
  const [focusedNode, setFocusedNode] = useState<string | null>(null)

  const graphQuery = useQuery({
    queryKey: queryKeys.pipelineGraph,
    queryFn: () => api.pipelines.graph(),
    refetchInterval: () => getPollIntervalMs(),
  })

  const nodes = useMemo(() => graphQuery.data?.nodes || [], [graphQuery.data])
  const edges = useMemo(() => graphQuery.data?.edges || [], [graphQuery.data])

  const layout = useMemo(() => computeDagLayout(nodes, edges), [nodes, edges])

  const q = search.trim().toLowerCase()
  const matchedNames = useMemo(() => {
    if (!q) return null
    const set = new Set<string>()
    for (const n of nodes) {
      const hay = `${n.name} ${n.source_type} ${(n.sink_types || []).join(' ')} ${n.status}`.toLowerCase()
      if (hay.includes(q)) set.add(n.name)
    }
    for (const e of edges) {
      if (`${e.via_type} ${e.target}`.toLowerCase().includes(q)) {
        set.add(e.from)
        set.add(e.to)
      }
    }
    return set
  }, [nodes, edges, q])

  const focusName = selectedNode

  const isEdgeHighlighted = (e: GraphEdge): boolean => {
    if (focusName) return e.from === focusName || e.to === focusName
    if (matchedNames) return matchedNames.has(e.from) || matchedNames.has(e.to)
    return true
  }

  const isNodeHighlighted = (name: string): boolean => {
    if (focusName) {
      if (name === focusName) return true
      return edges.some(
        (e) => (e.from === focusName && e.to === name) || (e.to === focusName && e.from === name),
      )
    }
    if (matchedNames) return matchedNames.has(name)
    return true
  }

  const openPipeline = (pipelineName: string) => {
    navigate(`/pipelines/${encodeURIComponent(pipelineName)}`)
  }

  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 18 }} data-testid="dependency-graph-page">
      {/* Header */}
      <div style={{ display: 'flex', alignItems: 'flex-start', justifyContent: 'space-between', gap: 12, flexWrap: 'wrap' }}>
        <div>
          <h1 style={{ margin: 0, fontSize: 22, fontWeight: 700, display: 'flex', alignItems: 'center', gap: 8 }}>
            <GitBranch size={20} aria-hidden="true" />
            Pipeline Dependency Graph
          </h1>
          <p style={{ margin: '4px 0 0', fontSize: 13, color: 'var(--muted)' }}>
            Visualizes how pipelines connect across shared sources and sinks.
          </p>
        </div>

        <div style={{ display: 'flex', gap: 8, alignItems: 'center', flexWrap: 'wrap' }}>
          <div style={{ position: 'relative', display: 'flex', alignItems: 'center' }}>
            <Search
              size={14}
              aria-hidden="true"
              style={{ position: 'absolute', left: 10, color: 'var(--muted)', pointerEvents: 'none' }}
            />
            <input
              type="search"
              className="tui-input"
              value={search}
              onChange={(e) => setSearch(e.target.value)}
              placeholder="Highlight pipeline or target…"
              aria-label="Highlight pipeline or target"
              data-testid="graph-search-input"
              style={{ paddingLeft: 30, minWidth: 220 }}
            />
          </div>
          <button
            type="button"
            className="tui-btn"
            onClick={() => void graphQuery.refetch()}
            data-testid="graph-refresh-btn"
          >
            <RefreshCw size={14} /> Refresh
          </button>
        </div>
      </div>

      {graphQuery.isLoading ? (
        <div style={{ display: 'flex', flexDirection: 'column', gap: 16 }} aria-busy="true" aria-label="Loading dependency graph">
          <div className="tui-card" style={{ padding: 16, display: 'flex', flexDirection: 'column', gap: 12 }}>
            <span className="tui-skeleton" style={{ height: 16, width: 220 }} />
            <span className="tui-skeleton" style={{ height: 220, width: '100%' }} />
          </div>
          <div className="tui-card" style={{ padding: 16, display: 'flex', flexDirection: 'column', gap: 10 }}>
            <span className="tui-skeleton" style={{ height: 16, width: 160 }} />
            <span className="tui-skeleton" style={{ height: 14, width: '92%' }} />
            <span className="tui-skeleton" style={{ height: 14, width: '84%' }} />
            <span className="tui-skeleton" style={{ height: 14, width: '76%' }} />
          </div>
        </div>
      ) : graphQuery.isError ? (
        <EmptyState
          title="Could not load dependency graph"
          description={graphQuery.error instanceof Error ? graphQuery.error.message : 'Unexpected error'}
          action={
            <button type="button" className="tui-btn tui-btn-sm" onClick={() => void graphQuery.refetch()}>
              Retry
            </button>
          }
        />
      ) : nodes.length === 0 ? (
        <EmptyState
          title="No pipelines registered"
          description="Create or import pipelines to visualize producer-to-consumer data flow chains."
          action={
            <Link to="/create" className="tui-btn tui-btn-sm tui-btn-primary">
              Create Pipeline
            </Link>
          }
        />
      ) : (
        <>
          {/* Interactive SVG DAG */}
          <section className="tui-card" style={{ padding: 16 }} data-testid="graph-canvas-card">
            <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', marginBottom: 12, flexWrap: 'wrap', gap: 8 }}>
              <h2 style={{ margin: 0, fontSize: 15, fontWeight: 600 }}>
                Topology ({nodes.length} node{nodes.length === 1 ? '' : 's'}, {edges.length} edge{edges.length === 1 ? '' : 's'})
              </h2>
              <span style={{ fontSize: 12, color: 'var(--muted)' }}>
                Click or press Enter on any pipeline node to open its detail view.
              </span>
            </div>

            <div style={{ overflowX: 'auto', borderRadius: 'var(--tui-radius-sm)', backgroundColor: 'var(--bg-2)', border: '1px solid var(--border)' }}>
              <svg
                width={layout.width}
                height={layout.height}
                viewBox={`0 0 ${layout.width} ${layout.height}`}
                role="img"
                aria-label={`Pipeline dependency graph with ${nodes.length} nodes and ${edges.length} edges`}
                data-testid="graph-svg"
                style={{ display: 'block', minWidth: '100%' }}
              >
                <defs>
                  <marker
                    id="tram-dag-arrow"
                    viewBox="0 0 10 10"
                    refX="9"
                    refY="5"
                    markerWidth="7"
                    markerHeight="7"
                    orient="auto-start-reverse"
                  >
                    <path d="M 0 1 L 10 5 L 0 9 z" fill="var(--accent)" />
                  </marker>
                </defs>

                {/* Edges */}
                {edges.map((edge, idx) => {
                  const src = layout.byName.get(edge.from)
                  const dst = layout.byName.get(edge.to)
                  if (!src || !dst) return null
                  const x1 = src.x + src.width
                  const y1 = src.y + src.height / 2
                  const x2 = dst.x
                  const y2 = dst.y + dst.height / 2
                  const midX = (x1 + x2) / 2
                  const midY = (y1 + y2) / 2
                  const highlighted = isEdgeHighlighted(edge)
                  const label = `${edge.via_type}: ${edge.target}`
                  const d = `M ${x1} ${y1} C ${midX} ${y1}, ${midX} ${y2}, ${x2} ${y2}`

                  return (
                    <g
                      key={`${edge.from}-${edge.to}-${edge.target}-${idx}`}
                      opacity={highlighted ? 1 : 0.25}
                      data-testid="graph-edge"
                      data-from={edge.from}
                      data-to={edge.to}
                    >
                      <title>{`${edge.from} → ${edge.to} (${label})`}</title>
                      <path
                        d={d}
                        fill="none"
                        stroke="var(--accent)"
                        strokeWidth={highlighted ? 2.2 : 1.5}
                        markerEnd="url(#tram-dag-arrow)"
                      />
                      <rect
                        x={midX - Math.min(110, Math.max(64, label.length * 4 + 12))}
                        y={midY - 12}
                        width={Math.min(220, Math.max(128, label.length * 8 + 24))}
                        height={22}
                        rx={11}
                        fill="var(--surface)"
                        stroke="var(--border)"
                      />
                      <text
                        x={midX}
                        y={midY + 3}
                        textAnchor="middle"
                        fill="var(--text)"
                        fontSize={12}
                        fontFamily="var(--tui-font-mono)"
                      >
                        {label.length > 26 ? `${label.slice(0, 24)}…` : label}
                      </text>
                    </g>
                  )
                })}

                {/* Nodes */}
                {layout.layoutNodes.map((item) => {
                  const { node, x, y, width, height } = item
                  const highlighted = isNodeHighlighted(node.name)
                  const strokeColor = statusStrokeVar(node.status)
                  const sub = `${node.source_type || '?'} → ${(node.sink_types || []).join(', ') || '?'}`
                  return (
                    <g
                      key={node.name}
                      role="link"
                      tabIndex={0}
                      aria-label={`Pipeline ${node.name}, status ${node.status}, ${sub}`}
                      data-testid={`graph-node-${node.name}`}
                      opacity={highlighted ? 1 : 0.3}
                      style={{ cursor: 'pointer' }}
                      onClick={() => openPipeline(node.name)}
                      onMouseEnter={() => setSelectedNode(node.name)}
                      onMouseLeave={() => setSelectedNode(null)}
                      onFocus={() => {
                        setSelectedNode(node.name)
                        setFocusedNode(node.name)
                      }}
                      onBlur={() => {
                        setSelectedNode(null)
                        setFocusedNode(null)
                      }}
                      onKeyDown={(e) => {
                        if (e.key === 'Enter' || e.key === ' ') {
                          e.preventDefault()
                          openPipeline(node.name)
                        }
                      }}
                    >
                      <title>{`${node.name} (${node.status} · ${node.schedule_type}) — ${sub}`}</title>
                      {focusedNode === node.name && (
                        <rect
                          x={x - 4}
                          y={y - 4}
                          width={width + 8}
                          height={height + 8}
                          rx={11}
                          fill="none"
                          stroke="var(--accent)"
                          strokeWidth={3}
                          data-testid={`graph-node-focus-ring-${node.name}`}
                        />
                      )}
                      <rect
                        x={x}
                        y={y}
                        width={width}
                        height={height}
                        rx={8}
                        fill="var(--surface)"
                        stroke={strokeColor}
                        strokeWidth={focusName === node.name ? 2.5 : 1.8}
                      />
                      <circle cx={x + 16} cy={y + 24} r={5} fill={strokeColor} />
                      <text
                        x={x + 28}
                        y={y + 28}
                        fill="var(--text)"
                        fontSize={13}
                        fontWeight={600}
                        fontFamily="var(--tui-font-sans)"
                      >
                        {node.name.length > 22 ? `${node.name.slice(0, 20)}…` : node.name}
                      </text>
                      <text
                        x={x + 14}
                        y={y + 50}
                        fill="var(--muted)"
                        fontSize={12}
                        fontFamily="var(--tui-font-mono)"
                      >
                        {sub.length > 26 ? `${sub.slice(0, 24)}…` : sub}
                      </text>
                      <text
                        x={x + 14}
                        y={y + 69}
                        fill="var(--muted)"
                        fontSize={12}
                        fontFamily="var(--tui-font-sans)"
                      >
                        {node.status} · {node.schedule_type}
                      </text>
                    </g>
                  )
                })}
              </svg>
            </div>
          </section>

          {/* Accessible Edge & Chain Summary Table */}
          <section className="tui-card" style={{ padding: 16 }} data-testid="graph-edges-table-section">
            <h2 style={{ margin: '0 0 10px', fontSize: 15, fontWeight: 600 }}>
              Data Flow Edges ({edges.length})
            </h2>
            {edges.length === 0 ? (
              <p style={{ margin: 0, fontSize: 13, color: 'var(--muted)' }}>
                No shared-target dependencies detected between registered pipelines.
              </p>
            ) : (
              <div className="tui-table-scroll">
                <table className="tui-table" aria-label="Data flow edges">
                  <thead>
                    <tr>
                      <th>Producer</th>
                      <th aria-label="Feeds" style={{ width: 32 }} />
                      <th>Consumer</th>
                      <th>Connector</th>
                      <th>Target</th>
                    </tr>
                  </thead>
                  <tbody>
                    {edges.map((edge, idx) => (
                      <tr key={`${edge.from}-${edge.to}-${idx}`}>
                        <td style={{ fontWeight: 600 }}>
                          <Link
                            to={`/pipelines/${encodeURIComponent(edge.from)}`}
                            style={{ color: 'var(--accent)', textDecoration: 'none' }}
                          >
                            {edge.from}
                          </Link>
                        </td>
                        <td style={{ color: 'var(--muted)' }}>
                          <ArrowRight size={14} aria-hidden="true" />
                        </td>
                        <td style={{ fontWeight: 600 }}>
                          <Link
                            to={`/pipelines/${encodeURIComponent(edge.to)}`}
                            style={{ color: 'var(--accent)', textDecoration: 'none' }}
                          >
                            {edge.to}
                          </Link>
                        </td>
                        <td>
                          <StatusBadge status="info" label={edge.via_type} />
                        </td>
                        <td className="mono" title={edge.target} style={{ fontSize: 12, color: 'var(--muted)' }}>
                          {edge.target}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
          </section>
        </>
      )}
    </div>
  )
}
