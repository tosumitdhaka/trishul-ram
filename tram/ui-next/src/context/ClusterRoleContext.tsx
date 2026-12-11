import { createContext, useContext, type ReactNode } from 'react'

export const STANDBY_REASON = 'Unavailable on standby manager'

export interface ClusterRoleContextValue {
  isStandby: boolean
  role?: 'leader' | 'standby' | string
  leaderId?: string | null
  standbyReason: string
}

const ClusterRoleContext = createContext<ClusterRoleContextValue>({
  isStandby: false,
  role: undefined,
  leaderId: null,
  standbyReason: STANDBY_REASON,
})

export function ClusterRoleProvider({
  value,
  children,
}: {
  value: ClusterRoleContextValue
  children: ReactNode
}) {
  return <ClusterRoleContext.Provider value={value}>{children}</ClusterRoleContext.Provider>
}

export function useClusterRole(): ClusterRoleContextValue {
  return useContext(ClusterRoleContext)
}
