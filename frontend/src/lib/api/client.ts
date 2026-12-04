import axios, { type AxiosRequestConfig } from 'axios'
import { clearAdminSession, getAdminSession } from '@/lib/auth/session'

export type ApiEnvelope<T> = {
  code: number
  msg: string
  trace_id: string
  data: T
}
export type ApiValidationIssue = { loc: string[]; msg: string; type: string }
function validationIssues(data: unknown): ApiValidationIssue[] {
  if (
    typeof data !== 'object' ||
    data === null ||
    !('errors' in data) ||
    !Array.isArray(data.errors)
  )
    return []
  return data.errors.flatMap((issue: unknown) => {
    if (
      typeof issue !== 'object' ||
      issue === null ||
      !('loc' in issue) ||
      !Array.isArray(issue.loc) ||
      !('msg' in issue) ||
      typeof issue.msg !== 'string'
    )
      return []
    return [
      {
        loc: issue.loc
          .filter(
            (part): part is string | number =>
              typeof part === 'string' || typeof part === 'number',
          )
          .map(String),
        msg: issue.msg,
        type:
          'type' in issue && typeof issue.type === 'string' ? issue.type : '',
      },
    ]
  })
}
function errorReason(data: unknown): string | undefined {
  if (
    typeof data === 'object' &&
    data !== null &&
    'reason' in data &&
    typeof data.reason === 'string' &&
    /^[a-z][a-z0-9_]{0,63}$/.test(data.reason)
  )
    return data.reason
  return undefined
}

export class ApiError extends Error {
  constructor(
    message: string,
    readonly status?: number,
    readonly code?: number,
    readonly traceId?: string,
    readonly validationIssues: ApiValidationIssue[] = [],
    readonly reason?: string,
  ) {
    super(message)
    this.name = 'ApiError'
  }
}
export const http = axios.create({
  baseURL: '/api/v1',
  timeout: 30_000,
  headers: { Accept: 'application/json' },
})
function isEnvelope(value: unknown): value is ApiEnvelope<unknown> {
  return (
    typeof value === 'object' &&
    value !== null &&
    'code' in value &&
    typeof value.code === 'number' &&
    'msg' in value &&
    typeof value.msg === 'string' &&
    'trace_id' in value &&
    typeof value.trace_id === 'string' &&
    'data' in value
  )
}

function responseError(
  payload: unknown,
  fallback: string,
  status?: number,
): ApiError {
  if (!isEnvelope(payload)) return new ApiError(fallback, status)
  return new ApiError(
    payload.msg || fallback,
    status,
    payload.code,
    payload.trace_id,
    validationIssues(payload.data),
    errorReason(payload.data),
  )
}

export function unwrapEnvelope<T>(payload: unknown): T {
  if (!isEnvelope(payload)) throw new ApiError('服务响应格式无效')
  if (payload.code !== 10000) throw responseError(payload, '请求失败')
  return payload.data as T
}

function requestSession(path: string, auth: boolean) {
  if (!path.startsWith('/') || path.startsWith('//') || path.includes('://'))
    throw new ApiError('API 路径必须是应用内路径')
  const session = auth ? getAdminSession() : null
  if (auth && !session) throw new ApiError('请先登录管理员账号', 401)
  return session
}

function expireSession(token: string | undefined) {
  if (!token || getAdminSession()?.token !== token) return
  clearAdminSession()
  window.dispatchEvent(new Event('rag-anchor:session-expired'))
}

export async function apiRequest<T>({
  path,
  auth = false,
  onTraceId,
  ...config
}: Omit<AxiosRequestConfig, 'url' | 'baseURL' | 'headers' | 'auth'> & {
  path: string
  auth?: boolean
  onTraceId?: (traceId: string) => void
}): Promise<T> {
  const session = requestSession(path, auth)
  try {
    const response = await http.request<unknown>({
      ...config,
      url: path,
      headers: session
        ? { Authorization: `Bearer ${session.token}` }
        : undefined,
    })
    const data = unwrapEnvelope<T>(response.data)
    if (onTraceId && isEnvelope(response.data))
      onTraceId(response.data.trace_id)
    return data
  } catch (error) {
    if (axios.isCancel(error) || error instanceof ApiError) throw error
    if (axios.isAxiosError(error)) {
      if (error.response?.status === 401) expireSession(session?.token)
      throw responseError(
        error.response?.data,
        error.code === 'ECONNABORTED'
          ? '请求超时，请稍后重试'
          : '请求失败，请检查服务连接',
        error.response?.status,
      )
    }
    throw error
  }
}

const maxPdfBytes = 20 * 1024 * 1024
const maxErrorBytes = 32 * 1024

async function boundedBlob(response: Response, limit: number) {
  const reader = response.body?.getReader()
  if (!reader) return
  const parts: BlobPart[] = []
  let bytes = 0
  try {
    if (Number(response.headers.get('Content-Length')) > limit) return
    for (;;) {
      const { done, value } = await reader.read()
      if (done) break
      bytes += value.byteLength
      if (bytes > limit) return
      parts.push(value)
    }
  } finally {
    await reader.cancel().catch(() => undefined)
    reader.releaseLock()
  }
  return new Blob(parts, { type: response.headers.get('Content-Type') ?? '' })
}

async function readErrorEnvelope(response: Response): Promise<unknown> {
  if (
    response.headers.get('Content-Type')?.split(';')[0]?.trim() !==
    'application/json'
  ) {
    await response.body?.cancel().catch(() => undefined)
    return
  }
  try {
    const body = await boundedBlob(response, maxErrorBytes)
    return body ? (JSON.parse(await body.text()) as unknown) : undefined
  } catch {
    // Preserve the HTTP error when its optional JSON body cannot be read.
    return undefined
  }
}

export async function fetchPdfAttachment(path: string, signal: AbortSignal) {
  const session = requestSession(path, true)
  const controller = new AbortController()
  const cancel = () => controller.abort(signal.reason)
  signal.addEventListener('abort', cancel, { once: true })
  if (signal.aborted) cancel()
  let timedOut = false
  const timer = setTimeout(() => {
    if (controller.signal.aborted) return
    timedOut = true
    controller.abort()
  }, 30_000)
  try {
    const response = await fetch('/api/v1' + path, {
      cache: 'no-store',
      redirect: 'error',
      signal: controller.signal,
      headers: {
        Accept: 'application/pdf',
        Authorization: `Bearer ${session?.token}`,
      },
    })
    if (response.status === 401) expireSession(session?.token)
    if (!response.ok)
      throw responseError(
        await readErrorEnvelope(response),
        '无法下载文字版 PDF。',
        response.status,
      )
    if (
      response.headers.get('Content-Type') !== 'application/pdf' ||
      !response.body
    ) {
      await response.body?.cancel().catch(() => undefined)
      throw new ApiError('无法下载文字版 PDF。', response.status)
    }
    const pdf = await boundedBlob(response, maxPdfBytes)
    if (!pdf) throw new ApiError('文字版 PDF 超过下载大小限制。')
    if (!pdf.size) throw new ApiError('文字版 PDF 内容为空。')
    return pdf
  } catch (error) {
    if (signal.aborted) throw signal.reason
    if (timedOut) throw new ApiError('下载超时，请稍后重试。')
    throw error
  } finally {
    clearTimeout(timer)
    signal.removeEventListener('abort', cancel)
  }
}
