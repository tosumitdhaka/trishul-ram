/* Shared same-origin localStorage keys (compatible with legacy tram/ui/)
 * plus tram_v2_* namespaced preferences for ui-next. */

export const STORAGE_KEYS = {
  // Shared with legacy tram/ui/
  BASE_URL: 'tram_base_url',
  API_KEY: 'tram_api_key',
  AUTH_TOKEN: 'tram_auth_token',
  AUTH_USER: 'tram_auth_user',
  THEME: 'tram_theme',
  POLL_INTERVAL: 'tram_poll_interval',
  DASH_CHART_METRIC: 'tram_dash_chart_metric',
  DASH_PERIOD: 'tram_dash_period',
  DASH_GRANULARITY: 'tram_dash_granularity',
  // ui-next only
  SIDEBAR_COLLAPSED: 'tram_v2_sidebar_collapsed',
  EDITOR_DRAFT: 'tram_v2_editor_draft',
} as const

export type ThemeMode = 'dark' | 'light'
export type ChartMetric = 'bytes_processed' | 'records_out'
export type ChartPeriod = '1h' | '6h' | '24h'
export type ChartGranularity = '5m' | '15m' | '1h'

export function safeGetItem(key: string): string | null {
  try {
    return window.localStorage.getItem(key)
  } catch {
    return null
  }
}

export function safeSetItem(key: string, value: string): void {
  try {
    window.localStorage.setItem(key, value)
  } catch {
    /* ignore quota/private-mode errors */
  }
}

export function safeRemoveItem(key: string): void {
  try {
    window.localStorage.removeItem(key)
  } catch {
    /* ignore */
  }
}

export function getApiConfig(): { baseUrl: string; apiKey: string } {
  const storedBase = safeGetItem(STORAGE_KEYS.BASE_URL)
  return {
    baseUrl: storedBase && storedBase.trim() ? storedBase.trim().replace(/\/+$/, '') : window.location.origin,
    apiKey: safeGetItem(STORAGE_KEYS.API_KEY) || '',
  }
}

export function saveApiConfig(baseUrl: string, apiKey: string): void {
  const cleanBase = baseUrl.trim().replace(/\/+$/, '')
  if (cleanBase && cleanBase !== window.location.origin) {
    safeSetItem(STORAGE_KEYS.BASE_URL, cleanBase)
  } else if (cleanBase) {
    safeSetItem(STORAGE_KEYS.BASE_URL, cleanBase)
  } else {
    safeRemoveItem(STORAGE_KEYS.BASE_URL)
  }
  if (apiKey.trim()) {
    safeSetItem(STORAGE_KEYS.API_KEY, apiKey.trim())
  } else {
    safeRemoveItem(STORAGE_KEYS.API_KEY)
  }
}

export function getAuthToken(): string {
  return safeGetItem(STORAGE_KEYS.AUTH_TOKEN) || ''
}

export function setAuthToken(token: string, username?: string | null): void {
  if (token) {
    safeSetItem(STORAGE_KEYS.AUTH_TOKEN, token)
    if (username) safeSetItem(STORAGE_KEYS.AUTH_USER, username)
  } else {
    safeRemoveItem(STORAGE_KEYS.AUTH_TOKEN)
    safeRemoveItem(STORAGE_KEYS.AUTH_USER)
  }
}

export function getStoredTheme(): ThemeMode {
  const v = safeGetItem(STORAGE_KEYS.THEME)
  return v === 'light' || v === 'dark' ? v : 'dark'
}

export function saveTheme(theme: ThemeMode): void {
  safeSetItem(STORAGE_KEYS.THEME, theme)
}

export const MIN_POLL_INTERVAL_SECONDS = 2

export const MAX_POLL_INTERVAL_SECONDS = 300

function normalizePollInterval(seconds: number): number {
  if (!Number.isFinite(seconds) || seconds < 0) return 10
  if (seconds === 0) return 0
  return Math.min(MAX_POLL_INTERVAL_SECONDS, Math.max(MIN_POLL_INTERVAL_SECONDS, seconds))
}

export function getPollIntervalSeconds(): number {
  return normalizePollInterval(Number(safeGetItem(STORAGE_KEYS.POLL_INTERVAL)?.trim() || '10'))
}

export function getPollIntervalMs(): number | false {
  const sec = getPollIntervalSeconds()
  return sec > 0 ? sec * 1000 : false
}

export function savePollIntervalSeconds(seconds: number): void {
  safeSetItem(STORAGE_KEYS.POLL_INTERVAL, String(normalizePollInterval(seconds)))
}

export function getSidebarCollapsed(): boolean {
  return safeGetItem(STORAGE_KEYS.SIDEBAR_COLLAPSED) === 'true'
}

export function setSidebarCollapsed(collapsed: boolean): void {
  safeSetItem(STORAGE_KEYS.SIDEBAR_COLLAPSED, collapsed ? 'true' : 'false')
}

export function getDashChartMetric(fallback: ChartMetric = 'bytes_processed'): ChartMetric {
  const v = safeGetItem(STORAGE_KEYS.DASH_CHART_METRIC)
  return v === 'bytes_processed' || v === 'records_out' ? v : fallback
}

export function getDashPeriod(fallback: ChartPeriod = '1h'): ChartPeriod {
  const v = safeGetItem(STORAGE_KEYS.DASH_PERIOD)
  return v === '1h' || v === '6h' || v === '24h' ? v : fallback
}

export function getDashGranularity(fallback: ChartGranularity = '5m'): ChartGranularity {
  const v = safeGetItem(STORAGE_KEYS.DASH_GRANULARITY)
  return v === '5m' || v === '15m' || v === '1h' ? v : fallback
}
