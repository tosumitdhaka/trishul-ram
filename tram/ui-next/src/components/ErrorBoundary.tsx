import { AlertTriangle, RotateCcw } from 'lucide-react'
import { Component, type ErrorInfo, type ReactNode } from 'react'

interface ErrorBoundaryProps {
  children: ReactNode
  fallbackTitle?: string
}

interface ErrorBoundaryState {
  hasError: boolean
  error: Error | null
}

export class ErrorBoundary extends Component<ErrorBoundaryProps, ErrorBoundaryState> {
  state: ErrorBoundaryState = { hasError: false, error: null }

  static getDerivedStateFromError(error: Error): ErrorBoundaryState {
    return { hasError: true, error }
  }

  componentDidCatch(error: Error, info: ErrorInfo): void {
    console.error('[ErrorBoundary] Uncaught render error:', error, info.componentStack)
  }

  private handleReset = (): void => {
    this.setState({ hasError: false, error: null })
  }

  private handleReload = (): void => {
    window.location.reload()
  }

  render(): ReactNode {
    if (!this.state.hasError) return this.props.children

    const title = this.props.fallbackTitle ?? 'Something went wrong'
    const message = this.state.error?.message || 'An unexpected rendering error occurred.'

    return (
      <div
        role="alert"
        data-testid="error-boundary"
        style={{
          minHeight: 240,
          display: 'flex',
          alignItems: 'center',
          justifyContent: 'center',
          padding: 24,
        }}
      >
        <div
          className="tui-card"
          style={{
            maxWidth: 480,
            width: '100%',
            padding: 24,
            display: 'flex',
            flexDirection: 'column',
            gap: 12,
          }}
        >
          <div style={{ display: 'flex', alignItems: 'center', gap: 10, color: 'var(--danger)' }}>
            <AlertTriangle size={20} aria-hidden="true" />
            <h2 style={{ margin: 0, fontSize: 16, fontWeight: 600 }}>{title}</h2>
          </div>
          <p style={{ margin: 0, fontSize: 13, color: 'var(--muted)', wordBreak: 'break-word' }}>
            {message}
          </p>
          <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap', marginTop: 4 }}>
            <button type="button" className="tui-btn tui-btn-primary" onClick={this.handleReload}>
              <RotateCcw size={14} aria-hidden="true" />
              Reload page
            </button>
            <button type="button" className="tui-btn" onClick={this.handleReset}>
              Try again
            </button>
          </div>
        </div>
      </div>
    )
  }
}
