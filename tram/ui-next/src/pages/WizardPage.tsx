import { useRequestWait } from '../lib/useRequestWait'
import {
  AlertTriangle,
  ArrowLeft,
  ArrowRight,
  ChevronDown,
  ChevronRight,
  Code2,
  PlayCircle,
  Plug,
  Plus,
  RefreshCw,
  Save,
  Sparkles,
  Trash2,
} from 'lucide-react'
import { useQueryClient } from '@tanstack/react-query'
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react'
import { Link, useNavigate, useSearchParams } from 'react-router-dom'
import { api } from '../api/client'
import { queryKeys } from '../api/queries'
import type {
  AiStatusResponse,
  ConfigSchemaField,
  ConfigSchemaModel,
  ConfigSchemaResponse,
  DryRunResult,
  PipelineTemplate,
  PluginsResponse,
} from '../api/types'
import { useAuth } from '../context/AuthContext'
import { useClusterRole } from '../context/ClusterRoleContext'
import { useToast } from '../context/ToastContext'
import {
  buildWizardYaml,
  extractYamlPipelineName,
  type WizardFormState,
  type WizardSinkState,
} from '../lib/yamlQuote'

const WIZARD_PREFILL_KEY = 'tram_wizard_prefill'
const DEFAULT_SCHEMA_POLL_MS = 60_000

declare global {
  interface Window {
    __TRAM_TEST_SCHEMA_POLL_MS__?: number
  }
}

function getSchemaPollMs(): number {
  const testMs = Number(window.__TRAM_TEST_SCHEMA_POLL_MS__)
  return Number.isInteger(testMs) && testMs > 0 ? testMs : DEFAULT_SCHEMA_POLL_MS
}

const EMPTY_SCHEMA: ConfigSchemaResponse = {
  sources: {},
  sinks: {},
  serializers: {},
  transforms: {},
  schema_version: null,
}

const EMPTY_PLUGINS: PluginsResponse = {
  sources: [],
  sinks: [],
  serializers: [],
  transforms: [],
}

function defaultState(): WizardFormState {
  return {
    name: '',
    description: '',
    scheduleType: 'interval',
    intervalSeconds: 300,
    cronExpr: '',
    onError: 'continue',
    serializer: 'json',
    serializerOut: '',
    source: { type: '', fields: {}, extraYaml: '' },
    transforms: [],
    sinks: [],
  }
}

function labelize(name: string): string {
  return String(name || '')
    .split('_')
    .filter(Boolean)
    .map((p) => p.charAt(0).toUpperCase() + p.slice(1))
    .join(' ')
}

function valueForInput(field: ConfigSchemaField, value: unknown): string {
  if (value === null || value === undefined) {
    if (field.default === null || field.default === undefined) {
      return field.kind === 'boolean' ? 'false' : ''
    }
    if (Array.isArray(field.default)) return field.default.join('\n')
    if (typeof field.default === 'object') {
      return Object.entries(field.default as Record<string, unknown>)
        .map(([k, v]) => `${k}: ${v}`)
        .join('\n')
    }
    return String(field.default)
  }
  if (Array.isArray(value)) return value.join('\n')
  if (typeof value === 'object') {
    return Object.entries(value as Record<string, unknown>)
      .map(([k, v]) => `${k}: ${v}`)
      .join('\n')
  }
  return String(value)
}

function parseFieldValue(field: ConfigSchemaField, raw: string): unknown {
  const value = String(raw ?? '').trim()
  if (!value) return undefined
  if (field.kind === 'boolean') return value === 'true'
  if (field.kind === 'integer') return Number.parseInt(value, 10)
  if (field.kind === 'number') return Number(value)
  if (field.kind === 'list') {
    return value
      .split('\n')
      .flatMap((line) => line.split(','))
      .map((item) => item.trim())
      .filter(Boolean)
  }
  if (field.kind === 'map') {
    const result: Record<string, string> = {}
    for (const line of value.split('\n')) {
      const idx = line.indexOf(':')
      if (idx < 0) continue
      const key = line.slice(0, idx).trim()
      const itemVal = line.slice(idx + 1).trim()
      if (key) result[key] = itemVal
    }
    return Object.keys(result).length ? result : undefined
  }
  return value
}

function extractTemplateBasics(yaml: string): Partial<WizardFormState> {
  const out: Partial<WizardFormState> & {
    source: { type: string; fields: Record<string, unknown>; extraYaml: string }
    sinks: WizardSinkState[]
  } = {
    source: { type: '', fields: {}, extraYaml: '' },
    sinks: [],
  }
  const lines = String(yaml || '').split('\n')
  const scalar = (raw: string) => {
    const v = String(raw).trim()
    if ((v.startsWith('"') && v.endsWith('"')) || (v.startsWith("'") && v.endsWith("'"))) {
      return v.slice(1, -1)
    }
    return v
  }

  let section: string | null = null
  let sink: WizardSinkState | null = null

  for (const line of lines) {
    if (!line.trim() || line.trim().startsWith('#')) continue
    const indent = line.length - line.trimStart().length
    const m = line.match(/^(\s*)([A-Za-z0-9_]+):\s*(.*)$/)
    if (!m) continue
    const [, , key, restRaw] = m
    const rest = restRaw.split('#')[0].trim()

    if (indent === 0) {
      section = key
      if (key === 'sinks') out.sinks = []
      if (key === 'source') out.source = { type: '', fields: {}, extraYaml: '' }
      sink = null
      if (key === 'name' && rest) out.name = scalar(rest)
      if (key === 'description' && rest) out.description = scalar(rest)
      if (key === 'on_error' && rest) out.onError = scalar(rest)
      continue
    }

    if (section === 'schedule' && indent === 2) {
      if (key === 'type' && rest) out.scheduleType = scalar(rest)
      if (key === 'interval_seconds' && rest) out.intervalSeconds = Number(scalar(rest)) || 300
      if (key === 'cron' && rest) out.cronExpr = scalar(rest)
    } else if (section === 'source' && indent === 2) {
      if (key === 'type' && rest) {
        out.source.type = scalar(rest)
        continue
      }
      if (rest) out.source.fields[key] = scalar(rest)
    } else if (section === 'sinks') {
      if (line.trim().startsWith('- ')) {
        const item = line.trim().slice(2)
        const tm = item.match(/^type:\s*(.*)$/)
        sink = {
          type: tm ? scalar(tm[1]) : '',
          fields: {},
          serializer_out: '',
          condition: '',
          extraYaml: '',
        }
        out.sinks.push(sink)
        continue
      }
      if (!sink) continue
      if (key === 'type' && rest) sink.type = scalar(rest)
      else if (key === 'condition' && rest) sink.condition = scalar(rest)
      else if (key === 'serializer_out') continue
      else if (rest) sink.fields[key] = scalar(rest)
    } else if (section === 'serializer_in' && indent === 2 && key === 'type' && rest) {
      out.serializer = scalar(rest)
    } else if (section === 'serializer_out' && indent === 2 && key === 'type' && rest) {
      out.serializerOut = scalar(rest)
    }
  }

  if (!out.sinks.length) {
    out.sinks = [{ type: '', fields: {}, serializer_out: '', condition: '', extraYaml: '' }]
  }
  return out
}

interface SchemaFieldGroupProps {
  prefix: string
  connectorType: string
  model?: ConfigSchemaModel | null
  values: Record<string, string>
  extraYaml: string
  invalidFields: Set<string>
  onFieldChange: (fieldName: string, rawVal: string) => void
  onExtraYamlChange: (nextYaml: string) => void
}

function SchemaFieldGroup({
  prefix,
  connectorType,
  model,
  values,
  extraYaml,
  invalidFields,
  onFieldChange,
  onExtraYamlChange,
}: SchemaFieldGroupProps) {
  const [advancedOpen, setAdvancedOpen] = useState(false)

  useEffect(() => {
    setAdvancedOpen(false)
  }, [connectorType])

  const fields = Array.isArray(model?.fields) ? model.fields : []
  const supported = fields.filter((f) => f.kind !== 'complex')
  const omitted = fields.filter((f) => f.kind === 'complex')
  const required = supported.filter((f) => f.required)
  const optional = supported.filter((f) => !f.required)

  const renderField = (field: ConfigSchemaField) => {
    const id = `${prefix}-${connectorType}-${field.name}`
    const strVal = values[field.name] ?? valueForInput(field, undefined)
    const isInvalid = invalidFields.has(field.name)
    const defaultHint =
      field.default !== null && field.default !== undefined && field.default !== ''
        ? ` · default ${String(field.default)}`
        : ''
    const isFullWidth = field.kind === 'list' || field.kind === 'map' || field.multiline

    return (
      <div key={field.name} style={{ gridColumn: isFullWidth ? '1 / -1' : undefined }}>
        <label
          htmlFor={id}
          style={{ display: 'block', fontSize: 12, fontWeight: 600, color: 'var(--text)', marginBottom: 4 }}
        >
          {labelize(field.name)}
          {field.required ? (
            <span style={{ color: 'var(--danger)', marginLeft: 4 }} aria-hidden="true">
              *
            </span>
          ) : null}
        </label>

        {field.kind === 'select' ? (
          <select
            id={id}
            className={`tui-select${isInvalid ? ' is-invalid' : ''}`}
            style={{
              width: '100%',
              borderColor: isInvalid ? 'var(--danger)' : undefined,
            }}
            data-field-name={field.name}
            data-field-kind={field.kind}
            aria-invalid={isInvalid || undefined}
            value={strVal}
            onChange={(e) => onFieldChange(field.name, e.target.value)}
          >
            {(field.choices || []).map((c) => (
              <option key={c} value={c}>
                {c}
              </option>
            ))}
          </select>
        ) : field.kind === 'boolean' ? (
          <select
            id={id}
            className={`tui-select${isInvalid ? ' is-invalid' : ''}`}
            style={{ width: '100%' }}
            data-field-name={field.name}
            data-field-kind={field.kind}
            value={strVal === 'true' ? 'true' : 'false'}
            onChange={(e) => onFieldChange(field.name, e.target.value)}
          >
            <option value="true">true</option>
            <option value="false">false</option>
          </select>
        ) : isFullWidth ? (
          <textarea
            id={id}
            rows={3}
            className={`tui-textarea${isInvalid ? ' is-invalid' : ''}`}
            style={{
              width: '100%',
              borderColor: isInvalid ? 'var(--danger)' : undefined,
            }}
            data-field-name={field.name}
            data-field-kind={field.kind}
            aria-invalid={isInvalid || undefined}
            placeholder={
              field.kind === 'map'
                ? 'key: value'
                : field.kind === 'list'
                  ? 'one item per line or comma-separated'
                  : ''
            }
            value={strVal}
            onChange={(e) => onFieldChange(field.name, e.target.value)}
          />
        ) : (
          <input
            id={id}
            type={
              field.secret
                ? 'password'
                : field.kind === 'integer' || field.kind === 'number'
                  ? 'number'
                  : 'text'
            }
            autoComplete={field.secret ? 'new-password' : undefined}
            className={`tui-input${isInvalid ? ' is-invalid' : ''}`}
            style={{
              width: '100%',
              borderColor: isInvalid ? 'var(--danger)' : undefined,
            }}
            data-field-name={field.name}
            data-field-kind={field.kind}
            aria-invalid={isInvalid || undefined}
            value={strVal}
            onChange={(e) => onFieldChange(field.name, e.target.value)}
          />
        )}

        <div style={{ fontSize: 12, color: 'var(--muted)', marginTop: 3 }}>
          {field.type}
          {defaultHint}
        </div>
      </div>
    )
  }

  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 14 }}>
      {!model || !supported.length ? (
        <div
          style={{
            padding: 10,
            borderRadius: 'var(--tui-radius-sm)',
            backgroundColor: 'var(--bg-2)',
            color: 'var(--muted)',
            fontSize: 13,
          }}
        >
          {model
            ? 'No simple fields available here. Use the advanced YAML patch below or continue in the editor.'
            : `Schema unavailable for ${connectorType}. Use the YAML editor for this connector.`}
        </div>
      ) : (
        <>
          {required.length > 0 ? (
            <div>
              <div style={{ fontSize: 12, fontWeight: 700, color: 'var(--muted)', textTransform: 'uppercase', marginBottom: 8 }}>
                Required
              </div>
              <div
                style={{
                  display: 'grid',
                  gridTemplateColumns: 'repeat(auto-fill, minmax(240px, 1fr))',
                  gap: 12,
                }}
              >
                {required.map(renderField)}
              </div>
            </div>
          ) : null}

          {optional.length > 0 ? (
            <div>
              <button
                type="button"
                className="tui-btn tui-btn-ghost tui-btn-sm"
                data-advanced-toggle="true"
                aria-expanded={advancedOpen}
                onClick={() => setAdvancedOpen((prev) => !prev)}
                style={{ paddingLeft: 4 }}
              >
                {advancedOpen ? <ChevronDown size={14} /> : <ChevronRight size={14} />}
                <span>
                  {advancedOpen ? 'Hide' : 'Show'} {optional.length} optional field
                  {optional.length === 1 ? '' : 's'}
                </span>
              </button>

              <div
                data-advanced-fields="true"
                className={advancedOpen ? 'open' : ''}
                style={{
                  display: advancedOpen ? 'grid' : 'none',
                  gridTemplateColumns: 'repeat(auto-fill, minmax(240px, 1fr))',
                  gap: 12,
                  marginTop: 10,
                  padding: 12,
                  borderRadius: 'var(--tui-radius-sm)',
                  backgroundColor: 'var(--bg-2)',
                  border: '1px solid var(--border)',
                }}
              >
                {optional.map(renderField)}
              </div>
            </div>
          ) : null}
        </>
      )}

      {omitted.length > 0 ? (
        <div
          data-testid={`${prefix}-omitted-note`}
          style={{
            padding: '8px 12px',
            borderRadius: 'var(--tui-radius-sm)',
            backgroundColor: 'var(--bg-2)',
            border: '1px solid var(--border)',
            color: 'var(--muted)',
            fontSize: 12,
          }}
        >
          Advanced fields omitted from the wizard: {omitted.map((f) => f.name).join(', ')}. Use the YAML patch below or continue in the editor.
        </div>
      ) : null}

      <div>
        <label
          style={{ display: 'block', fontSize: 12, fontWeight: 600, color: 'var(--text)', marginBottom: 4 }}
        >
          Advanced YAML Patch <span style={{ color: 'var(--muted)', fontWeight: 400 }}>(optional)</span>
        </label>
        <textarea
          rows={3}
          className="tui-textarea mono"
          style={{ width: '100%' }}
          data-extra-yaml="true"
          placeholder={'Add nested or unsupported fields here, relative to this block.\nExample:\nsubscriptions:\n  - path: /interfaces/interface/state'}
          value={extraYaml}
          onChange={(e) => onExtraYamlChange(e.target.value)}
        />
        <div style={{ fontSize: 12, color: 'var(--muted)', marginTop: 3 }}>
          Inserted under the current {connectorType} section with indentation preserved.
        </div>
      </div>
    </div>
  )
}

interface SinkDraft {
  id: string
  type: string
  rawFields: Record<string, string>
  serializer_out: string
  condition: string
  extraYaml: string
  testResult?: { text: string; tone: 'info' | 'success' | 'error' } | null
}

const STEP_LABELS = ['Basics', 'Source', 'Sinks', 'Schedule', 'Review'] as const

export function WizardPage() {
  const navigate = useNavigate()
  const [searchParams] = useSearchParams()
  const qc = useQueryClient()
  const { toast } = useToast()
  const { hasRole } = useAuth()
  const { isStandby, standbyReason } = useClusterRole()

  const returnParam = searchParams.get('return') || 'pipelines'
  const templateParam = searchParams.get('template') || ''
  const returnTo = ['dashboard', 'pipelines', 'detail'].includes(returnParam) ? returnParam : 'pipelines'

  const [step, setStep] = useState(1)
  const [plugins, setPlugins] = useState<PluginsResponse>(EMPTY_PLUGINS)
  const [schema, setSchema] = useState<ConfigSchemaResponse>(EMPTY_SCHEMA)
  const [templates, setTemplates] = useState<PipelineTemplate[]>([])
  const [selectedTemplate, setSelectedTemplate] = useState('')
  const [aiStatus, setAiStatus] = useState<AiStatusResponse>({ enabled: false })
  const [aiPrompt, setAiPrompt] = useState('')
  const [aiGenerating, setAiGenerating] = useState(false)
  const aiWait = useRequestWait()

  // Stale-schema guard
  const schemaVersionRef = useRef<string | null>(null)
  const [schemaStale, setSchemaStale] = useState(false)
  const schemaStaleRef = useRef(false)
  const unmountedRef = useRef(false)
  const pollTimerRef = useRef<number | null>(null)

  // Form state
  const [name, setName] = useState('')
  const [description, setDescription] = useState('')
  const [sourceType, setSourceType] = useState('')
  const [sourceRawFields, setSourceRawFields] = useState<Record<string, string>>({})
  const [sourceExtraYaml, setSourceExtraYaml] = useState('')
  const [sourceTestResult, setSourceTestResult] = useState<{ text: string; tone: 'info' | 'success' | 'error' } | null>(null)
  const [serializer, setSerializer] = useState('json')
  const [serializerOut, setSerializerOut] = useState('')
  const [sinks, setSinks] = useState<SinkDraft[]>([])
  const [scheduleType, setScheduleType] = useState('interval')
  const [intervalVal, setIntervalVal] = useState(5)
  const [intervalUnit, setIntervalUnit] = useState(60)
  const [cronExpr, setCronExpr] = useState('')
  const [onError, setOnError] = useState('continue')

  // Validation & review
  const [invalidSourceFields, setInvalidSourceFields] = useState<Set<string>>(() => new Set())
  const [invalidSinkFields, setInvalidSinkFields] = useState<Record<string, Set<string>>>({})
  const [reviewYaml, setReviewYaml] = useState('')
  const aiFormFingerprintRef = useRef<string | null>(null)
  const [dryRunResult, setDryRunResult] = useState<DryRunResult | null>(null)
  const [dryRunning, setDryRunning] = useState(false)
  const [saving, setSaving] = useState(false)

  const sinkCounterRef = useRef(1)
  const makeSinkId = () => `sink-${sinkCounterRef.current++}`

  const stopSchemaPoll = useCallback(() => {
    if (pollTimerRef.current !== null) {
      window.clearInterval(pollTimerRef.current)
      pollTimerRef.current = null
    }
  }, [])

  const checkSchemaFreshness = useCallback(async (): Promise<boolean> => {
    if (schemaStaleRef.current) return false
    try {
      const fresh = await api.configSchema.get()
      if (unmountedRef.current) return false
      const freshVersion = fresh?.schema_version || null
      if (
        schemaVersionRef.current !== null &&
        freshVersion !== null &&
        freshVersion !== schemaVersionRef.current
      ) {
        schemaStaleRef.current = true
        setSchemaStale(true)
        stopSchemaPoll()
        return false
      }
    } catch {
      /* offline banner covers daemon unreachable */
    }
    return true
  }, [stopSchemaPoll])

  const startSchemaPoll = useCallback(() => {
    if (unmountedRef.current) return
    stopSchemaPoll()
    if (schemaVersionRef.current === null) return
    pollTimerRef.current = window.setInterval(() => {
      void checkSchemaFreshness()
    }, getSchemaPollMs())
  }, [checkSchemaFreshness, stopSchemaPoll])

  const applySeededTemplate = useCallback(
    (tpl: PipelineTemplate, loadedSchema: ConfigSchemaResponse) => {
      const seeded = extractTemplateBasics(tpl.yaml)
      const def = defaultState()
      const merged = { ...def, ...seeded }
      setName(merged.name || '')
      setDescription(merged.description || '')
      setScheduleType(merged.scheduleType || 'interval')
      const mins = Math.max(1, Math.round((merged.intervalSeconds || 300) / 60))
      setIntervalVal(mins)
      setIntervalUnit(60)
      setCronExpr(merged.cronExpr || '')
      setOnError(merged.onError || 'continue')
      setSerializer(merged.serializer || 'json')
      setSerializerOut(merged.serializerOut || '')

      const srcType = merged.source?.type || ''
      setSourceType(srcType)
      const srcModel = loadedSchema.sources[srcType]
      const srcRaw: Record<string, string> = {}
      for (const f of srcModel?.fields || []) {
        srcRaw[f.name] = valueForInput(f, merged.source?.fields?.[f.name])
      }
      for (const [k, v] of Object.entries(merged.source?.fields || {})) {
        if (!(k in srcRaw)) srcRaw[k] = String(v)
      }
      setSourceRawFields(srcRaw)
      setSourceExtraYaml(merged.source?.extraYaml || '')

      const mappedSinks: SinkDraft[] = (merged.sinks || []).map((sk) => {
        const skModel = loadedSchema.sinks[sk.type]
        const raw: Record<string, string> = {}
        for (const f of skModel?.fields || []) {
          raw[f.name] = valueForInput(f, sk.fields?.[f.name])
        }
        for (const [k, v] of Object.entries(sk.fields || {})) {
          if (!(k in raw)) raw[k] = String(v)
        }
        return {
          id: makeSinkId(),
          type: sk.type,
          rawFields: raw,
          serializer_out: sk.serializer_out || '',
          condition: sk.condition || '',
          extraYaml: sk.extraYaml || '',
        }
      })
      setSinks(mappedSinks)
      toast(`Template '${tpl.name}' loaded — review each step before saving`, 'info')
    },
    [toast],
  )

  useEffect(() => {
    unmountedRef.current = false
    let active = true

    const boot = async () => {
      const [loadedPlugins, loadedSchema, loadedAi, loadedTemplates] = await Promise.all([
        api.plugins().catch(() => EMPTY_PLUGINS),
        api.configSchema.get().catch(() => null),
        api.ai.status().catch(() => ({ enabled: false })),
        api.templates.list().catch(() => [] as PipelineTemplate[]),
      ])

      if (!active || unmountedRef.current) return

      setPlugins(loadedPlugins || EMPTY_PLUGINS)
      const effectiveSchema = loadedSchema || EMPTY_SCHEMA
      setSchema(effectiveSchema)
      schemaVersionRef.current = effectiveSchema.schema_version || null
      setAiStatus(loadedAi || { enabled: false })
      const tplList = Array.isArray(loadedTemplates) ? loadedTemplates : []
      setTemplates(tplList)

      if (templateParam) {
        const match = tplList.find((t) => t.name === templateParam)
        if (match?.yaml) {
          setSelectedTemplate(match.name)
          applySeededTemplate(match, effectiveSchema)
        } else {
          toast(`Template '${templateParam}' not found — starting blank`, 'warning')
        }
      }

      if (!unmountedRef.current) {
        startSchemaPoll()
      }
    }

    void boot()

    return () => {
      active = false
      unmountedRef.current = true
      stopSchemaPoll()
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [templateParam])

  const availableTypeOptions = useCallback(
    (category: 'sources' | 'sinks' | 'serializers' | 'transforms'): string[] => {
      const pluginItems = Array.isArray(plugins[category]) ? plugins[category] : []
      const schemaItems = Object.keys(schema[category] || {})
      if (!pluginItems.length) return [...schemaItems].sort()
      return pluginItems.filter((item) => schemaItems.includes(item)).sort()
    },
    [plugins, schema],
  )

  const sourceOptions = useMemo(() => availableTypeOptions('sources'), [availableTypeOptions])
  const sinkOptions = useMemo(() => availableTypeOptions('sinks'), [availableTypeOptions])
  const serializerOptions = useMemo(() => availableTypeOptions('serializers'), [availableTypeOptions])

  const collectParsedFields = useCallback(
    (rawFields: Record<string, string>, model?: ConfigSchemaModel | null): Record<string, unknown> => {
      const fields = Array.isArray(model?.fields) ? model.fields : []
      const collected: Record<string, unknown> = {}
      for (const field of fields.filter((f) => f.kind !== 'complex')) {
        const raw = rawFields[field.name] ?? valueForInput(field, undefined)
        const parsed = parseFieldValue(field, raw)
        if (
          parsed !== undefined &&
          parsed !== null &&
          !(Array.isArray(parsed) && parsed.length === 0) &&
          !(typeof parsed === 'string' && parsed === '')
        ) {
          collected[field.name] = parsed
        }
      }
      return collected
    },
    [],
  )

  const buildCurrentState = useCallback((): WizardFormState => {
    const srcModel = schema.sources[sourceType]
    return {
      name: name.trim(),
      description: description.trim(),
      scheduleType,
      intervalSeconds: Math.max(1, intervalVal) * Math.max(1, intervalUnit),
      cronExpr: cronExpr.trim(),
      onError,
      serializer,
      serializerOut,
      source: {
        type: sourceType,
        fields: collectParsedFields(sourceRawFields, srcModel),
        extraYaml: sourceExtraYaml,
      },
      transforms: [],
      sinks: sinks.map((sk) => ({
        type: sk.type,
        fields: collectParsedFields(sk.rawFields, schema.sinks[sk.type]),
        serializer_out: sk.serializer_out,
        condition: sk.condition.trim(),
        extraYaml: sk.extraYaml,
      })),
    }
  }, [
    collectParsedFields,
    cronExpr,
    description,
    intervalUnit,
    intervalVal,
    name,
    onError,
    scheduleType,
    schema.sinks,
    schema.sources,
    serializer,
    serializerOut,
    sinks,
    sourceExtraYaml,
    sourceRawFields,
    sourceType,
  ])

  // A freshness response is permission to proceed only for the exact form
  // and navigation intent which asked for it, not for a newer AI/Back/edit.
  const revision = useRef(0)
  useLayoutEffect(() => {
    revision.current++
    setDryRunResult(null)
    return () => { revision.current++ }
  }, [buildCurrentState, reviewYaml, aiPrompt, selectedTemplate, step, schemaStale])
  const owns = (id: number) => revision.current === id && !unmountedRef.current

  const validateStep = (n: number): boolean => {
    if (n === 1) {
      const trimmed = name.trim()
      if (!trimmed) {
        toast('Pipeline name is required', 'error')
        return false
      }
      if (!/^[a-zA-Z0-9_-]+$/.test(trimmed)) {
        toast('Name must be alphanumeric with hyphens/underscores', 'error')
        return false
      }
      return true
    }

    if (n === 2) {
      if (!sourceType) {
        toast('Select a source type', 'error')
        return false
      }
      const model = schema.sources[sourceType]
      const missing: string[] = []
      const bad = new Set<string>()
      for (const field of (model?.fields || []).filter((f) => f.required && f.kind !== 'complex')) {
        const val = (sourceRawFields[field.name] ?? valueForInput(field, undefined)).trim()
        if (!val) {
          bad.add(field.name)
          missing.push(labelize(field.name))
        }
      }
      setInvalidSourceFields(bad)
      if (missing.length) {
        toast(`Required field${missing.length === 1 ? '' : 's'} missing: ${missing.join(', ')}`, 'error')
        return false
      }
      return true
    }

    if (n === 3) {
      if (!sinks.some((s) => s.type)) {
        toast('Add at least one sink', 'error')
        return false
      }
      const missingAll: string[] = []
      const badMap: Record<string, Set<string>> = {}
      for (const sk of sinks) {
        if (!sk.type) continue
        const model = schema.sinks[sk.type]
        const bad = new Set<string>()
        for (const field of (model?.fields || []).filter((f) => f.required && f.kind !== 'complex')) {
          const val = (sk.rawFields[field.name] ?? valueForInput(field, undefined)).trim()
          if (!val) {
            bad.add(field.name)
            missingAll.push(labelize(field.name))
          }
        }
        if (bad.size) badMap[sk.id] = bad
      }
      setInvalidSinkFields(badMap)
      if (missingAll.length) {
        toast(`Required field${missingAll.length === 1 ? '' : 's'} missing: ${missingAll.join(', ')}`, 'error')
        return false
      }
      return true
    }

    if (n === 4) {
      if (scheduleType === 'cron' && !cronExpr.trim()) {
        toast('Enter a cron expression (or pick a different schedule type)', 'error')
        return false
      }
      return true
    }

    return true
  }

  const handleNext = async () => {
    const id = ++revision.current
    if (!(await checkSchemaFreshness()) || !owns(id)) return
    if (!validateStep(step)) return
    const nextStep = step + 1
    if (nextStep === 5) {
      const currentState = buildCurrentState()
      const currentFingerprint = JSON.stringify(currentState)
      if (aiFormFingerprintRef.current === null || currentFingerprint !== aiFormFingerprintRef.current) {
        aiFormFingerprintRef.current = null
        setReviewYaml(buildWizardYaml(currentState, schema))
      }
      setDryRunResult(null)
    }
    setStep(nextStep)
  }

  const handleBack = () => {
    revision.current++
    aiWait.stop()
    if (step > 1) setStep((s) => s - 1)
  }

  const handleCancel = () => {
    revision.current++
    if (returnTo === 'dashboard') navigate('/dashboard')
    else navigate('/pipelines')
  }

  const handleReloadSchema = async () => {
    const id = ++revision.current
    try {
      const fresh = await api.configSchema.get()
      if (!owns(id)) return
      setSchema(fresh || EMPTY_SCHEMA)
      schemaVersionRef.current = fresh?.schema_version || null
      schemaStaleRef.current = false
      setSchemaStale(false)
      startSchemaPoll()
      toast('Form reloaded from the current connector schema — please review your fields', 'info')
    } catch (err) {
      toast(`Reload failed: ${(err as Error).message}`, 'error')
    }
  }

  const handleAiGenerate = async () => {
    const prompt = aiPrompt.trim()
    if (!prompt) {
      toast('Enter a description first', 'error')
      return
    }
    const id = ++revision.current
    const controller = aiWait.start()
    setAiGenerating(true)
    try {
      const result = await api.ai.suggest({ mode: 'generate', prompt, plugins }, controller.signal)
      if (controller.signal.aborted || !owns(id)) return
      if (!result?.yaml) throw new Error('No YAML returned')
      aiFormFingerprintRef.current = JSON.stringify(buildCurrentState())
      setReviewYaml(result.yaml)
      setDryRunResult(null)
      // Jump directly to Step 5 without firing any Step 1-4 validation toasts
      setStep(5)
      toast('YAML generated — review and save', 'info')
    } catch (err) {
      if (!controller.signal.aborted && owns(id)) toast(`AI error: ${(err as Error).message}`, 'error')
    } finally {
      if (aiWait.finish(controller)) setAiGenerating(false)
    }
  }

  const handleTestSource = async () => {
    if (!sourceType) {
      toast('Select a source type first', 'error')
      return
    }
    setSourceTestResult({ text: 'Testing…', tone: 'info' })
    try {
      const fields = collectParsedFields(sourceRawFields, schema.sources[sourceType])
      const res = await api.connectors.test(sourceType, fields)
      setSourceTestResult({
        text: res.ok
          ? `✓ ${res.detail || 'OK'}${res.latency_ms != null ? ` (${res.latency_ms}ms)` : ''}`
          : `✗ ${res.error || 'failed'}`,
        tone: res.ok ? 'success' : 'error',
      })
    } catch (err) {
      setSourceTestResult({ text: `✗ ${(err as Error).message}`, tone: 'error' })
    }
  }

  const handleAddSink = () => {
    setSinks((prev) => [
      ...prev,
      { id: makeSinkId(), type: '', rawFields: {}, serializer_out: '', condition: '', extraYaml: '' },
    ])
  }

  const handleSinkTypeChange = (sinkId: string, nextType: string) => {
    const model = schema.sinks[nextType]
    const raw: Record<string, string> = {}
    for (const f of model?.fields || []) {
      raw[f.name] = valueForInput(f, undefined)
    }
    setSinks((prev) =>
      prev.map((sk) =>
        sk.id === sinkId
          ? { ...sk, type: nextType, rawFields: raw, serializer_out: '', condition: '', extraYaml: '', testResult: null }
          : sk,
      ),
    )
  }

  const handleTestSink = async (sink: SinkDraft) => {
    if (!sink.type) return
    setSinks((prev) =>
      prev.map((sk) => (sk.id === sink.id ? { ...sk, testResult: { text: 'Testing…', tone: 'info' } } : sk)),
    )
    try {
      const fields = collectParsedFields(sink.rawFields, schema.sinks[sink.type])
      const res = await api.connectors.test(sink.type, fields)
      setSinks((prev) =>
        prev.map((sk) =>
          sk.id === sink.id
            ? {
                ...sk,
                testResult: {
                  text: res.ok
                    ? `✓${res.latency_ms != null ? ` ${res.latency_ms}ms` : ' OK'}`
                    : `✗ ${res.error || 'fail'}`,
                  tone: res.ok ? 'success' : 'error',
                },
              }
            : sk,
        ),
      )
    } catch (err) {
      setSinks((prev) =>
        prev.map((sk) =>
          sk.id === sink.id ? { ...sk, testResult: { text: `✗ ${(err as Error).message}`, tone: 'error' } } : sk,
        ),
      )
    }
  }

  const flagDryRunIssueFields = (issues: string[]) => {
    const texts = issues.map(String)
    if (!texts.length) return
    const flaggedNames = new Set<string>()

    const srcBad = new Set<string>()
    if (sourceType) {
      for (const f of schema.sources[sourceType]?.fields || []) {
        if (texts.some((t) => t.includes(f.name))) {
          srcBad.add(f.name)
          flaggedNames.add(labelize(f.name))
        }
      }
    }
    setInvalidSourceFields(srcBad)

    const sinkBadMap: Record<string, Set<string>> = {}
    let sinkHit = false
    for (const sk of sinks) {
      if (!sk.type) continue
      const bad = new Set<string>()
      for (const f of schema.sinks[sk.type]?.fields || []) {
        if (texts.some((t) => t.includes(f.name))) {
          bad.add(f.name)
          flaggedNames.add(labelize(f.name))
          sinkHit = true
        }
      }
      if (bad.size) sinkBadMap[sk.id] = bad
    }
    setInvalidSinkFields(sinkBadMap)

    if (srcBad.size > 0 || sinkHit) {
      setStep(srcBad.size > 0 ? 2 : 3)
      toast(
        `Issue${flaggedNames.size === 1 ? '' : 's'} point at field${flaggedNames.size === 1 ? '' : 's'}: ${Array.from(flaggedNames).join(', ')} — marked on the wiring step`,
        'error',
      )
    }
  }

  const handleDryRun = async () => {
    const id = revision.current
    const yaml = reviewYaml.trim()
    if (!yaml) return
    setDryRunning(true)
    try {
      const res = await api.pipelines.dryRun(yaml)
      if (!owns(id)) return
      setDryRunResult(res)
      if (!res.valid && res.issues.length) {
        flagDryRunIssueFields(res.issues)
      }
    } catch (err) {
      if (!owns(id)) return
      setDryRunResult({
        valid: false,
        issues: [(err as Error).message],
        errors: [(err as Error).message],
        warnings: [],
      })
    } finally {
      setDryRunning(false)
    }
  }

  const handleContinueInEditor = () => {
    revision.current++
    const yaml = reviewYaml.trim() || buildWizardYaml(buildCurrentState(), schema)
    try {
      sessionStorage.setItem(WIZARD_PREFILL_KEY, yaml)
    } catch {
      /* ignore quota errors */
    }
    navigate(`/editor?from=wizard&return=${encodeURIComponent(returnTo)}`)
  }

  const handleSave = async () => {
    if (isStandby) {
      toast(standbyReason, 'warning')
      return
    }
    if (!hasRole('admin')) {
      toast('Admin role required to save pipelines', 'error')
      return
    }
    const id = ++revision.current
    if (!(await checkSchemaFreshness()) || !owns(id)) return
    const yaml = reviewYaml.trim()
    if (!yaml) {
      toast('No YAML to save', 'error')
      return
    }
    if (yaml.includes('***redacted***')) {
      toast(
        'Cannot save: replace "***redacted***" placeholders with real credentials or ${ENV_VAR} references first',
        'error',
      )
      return
    }
    setSaving(true)
    try {
      const created = await api.pipelines.create(yaml)
      const createdName = created?.name || extractYamlPipelineName(yaml) || name.trim()
      const invalidations: Promise<unknown>[] = [
        qc.invalidateQueries({ queryKey: queryKeys.pipelines }),
        qc.invalidateQueries({ queryKey: ['stats'] }),
      ]
      if (createdName) {
        invalidations.push(
          qc.invalidateQueries({ queryKey: queryKeys.pipeline(createdName) }),
          qc.invalidateQueries({ queryKey: queryKeys.pipelineVersions(createdName) }),
        )
      }
      await Promise.all(invalidations)
      toast(`Pipeline '${createdName}' created`, 'success')
      if (owns(id)) navigate(`/pipelines/${encodeURIComponent(createdName)}`)
    } catch (err) {
      toast((err as Error).message, 'error')
    } finally {
      setSaving(false)
    }
  }

  const canOperate = hasRole('operator')
  const canSave = hasRole('admin')

  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 16, maxWidth: 920 }}>
      {/* Header */}
      <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', flexWrap: 'wrap', gap: 12 }}>
        <div>
          <h1 style={{ margin: 0, fontSize: 22, fontWeight: 700, color: 'var(--text)' }}>
            Create Pipeline
          </h1>
          <p style={{ margin: '2px 0 0', fontSize: 13, color: 'var(--muted)' }}>
            Guided 5-step pipeline builder powered by live connector schemas.
          </p>
        </div>
        <button
          type="button"
          className="tui-btn tui-btn-ghost tui-btn-sm"
          onClick={() => navigate(`/editor?return=${encodeURIComponent(returnTo)}`)}
          data-testid="wiz-open-blank-editor-btn"
        >
          <Code2 size={14} /> Open blank YAML editor
        </button>
      </div>

      {/* Read-only permission banner (U7) */}
      {!canSave ? (
        <div
          className="tui-card"
          role="status"
          data-testid="wiz-readonly-banner"
          style={{
            padding: '10px 14px',
            borderColor: 'var(--warning-border)',
            backgroundColor: 'var(--warning-bg)',
            color: 'var(--warning)',
            fontSize: 13,
            fontWeight: 600,
          }}
        >
          Read-only mode: admin role is required to create pipelines. You can still preview generated YAML.
        </div>
      ) : null}

      {/* Stale schema banner */}
      {schemaStale ? (
        <div
          className="tui-card"
          role="alert"
          data-testid="wiz-stale-banner"
          style={{
            padding: '12px 14px',
            borderColor: 'var(--warning-border)',
            backgroundColor: 'var(--warning-bg)',
            color: 'var(--warning)',
            display: 'flex',
            alignItems: 'center',
            justifyContent: 'space-between',
            flexWrap: 'wrap',
            gap: 10,
          }}
        >
          <div style={{ display: 'flex', alignItems: 'center', gap: 8, fontSize: 13, fontWeight: 600 }}>
            <AlertTriangle size={16} />
            <span>Connector schema changed on the daemon. Reload the form before continuing or saving.</span>
          </div>
          <button
            type="button"
            className="tui-btn tui-btn-sm"
            onClick={() => void handleReloadSchema()}
            data-testid="wiz-reload-schema-btn"
          >
            <RefreshCw size={14} /> Reload schema
          </button>
        </div>
      ) : null}

      {/* 5-step indicator */}
      <ol
        data-testid="wiz-steps"
        className="grid grid-cols-1 sm:grid-cols-2 md:grid-cols-3 lg:grid-cols-5 gap-2"
        style={{
          listStyle: 'none',
          margin: 0,
          padding: 0,
        }}
      >
        {STEP_LABELS.map((label, idx) => {
          const stepNum = idx + 1
          const active = step === stepNum
          const done = step > stepNum
          return (
            <li
              key={label}
              data-step={stepNum}
              data-testid={`wiz-step-indicator-${stepNum}`}
              aria-current={active ? 'step' : undefined}
              style={{
                padding: '8px 10px',
                borderRadius: 'var(--tui-radius-sm)',
                border: `1px solid ${active ? 'var(--accent)' : done ? 'var(--success-border)' : 'var(--border)'}`,
                backgroundColor: active ? 'var(--bg-2)' : 'var(--surface)',
                fontSize: 12,
                fontWeight: active ? 700 : 500,
                color: active ? 'var(--text)' : done ? 'var(--success)' : 'var(--muted)',
                display: 'flex',
                alignItems: 'center',
                gap: 6,
              }}
            >
              <span className="tabular-nums">{stepNum}.</span>
              <span>{label}</span>
            </li>
          )
        })}
      </ol>

      {/* Step 1: Basics + AI Generate + Template */}
      {step === 1 ? (
        <div style={{ display: 'flex', flexDirection: 'column', gap: 16 }} data-testid="wiz-step-1">
          <div className="tui-card" style={{ padding: 18 }}>
            <h2 style={{ margin: '0 0 12px', fontSize: 15, fontWeight: 600 }}>1. Pipeline Basics</h2>
            <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(min(100%, 260px), 1fr))', gap: 14 }}>
              <div>
                <label htmlFor="wiz-name" style={{ display: 'block', fontSize: 12, fontWeight: 600, marginBottom: 4 }}>
                  Pipeline Name <span style={{ color: 'var(--danger)' }}>*</span>
                </label>
                <input
                  id="wiz-name"
                  type="text"
                  className="tui-input mono"
                  style={{ width: '100%' }}
                  placeholder="my-telemetry-pipeline"
                  value={name}
                  onChange={(e) => setName(e.target.value)}
                  data-testid="wiz-name"
                />
              </div>

              <div>
                <label htmlFor="wiz-template" style={{ display: 'block', fontSize: 12, fontWeight: 600, marginBottom: 4 }}>
                  Start from Template (optional)
                </label>
                <select
                  id="wiz-template"
                  className="tui-select"
                  style={{ width: '100%' }}
                  value={selectedTemplate}
                  onChange={(e) => {
                    const val = e.target.value
                    setSelectedTemplate(val)
                    const tpl = templates.find((t) => t.name === val)
                    if (tpl) applySeededTemplate(tpl, schema)
                  }}
                  data-testid="wiz-template-select"
                >
                  <option value="">— start blank —</option>
                  {templates.map((t) => (
                    <option key={t.id || t.name} value={t.name}>
                      {t.name}
                      {t.description ? ` — ${t.description}` : ''}
                    </option>
                  ))}
                </select>
              </div>

              <div style={{ gridColumn: '1 / -1' }}>
                <label htmlFor="wiz-desc" style={{ display: 'block', fontSize: 12, fontWeight: 600, marginBottom: 4 }}>
                  Description
                </label>
                <input
                  id="wiz-desc"
                  type="text"
                  className="tui-input"
                  style={{ width: '100%' }}
                  placeholder="Optional summary of what this pipeline collects and delivers"
                  value={description}
                  onChange={(e) => setDescription(e.target.value)}
                  data-testid="wiz-desc"
                />
              </div>
            </div>
          </div>

          <div className="tui-card" style={{ padding: 18 }}>
            <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', marginBottom: 10 }}>
              <h2 style={{ margin: 0, fontSize: 15, fontWeight: 600, display: 'inline-flex', alignItems: 'center', gap: 6 }}>
                <Sparkles size={16} style={{ color: 'var(--accent)' }} />
                Generate with AI
              </h2>
              {aiStatus.enabled && aiStatus.provider ? (
                <span className="tui-badge tui-badge-info mono" data-testid="wiz-ai-model">
                  {aiStatus.provider} / {aiStatus.model}
                </span>
              ) : null}
            </div>

            {!aiStatus.enabled ? (
              <div
                data-testid="wiz-ai-unconfigured"
                style={{ fontSize: 13, color: 'var(--muted)', marginBottom: 10 }}
              >
                AI Assist is not configured.{' '}
                <Link to="/settings" style={{ color: 'var(--accent)', fontWeight: 600 }}>
                  Configure provider in Settings
                </Link>
              </div>
            ) : null}

            <div style={{ display: 'flex', flexDirection: 'column', gap: 10 }}>
              <textarea
                rows={3}
                className="tui-textarea"
                style={{ width: '100%', fontFamily: 'var(--tui-font-sans)' }}
                placeholder="Describe your pipeline in plain English (e.g., Poll SFTP every 5 minutes for CSV files and publish to Kafka)…"
                value={aiPrompt}
                onChange={(e) => setAiPrompt(e.target.value)}
                disabled={!aiStatus.enabled || !canOperate || aiGenerating}
                data-testid="wiz-ai-prompt"
              />
              <div style={{ display: 'flex', justifyContent: 'flex-end' }}>
                <button
                  type="button"
                  className="tui-btn tui-btn-primary"
                  disabled={!aiStatus.enabled || !canOperate || aiGenerating}
                  onClick={() => void handleAiGenerate()}
                  data-testid="wiz-ai-gen-btn"
                >
                  <Sparkles size={14} /> {aiGenerating ? 'Generating…' : 'Generate YAML & Review'}
                </button>
                {aiGenerating && (
                  <button type="button" className="tui-btn" onClick={aiWait.stop} data-testid="wiz-ai-stop-btn">
                    Stop waiting
                  </button>
                )}
              </div>
            </div>
          </div>
        </div>
      ) : null}

      {/* Step 2: Source */}
      {step === 2 ? (
        <div className="tui-card" style={{ padding: 18 }} data-testid="wiz-step-2">
          <h2 style={{ margin: '0 0 14px', fontSize: 15, fontWeight: 600 }}>2. Source Connector</h2>

          <div style={{ display: 'flex', flexWrap: 'wrap', gap: 12, alignItems: 'flex-end', marginBottom: 16 }}>
            <div style={{ flex: '1 1 220px' }}>
              <label htmlFor="wiz-src-type" style={{ display: 'block', fontSize: 12, fontWeight: 600, marginBottom: 4 }}>
                Source Type <span style={{ color: 'var(--danger)' }}>*</span>
              </label>
              <select
                id="wiz-src-type"
                className="tui-select"
                style={{ width: '100%' }}
                value={sourceType}
                onChange={(e) => {
                  const nextType = e.target.value
                  setSourceType(nextType)
                  setSourceTestResult(null)
                  setInvalidSourceFields(new Set())
                  const model = schema.sources[nextType]
                  const raw: Record<string, string> = {}
                  for (const f of model?.fields || []) {
                    raw[f.name] = valueForInput(f, undefined)
                  }
                  setSourceRawFields(raw)
                }}
                data-testid="wiz-src-type"
              >
                <option value="">— select —</option>
                {sourceOptions.map((opt) => (
                  <option key={opt} value={opt}>
                    {opt}
                  </option>
                ))}
              </select>
            </div>

            <div style={{ flex: '1 1 180px' }}>
              <label htmlFor="wiz-serializer" style={{ display: 'block', fontSize: 12, fontWeight: 600, marginBottom: 4 }}>
                Input Serializer
              </label>
              <select
                id="wiz-serializer"
                className="tui-select"
                style={{ width: '100%' }}
                value={serializer}
                onChange={(e) => setSerializer(e.target.value)}
                data-testid="wiz-serializer"
              >
                {serializerOptions.map((opt) => (
                  <option key={opt} value={opt}>
                    {opt}
                  </option>
                ))}
              </select>
            </div>

            {canOperate ? (
              <button
                type="button"
                className="tui-btn"
                disabled={!sourceType}
                onClick={() => void handleTestSource()}
                data-testid="wiz-test-src-btn"
              >
                <Plug size={14} /> Test Connection
              </button>
            ) : null}
          </div>

          {sourceTestResult ? (
            <div
              aria-live="polite"
              data-testid="wiz-src-test-result"
              style={{
                marginBottom: 14,
                fontSize: 13,
                fontWeight: 600,
                color:
                  sourceTestResult.tone === 'success'
                    ? 'var(--success)'
                    : sourceTestResult.tone === 'error'
                      ? 'var(--danger)'
                      : 'var(--info)',
              }}
            >
              {sourceTestResult.text}
            </div>
          ) : null}

          <div data-testid="wiz-src-fields">
            {sourceType ? (
              <SchemaFieldGroup
                prefix="source"
                connectorType={sourceType}
                model={schema.sources[sourceType]}
                values={sourceRawFields}
                extraYaml={sourceExtraYaml}
                invalidFields={invalidSourceFields}
                onFieldChange={(fieldName, rawVal) => {
                  setSourceRawFields((prev) => ({ ...prev, [fieldName]: rawVal }))
                  setInvalidSourceFields((prev) => {
                    if (!prev.has(fieldName)) return prev
                    const next = new Set(prev)
                    next.delete(fieldName)
                    return next
                  })
                }}
                onExtraYamlChange={setSourceExtraYaml}
              />
            ) : (
              <div style={{ fontSize: 13, color: 'var(--muted)' }}>
                Select a source connector type to configure its fields.
              </div>
            )}
          </div>
        </div>
      ) : null}

      {/* Step 3: Sinks */}
      {step === 3 ? (
        <div className="tui-card" style={{ padding: 18 }} data-testid="wiz-step-3">
          <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', flexWrap: 'wrap', gap: 10, marginBottom: 14 }}>
            <h2 style={{ margin: 0, fontSize: 15, fontWeight: 600 }}>3. Sink Connectors</h2>
            <div style={{ display: 'flex', alignItems: 'center', gap: 10 }}>
              <select
                className="tui-select"
                aria-label="Default output serializer"
                value={serializerOut}
                onChange={(e) => setSerializerOut(e.target.value)}
                data-testid="wiz-serializer-out"
              >
                <option value="">Default output serializer</option>
                {serializerOptions.map((opt) => (
                  <option key={opt} value={opt}>
                    {opt}
                  </option>
                ))}
              </select>
              <button
                type="button"
                className="tui-btn tui-btn-primary tui-btn-sm"
                onClick={handleAddSink}
                data-testid="wiz-add-sink-btn"
              >
                <Plus size={14} /> Add Sink
              </button>
            </div>
          </div>

          <div data-testid="wiz-sinks-list" style={{ display: 'flex', flexDirection: 'column', gap: 14 }}>
            {sinks.length === 0 ? (
              <div style={{ fontSize: 13, color: 'var(--muted)', padding: '16px 0' }}>
                No sinks yet — click <strong>Add Sink</strong> to continue.
              </div>
            ) : (
              sinks.map((sink, idx) => (
                <div
                  key={sink.id}
                  className="tui-card"
                  data-testid={`wiz-sink-card-${idx}`}
                  style={{ padding: 14, backgroundColor: 'var(--bg-2)' }}
                >
                  <div style={{ display: 'flex', alignItems: 'center', flexWrap: 'wrap', gap: 8, marginBottom: 12 }}>
                    <select
                      className="tui-select"
                      aria-label={`Sink ${idx + 1} type`}
                      value={sink.type}
                      onChange={(e) => handleSinkTypeChange(sink.id, e.target.value)}
                      data-testid={`wiz-sink-type-${idx}`}
                    >
                      <option value="">— select sink —</option>
                      {sinkOptions.map((opt) => (
                        <option key={opt} value={opt}>
                          {opt}
                        </option>
                      ))}
                    </select>

                    <select
                      className="tui-select"
                      aria-label={`Sink ${idx + 1} serializer`}
                      value={sink.serializer_out}
                      onChange={(e) =>
                        setSinks((prev) =>
                          prev.map((s) => (s.id === sink.id ? { ...s, serializer_out: e.target.value } : s)),
                        )
                      }
                    >
                      <option value="">default ser.</option>
                      {serializerOptions.map((opt) => (
                        <option key={opt} value={opt}>
                          {opt}
                        </option>
                      ))}
                    </select>

                    {canOperate ? (
                      <button
                        type="button"
                        className="tui-btn tui-btn-sm"
                        disabled={!sink.type}
                        onClick={() => void handleTestSink(sink)}
                        data-testid={`wiz-test-sink-${idx}`}
                      >
                        <Plug size={13} /> Test
                      </button>
                    ) : null}

                    {sink.testResult ? (
                      <span
                        aria-live="polite"
                        style={{
                          fontSize: 12,
                          fontWeight: 600,
                          color:
                            sink.testResult.tone === 'success'
                              ? 'var(--success)'
                              : sink.testResult.tone === 'error'
                                ? 'var(--danger)'
                                : 'var(--info)',
                        }}
                      >
                        {sink.testResult.text}
                      </span>
                    ) : null}

                    <button
                      type="button"
                      className="tui-btn tui-btn-danger tui-btn-sm"
                      style={{ marginLeft: 'auto' }}
                      aria-label={`Remove sink ${idx + 1}`}
                      onClick={() => setSinks((prev) => prev.filter((s) => s.id !== sink.id))}
                      data-testid={`wiz-delete-sink-${idx}`}
                    >
                      <Trash2 size={13} />
                    </button>
                  </div>

                  {sink.type ? (
                    <SchemaFieldGroup
                      prefix={`sink-${idx}`}
                      connectorType={sink.type}
                      model={schema.sinks[sink.type]}
                      values={sink.rawFields}
                      extraYaml={sink.extraYaml}
                      invalidFields={invalidSinkFields[sink.id] || new Set()}
                      onFieldChange={(fieldName, rawVal) => {
                        setSinks((prev) =>
                          prev.map((s) =>
                            s.id === sink.id ? { ...s, rawFields: { ...s.rawFields, [fieldName]: rawVal } } : s,
                          ),
                        )
                        setInvalidSinkFields((prev) => {
                          const existing = prev[sink.id]
                          if (!existing || !existing.has(fieldName)) return prev
                          const nextSet = new Set(existing)
                          nextSet.delete(fieldName)
                          return { ...prev, [sink.id]: nextSet }
                        })
                      }}
                      onExtraYamlChange={(nextYaml) =>
                        setSinks((prev) =>
                          prev.map((s) => (s.id === sink.id ? { ...s, extraYaml: nextYaml } : s)),
                        )
                      }
                    />
                  ) : (
                    <div style={{ fontSize: 13, color: 'var(--muted)' }}>
                      Select a sink type to configure its fields.
                    </div>
                  )}

                  <div style={{ marginTop: 12 }}>
                    <label style={{ display: 'block', fontSize: 12, fontWeight: 600, marginBottom: 4 }}>
                      Condition <span style={{ color: 'var(--muted)', fontWeight: 400 }}>(optional)</span>
                    </label>
                    <input
                      type="text"
                      className="tui-input mono"
                      style={{ width: '100%' }}
                      placeholder="status == 'ok'"
                      value={sink.condition}
                      onChange={(e) =>
                        setSinks((prev) =>
                          prev.map((s) => (s.id === sink.id ? { ...s, condition: e.target.value } : s)),
                        )
                      }
                    />
                  </div>
                </div>
              ))
            )}
          </div>
        </div>
      ) : null}

      {/* Step 4: Schedule & Error Policy */}
      {step === 4 ? (
        <div className="tui-card" style={{ padding: 18 }} data-testid="wiz-step-4">
          <h2 style={{ margin: '0 0 14px', fontSize: 15, fontWeight: 600 }}>4. Schedule &amp; Error Policy</h2>
          <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(min(100%, 220px), 1fr))', gap: 14 }}>
            <div>
              <label htmlFor="wiz-sched-type" style={{ display: 'block', fontSize: 12, fontWeight: 600, marginBottom: 4 }}>
                Schedule Type
              </label>
              <select
                id="wiz-sched-type"
                className="tui-select"
                style={{ width: '100%' }}
                value={scheduleType}
                onChange={(e) => setScheduleType(e.target.value)}
                data-testid="wiz-sched-type"
              >
                <option value="interval">interval</option>
                <option value="cron">cron</option>
                <option value="stream">stream</option>
                <option value="manual">manual</option>
              </select>
            </div>

            {scheduleType === 'interval' ? (
              <div style={{ display: 'flex', gap: 8 }}>
                <div style={{ flex: 1 }}>
                  <label htmlFor="wiz-interval-val" style={{ display: 'block', fontSize: 12, fontWeight: 600, marginBottom: 4 }}>
                    Every
                  </label>
                  <input
                    id="wiz-interval-val"
                    type="number"
                    min={1}
                    className="tui-input"
                    style={{ width: '100%' }}
                    value={intervalVal}
                    onChange={(e) => setIntervalVal(Number.parseInt(e.target.value, 10) || 1)}
                  />
                </div>
                <div style={{ flex: 1 }}>
                  <label htmlFor="wiz-interval-unit" style={{ display: 'block', fontSize: 12, fontWeight: 600, marginBottom: 4 }}>
                    Unit
                  </label>
                  <select
                    id="wiz-interval-unit"
                    className="tui-select"
                    style={{ width: '100%' }}
                    value={intervalUnit}
                    onChange={(e) => setIntervalUnit(Number.parseInt(e.target.value, 10) || 60)}
                  >
                    <option value={1}>seconds</option>
                    <option value={60}>minutes</option>
                    <option value={3600}>hours</option>
                  </select>
                </div>
              </div>
            ) : null}

            {scheduleType === 'cron' ? (
              <div>
                <label htmlFor="wiz-cron-expr" style={{ display: 'block', fontSize: 12, fontWeight: 600, marginBottom: 4 }}>
                  Cron Expression <span style={{ color: 'var(--danger)' }}>*</span>
                </label>
                <input
                  id="wiz-cron-expr"
                  type="text"
                  className="tui-input mono"
                  style={{ width: '100%' }}
                  placeholder="*/5 * * * *"
                  value={cronExpr}
                  onChange={(e) => setCronExpr(e.target.value)}
                  data-testid="wiz-cron-expr"
                />
              </div>
            ) : null}

            <div>
              <label htmlFor="wiz-on-error" style={{ display: 'block', fontSize: 12, fontWeight: 600, marginBottom: 4 }}>
                On Error Policy
              </label>
              <select
                id="wiz-on-error"
                className="tui-select"
                style={{ width: '100%' }}
                value={onError}
                onChange={(e) => setOnError(e.target.value)}
                data-testid="wiz-on-error"
              >
                <option value="continue">continue</option>
                <option value="stop">stop</option>
                <option value="dlq">dlq</option>
              </select>
            </div>
          </div>
        </div>
      ) : null}

      {/* Step 5: Review & Save */}
      {step === 5 ? (
        <div className="tui-card" style={{ padding: 18, display: 'flex', flexDirection: 'column', gap: 14 }} data-testid="wiz-step-5">
          <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', flexWrap: 'wrap', gap: 10 }}>
            <h2 style={{ margin: 0, fontSize: 15, fontWeight: 600 }}>5. Review YAML</h2>
            <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
              {canOperate ? (
                <button
                  type="button"
                  className="tui-btn tui-btn-sm"
                  disabled={dryRunning}
                  onClick={() => void handleDryRun()}
                  data-testid="wiz-dry-run-btn"
                >
                  <PlayCircle size={14} /> {dryRunning ? 'Running…' : 'Dry Run'}
                </button>
              ) : null}
              <button
                type="button"
                className="tui-btn tui-btn-sm"
                onClick={handleContinueInEditor}
                data-testid="wiz-open-editor-btn"
              >
                <Code2 size={14} /> Continue in Editor
              </button>
            </div>
          </div>

          <textarea
            rows={16}
            className="tui-textarea mono"
            style={{ width: '100%', backgroundColor: 'var(--tui-bg-terminal)' }}
            aria-label="Generated pipeline YAML"
            value={reviewYaml}
            readOnly={saving}
            onChange={(e) => setReviewYaml(e.target.value)}
            data-testid="wiz-yaml-preview"
          />

          {dryRunResult ? (
            <div
              className="tui-card"
              data-testid="wiz-dryrun-result"
              style={{
                padding: 12,
                backgroundColor: dryRunResult.valid ? 'var(--success-bg)' : 'var(--danger-bg)',
                borderColor: dryRunResult.valid ? 'var(--success-border)' : 'var(--danger-border)',
              }}
            >
              <div
                style={{
                  fontWeight: 600,
                  fontSize: 13,
                  color: dryRunResult.valid ? 'var(--success)' : 'var(--danger)',
                  marginBottom: dryRunResult.issues.length || dryRunResult.warnings.length ? 6 : 0,
                }}
              >
                {dryRunResult.valid ? '✓ Dry run passed' : '✗ Dry run failed'}
              </div>
              {dryRunResult.issues.map((issue, idx) => (
                <div key={idx} className="mono" style={{ fontSize: 12, color: 'var(--danger)' }}>
                  {issue}
                </div>
              ))}
              {dryRunResult.warnings.map((w, idx) => (
                <div key={idx} className="mono" style={{ fontSize: 12, color: 'var(--warning)' }}>
                  {w}
                </div>
              ))}
            </div>
          ) : null}
        </div>
      ) : null}

      {/* Footer Navigation */}
      <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 10 }}>
        <div>
          {step === 1 ? (
            <button type="button" className="tui-btn" onClick={handleCancel} data-testid="wiz-cancel-btn">
              Cancel
            </button>
          ) : (
            <button type="button" className="tui-btn" onClick={handleBack} data-testid="wiz-back-btn">
              <ArrowLeft size={14} /> Back
            </button>
          )}
        </div>

        <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
          {step < 5 ? (
            <button
              type="button"
              className="tui-btn tui-btn-primary"
              disabled={schemaStale || aiGenerating}
              onClick={() => void handleNext()}
              data-testid="wiz-next-btn"
            >
              Next <ArrowRight size={14} />
            </button>
          ) : (
            <button
              type="button"
              className="tui-btn tui-btn-primary"
              disabled={schemaStale || saving || !canSave || isStandby}
              title={isStandby ? standbyReason : !canSave ? 'Admin role required to save pipelines' : undefined}
              onClick={() => void handleSave()}
              data-testid="wiz-save-btn"
            >
              <Save size={14} /> {saving ? 'Saving…' : 'Save Pipeline'}
            </button>
          )}
        </div>
      </div>
    </div>
  )
}
