import { afterEach, beforeEach, expect, test, vi } from 'vitest'
import { saveAdminSession } from '@/lib/auth/session'
import { ApiError, fetchPdfAttachment } from './client'

const path = '/admin/documents/example/searchable-pdf?revision_id=example'

beforeEach(() => {
  const storage = new Map<string, string>()
  vi.stubGlobal(
    'window',
    Object.assign(new EventTarget(), {
      sessionStorage: {
        getItem: (key: string) => storage.get(key) ?? null,
        setItem: (key: string, value: string) => storage.set(key, value),
        removeItem: (key: string) => storage.delete(key),
      },
    }),
  )
  saveAdminSession({
    token: 'synthetic-admin-token',
    expires_at: new Date(Date.now() + 60_000).toISOString(),
  })
})

afterEach(() => {
  vi.useRealTimers()
  vi.unstubAllGlobals()
})

test('downloads an attachment without AbortSignal.any', async () => {
  const result = new Response('%PDF-example', {
    headers: { 'Content-Type': 'application/pdf' },
  })
  const request = vi.fn().mockResolvedValue(result)
  vi.stubGlobal('fetch', request)
  vi.stubGlobal('AbortSignal', { timeout: AbortSignal.timeout })

  const pdf = await fetchPdfAttachment(path, new AbortController().signal)
  expect(pdf.type).toBe('application/pdf')
  expect(await pdf.text()).toBe('%PDF-example')
  expect(request).toHaveBeenCalledExactlyOnceWith(
    '/api/v1' + path,
    expect.objectContaining({
      redirect: 'error',
      headers: {
        Accept: 'application/pdf',
        Authorization: 'Bearer synthetic-admin-token',
      },
    }),
  )
})

test('preserves the PDF download error envelope and trace ID', async () => {
  vi.stubGlobal(
    'fetch',
    vi.fn().mockResolvedValue(
      new Response(
        JSON.stringify({
          code: 50301,
          msg: 'database_unavailable',
          trace_id: 'trace-pdf-example',
          data: { reason: 'database_unavailable' },
        }),
        {
          status: 503,
          headers: { 'Content-Type': 'application/json; charset=utf-8' },
        },
      ),
    ),
  )

  await expect(
    fetchPdfAttachment(path, new AbortController().signal),
  ).rejects.toMatchObject({
    name: 'ApiError',
    status: 503,
    code: 50301,
    traceId: 'trace-pdf-example',
    reason: 'database_unavailable',
  })
})

test('uses the HTTP fallback when the JSON failure exceeds the error-body limit', async () => {
  vi.stubGlobal(
    'fetch',
    vi.fn().mockResolvedValue(
      new Response(
        JSON.stringify({
          code: 50301,
          msg: 'oversized',
          trace_id: 'ignored',
          data: 'x'.repeat(128 * 1024),
        }),
        { status: 503, headers: { 'Content-Type': 'application/json' } },
      ),
    ),
  )
  await expect(
    fetchPdfAttachment(path, new AbortController().signal),
  ).rejects.toMatchObject({ status: 503, traceId: undefined })
})

test.each(['caller', 'deadline'])(
  'cancels a pending download on %s',
  async (cause) => {
    vi.useFakeTimers()
    vi.stubGlobal(
      'fetch',
      vi.fn((_path: string, config: RequestInit) => {
        const signal = config.signal
        if (!signal) throw new Error('Expected cancellation signal')
        return new Promise<Response>((_resolve, reject) => {
          signal.addEventListener('abort', () => reject(signal.reason), {
            once: true,
          })
        })
      }),
    )
    const controller = new AbortController()
    const result = fetchPdfAttachment(path, controller.signal).catch(
      (error: unknown) => error,
    )
    if (cause === 'caller') {
      const cancellation = new DOMException('Cancelled', 'AbortError')
      controller.abort(cancellation)
      expect(await result).toBe(cancellation)
    } else {
      await vi.advanceTimersByTimeAsync(30_000)
      expect(await result).toEqual(new ApiError('下载超时，请稍后重试。'))
    }
    expect(vi.getTimerCount()).toBe(0)
  },
)
