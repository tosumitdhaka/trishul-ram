import { ArrowLeft, Construction } from 'lucide-react'
import { Link } from 'react-router-dom'
import { EmptyState } from '../components/EmptyState'

export interface PlaceholderPageProps {
  title: string
  wave: 'Wave 2' | 'Wave 3'
  description: string
  classicHash?: string
}

export function PlaceholderPage({ title, wave, description, classicHash }: PlaceholderPageProps) {
  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 16 }}>
      <h1 style={{ margin: 0, fontSize: 22, fontWeight: 700 }}>{title}</h1>
      <EmptyState
        icon={<Construction size={28} />}
        title={`${title} — Scheduled for ${wave}`}
        description={description}
        action={
          <div style={{ display: 'flex', gap: 8, justifyContent: 'center', flexWrap: 'wrap' }}>
            <Link to="/dashboard" className="tui-btn tui-btn-sm">
              <ArrowLeft size={14} /> Back to Dashboard
            </Link>
            {classicHash && (
              <a href={`/ui/${classicHash}`} className="tui-btn tui-btn-primary tui-btn-sm">
                Open in Classic UI
              </a>
            )}
          </div>
        }
      />
    </div>
  )
}
