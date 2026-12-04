import { type Page, type Route } from '@playwright/test'
import { test as base, expect } from './fixtures'
import { randomBytes } from 'node:crypto'
import type { components } from '../../src/lib/api/generated'

export const NOW = '2026-11-14T01:00:00Z'
export const KB: components['schemas']['KnowledgeBaseData'] = {
  id: '42',
  name: 'Acceptance library',
  description: 'Synthetic management content',
  status: 'active',
  active_index_version_id: null,
  document_count: 1,
  chunk_count: 0,
  token_count: 0,
  created_at: NOW,
}
export const CONFIG: components['schemas']['ChunkConfigData'] = {
  chunk_config: {
    target_tokens: 512,
    overlap_tokens: 64,
    min_tokens: 80,
    max_tokens: 800,
    strategy: 'structure',
    token_counter: 'regex_word_v1',
  },
  chunk_config_hash: 'baseline-config',
  updated_by: null,
  updated_at: NOW,
}
export const DOCUMENT: components['schemas']['DocumentData'] = {
  id: 'doc-a',
  knowledge_base_id: KB.id,
  title: 'Amber handbook',
  source_type: 'upload',
  external_id: 'upload-a',
  source_url: 'upload://synthetic-a',
  active_revision_id: null,
  active_revision_status: null,
  updated_at: NOW,
}
export const JOB: components['schemas']['JobData'] = {
  id: 'job-a',
  kind: 'reindex_knowledge_base',
  status: 'running',
  knowledge_base_id: KB.id,
  document_id: null,
  error_message: null,
  created_at: NOW,
  started_at: NOW,
  finished_at: null,
  attempt: 1,
  max_attempts: 3,
  cancel_requested_at: null,
}
export function preview(): components['schemas']['PreviewData'] {
  return {
    preview_id: 'preview-a',
    expires_at: new Date(Date.now() + 60_000).toISOString(),
    knowledge_base_id: KB.id,
    filename: 'management-note-a.md',
    title: 'Amber handbook',
    size_bytes: 64,
    content_hash: 'content-a',
    chunk_config: CONFIG.chunk_config,
    chunk_config_hash: CONFIG.chunk_config_hash,
    chunk_count: 1,
    token_count: 12,
    warnings: [],
    chunks: [
      {
        position: 0,
        content: '# Amber handbook\n\nSynthetic ORBITAL_ACCEPTANCE.',
        token_count: 12,
        heading_path: ['Amber handbook'],
        structure_type: 'paragraph',
      },
    ],
  }
}
export async function reply(
  route: Route,
  data: unknown,
  status = 200,
  msg = 'success',
) {
  await route.fulfill({
    status,
    contentType: 'application/json',
    body: JSON.stringify({
      code: status < 400 ? 10000 : 10000 + status,
      msg,
      trace_id: 'acceptance-trace',
      data,
    }),
  })
}
export class MockApi {
  readonly requests: {
    method: string
    path: string
    params: URLSearchParams
  }[] = []
  readonly unexpected: string[] = []
  private handlers = new Map<string, (route: Route) => Promise<void>>()
  constructor(readonly page: Page) {}
  on(method: string, path: string, handler: (route: Route) => Promise<void>) {
    this.handlers.set(method + ' ' + path, handler)
  }
  async install() {
    const token = randomBytes(32).toString('hex')
    this.on('POST', '/api/v1/auth/login', (route) =>
      reply(route, {
        token,
        expires_at: new Date(Date.now() + 3600_000).toISOString(),
        username: 'acceptance_admin',
      } satisfies components['schemas']['TokenData']),
    )
    this.on('POST', '/api/v1/auth/logout', (route) => reply(route, null))
    this.on('GET', '/api/v1/admin/knowledge-bases', (route) =>
      reply(route, [KB]),
    )
    this.on('GET', '/api/v1/admin/knowledge-bases/42', (route) =>
      reply(route, KB),
    )
    this.on('GET', '/api/v1/admin/knowledge-bases/42/chunk-config', (route) =>
      reply(route, CONFIG),
    )
    this.on('GET', '/api/v1/admin/knowledge-bases/42/documents', (route) =>
      reply(route, { items: [DOCUMENT], total: 1, offset: 0, limit: 20 }),
    )
    this.on('GET', '/api/v1/admin/knowledge-bases/42/index-versions', (route) =>
      reply(route, { items: [], total: 0, offset: 0, limit: 20 }),
    )
    this.on('GET', '/api/v1/admin/jobs', (route) =>
      reply(route, { items: [], total: 0, offset: 0, limit: 20 }),
    )
    this.on('GET', '/api/v1/admin/document-imports/capabilities', (route) =>
      reply(route, { file_formats: [], max_file_bytes: 10 * 1024 * 1024 }),
    )
    this.on('POST', '/api/v1/admin/document-previews', (route) =>
      reply(route, preview()),
    )
    this.on('DELETE', '/api/v1/admin/document-previews/preview-a', (route) =>
      reply(route, { deleted: true }),
    )
    await this.page
      .context()
      .route(/\/(?:api\/|health(?:\?|$)|ready(?:\?|$))/, async (route) => {
        const request = route.request()
        const url = new URL(request.url())
        this.requests.push({
          method: request.method(),
          path: url.pathname,
          params: url.searchParams,
        })
        const handler = this.handlers.get(request.method() + ' ' + url.pathname)
        if (handler) await handler(route)
        else {
          this.unexpected.push(request.method() + ' ' + url.pathname)
          await reply(route, null, 501, 'Unexpected acceptance endpoint')
        }
      })
  }
  async login(path = '/console/knowledge-bases') {
    await this.page.goto('/console/login')
    await this.page
      .getByLabel('用户名', { exact: true })
      .fill('acceptance_admin')
    await this.page
      .getByLabel('密码', { exact: true })
      .fill(randomBytes(20).toString('hex'))
    await this.page.getByRole('button', { name: '登录', exact: true }).click()
    await expect(
      this.page.getByRole('heading', { name: '知识库管理', exact: true }),
    ).toBeVisible()
    if (path != '/console/knowledge-bases') await this.page.goto(path)
  }
}
export const test = base.extend<{ api: MockApi }>({
  api: async ({ page }, use) => {
    const api = new MockApi(page)
    await api.install()
    await use(api)
    expect(
      api.unexpected,
      'unmatched requests must never pass through',
    ).toEqual([])
  },
})
export { expect }
