import { KeyRound, LogIn, Network } from 'lucide-react'
import { useState, type FormEvent } from 'react'
import { useNavigate } from 'react-router-dom'
import { api, ApiError } from '../api/client'
import { useAuth } from '../context/AuthContext'
import { getApiConfig, saveApiConfig } from '../lib/storage'

export function LoginPage() {
  const { login, refreshSession } = useAuth()
  const navigate = useNavigate()
  const [username, setUsername] = useState('')
  const [password, setPassword] = useState('')
  const [apiKey, setApiKey] = useState(() => getApiConfig().apiKey)
  const [mode, setMode] = useState<'password' | 'apikey'>('password')
  const [error, setError] = useState('')
  const [submitting, setSubmitting] = useState(false)

  const handlePasswordSubmit = async (e: FormEvent) => {
    e.preventDefault()
    setError('')
    if (!username.trim() || !password) {
      setError('Enter both username and password.')
      return
    }
    setSubmitting(true)
    try {
      await login(username.trim(), password)
      navigate('/dashboard', { replace: true })
    } catch (err) {
      setError(err instanceof ApiError ? err.message : 'Login failed.')
    } finally {
      setSubmitting(false)
    }
  }

  const handleApiKeySubmit = async (e: FormEvent) => {
    e.preventDefault()
    setError('')
    if (!apiKey.trim()) {
      setError('Enter an API key.')
      return
    }
    setSubmitting(true)
    const { baseUrl, apiKey: prevKey } = getApiConfig()
    try {
      saveApiConfig(baseUrl, apiKey.trim())
      await api.auth.session()
      await refreshSession()
      navigate('/dashboard', { replace: true })
    } catch (err) {
      if (err instanceof ApiError && err.status === 401) {
        saveApiConfig(baseUrl, '')
        setError(err.message || 'Invalid API key.')
      } else {
        saveApiConfig(baseUrl, prevKey)
        setError(err instanceof ApiError ? err.message : 'API key verification failed.')
      }
    } finally {
      setSubmitting(false)
    }
  }

  return (
    <div
      style={{
        minHeight: '100vh',
        display: 'flex',
        alignItems: 'center',
        justifyContent: 'center',
        padding: 20,
        backgroundColor: 'var(--bg)',
      }}
    >
      <main id="main-content" tabIndex={-1} className="tui-card" style={{ width: '100%', maxWidth: 420, padding: 24 }}>
        <div style={{ display: 'flex', alignItems: 'center', gap: 10, marginBottom: 16 }}>
          <Network size={22} style={{ color: 'var(--accent)' }} aria-hidden="true" />
          <h1 style={{ margin: 0, fontSize: 20, fontWeight: 700 }}>Sign in to TRAM</h1>
        </div>

        <p style={{ margin: '0 0 18px', fontSize: 13, color: 'var(--muted)' }}>
          Authenticate with your operator account or an API key to access the workbench.
        </p>

        <div
          className="tui-segmented"
          style={{ display: 'flex', width: '100%', marginBottom: 16 }}
          role="tablist"
          aria-label="Authentication method"
        >
          <button
            type="button"
            role="tab"
            aria-selected={mode === 'password'}
            className={`tui-segmented-btn ${mode === 'password' ? 'is-active' : ''}`}
            onClick={() => { setMode('password'); setError('') }}
            style={{ flex: 1, minHeight: 34 }}
            data-testid="login-tab-password"
          >
            <LogIn size={14} aria-hidden="true" />
            Username &amp; Password
          </button>
          <button
            type="button"
            role="tab"
            aria-selected={mode === 'apikey'}
            className={`tui-segmented-btn ${mode === 'apikey' ? 'is-active' : ''}`}
            onClick={() => { setMode('apikey'); setError('') }}
            style={{ flex: 1, minHeight: 34 }}
            data-testid="login-tab-apikey"
          >
            <KeyRound size={14} aria-hidden="true" />
            API Key
          </button>
        </div>

        {error && (
          <div
            role="alert"
            data-testid="login-error"
            style={{
              marginBottom: 14,
              padding: '8px 10px',
              borderRadius: 'var(--tui-radius-sm)',
              backgroundColor: 'var(--danger-bg)',
              border: '1px solid var(--danger-border)',
              color: 'var(--danger)',
              fontSize: 13,
            }}
          >
            {error}
          </div>
        )}

        {mode === 'password' ? (
          <form onSubmit={(e) => void handlePasswordSubmit(e)} style={{ display: 'flex', flexDirection: 'column', gap: 12 }}>
            <label style={{ display: 'flex', flexDirection: 'column', gap: 4, fontSize: 13 }}>
              <span>Username</span>
              <input
                type="text"
                className="tui-input"
                autoComplete="username"
                value={username}
                onChange={(e) => setUsername(e.target.value)}
                data-testid="login-username"
                required
              />
            </label>
            <label style={{ display: 'flex', flexDirection: 'column', gap: 4, fontSize: 13 }}>
              <span>Password</span>
              <input
                type="password"
                className="tui-input"
                autoComplete="current-password"
                value={password}
                onChange={(e) => setPassword(e.target.value)}
                data-testid="login-password"
                required
              />
            </label>
            <button
              type="submit"
              className="tui-btn tui-btn-primary"
              disabled={submitting}
              data-testid="login-submit"
              style={{ marginTop: 4 }}
            >
              {submitting ? 'Signing in…' : 'Sign in'}
            </button>
          </form>
        ) : (
          <form onSubmit={(e) => void handleApiKeySubmit(e)} style={{ display: 'flex', flexDirection: 'column', gap: 12 }}>
            <label style={{ display: 'flex', flexDirection: 'column', gap: 4, fontSize: 13 }}>
              <span>X-API-Key</span>
              <input
                type="password"
                className="tui-input mono"
                value={apiKey}
                onChange={(e) => setApiKey(e.target.value)}
                placeholder="tram_…"
                data-testid="login-apikey"
                required
              />
            </label>
            <button
              type="submit"
              className="tui-btn tui-btn-primary"
              disabled={submitting}
              data-testid="login-apikey-submit"
              style={{ marginTop: 4 }}
            >
              {submitting ? 'Verifying…' : 'Continue with API Key'}
            </button>
          </form>
        )}
      </main>
    </div>
  )
}
