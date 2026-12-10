export type UserRole = 'viewer' | 'operator' | 'admin'
export type AuthMode = 'anonymous' | 'legacy_key' | 'api_key' | 'bearer'

export interface AuthSession {
  authenticated: boolean
  auth_mode: AuthMode
  actor: string
  username: string | null
  role: UserRole
  allowed_pipelines: string[] | null
  browser_auth_enabled: boolean
}

export interface MetaResponse {
  version: string
  build_time?: string | null
  python_version?: string | null
}

export interface HealthResponse {
  status: string
  role?: 'leader' | 'standby'
  leader_id?: string | null
  fencing_epoch?: number
}

export interface ReadyResponse {
  status: string
  db?: string
  db_engine?: string
  scheduler?: string
  pipelines_loaded?: number
  uptime?: string | null
  cluster?: string
  role?: 'leader' | 'standby'
  leader_id?: string | null
  fencing_epoch?: number
}

export interface PipelineSummary {
  name: string
  description?: string
  enabled?: boolean
  status: string
  schedule_type?: string
  interval_seconds?: number | null
  cron_expr?: string | null
  registered_at?: string | null
  last_run?: string | null
  last_run_status?: string | null
  source?: { type?: string } | null
  sinks?: Array<{ type?: string }> | null
  queued_run?: Record<string, unknown> | null
}

export interface PipelineDetail extends PipelineSummary {
  yaml?: string
  raw?: string
}

export interface PipelineRunReceipt {
  status?: string
  run_id?: string
  operation_id?: string
  detail?: string
  [key: string]: unknown
}

export interface DryRunResult {
  valid: boolean
  status?: string
  issues: string[]
  errors: string[]
  warnings: string[]
  records_out?: number
}

export type BulkPipelineAction = 'start' | 'stop' | 'restart' | 'delete'

export interface BulkPipelineItemResult {
  name: string
  ok: boolean
  status?: string
  detail?: string
}

export interface BulkPipelineResponse {
  action: BulkPipelineAction
  succeeded: number
  failed: number
  results: BulkPipelineItemResult[]
}

export interface PipelineTemplate {
  id: string
  name: string
  description?: string
  tags?: string[]
  source_type: string
  sink_types: string[]
  schedule_type: string
  yaml: string
}

export interface ConfigSchemaField {
  name: string
  type: string
  kind: 'text' | 'integer' | 'number' | 'boolean' | 'select' | 'list' | 'map' | 'complex' | string
  choices?: string[]
  required?: boolean
  default?: unknown
  secret?: boolean
  multiline?: boolean
}

export interface ConfigSchemaModel {
  fields: ConfigSchemaField[]
}

export interface ConfigSchemaResponse {
  sources: Record<string, ConfigSchemaModel>
  sinks: Record<string, ConfigSchemaModel>
  serializers: Record<string, ConfigSchemaModel>
  transforms: Record<string, ConfigSchemaModel>
  schema_version?: string | null
}

export interface ConnectorTestItem {
  ok: boolean
  type?: string
  detail?: string
  error?: string
  latency_ms?: number | null
}

export interface ConnectorTestPipelineResult {
  source?: ConnectorTestItem
  sinks?: ConnectorTestItem[]
  error?: string
}

export interface StatsSeriesPoint {
  bucket?: string
  ts?: string
  timestamp?: string
  bytes_in?: number
  bytes_out?: number
  bytes_processed?: number
  records_in?: number
  records_out?: number
  errors?: number
}

export interface StatsChart {
  period?: string
  granularity?: string
  points?: StatsSeriesPoint[]
}

export interface PerPipelineStat {
  name: string
  status: string
  runs_last_hour: number
  records_in: number
  records_out: number
  errors: number
}

export interface StatsResponse {
  pipelines_total: number
  pipelines_running: number
  pipelines_scheduled: number
  pipelines_error: number
  runs_today: number
  runs_last_hour: number
  records_in_last_15m: number
  records_out_last_15m: number
  bytes_in_last_15m: number
  bytes_out_last_15m: number
  errors_last_15m: number
  avg_duration_last_hour_s?: number | null
  per_pipeline?: PerPipelineStat[]
  chart?: StatsChart
  sparkline?: StatsSeriesPoint[]
  series?: StatsSeriesPoint[]
}

export interface SinkDisposition {
  delivered?: number
  failed?: number
  dlq?: number
  skipped?: number
  [key: string]: number | string | undefined
}

export interface DbDisposition {
  dlq_count?: number
  records_failed?: number
  dlq_succeeded?: number
  dlq_failed?: number
  per_sink?: Record<string, SinkDisposition>
  spool?: Record<string, unknown> | null
}

export interface RunRecord {
  run_id: string
  pipeline: string
  status: string
  outcome?: string | null
  started_at?: string | null
  finished_at?: string | null
  records_in: number
  records_out: number
  records_skipped: number
  records_failed?: number
  bytes_in: number
  bytes_out: number
  dlq_count: number
  dlq_succeeded?: number
  dlq_failed?: number
  disposition?: DbDisposition | Record<string, SinkDisposition | number | string> | null
  spool?: Record<string, unknown> | null
  error?: string | null
  errors?: string[]
  node?: string | null
}

export interface SchemaItem {
  path: string
  type: string
  size_bytes: number
  schema_file?: string
}

export interface MibItem {
  name: string
  raw_available: boolean
  raw_file?: string | null
  raw_size_bytes?: number | null
  raw_origin?: string | null
  compiled_available: boolean
  compiled_file?: string | null
  compiled_size_bytes?: number | null
}

export interface MibUploadResult {
  filename?: string
  module?: string
  target_status?: string
  compiled?: string[]
  imports?: string[]
  builtin_imports?: string[]
  local_imports?: string[]
  resolved_imports?: string[]
  unresolved_imports?: string[]
  results?: Record<string, string>
  resolve_missing?: boolean
  permissive?: boolean
  stack?: string
  error?: string
  detail?: string
}

export interface MibDownloadResult {
  compiled?: string[]
  results?: Record<string, string>
  mib_dir?: string
  mib_source_dir?: string
  permissive?: boolean
  stack?: string
  detail?: string
}

export interface PluginFieldSchema {
  name: string
  type?: string
  required?: boolean
  default?: unknown
  description?: string
  secret?: boolean
  multiline?: boolean
  choices?: string[]
}

export interface PluginDetail {
  name: string
  class_name?: string
  summary?: string
  description?: string
  required_fields?: string[]
  common_optional_fields?: string[]
  fields?: PluginFieldSchema[]
  field_count?: number
}

export interface PluginsResponse {
  sources: string[]
  sinks: string[]
  serializers: string[]
  transforms: string[]
  details?: {
    sources?: PluginDetail[]
    sinks?: PluginDetail[]
    serializers?: PluginDetail[]
    transforms?: PluginDetail[]
  }
  schema_mismatch?: Record<string, Record<string, unknown>>
  schema_version?: string
}

export interface AiStatusResponse {
  enabled: boolean
  provider?: string
  model?: string
  schema_version?: string
}

export interface AiConfigResponse {
  provider?: string
  api_key_set?: boolean
  api_key_hint?: string | null
  model?: string | null
  base_url?: string | null
  source?: string | null
  enabled?: boolean
}

export interface AiConfigPayload {
  provider?: string
  api_key?: string | null
  model?: string | null
  base_url?: string | null
}

export interface AiSuggestResponse {
  explanation?: string
  yaml?: string
  valid?: boolean
  issues?: string[]
  redacted_fields?: string[]
  [key: string]: unknown
}

export interface ApiKeyMetadata {
  name: string
  key_prefix: string
  role: UserRole
  allowed_pipelines: string[] | null
  created_by: string | null
  created_at: string
  expires_at: string | null
  last_used_at: string | null
  revoked: boolean
  revoked_at: string | null
}

export interface ApiKeyListResponse {
  keys: ApiKeyMetadata[]
  count: number
}

export interface ApiKeyCreateResponse extends ApiKeyMetadata {
  key: string
}

export interface AuditLogItem {
  id: string
  timestamp: string
  actor: string
  role: string
  method: string
  path: string
  resource_type: string | null
  resource_id: string | null
  status_code: number
  request_id: string | null
  summary: Record<string, unknown> | null
}

export interface AuditLogResponse {
  items: AuditLogItem[]
  total: number
  limit: number
  offset: number
}
