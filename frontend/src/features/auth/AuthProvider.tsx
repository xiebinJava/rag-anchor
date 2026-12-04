import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useState,
  type ReactNode,
} from 'react'
import {
  clearAdminSession,
  getAdminSession,
  saveAdminSession,
  type AdminSession,
} from '@/lib/auth/session'
import { login, logout, type LoginCredentials } from './api'

const AuthContext = createContext<{
  session: AdminSession | null
  signIn: (credentials: LoginCredentials, signal: AbortSignal) => Promise<void>
  signOut: () => Promise<void>
} | null>(null)

export function AuthProvider({ children }: { children: ReactNode }) {
  const [session, setSession] = useState<AdminSession | null>(getAdminSession)
  const signIn = useCallback(
    async (credentials: LoginCredentials, signal: AbortSignal) => {
      const result = await login(credentials, signal)
      signal.throwIfAborted()
      const next = {
        token: result.token,
        expires_at: result.expires_at,
        username: result.username,
      }
      saveAdminSession(next)
      setSession(next)
    },
    [],
  )
  const signOut = useCallback(async () => {
    try {
      await logout()
    } catch {
      /* Local sign-out remains available while offline. */
    } finally {
      clearAdminSession()
      setSession(null)
    }
  }, [])

  useEffect(() => {
    const refresh = () => setSession(getAdminSession())
    window.addEventListener('rag-anchor:session-expired', refresh)
    window.addEventListener('focus', refresh)
    return () => {
      window.removeEventListener('rag-anchor:session-expired', refresh)
      window.removeEventListener('focus', refresh)
    }
  }, [])

  useEffect(() => {
    if (!session) return
    const expiresAt = Date.parse(session.expires_at)
    let timer: ReturnType<typeof window.setTimeout>
    function checkExpiry() {
      const remaining = expiresAt - Date.now()
      if (remaining <= 0) {
        clearAdminSession()
        setSession(null)
        return
      }
      timer = window.setTimeout(checkExpiry, Math.min(remaining, 2_147_483_647))
    }
    checkExpiry()
    return () => window.clearTimeout(timer)
  }, [session])
  return (
    <AuthContext.Provider value={{ session, signIn, signOut }}>
      {children}
    </AuthContext.Provider>
  )
}
export function useAuth() {
  const context = useContext(AuthContext)
  if (!context) throw new Error('AuthProvider is required')
  return context
}
