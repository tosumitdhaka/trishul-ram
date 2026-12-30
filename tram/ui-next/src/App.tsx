import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { lazy, Suspense, useEffect } from 'react'
import { HashRouter, Navigate, Route, Routes, useLocation, useNavigate, useParams } from 'react-router-dom'
import { AppShell } from './components/AppShell'
import { ErrorBoundary } from './components/ErrorBoundary'
import { AuthProvider, useAuth } from './context/AuthContext'
import { ThemeProvider } from './context/ThemeContext'
import { ToastProvider } from './context/ToastContext'

const AuditPage = lazy(() => import('./pages/AuditPage').then((m) => ({ default: m.AuditPage })))
const ClusterPage = lazy(() => import('./pages/ClusterPage').then((m) => ({ default: m.ClusterPage })))
const DashboardPage = lazy(() => import('./pages/DashboardPage').then((m) => ({ default: m.DashboardPage })))
const DependencyGraphPage = lazy(() =>
  import('./pages/DependencyGraphPage').then((m) => ({ default: m.DependencyGraphPage })),
)
const EditorPage = lazy(() => import('./pages/EditorPage').then((m) => ({ default: m.EditorPage })))
const LoginPage = lazy(() => import('./pages/LoginPage').then((m) => ({ default: m.LoginPage })))
const MibsPage = lazy(() => import('./pages/MibsPage').then((m) => ({ default: m.MibsPage })))
const NodeDetailPage = lazy(() => import('./pages/NodeDetailPage').then((m) => ({ default: m.NodeDetailPage })))
const PipelineDetailPage = lazy(() =>
  import('./pages/PipelineDetailPage').then((m) => ({ default: m.PipelineDetailPage })),
)
const PipelinesPage = lazy(() => import('./pages/PipelinesPage').then((m) => ({ default: m.PipelinesPage })))
const PluginsPage = lazy(() => import('./pages/PluginsPage').then((m) => ({ default: m.PluginsPage })))
const RunDetailPage = lazy(() => import('./pages/RunDetailPage').then((m) => ({ default: m.RunDetailPage })))
const RunsPage = lazy(() => import('./pages/RunsPage').then((m) => ({ default: m.RunsPage })))
const SchemasPage = lazy(() => import('./pages/SchemasPage').then((m) => ({ default: m.SchemasPage })))
const SettingsPage = lazy(() => import('./pages/SettingsPage').then((m) => ({ default: m.SettingsPage })))
const WizardPage = lazy(() => import('./pages/WizardPage').then((m) => ({ default: m.WizardPage })))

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

function RouteFallback() {
  return (
    <div
      role="status"
      aria-live="polite"
      style={{
        minHeight: 200,
        display: 'flex',
        alignItems: 'center',
        justifyContent: 'center',
        color: 'var(--muted)',
        fontSize: 13,
      }}
    >
      Loading view…
    </div>
  )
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
      <ErrorBoundary fallbackTitle="Failed to load sign-in view">
        <Suspense fallback={<RouteFallback />}>
          <Routes>
            <Route path="/login" element={<LoginPage />} />
          </Routes>
        </Suspense>
      </ErrorBoundary>
    )
  }

  return (
    <AppShell>
      <ErrorBoundary key={location.pathname} fallbackTitle="This view encountered an error">
        <Suspense fallback={<RouteFallback />}>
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

            {/* Wave 2 routes */}
            <Route path="/pipelines" element={<PipelinesPage />} />
            <Route path="/pipelines/templates" element={<PipelinesPage />} />
            <Route path="/create" element={<WizardPage />} />
            <Route path="/editor" element={<EditorPage />} />
            <Route path="/editor/:name" element={<EditorPage />} />

            {/* Wave 3 routes */}
            <Route path="/pipelines/:name" element={<PipelineDetailPage />} />
            <Route path="/cluster" element={<ClusterPage />} />
            <Route path="/cluster/nodes/:workerId" element={<NodeDetailPage />} />
            <Route path="/graph" element={<DependencyGraphPage />} />

            <Route path="*" element={<Navigate to="/dashboard" replace />} />
          </Routes>
        </Suspense>
      </ErrorBoundary>
    </AppShell>
  )
}

export function App() {
  return (
    <ErrorBoundary fallbackTitle="TRAM Workbench failed to render">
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
    </ErrorBoundary>
  )
}
