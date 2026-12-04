export type AdminSession = {
  token: string
  expires_at: string
  username?: string
}
const KEY = 'rag-anchor:admin-session'
export function clearAdminSession() {
  try {
    window.sessionStorage.removeItem(KEY)
  } catch {
    /* Storage can be unavailable. */
  }
}
export function getAdminSession(): AdminSession | null {
  try {
    const raw = window.sessionStorage.getItem(KEY)
    if (!raw) return null
    const value: unknown = JSON.parse(raw)
    if (
      typeof value === 'object' &&
      value !== null &&
      'token' in value &&
      typeof value.token === 'string' &&
      value.token.length > 0 &&
      'expires_at' in value &&
      typeof value.expires_at === 'string' &&
      Date.parse(value.expires_at) > Date.now()
    )
      return {
        token: value.token,
        expires_at: value.expires_at,
        username:
          'username' in value && typeof value.username === 'string'
            ? value.username
            : undefined,
      }
  } catch {
    /* Invalid sessions fail closed. */
  }
  clearAdminSession()
  return null
}
export function saveAdminSession(session: AdminSession) {
  if (
    !session.token ||
    !Number.isFinite(Date.parse(session.expires_at)) ||
    Date.parse(session.expires_at) <= Date.now()
  )
    throw new Error('Invalid administrator session')
  window.sessionStorage.setItem(KEY, JSON.stringify(session))
}
