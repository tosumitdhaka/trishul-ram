import type { ConfigSchemaField, ConfigSchemaModel, ConfigSchemaResponse } from '../api/types'

/**
 * Format a YAML scalar preserving legacy TRAM `forceQuote` guarantees:
 * Only schema kinds that genuinely carry numbers/bools emit scalars unquoted;
 * every other kind (text/secret/select/list/map — and values without a descriptor)
 * is quoted so e.g. `password: "12345"` or `topic: "true"` or `name: "123"`
 * never becomes a YAML int or bool that Pydantic rejects.
 */
export function yamlScalar(value: unknown, forceQuote = false): string {
  if (typeof value === 'boolean') return value ? 'true' : 'false'
  if (typeof value === 'number') return String(value)
  const str = String(value)
  if (!forceQuote && /^-?\d+(\.\d+)?$/.test(str)) return str
  if (!forceQuote && /^(true|false|null)$/i.test(str)) return str.toLowerCase()
  return `"${str.replace(/\\/g, '\\\\').replace(/"/g, '\\"')}"`
}

export function shouldForceQuote(field?: Pick<ConfigSchemaField, 'kind'> | null): boolean {
  return !field || (field.kind !== 'integer' && field.kind !== 'number' && field.kind !== 'boolean')
}

export function emitField(
  lines: string[],
  key: string,
  value: unknown,
  indent: number,
  field?: Pick<ConfigSchemaField, 'kind'> | null,
): void {
  if (value === undefined || value === null || value === '') return
  const pad = ' '.repeat(indent)
  const forceQuote = shouldForceQuote(field)

  if (Array.isArray(value)) {
    if (!value.length) return
    lines.push(`${pad}${key}:`)
    for (const item of value) {
      if (typeof item === 'object' && item !== null) {
        lines.push(`${pad}  -`)
        for (const [childKey, childValue] of Object.entries(item as Record<string, unknown>)) {
          emitField(lines, childKey, childValue, indent + 4)
        }
      } else {
        lines.push(`${pad}  - ${yamlScalar(item, forceQuote)}`)
      }
    }
    return
  }

  if (typeof value === 'object') {
    const entries = Object.entries(value as Record<string, unknown>)
    if (!entries.length) return
    lines.push(`${pad}${key}:`)
    for (const [childKey, childValue] of entries) {
      emitField(lines, childKey, childValue, indent + 2, { kind: 'string' })
    }
    return
  }

  lines.push(`${pad}${key}: ${yamlScalar(value, forceQuote)}`)
}

export function emitFields(
  lines: string[],
  fields: Record<string, unknown>,
  indent: number,
  model?: ConfigSchemaModel | null,
): void {
  const descriptors: Record<string, ConfigSchemaField> = {}
  for (const field of Array.isArray(model?.fields) ? model.fields : []) {
    descriptors[field.name] = field
  }
  for (const [key, value] of Object.entries(fields || {})) {
    emitField(lines, key, value, indent, descriptors[key])
  }
}

export function appendExtraYaml(lines: string[], extraYaml: string, indent: number): void {
  const text = (extraYaml || '').trim()
  if (!text) return
  const pad = ' '.repeat(indent)
  for (const line of text.split('\n')) {
    lines.push(line.trim() ? `${pad}${line}` : '')
  }
}

export interface WizardSinkState {
  type: string
  fields: Record<string, unknown>
  serializer_out: string
  condition: string
  extraYaml: string
}

export interface WizardTransformState {
  type: string
  fields: Record<string, unknown>
}

export interface WizardFormState {
  name: string
  description: string
  scheduleType: string
  intervalSeconds: number
  cronExpr: string
  onError: string
  serializer: string
  serializerOut: string
  source: {
    type: string
    fields: Record<string, unknown>
    extraYaml: string
  }
  transforms: WizardTransformState[]
  sinks: WizardSinkState[]
}

export function buildWizardYaml(state: WizardFormState, schema: ConfigSchemaResponse): string {
  const lines: string[] = []
  lines.push(`name: ${yamlScalar(state.name, true)}`)
  if (state.description) lines.push(`description: ${yamlScalar(state.description, true)}`)
  lines.push('schedule:')
  lines.push(`  type: ${state.scheduleType}`)
  if (state.scheduleType === 'interval') lines.push(`  interval_seconds: ${state.intervalSeconds}`)
  if (state.scheduleType === 'cron' && state.cronExpr) lines.push(`  cron: ${yamlScalar(state.cronExpr, true)}`)
  if (state.onError && state.onError !== 'continue') lines.push(`on_error: ${state.onError}`)

  lines.push('source:')
  lines.push(`  type: ${state.source.type}`)
  emitFields(lines, state.source.fields, 2, schema.sources[state.source.type])
  appendExtraYaml(lines, state.source.extraYaml, 2)

  if (state.serializer) {
    lines.push('serializer_in:')
    lines.push(`  type: ${state.serializer}`)
  }

  if (state.serializerOut) {
    lines.push('serializer_out:')
    lines.push(`  type: ${state.serializerOut}`)
  }

  if (state.transforms?.length) {
    lines.push('transforms:')
    for (const transform of state.transforms) {
      lines.push(`  - type: ${transform.type}`)
      emitFields(lines, transform.fields || {}, 4, schema.transforms[transform.type])
    }
  }

  if (state.sinks.length) {
    lines.push('sinks:')
    for (const sink of state.sinks.filter((s) => s.type)) {
      lines.push(`  - type: ${sink.type}`)
      emitFields(lines, sink.fields, 4, schema.sinks[sink.type])
      if (sink.serializer_out) {
        lines.push('    serializer_out:')
        lines.push(`      type: ${sink.serializer_out}`)
      }
      if (sink.condition) lines.push(`    condition: ${yamlScalar(sink.condition, true)}`)
      appendExtraYaml(lines, sink.extraYaml, 4)
    }
  }

  return lines.join('\n')
}

export function extractYamlPipelineName(yaml: string): string {
  const m = String(yaml || '').match(/^\s*name:\s*(.+)$/m)
  if (!m) return ''
  const raw = m[1].split('#')[0].trim()
  if ((raw.startsWith('"') && raw.endsWith('"')) || (raw.startsWith("'") && raw.endsWith("'"))) {
    return raw.slice(1, -1)
  }
  return raw
}

export function patchYamlPipelineName(yaml: string, newName: string): string {
  return String(yaml || '').replace(/^(\s*name:\s*).+$/m, (_match, prefix: string) => `${prefix}${yamlScalar(newName, true)}`)
}
