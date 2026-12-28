import { useQuery, useQueryClient } from '@tanstack/react-query'
import { Inbox, Play, Plus, RefreshCw, Square, Zap } from 'lucide-react'
import { memo, useEffect, useMemo, useState } from 'react'
import { Link, useSearchParams } from 'react-router-dom'
import { api } from '../api/client'
import { queryKeys, usePipelinesQuery } from '../api/queries'
import type { StatsSeriesPoint } from '../api/types'
import { ConfirmDialog } from '../components/ConfirmDialog'
import { KpiGrid, type KpiItem } from '../components/KpiGrid'
import { RbacGuard } from '../components/RbacGuard'
import { StatusBadge } from '../components/StatusBadge'
import { useClusterRole } from '../context/ClusterRoleContext'
import { useToast } from '../context/ToastContext'
import { fmtBytes, fmtDuration, fmtDurationSeconds, fmtNum, fmtRelTime } from '../lib/format'
import {
  getDashChartMetric,
  getDashGranularity,
  getDashPeriod,
  getPollIntervalMs,
  safeSetItem,
  STORAGE_KEYS,
  type ChartGranularity,
  type ChartMetric,
  type ChartPeriod,
} from '../lib/storage'

const PERIODS: ChartPeriod[] = ['1h', '6h', '24h']
const GRANULARITIES: ChartGranularity[] = ['5m', '15m', '1h']

function formatAxisTick(val: number, metric: ChartMetric): string {
  if (metric === 'bytes_processed') return fmtBytes(val)
  if (val >= 1_000_000) return `${(val / 1_000_000).toFixed(1)}M`
  if (val >= 1_000) return `${(val / 1_000).toFixed(1)}k`
  return String(Math.round(val))
}

function formatXAxisLabel(raw: string): string {
  const s = String(raw || '')
  const timeMatch = s.match(/T(\d{2}:\d{2})/)
  if (timeMatch) return timeMatch[1]
  if (s.length > 12) return s.slice(-8)
  return s
}

function ThroughputChart({
  series,
  metric,
  loading = false,
}: {
  series: StatsSeriesPoint[]
  metric: ChartMetric
  loading?: boolean
}) {
  const [hoverIdx, setHoverIdx] = useState<number | null>(null)

  const points = useMemo(() => {
    return series.map((pt, idx) => {
      const val =
        metric === 'bytes_processed'
          ? (pt.bytes_processed ?? ((pt.bytes_in || 0) + (pt.bytes_out || 0)))
          : (pt.records_out ?? 0)
      const label = pt.bucket || pt.ts || pt.timestamp || `#${idx + 1}`
      return { val, label, errors: pt.errors || 0 }
    })
  }, [series, metric])

  if (loading && points.length === 0) {
    return (
      <div
        aria-busy="true"
        aria-label="Loading throughput chart"
        data-testid="throughput-chart-loading"
        style={{
          height: 190,
          display: 'flex',
          flexDirection: 'column',
          justifyContent: 'space-between',
          padding: '12px 14px',
          backgroundColor: 'var(--bg-2)',
          borderRadius: 'var(--tui-radius-sm)',
        }}
      >
        <span className="tui-skeleton" style={{ height: 12, width: '24%' }} />
        <span className="tui-skeleton" style={{ height: 110, width: '100%' }} />
        <div style={{ display: 'flex', justifyContent: 'space-between', gap: 12 }}>
          <span className="tui-skeleton" style={{ height: 10, width: 48 }} />
          <span className="tui-skeleton" style={{ height: 10, width: 48 }} />
          <span className="tui-skeleton" style={{ height: 10, width: 48 }} />
        </div>
      </div>
    )
  }

  if (points.length === 0) {
    return (
      <div
        style={{
          height: 190,
          display: 'flex',
          alignItems: 'center',
          justifyContent: 'center',
          color: 'var(--muted)',
          fontSize: 13,
          backgroundColor: 'var(--bg-2)',
          borderRadius: 'var(--tui-radius-sm)',
        }}
      >
        No time-series throughput buckets reported for this window.
      </div>
    )
  }

  const width = 640
  const height = 190
  const padLeft = 64
  const padRight = 16
  const padTop = 14
  const padBottom = 28
  const plotW = width - padLeft - padRight
  const plotH = height - padTop - padBottom
  const plotBottom = height - padBottom
  const maxVal = Math.max(1, ...points.map((p) => p.val))
  const stepX = points.length > 1 ? plotW / (points.length - 1) : 0

  const coords = points.map((p, i) => {
    const x = points.length === 1 ? padLeft + plotW / 2 : padLeft + i * stepX
    const y = plotBottom - (p.val / maxVal) * plotH
    return { x, y, ...p }
  })

  const lineD = coords.map((c, i) => `${i === 0 ? 'M' : 'L'} ${c.x.toFixed(1)} ${c.y.toFixed(1)}`).join(' ')
  const areaD =
    coords.length > 1
      ? `${lineD} L ${coords[coords.length - 1].x.toFixed(1)} ${plotBottom.toFixed(1)} L ${coords[0].x.toFixed(1)} ${plotBottom.toFixed(1)} Z`
      : ''

  const yTicks = [
    { value: maxVal, y: padTop },
    { value: maxVal / 2, y: padTop + plotH / 2 },
    { value: 0, y: plotBottom },
  ]

  const xTickIndices =
    coords.length === 1
      ? [0]
      : coords.length === 2
        ? [0, 1]
        : [0, Math.floor((coords.length - 1) / 2), coords.length - 1]

  const hovered = hoverIdx !== null ? coords[hoverIdx] : null
  const tooltipOnLeft = hovered !== null && hovered.x > width * 0.55

  return (
    <div style={{ position: 'relative' }} data-testid="throughput-chart">
      <svg
        viewBox={`0 0 ${width} ${height}`}
        style={{ width: '100%', height: 190, display: 'block', overflow: 'visible' }}
        role="img"
        aria-label={`Throughput chart (${metric === 'bytes_processed' ? 'Bytes processed' : 'Records out'})`}
        onMouseLeave={() => setHoverIdx(null)}
      >
        {/* Horizontal dashed gridlines & Y-axis ticks */}
        {yTicks.map((tick, idx) => (
          <g key={idx}>
            <line
              x1={padLeft}
              x2={width - padRight}
              y1={tick.y}
              y2={tick.y}
              stroke="var(--border)"
              strokeDasharray={tick.value === 0 ? undefined : '3 3'}
              strokeWidth={1}
            />
            <text
              x={padLeft - 8}
              y={tick.y + 4}
              textAnchor="end"
              fill="var(--muted)"
              fontSize={12}
              className="tabular-nums"
            >
              {formatAxisTick(tick.value, metric)}
            </text>
          </g>
        ))}

        {/* Area & line path (for 2+ points) or single-point vertical guide */}
        {coords.length > 1 ? (
          <>
            <path d={areaD} fill="var(--accent)" fillOpacity={0.14} />
            <path d={lineD} fill="none" stroke="var(--accent)" strokeWidth={2} />
          </>
        ) : (
          <line
            x1={coords[0].x}
            x2={coords[0].x}
            y1={coords[0].y}
            y2={plotBottom}
            stroke="var(--accent)"
            strokeOpacity={0.35}
            strokeWidth={2}
            strokeDasharray="3 3"
          />
        )}

        {/* Hover vertical crosshair */}
        {hovered && (
          <line
            x1={hovered.x}
            x2={hovered.x}
            y1={padTop}
            y2={plotBottom}
            stroke="var(--border-control)"
            strokeWidth={1}
            strokeDasharray="3 3"
          />
        )}

        {/* Data points & error-bucket markers */}
        {coords.map((c, i) => {
          const hasErrors = c.errors > 0
          const isHovered = hoverIdx === i
          const hitWidth = coords.length === 1 ? plotW : Math.max(24, stepX)
          const hitX = coords.length === 1 ? padLeft : Math.max(padLeft, c.x - hitWidth / 2)
          return (
            <g key={i}>
              {hasErrors && (
                <rect
                  x={c.x - (isHovered ? 8 : 6)}
                  y={c.y - (isHovered ? 8 : 6)}
                  width={isHovered ? 16 : 12}
                  height={isHovered ? 16 : 12}
                  rx={isHovered ? 8 : 6}
                  fill="var(--danger)"
                  fillOpacity={0.2}
                  stroke="var(--danger)"
                  strokeWidth={1.5}
                />
              )}
              <circle
                cx={c.x}
                cy={c.y}
                r={isHovered ? 5 : coords.length === 1 ? 4.5 : 3}
                fill={hasErrors ? 'var(--danger)' : 'var(--accent)'}
                stroke="var(--surface)"
                strokeWidth={1.5}
              />
              <rect
                x={hitX}
                y={padTop}
                width={hitWidth}
                height={plotH}
                fill="transparent"
                onMouseEnter={() => setHoverIdx(i)}
              />
            </g>
          )
        })}

        {/* X-axis timestamp ticks */}
        {xTickIndices.map((idx, pos) => {
          const c = coords[idx]
          if (!c) return null
          const anchor =
            xTickIndices.length === 1
              ? 'middle'
              : pos === 0
                ? 'start'
                : pos === xTickIndices.length - 1
                  ? 'end'
                  : 'middle'
          return (
            <text
              key={idx}
              x={c.x}
              y={height - 6}
              textAnchor={anchor}
              fill="var(--muted)"
              fontSize={12}
              className="tabular-nums"
            >
              {formatXAxisLabel(c.label)}
            </text>
          )
        })}
      </svg>

      {hovered && (
        <div
          className="tui-card tabular-nums"
          style={{
            position: 'absolute',
            top: 8,
            left: tooltipOnLeft ? 64 : undefined,
            right: tooltipOnLeft ? undefined : 12,
            padding: '6px 10px',
            fontSize: 12,
            pointerEvents: 'none',
            boxShadow: 'var(--tui-shadow-md)',
          }}
        >
          <div style={{ color: 'var(--muted)' }}>{hovered.label}</div>
          <div style={{ fontWeight: 600 }}>
            {metric === 'bytes_processed' ? fmtBytes(hovered.val) : `${fmtNum(hovered.val)} records`}
          </div>
          {hovered.errors > 0 && (
            <div style={{ color: 'var(--danger)', fontWeight: 600 }}>{fmtNum(hovered.errors)} errors</div>
          )}
        </div>
      )}
    </div>
  )
}

const FreshnessTicker = memo(function FreshnessTicker({ dataUpdatedAt }: { dataUpdatedAt: number }) {
  const [nowTick, setNowTick] = useState(() => Date.now())

  useEffect(() => {
    if (!dataUpdatedAt) return
    const t = window.setInterval(() => setNowTick(Date.now()), 5000)
    return () => window.clearInterval(t)
  }, [dataUpdatedAt])

  const freshnessSec = dataUpdatedAt
    ? Math.max(0, Math.floor((nowTick - dataUpdatedAt) / 1000))
    : null

  return (
    <div
      className="tabular-nums"
      style={{ fontSize: 12, color: 'var(--muted)', marginTop: 2 }}
      data-testid="dash-freshness"
    >
      {freshnessSec !== null ? `Updated ${freshnessSec}s ago` : 'Loading metrics…'}
    </div>
  )
})

export function DashboardPage() {
  const [searchParams, setSearchParams] = useSearchParams()
  const { toast } = useToast()
  const { isStandby, standbyReason } = useClusterRole()
  const qc = useQueryClient()

  const initialPeriod = (PERIODS.includes(searchParams.get('period') as ChartPeriod)
    ? searchParams.get('period')
    : getDashPeriod()) as ChartPeriod
  const initialGran = (GRANULARITIES.includes(searchParams.get('granularity') as ChartGranularity)
    ? searchParams.get('granularity')
    : getDashGranularity()) as ChartGranularity

  const [period, setPeriod] = useState<ChartPeriod>(initialPeriod)
  const [granularity, setGranularity] = useState<ChartGranularity>(initialGran)
  const [metric, setMetric] = useState<ChartMetric>(() => getDashChartMetric())
  const [stopTarget, setStopTarget] = useState<string | null>(null)
  const [pendingByName, setPendingByName] = useState<Record<string, 'start' | 'stop' | 'run' | undefined>>({})

  const updateWindow = (nextPeriod: ChartPeriod, nextGran: ChartGranularity) => {
    setPeriod(nextPeriod)
    setGranularity(nextGran)
    safeSetItem(STORAGE_KEYS.DASH_PERIOD, nextPeriod)
    safeSetItem(STORAGE_KEYS.DASH_GRANULARITY, nextGran)
    const next = new URLSearchParams(searchParams)
    next.set('period', nextPeriod)
    next.set('granularity', nextGran)
    setSearchParams(next, { replace: true })
  }

  const updateMetric = (nextMetric: ChartMetric) => {
    setMetric(nextMetric)
    safeSetItem(STORAGE_KEYS.DASH_CHART_METRIC, nextMetric)
  }

  const statsQuery = useQuery({
    queryKey: queryKeys.stats({ period, granularity }),
    queryFn: () => api.stats.get({ period, granularity }),
    refetchInterval: () => getPollIntervalMs(),
  })

  const runsQuery = useQuery({
    queryKey: queryKeys.runs({ limit: 10 }),
    queryFn: () => api.runs.list({ limit: 10 }),
    refetchInterval: () => getPollIntervalMs(),
  })

  const pipelinesQuery = usePipelinesQuery(true)

  const dlqQuery = useQuery({
    queryKey: queryKeys.dlq({ limit: 500 }),
    queryFn: () => api.dlq.list({ limit: 500 }),
    refetchInterval: () => getPollIntervalMs(),
    retry: false,
  })
  const dlqCount = dlqQuery.data?.items?.length ?? 0

  const pipelineMetaByName = useMemo(() => {
    const map = new Map<string, { schedule_type?: string }>()
    for (const item of pipelinesQuery.data || []) {
      map.set(item.name, { schedule_type: item.schedule_type })
    }
    return map
  }, [pipelinesQuery.data])

  const stats = statsQuery.data

  const kpis: KpiItem[] = [
    {
      id: 'pipelines-total',
      label: 'Pipelines',
      value: fmtNum(stats?.pipelines_total),
      sub: `${fmtNum(stats?.pipelines_running)} running · ${fmtNum(stats?.pipelines_scheduled)} scheduled`,
    },
    {
      id: 'pipelines-error',
      label: 'Error Pipelines',
      value: fmtNum(stats?.pipelines_error),
      tone: (stats?.pipelines_error || 0) > 0 ? 'danger' : 'success',
    },
    {
      id: 'runs-today',
      label: 'Runs Today',
      value: fmtNum(stats?.runs_today),
      sub: `${fmtNum(stats?.runs_last_hour)} last hour`,
    },
    {
      id: 'records-15m',
      label: 'Records (15m)',
      value: fmtNum(stats?.records_out_last_15m),
      sub: `${fmtNum(stats?.records_in_last_15m)} in`,
    },
    {
      id: 'bytes-15m',
      label: 'Volume (15m)',
      value: fmtBytes((stats?.bytes_in_last_15m || 0) + (stats?.bytes_out_last_15m || 0)),
      sub: `${fmtBytes(stats?.bytes_in_last_15m)} in / ${fmtBytes(stats?.bytes_out_last_15m)} out`,
    },
    {
      id: 'errors-15m',
      label: 'Errors (15m)',
      value: fmtNum(stats?.errors_last_15m),
      tone: (stats?.errors_last_15m || 0) > 0 ? 'danger' : 'default',
    },
    {
      id: 'avg-duration',
      label: 'Avg Duration (1h)',
      value: fmtDurationSeconds(stats?.avg_duration_last_hour_s),
    },
  ]

  const runPipelineAction = async (name: string, action: 'start' | 'stop' | 'run') => {
    if (isStandby) {
      toast(standbyReason, 'warning')
      return
    }
    setPendingByName((prev) => ({ ...prev, [name]: action }))
    try {
      if (action === 'start') await api.pipelines.start(name)
      else if (action === 'stop') await api.pipelines.stop(name)
      else await api.pipelines.run(name)
      toast(`Pipeline "${name}" ${action} requested`, 'success')
      await Promise.all([
        qc.invalidateQueries({ queryKey: queryKeys.pipelines }),
        qc.invalidateQueries({ queryKey: ['runs'] }),
        qc.invalidateQueries({ queryKey: ['stats'] }),
      ])
    } catch (err) {
      toast(err instanceof Error ? err.message : `Failed to ${action} ${name}`, 'error')
    } finally {
      setPendingByName((prev) => {
        const next = { ...prev }
        delete next[name]
        return next
      })
    }
  }

  const refreshAll = () => {
    void statsQuery.refetch()
    void runsQuery.refetch()
    void pipelinesQuery.refetch()
  }

  const pipelineRows = stats?.per_pipeline ?? (pipelinesQuery.data || []).map((p) => ({
    name: p.name,
    status: p.status,
    runs_last_hour: 0,
    records_in: 0,
    records_out: 0,
    errors: 0,
  }))

  const chartSeries = stats?.chart?.points ?? stats?.sparkline ?? stats?.series ?? []
  const loadingPipelines = (statsQuery.isLoading && pipelinesQuery.isLoading) && pipelineRows.length === 0
  const loadingRuns = runsQuery.isLoading && (runsQuery.data || []).length === 0

  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 20 }}>
      <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 12, flexWrap: 'wrap' }}>
        <div>
          <h1 style={{ margin: 0, fontSize: 22, fontWeight: 700 }}>Dashboard</h1>
          <FreshnessTicker dataUpdatedAt={statsQuery.dataUpdatedAt} />
        </div>
        <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
          <Link
            to="/cluster?section=dlq"
            className="tui-btn"
            data-testid="dash-dlq-link"
          >
            <Inbox size={14} aria-hidden="true" />
            DLQ
            {dlqCount > 0 && (
              <span
                className="tabular-nums"
                data-testid="dash-dlq-badge"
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
                {fmtNum(dlqCount)}
              </span>
            )}
          </Link>
          <button type="button" className="tui-btn" onClick={refreshAll}>
            <RefreshCw size={14} aria-hidden="true" />
            Refresh
          </button>
          <RbacGuard minRole="admin">
            <Link to="/create?return=dashboard" className="tui-btn tui-btn-primary">
              <Plus size={14} aria-hidden="true" />
              New Pipeline
            </Link>
          </RbacGuard>
        </div>
      </div>

      <KpiGrid items={kpis} loading={statsQuery.isLoading && !stats} skeletonCount={7} />

      <section className="tui-card" style={{ padding: 16 }}>
        <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 12, flexWrap: 'wrap', marginBottom: 12 }}>
          <h2 style={{ margin: 0, fontSize: 15, fontWeight: 600 }}>Throughput</h2>
          <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
            <div className="tui-segmented" role="group" aria-label="Chart metric">
              <button
                type="button"
                aria-pressed={metric === 'bytes_processed'}
                className={`tui-segmented-btn ${metric === 'bytes_processed' ? 'is-active' : ''}`}
                onClick={() => updateMetric('bytes_processed')}
              >
                Bytes
              </button>
              <button
                type="button"
                aria-pressed={metric === 'records_out'}
                className={`tui-segmented-btn ${metric === 'records_out' ? 'is-active' : ''}`}
                onClick={() => updateMetric('records_out')}
              >
                Records Out
              </button>
            </div>
            <label style={{ display: 'inline-flex', alignItems: 'center', gap: 4, fontSize: 12, color: 'var(--muted)' }}>
              Period
              <select
                className="tui-select"
                style={{ minHeight: 30, padding: '2px 8px' }}
                value={period}
                onChange={(e) => updateWindow(e.target.value as ChartPeriod, granularity)}
              >
                {PERIODS.map((p) => (
                  <option key={p} value={p}>{p}</option>
                ))}
              </select>
            </label>
            <label style={{ display: 'inline-flex', alignItems: 'center', gap: 4, fontSize: 12, color: 'var(--muted)' }}>
              Bucket
              <select
                className="tui-select"
                style={{ minHeight: 30, padding: '2px 8px' }}
                value={granularity}
                onChange={(e) => updateWindow(period, e.target.value as ChartGranularity)}
              >
                {GRANULARITIES.map((g) => (
                  <option key={g} value={g}>{g}</option>
                ))}
              </select>
            </label>
          </div>
        </div>
        <ThroughputChart series={chartSeries} metric={metric} loading={statsQuery.isLoading && !stats} />
      </section>

      <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(min(100%, 420px), 1fr))', gap: 16 }}>
        <section className="tui-card tui-table-scroll" style={{ padding: 16 }}>
          <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', marginBottom: 12 }}>
            <h2 style={{ margin: 0, fontSize: 15, fontWeight: 600 }}>Pipelines</h2>
            <Link to="/pipelines" style={{ fontSize: 12, color: 'var(--accent)', textDecoration: 'none' }}>
              Manage all →
            </Link>
          </div>
          <table className="tui-table" aria-label="Pipelines summary">
            <thead>
              <tr>
                <th>Pipeline</th>
                <th>Status</th>
                <th style={{ textAlign: 'right' }}>Runs (1h)</th>
                <th style={{ textAlign: 'right' }}>In / Out</th>
                <th style={{ textAlign: 'right' }}>Errors</th>
                <th style={{ textAlign: 'right' }}>Actions</th>
              </tr>
            </thead>
            <tbody>
              {loadingPipelines ? (
                Array.from({ length: 4 }).map((_, idx) => (
                  <tr key={`pipe-sk-${idx}`}>
                    {Array.from({ length: 6 }).map((__, cIdx) => (
                      <td key={cIdx}>
                        <span className="tui-skeleton" style={{ height: 14, width: cIdx === 0 ? '70%' : '50%', marginLeft: cIdx >= 2 ? 'auto' : undefined }} />
                      </td>
                    ))}
                  </tr>
                ))
              ) : pipelineRows.length === 0 ? (
                <tr>
                  <td colSpan={6} style={{ textAlign: 'center', color: 'var(--muted)' }}>
                    No pipelines registered.
                  </td>
                </tr>
              ) : (
                pipelineRows.map((p) => (
                  <tr key={p.name}>
                    <td>
                      <Link
                        to={`/pipelines/${encodeURIComponent(p.name)}`}
                        style={{ color: 'var(--text)', fontWeight: 600, textDecoration: 'none' }}
                      >
                        {p.name}
                      </Link>
                    </td>
                    <td>
                      <StatusBadge status={p.status} />
                    </td>
                    <td className="tabular-nums" style={{ textAlign: 'right' }}>{fmtNum(p.runs_last_hour)}</td>
                    <td className="tabular-nums" style={{ textAlign: 'right' }}>
                      {fmtNum(p.records_in)} / {fmtNum(p.records_out)}
                    </td>
                    <td
                      className="tabular-nums"
                      style={{ textAlign: 'right', color: p.errors > 0 ? 'var(--danger)' : 'var(--muted)' }}
                    >
                      {fmtNum(p.errors)}
                    </td>
                    <td style={{ textAlign: 'right' }}>
                      <RbacGuard minRole="operator" pipeline={p.name}>
                        {(() => {
                          const rowBusy = Boolean(pendingByName[p.name])
                          const meta = pipelineMetaByName.get(p.name)
                          const isStream = meta?.schedule_type === 'stream'
                          const isManual = meta?.schedule_type === 'manual'
                          const isActive = p.status === 'running' || p.status === 'scheduled'
                          const isTransition = p.status === 'stopping' || p.status === 'draining'
                          const runNowDisabled =
                            isStandby || rowBusy || isTransition || p.status === 'running' || p.status === 'queued' || isStream
                          return (
                            <div style={{ display: 'inline-flex', gap: 4 }}>
                              {isActive ? (
                                <button
                                  type="button"
                                  className="tui-btn tui-btn-sm"
                                  aria-label={`Stop ${p.name}`}
                                  title={isStandby ? standbyReason : `Stop ${p.name}`}
                                  disabled={isStandby || rowBusy || isTransition}
                                  onClick={() => setStopTarget(p.name)}
                                >
                                  <Square size={14} aria-hidden="true" />
                                </button>
                              ) : !isManual ? (
                                <button
                                  type="button"
                                  className="tui-btn tui-btn-sm"
                                  aria-label={`Start ${p.name}`}
                                  title={isStandby ? standbyReason : `Start ${p.name}`}
                                  disabled={isStandby || rowBusy || isTransition}
                                  onClick={() => void runPipelineAction(p.name, 'start')}
                                >
                                  <Play size={14} aria-hidden="true" />
                                </button>
                              ) : null}
                              {!isStream && (
                                <button
                                  type="button"
                                  className="tui-btn tui-btn-sm"
                                  aria-label={`Run ${p.name} now`}
                                  title={isStandby ? standbyReason : `Run ${p.name} now`}
                                  disabled={runNowDisabled}
                                  onClick={() => void runPipelineAction(p.name, 'run')}
                                >
                                  <Zap size={14} aria-hidden="true" />
                                </button>
                              )}
                            </div>
                          )
                        })()}
                      </RbacGuard>
                    </td>
                  </tr>
                ))
              )}
            </tbody>
          </table>
        </section>

        <section className="tui-card tui-table-scroll" style={{ padding: 16 }}>
          <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', marginBottom: 12 }}>
            <h2 style={{ margin: 0, fontSize: 15, fontWeight: 600 }}>Recent Runs</h2>
            <Link to="/runs" style={{ fontSize: 12, color: 'var(--accent)', textDecoration: 'none' }}>
              View all →
            </Link>
          </div>
          <table className="tui-table" aria-label="Recent runs">
            <thead>
              <tr>
                <th>Run</th>
                <th>Pipeline</th>
                <th>Outcome</th>
                <th style={{ textAlign: 'right' }}>Records</th>
                <th style={{ textAlign: 'right' }}>Duration</th>
              </tr>
            </thead>
            <tbody>
              {loadingRuns ? (
                Array.from({ length: 4 }).map((_, idx) => (
                  <tr key={`run-sk-${idx}`}>
                    {Array.from({ length: 5 }).map((__, cIdx) => (
                      <td key={cIdx}>
                        <span className="tui-skeleton" style={{ height: 14, width: cIdx === 0 ? '60%' : '55%', marginLeft: cIdx >= 3 ? 'auto' : undefined }} />
                      </td>
                    ))}
                  </tr>
                ))
              ) : (runsQuery.data || []).length === 0 ? (
                <tr>
                  <td colSpan={5} style={{ textAlign: 'center', color: 'var(--muted)' }}>
                    No recent runs.
                  </td>
                </tr>
              ) : (
                (runsQuery.data || []).map((r) => (
                  <tr key={r.run_id}>
                    <td>
                      <Link
                        to={`/runs/${encodeURIComponent(r.run_id)}`}
                        className="mono"
                        title={r.run_id}
                        style={{ color: 'var(--accent)', textDecoration: 'none', fontSize: 12 }}
                      >
                        {r.run_id.slice(0, 8)}
                      </Link>
                    </td>
                    <td>{r.pipeline}</td>
                    <td>
                      <StatusBadge status={r.outcome || r.status} />
                    </td>
                    <td className="tabular-nums" style={{ textAlign: 'right' }}>
                      {fmtNum(r.records_in)} → {fmtNum(r.records_out)}
                    </td>
                    <td className="tabular-nums" style={{ textAlign: 'right', color: 'var(--muted)' }}>
                      {fmtDuration(r.started_at, r.finished_at)} · {fmtRelTime(r.started_at)}
                    </td>
                  </tr>
                ))
              )}
            </tbody>
          </table>
        </section>
      </div>

      <ConfirmDialog
        open={stopTarget !== null}
        onOpenChange={(open) => { if (!open) setStopTarget(null) }}
        title={`Stop pipeline "${stopTarget || ''}"?`}
        description="Stopping this pipeline halts active polling or streaming runs."
        confirmLabel="Stop Pipeline"
        danger
        onConfirm={async () => {
          if (!stopTarget) return
          const name = stopTarget
          setStopTarget(null)
          await runPipelineAction(name, 'stop')
        }}
      />
    </div>
  )
}
