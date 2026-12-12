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

export interface WsTicketResponse {
  ticket: string
  pipeline: string
  expires_in: number
}

export interface MetaResponse {
  version: string
  build_time?: string | null
  python_version?: string | null
  legacy_ui_enabled?: boolean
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
  db_path?: string | null
  detail?: string | null
  scheduler?: string
  pipelines_loaded?: number
  uptime?: string | null
  cluster?: string
  role?: 'leader' | 'standby'
  leader_id?: string | null
  fencing_epoch?: number
}

export interface QueuedRunInfo {
  run_id?: string
  requested_at?: string | null
  expires_at?: string | null
  [key: string]: unknown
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
  queued_run?: QueuedRunInfo | null
}

export interface PipelineDetail extends PipelineSummary {
  yaml?: string
  raw?: string
  serializer_in?: string | null
  transforms?: Array<{ type?: string } | string> | null
  on_error?: string | null
  dlq?: Record<string, unknown> | null
}

export interface PipelineRunReceipt {
  name?: string
  status?: string
  run_id?: string
  operation_id?: string
  expires_at?: string | null
  detail?: string
  [key: string]: unknown
}

export interface PlacementSlotStats {
  schedule_type?: string
  timestamp?: string | null
  uptime_seconds?: number
  records_in?: number
  records_out?: number
  records_skipped?: number
  dlq_count?: number
  error_count?: number
  bytes_in?: number
  bytes_out?: number
  stale?: boolean
  records_in_per_sec?: number
  records_out_per_sec?: number
  bytes_in_per_sec?: number
  bytes_out_per_sec?: number
}

export interface PlacementSlot {
  worker_index?: number
  worker_id?: string | null
  worker_url?: string | null
  run_id_prefix?: string | null
  current_run_id?: string | null
  status?: string
  restart_count?: number
  stats?: PlacementSlotStats | null
}

export interface PipelinePlacement {
  pipeline_name: string
  placement_group_id?: string | null
  status: string
  target_count?: number | string
  started_at?: string | null
  slot_count: number
  active_slots: number
  records_in?: number
  records_out?: number
  records_skipped?: number
  dlq_count?: number
  error_count?: number
  bytes_in?: number
  bytes_out?: number
  records_in_per_sec?: number
  records_out_per_sec?: number
  bytes_in_per_sec?: number
  bytes_out_per_sec?: number
  slots?: PlacementSlot[]
}

export interface LifecycleOperation {
  operation_id: string
  pipeline_name: string
  op_kind: string
  state: 'pending' | 'complete' | 'failed' | string
  attempt_id?: string | null
  detail?: string | null
  created_at?: string | null
  updated_at?: string | null
}

export interface PipelineVersion {
  version: number
  created_at?: string | null
  is_active?: boolean
  source?: string | null
}

export interface AlertRule {
  index: number
  name?: string | null
  condition: string
  action: 'webhook' | 'email' | string
  webhook_url?: string | null
  email_to?: string | null
  subject?: string | null
  cooldown_seconds?: number
  cron?: string | null
  timezone?: string | null
}

export interface AlertRulePayload {
  name?: string | null
  condition: string
  action: string
  webhook_url?: string | null
  email_to?: string | null
  subject?: string | null
  cooldown_seconds: number
  cron?: string | null
  timezone?: string | null
}

export interface AlertEvaluation {
  id: number | string
  pipeline_name: string
  rule_name?: string | null
  trigger_type?: string | null
  matched: boolean
  fired: boolean
  details?: Record<string, unknown> | null
  evaluated_at?: string | null
}

export interface DaemonScheduledJob {
  pipeline: string
  next_run?: string | null
  [key: string]: unknown
}

export interface DaemonStatusResponse {
  running?: boolean
  active_streams?: string[]
  scheduled_jobs?: DaemonScheduledJob[]
  [key: string]: unknown
}

export interface WorkerDrainStatus {
  draining?: boolean
  started_at?: string | null
  deadline_expired?: boolean
  idle?: boolean
  drained?: boolean
}

export interface WorkerLiveItem {
  pipeline_name?: string
  run_id?: string
  uptime_seconds?: number
  stats?: {
    records_in?: number
    records_out?: number
    bytes_in?: number
    bytes_out?: number
    error_count?: number
    [key: string]: unknown
  }
  [key: string]: unknown
}

export interface ClusterWorker {
  url?: string
  worker_id?: string
  ok: boolean
  active_runs?: number
  active_streams?: number
  running_pipelines?: string[]
  assigned_pipelines?: string[]
  running?: WorkerLiveItem[]
  streams?: WorkerLiveItem[]
  admission_state?: 'admitting' | 'draining' | 'drained' | 'expired' | string
  drain?: WorkerDrainStatus | null
  [key: string]: unknown
}

export interface ClusterNodesResponse {
  mode: string
  workers: ClusterWorker[]
  role?: 'leader' | 'standby'
  leader_id?: string | null
  fencing_epoch?: number
}

export interface ClusterStreamsResponse {
  mode: string
  streams: PipelinePlacement[]
}

export interface DlqEnvelopeSummary {
  id: string
  pipeline: string
  run_id: string
  stage: string
  error: string
  dlq_sink_error: string
  timestamp: string
  size_bytes: number
}

export interface DlqListResponse {
  spool_dir: string
  count: number
  items: DlqEnvelopeSummary[]
}

export interface DlqEnvelopeDetail {
  id: string
  size_bytes: number
  envelope: Record<string, unknown>
}

export interface GraphNode {
  name: string
  status: string
  schedule_type: string
  source_type: string
  sink_types: string[]
}

export interface GraphEdge {
  from: string
  to: string
  via_type: string
  target: string
}

export interface PipelineGraphResponse {
  nodes: GraphNode[]
  edges: GraphEdge[]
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
  bundled?: boolean
  readonly?: boolean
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
