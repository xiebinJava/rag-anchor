import type { components } from '@/lib/api/generated'
import { apiRequest } from '@/lib/api/client'

export type LoginCredentials = components['schemas']['LoginRequest']
export type LoginResult = components['schemas']['TokenData']

export function login(credentials: LoginCredentials, signal?: AbortSignal) {
  return apiRequest<LoginResult>({
    path: '/auth/login',
    method: 'POST',
    data: credentials,
    signal,
  })
}
export function logout() {
  return apiRequest<null>({ path: '/auth/logout', method: 'POST', auth: true })
}
