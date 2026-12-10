import type { ReactNode } from 'react'
import type { UserRole } from '../api/types'
import { useAuth } from '../context/AuthContext'

export interface RbacGuardProps {
  minRole: UserRole
  pipeline?: string
  fallback?: ReactNode
  children: ReactNode
}

export function RbacGuard({ minRole, pipeline, fallback = null, children }: RbacGuardProps) {
  const { hasRole, allowsPipeline } = useAuth()
  const okRole = hasRole(minRole)
  const okPipeline = pipeline ? allowsPipeline(pipeline) : true
  if (!okRole || !okPipeline) return <>{fallback}</>
  return <>{children}</>
}
