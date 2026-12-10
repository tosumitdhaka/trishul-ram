import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useState,
  type ReactNode,
} from 'react'
import { api, ApiError, setSuppressUnauthorized } from '../api/client'
import type { AuthSession, UserRole } from '../api/types'
import { safeRemoveItem, setAuthToken, STORAGE_KEYS } from '../lib/storage'

const ROLE_RANK: Record<UserRole, number> = {
  viewer: 1,
  operator: 2,
  admin: 3,
}

const DEFAULT_OFFLINE_SESSION: AuthSession = {
  authenticated: false,
  auth_mode: 'anonymous',
  actor: 'anonymous',
  username: null,
  role: 'viewer',
  allowed_pipelines: null,
  browser_auth_enabled: false,
}

function globMatch(pattern: string, value: string): boolean {
  const escaped = pattern.replace(/[.+^${}()|[\]\\]/g, '\\$&').replace(/\*/g, '.*').replace(/\?/g, '.')
  return new RegExp(`^${escaped}$`).test(value)
}

export interface AuthContextValue {
  session: AuthSession | null
  loading: boolean
  requiresLogin: boolean
  role: UserRole
  hasRole: (minRole: UserRole) => boolean
  allowsPipeline: (pipelineName: string) => boolean
  login: (username: string, password: string) => Promise<void>
  logout: () => Promise<void>
  refreshSession: () => Promise<void>
}

const AuthContext = createContext<AuthContextValue | null>(null)

export function AuthProvider({ children }: { children: ReactNode }) {
  const [session, setSession] = useState<AuthSession | null>(null)
  const [loading, setLoading] = useState(true)
  const [requiresLogin, setRequiresLogin] = useState(false)

  const refreshSession = useCallback(async () => {
    setLoading(true)
    setSuppressUnauthorized(true)
    try {
      const data = await api.auth.session()
      setSession(data)
      setRequiresLogin(false)
    } catch (err) {
      if (err instanceof ApiError && err.status === 401) {
        setSession(null)
        setRequiresLogin(true)
      } else {
        // Fallback if backend is unreachable or offline: least-privilege viewer role
        setSession(DEFAULT_OFFLINE_SESSION)
        setRequiresLogin(false)
      }
    } finally {
      setSuppressUnauthorized(false)
      setLoading(false)
    }
  }, [])

  useEffect(() => {
    void refreshSession()
  }, [refreshSession])

  useEffect(() => {
    const onUnauthorized = () => {
      setAuthToken('')
      safeRemoveItem(STORAGE_KEYS.API_KEY)
      setSession(null)
      setRequiresLogin(true)
    }
    window.addEventListener('tram:unauthorized', onUnauthorized)
    return () => window.removeEventListener('tram:unauthorized', onUnauthorized)
  }, [])

  const login = useCallback(
    async (username: string, password: string) => {
      // Clear any stale X-API-Key so it cannot shadow Bearer authentication
      safeRemoveItem(STORAGE_KEYS.API_KEY)
      const res = await api.auth.login(username, password)
      setAuthToken(res.token, res.username)
      await refreshSession()
    },
    [refreshSession],
  )

  const logout = useCallback(async () => {
    setAuthToken('')
    safeRemoveItem(STORAGE_KEYS.API_KEY)
    safeRemoveItem(STORAGE_KEYS.AUTH_USER)
    await refreshSession()
  }, [refreshSession])

  const role: UserRole = session?.role ?? 'viewer'

  const hasRole = useCallback(
    (minRole: UserRole) => {
      if (!session) return false
      return (ROLE_RANK[session.role] ?? 0) >= ROLE_RANK[minRole]
    },
    [session],
  )

  const allowsPipeline = useCallback(
    (pipelineName: string) => {
      if (!session) return false
      if (session.allowed_pipelines === null || session.allowed_pipelines === undefined) return true
      return session.allowed_pipelines.some((pat) => globMatch(pat, pipelineName))
    },
    [session],
  )

  const value = useMemo<AuthContextValue>(
    () => ({
      session,
      loading,
      requiresLogin,
      role,
      hasRole,
      allowsPipeline,
      login,
      logout,
      refreshSession,
    }),
    [session, loading, requiresLogin, role, hasRole, allowsPipeline, login, logout, refreshSession],
  )

  return <AuthContext.Provider value={value}>{children}</AuthContext.Provider>
}

export function useAuth(): AuthContextValue {
  const ctx = useContext(AuthContext)
  if (!ctx) throw new Error('useAuth must be used within AuthProvider')
  return ctx
}
