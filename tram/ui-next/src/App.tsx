import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { useEffect } from 'react'
import { HashRouter, Navigate, Route, Routes, useLocation, useNavigate, useParams } from 'react-router-dom'
import { AppShell } from './components/AppShell'
import { AuthProvider, useAuth } from './context/AuthContext'
import { ThemeProvider } from './context/ThemeContext'
import { ToastProvider } from './context/ToastContext'
import { AuditPage } from './pages/AuditPage'
import { DashboardPage } from './pages/DashboardPage'
import { LoginPage } from './pages/LoginPage'
import { MibsPage } from './pages/MibsPage'
import { PlaceholderPage } from './pages/PlaceholderPage'
import { PluginsPage } from './pages/PluginsPage'
import { RunDetailPage } from './pages/RunDetailPage'
import { RunsPage } from './pages/RunsPage'
import { SchemasPage } from './pages/SchemasPage'
import { SettingsPage } from './pages/SettingsPage'

const queryClient = new QueryClient({
  defaultOptions: {
    queries: {
      retry: 1,
      refetchOnWindowFocus: false,
    },
  },
})


function LegacyDetailRedirect() {
  const { name = '' } = useParams()
  const location = useLocation()
  return <Navigate to={`/pipelines/${encodeURIComponent(name)}${location.search}`} replace />
}

function LegacyPathRedirect({ to }: { to: string }) {
  const location = useLocation()
  return <Navigate to={`${to}${location.search}`} replace />
}

function AppRoutes() {
  const { loading, requiresLogin } = useAuth()
  const location = useLocation()
  const navigate = useNavigate()

  useEffect(() => {
    if (!loading && requiresLogin && location.pathname !== '/login') {
      navigate('/login', { replace: true })
    }
  }, [loading, requiresLogin, location.pathname, navigate])

  if (loading) {
    return (
      <div
        style={{
          minHeight: '100vh',
          display: 'flex',
          alignItems: 'center',
          justifyContent: 'center',
          backgroundColor: 'var(--bg)',
          color: 'var(--muted)',
          fontSize: 14,
        }}
      >
        Loading TRAM Workbench…
      </div>
    )
  }

  if (location.pathname === '/login') {
    return (
      <Routes>
        <Route path="/login" element={<LoginPage />} />
      </Routes>
    )
  }

  return (
    <AppShell>
      <Routes>
        <Route path="/" element={<Navigate to="/dashboard" replace />} />
        <Route path="/detail/:name" element={<LegacyDetailRedirect />} />
        <Route path="/wizard" element={<LegacyPathRedirect to="/create" />} />
        <Route path="/templates" element={<LegacyPathRedirect to="/pipelines/templates" />} />
        <Route path="/dashboard" element={<DashboardPage />} />
        <Route path="/runs" element={<RunsPage />} />
        <Route path="/runs/:runId" element={<RunDetailPage />} />
        <Route path="/schemas" element={<SchemasPage />} />
        <Route path="/mibs" element={<MibsPage />} />
        <Route path="/plugins" element={<PluginsPage />} />
        <Route path="/settings" element={<SettingsPage />} />
        <Route path="/audit" element={<AuditPage />} />

        {/* Wave 2 & Wave 3 placeholder routes */}
        <Route
          path="/pipelines"
          element={
            <PlaceholderPage
              title="Pipelines"
              wave="Wave 2"
              description="Pipeline management, bulk actions, clone, import conflict diff, and templates."
              classicHash="#pipelines"
            />
          }
        />
        <Route
          path="/pipelines/templates"
          element={
            <PlaceholderPage
              title="Pipeline Templates"
              wave="Wave 2"
              description="Built-in reference pipeline templates catalog."
              classicHash="#templates"
            />
          }
        />
        <Route
          path="/pipelines/:name"
          element={
            <PlaceholderPage
              title="Pipeline Detail"
              wave="Wave 3"
              description="Pipeline detail tabs (Runs, Operations, Config, Versions, Alerts) and live log streaming."
              classicHash="#pipelines"
            />
          }
        />
        <Route
          path="/create"
          element={
            <PlaceholderPage
              title="Create Pipeline Wizard"
              wave="Wave 2"
              description="5-step guided pipeline wizard with schema-driven forms and AI generate."
              classicHash="#create"
            />
          }
        />
        <Route
          path="/editor"
          element={
            <PlaceholderPage
              title="YAML Editor"
              wave="Wave 2"
              description="CodeMirror 6 YAML editor with inline dry-run lint diagnostics and AI workbench."
              classicHash="#editor"
            />
          }
        />
        <Route
          path="/editor/:name"
          element={
            <PlaceholderPage
              title="Edit Pipeline YAML"
              wave="Wave 2"
              description="CodeMirror 6 YAML editor with secret reveal and diff preview."
              classicHash="#editor"
            />
          }
        />
        <Route
          path="/cluster"
          element={
            <PlaceholderPage
              title="Cluster & Workers"
              wave="Wave 3"
              description="HA Leader/Standby telemetry, worker admission drain/resume, and DLQ triage."
              classicHash="#cluster"
            />
          }
        />
        <Route
          path="/cluster/nodes/:workerId"
          element={
            <PlaceholderPage
              title="Cluster Node Detail"
              wave="Wave 3"
              description="Per-worker lease, assigned pipelines, and drain diagnostics."
              classicHash="#cluster"
            />
          }
        />
        <Route
          path="/graph"
          element={
            <PlaceholderPage
              title="Pipeline Dependency Graph"
              wave="Wave 3"
              description="Interactive DAG showing producer-to-consumer pipeline chains."
            />
          }
        />

        <Route path="*" element={<Navigate to="/dashboard" replace />} />
      </Routes>
    </AppShell>
  )
}

export function App() {
  return (
    <QueryClientProvider client={queryClient}>
      <ThemeProvider>
        <ToastProvider>
          <AuthProvider>
            <HashRouter>
              <AppRoutes />
            </HashRouter>
          </AuthProvider>
        </ToastProvider>
      </ThemeProvider>
    </QueryClientProvider>
  )
}
