import { useQuery } from '@tanstack/react-query'
import { api } from './client'
import { getPollIntervalMs } from '../lib/storage'

export const queryKeys = {
  meta: ['meta'] as const,
  ready: ['ready'] as const,
  health: ['health'] as const,
  daemonStatus: ['daemon-status'] as const,
  pipelines: ['pipelines'] as const,
  pipeline: (name: string) => ['pipeline', name] as const,
  pipelinePlacement: (name: string) => ['pipeline-placement', name] as const,
  pipelineOperations: (name: string, params: { limit?: number; state?: string; op_kind?: string }) =>
    ['pipeline-operations', name, params] as const,
  pipelineVersions: (name: string) => ['pipeline-versions', name] as const,
  pipelineAlerts: (name: string) => ['pipeline-alerts', name] as const,
  pipelineAlertHistory: (name: string) => ['pipeline-alert-history', name] as const,
  pipelineGraph: ['pipeline-graph'] as const,
  clusterNodes: ['cluster-nodes'] as const,
  clusterStreams: ['cluster-streams'] as const,
  dlq: (params: { pipeline?: string; limit?: number }) => ['dlq', params] as const,
  plugins: ['plugins'] as const,
  templates: ['templates'] as const,
  configSchema: ['config-schema'] as const,
  stats: (params: { period?: string; granularity?: string; pipeline?: string }) =>
    ['stats', params] as const,
  runs: (params: { pipeline?: string; status?: string; from_dt?: string; limit?: number; offset?: number }) =>
    ['runs', params] as const,
  runsCount: (params: { pipeline?: string; status?: string; from_dt?: string }) =>
    ['runs-count', params] as const,
  run: (runId: string) => ['run', runId] as const,
  schemas: ['schemas'] as const,
  mibs: ['mibs'] as const,
  aiStatus: ['ai-status'] as const,
  aiConfig: ['ai-config'] as const,
  apiKeys: (includeRevoked: boolean) => ['api-keys', includeRevoked] as const,
  audit: (params: Record<string, unknown>) => ['audit', params] as const,
}

/** Cached once per session (staleTime: Infinity) — eliminates legacy 10s redundant polling. */
export function useMetaQuery() {
  return useQuery({
    queryKey: queryKeys.meta,
    queryFn: () => api.meta(),
    staleTime: Infinity,
    gcTime: Infinity,
    retry: 1,
  })
}

export function useReadyQuery(enabled = true) {
  return useQuery({
    queryKey: queryKeys.ready,
    queryFn: () => api.ready(),
    enabled,
    refetchInterval: () => getPollIntervalMs(),
    retry: 1,
  })
}

export function usePipelinesQuery(enabled = true) {
  return useQuery({
    queryKey: queryKeys.pipelines,
    queryFn: () => api.pipelines.list(),
    enabled,
    refetchInterval: () => getPollIntervalMs(),
  })
}

export function usePluginsQuery(enabled = true) {
  return useQuery({
    queryKey: queryKeys.plugins,
    queryFn: () => api.plugins(),
    enabled,
    staleTime: 60_000,
  })
}

export function useAiStatusQuery(enabled = true) {
  return useQuery({
    queryKey: queryKeys.aiStatus,
    queryFn: () => api.ai.status(),
    enabled,
    staleTime: 30_000,
    retry: false,
  })
}
