import { randomUUID } from 'node:crypto'
import {
  createServer,
  type IncomingMessage,
  type ServerResponse,
} from 'node:http'
import { afterEach, beforeEach, expect, test, vi } from 'vitest'
import { getAdminSession, saveAdminSession } from '@/lib/auth/session'
import { ApiError, apiRequest, http } from './client'

let respond: (request: IncomingMessage, response: ServerResponse) => void
const server = createServer((request, response) => respond(request, response))
const originalBase = http.defaults.baseURL

beforeEach(async () => {
  await new Promise<void>((resolve) => server.listen(0, '127.0.0.1', resolve))
  const address = server.address()
  if (!address || typeof address === 'string') throw new Error('No test port')
  http.defaults.baseURL = 'http://127.0.0.1:' + address.port + '/api/v1'
})
afterEach(async () => {
  vi.unstubAllGlobals()
  http.defaults.baseURL = originalBase
  server.closeAllConnections()
  await new Promise<void>((resolve, reject) =>
    server.close((error) => (error ? reject(error) : resolve())),
  )
})

test('U01 preserves structured validation without raw inputs', async () => {
  respond = (_request, response) => {
    response.writeHead(422, { 'Content-Type': 'application/json' })
    response.end(
      JSON.stringify({
        code: 42201,
        msg: 'validation_error',
        trace_id: 'trace-example',
        data: {
          errors: [
            {
              loc: ['body', 'file'],
              msg: 'upload is not valid UTF-8',
              type: 'value_error',
              input: 'private-input-example',
            },
          ],
        },
      }),
    )
  }
  const error: unknown = await apiRequest({ path: '/example' }).catch(
    (failure: unknown) => failure,
  )
  expect(error).toBeInstanceOf(ApiError)
  if (!(error instanceof ApiError)) throw new Error('Expected ApiError')
  expect(error.status).toBe(422)
  expect(error.traceId).toBe('trace-example')
  expect(error.validationIssues).toEqual([
    {
      loc: ['body', 'file'],
      msg: 'upload is not valid UTF-8',
      type: 'value_error',
    },
  ])
})

test('U02 a late old-session 401 keeps the new session', async () => {
  const storage = new Map<string, string>()
  const target = Object.assign(new EventTarget(), {
    sessionStorage: {
      getItem: (key: string) => storage.get(key) ?? null,
      setItem: (key: string, value: string) => {
        storage.set(key, value)
      },
      removeItem: (key: string) => {
        storage.delete(key)
      },
    },
  })
  vi.stubGlobal('window', target)
  const expires_at = new Date(Date.now() + 60_000).toISOString()
  saveAdminSession({ token: randomUUID(), expires_at })
  let finish: (() => void) | undefined
  let received: (() => void) | undefined
  const incoming = new Promise<void>((resolve) => {
    received = resolve
  })
  respond = (_request, response) => {
    finish = () => {
      response.writeHead(401, { 'Content-Type': 'application/json' })
      response.end(
        JSON.stringify({
          code: 40101,
          msg: 'unauthorized',
          trace_id: 'late-example',
          data: null,
        }),
      )
    }
    received?.()
  }
  const pending = apiRequest({ path: '/example', auth: true }).catch(
    (error: unknown) => error,
  )
  await incoming
  const next = { token: randomUUID(), expires_at }
  saveAdminSession(next)
  finish?.()
  expect(await pending).toBeInstanceOf(ApiError)
  expect(getAdminSession()).toEqual(next)
})

test('U03 a current-session 401 clears the session', async () => {
  const storage = new Map<string, string>()
  vi.stubGlobal(
    'window',
    Object.assign(new EventTarget(), {
      sessionStorage: {
        getItem: (key: string) => storage.get(key) ?? null,
        setItem: (key: string, value: string) => {
          storage.set(key, value)
        },
        removeItem: (key: string) => {
          storage.delete(key)
        },
      },
    }),
  )
  saveAdminSession({
    token: randomUUID(),
    expires_at: new Date(Date.now() + 60_000).toISOString(),
  })
  respond = (_request, response) => {
    response.writeHead(401, { 'Content-Type': 'application/json' })
    response.end(
      JSON.stringify({
        code: 40101,
        msg: 'unauthorized',
        trace_id: 'current-example',
        data: null,
      }),
    )
  }
  await expect(
    apiRequest({ path: '/example', auth: true }),
  ).rejects.toBeInstanceOf(ApiError)
  expect(getAdminSession()).toBeNull()
})

test('U01 rejects a non-envelope response', async () => {
  respond = (_request, response) => {
    response.end('{}')
  }
  await expect(apiRequest({ path: '/example' })).rejects.toMatchObject({
    name: 'ApiError',
    message: '服务响应格式无效',
  })
})

test('U01 preserves a transport failure as an error', async () => {
  respond = (_request, response) => {
    response.writeHead(503)
    response.end('unavailable')
  }
  await expect(apiRequest({ path: '/example' })).rejects.toMatchObject({
    status: 503,
  })
})
