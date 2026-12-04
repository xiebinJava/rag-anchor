import { expect, type Page } from '@playwright/test'
import { randomUUID } from 'node:crypto'
import { readFile } from 'node:fs/promises'
import { fileURLToPath } from 'node:url'
import type { components } from '../../src/lib/api/generated'

export const A = {
  target_tokens: 256,
  overlap_tokens: 32,
  min_tokens: 40,
  max_tokens: 400,
  strategy: 'structure',
}
export const B = {
  target_tokens: 128,
  overlap_tokens: 16,
  min_tokens: 20,
  max_tokens: 240,
  strategy: 'structure',
}
export const A_HASH =
  '3459646992485c75ab2c45daec96f7d99e97aca8e04daa0a1d74abe2caa174e8'
export const B_HASH =
  '3abfabdacd77a110cc8d9613d41097fa519b5fde3de5f8cd7b2095c4dce105ed'
export const MIXED =
  'set-v1:a5a138399e8338a20cc794bec17c6b38e624743794ff2eea41f8f4d569ad02dd'
export const fixture = (letter: 'a' | 'b') =>
  fileURLToPath(
    new URL(
      '../fixtures-data/management-note-' + letter + '.md',
      import.meta.url,
    ),
  )
type Schemas = components['schemas']
export class LiveApi {
  constructor(
    readonly page: Page,
    private readonly token: string,
  ) {}
  async request<T>(
    method: string,
    path: string,
    data?: unknown,
    expected = 200,
  ): Promise<T> {
    try {
      if (!path.startsWith('/api/v1/') || path.includes('://'))
        throw new Error('Invalid path')
      const response = await this.page.request.fetch(path, {
        method,
        data,
        headers: { Authorization: 'Bearer ' + this.token },
        timeout: 10_000,
      })
      if (response.status() !== expected) throw new Error('Unexpected status')
      const payload: unknown = await response.json()
      if (
        !payload ||
        typeof payload !== 'object' ||
        !('data' in payload) ||
        !('code' in payload) ||
        !('trace_id' in payload)
      )
        throw new Error('Invalid envelope')
      if (expected < 400 && payload.code !== 10000)
        throw new Error('Unexpected business code')
      return payload.data as T
    } catch {
      throw new Error(
        'Acceptance request failed: ' +
          method +
          ' ' +
          path +
          ' (expected ' +
          expected +
          ')',
      )
    }
  }
  get<T>(path: string) {
    return this.request<T>('GET', '/api/v1/admin' + path)
  }
  async create() {
    return this.request<Schemas['KnowledgeBaseData']>(
      'POST',
      '/api/v1/admin/knowledge-bases',
      {
        name: 'Acceptance ' + randomUUID(),
        description: 'Synthetic acceptance library',
      },
    )
  }
  async rebuildIndex(knowledgeBaseId: string) {
    const job = await this.request<Schemas['JobData']>(
      'POST',
      '/api/v1/admin/knowledge-bases/' +
        encodeURIComponent(knowledgeBaseId) +
        '/reindex',
      undefined,
      202,
    )
    await this.waitJob(job.id)
    return job
  }
  async waitJob(id: string) {
    let job: Schemas['JobData'] | undefined
    await expect
      .poll(
        async () => {
          job = await this.get<Schemas['JobData']>('/jobs/' + id)
          if (!['pending', 'running', 'succeeded'].includes(job.status))
            throw new Error('Job terminated: ' + job.status)
          return job.status
        },
        { timeout: 60_000, intervals: [100, 250, 500] },
      )
      .toBe('succeeded')
    return job!
  }
  query(id: string, expected = 200) {
    return this.request<Schemas['QueryData']>(
      'POST',
      '/api/v1/query',
      { knowledge_base_id: id, question: 'ORBITAL_ACCEPTANCE', top_k: 1 },
      expected,
    )
  }
  async prepareDocument(kb: string) {
    await this.request(
      'PUT',
      '/api/v1/admin/knowledge-bases/' + kb + '/chunk-config',
      A,
    )
    const file = await readFile(fixture('a'))
    let preview: Schemas['PreviewData']
    try {
      const response = await this.page.request.post(
        '/api/v1/admin/document-previews',
        {
          headers: { Authorization: 'Bearer ' + this.token },
          multipart: {
            knowledge_base_id: kb,
            file: {
              name: 'management-note-a.md',
              mimeType: 'text/markdown',
              buffer: file,
            },
          },
        },
      )
      if (response.status() !== 200) throw new Error()
      preview = ((await response.json()) as { data: Schemas['PreviewData'] })
        .data
    } catch {
      throw new Error('Acceptance preview preparation failed')
    }
    return this.request<Schemas['UploadedDocumentData']>(
      'POST',
      '/api/v1/admin/document-previews/' + preview.preview_id + '/commit',
      {
        title: preview.title,
        content_hash: preview.content_hash,
        chunk_config_hash: preview.chunk_config_hash,
      },
    )
  }
}
export async function login(page: Page) {
  const username = process.env.E2E_ADMIN_USERNAME
  const password = process.env.E2E_ADMIN_PASSWORD
  if (!username || !password)
    throw new Error('Missing runtime acceptance credentials')
  await page.goto('/console/login')
  await page.getByLabel('用户名', { exact: true }).fill(username)
  await page.getByLabel('密码', { exact: true }).fill(password)
  const issued = page.waitForResponse(
    (r) =>
      r.url().endsWith('/api/v1/auth/login') && r.request().method() === 'POST',
  )
  await page.getByRole('button', { name: '登录', exact: true }).click()
  const response = await issued
  if (response.status() !== 200) throw new Error('UI login failed')
  const payload = (await response.json()) as { data: Schemas['TokenData'] }
  await expect(
    page.getByRole('heading', { name: '知识库管理', exact: true }),
  ).toBeVisible()
  return new LiveApi(page, payload.data.token)
}
export async function saveConfig(page: Page, config: typeof A) {
  await page
    .getByRole('navigation', { name: '知识库功能' })
    .getByRole('link', { name: '分片配置', exact: true })
    .click()
  for (const [label, key] of [
    ['目标大小', 'target_tokens'],
    ['重叠大小', 'overlap_tokens'],
    ['最小大小', 'min_tokens'],
    ['最大大小', 'max_tokens'],
  ] as const)
    await page
      .getByLabel(label + '（tokens）', { exact: true })
      .fill(String(config[key]))
  await page.getByRole('button', { name: '保存分片配置' }).click()
  await expect(
    page.getByText('分片默认配置已保存，已有文档版本未改变。', { exact: true }),
  ).toBeVisible()
  await expect(
    page.getByLabel('目标大小（tokens）', { exact: true }),
  ).toHaveValue(String(config.target_tokens))
}
export async function upload(page: Page, kb: string, letter: 'a' | 'b') {
  await page.goto('/console/knowledge-bases/' + kb + '/upload')
  await page
    .getByLabel('选择文档', { exact: true })
    .setInputFiles(fixture(letter))
  await page.getByRole('button', { name: '生成分片预览' }).click()
  await expect(page.getByLabel('分片 1 预览', { exact: true })).toContainText(
    letter === 'a' ? 'ORBITAL_ACCEPTANCE' : 'COBALT_ACCEPTANCE',
  )
  const committed = page.waitForResponse(
    (r) => r.url().endsWith('/commit') && r.request().method() === 'POST',
  )
  await page.getByRole('button', { name: '确认入库', exact: true }).click()
  const response = await committed
  if (response.status() !== 200) throw new Error('UI commit failed')
  const value = (await response.json()) as {
    data: Schemas['UploadedDocumentData']
  }
  await expect(
    page.getByRole('heading', { name: '文档已入库，待启动解析', exact: true }),
  ).toBeVisible()
  await page.getByRole('link', { name: '查看文档', exact: true }).click()
  await expect(
    page.getByRole('heading', { name: '分片预览', exact: true }),
  ).toBeVisible()
  return value.data
}
export async function rebuild(page: Page, api: LiveApi) {
  await page
    .getByRole('navigation', { name: '知识库功能' })
    .getByRole('link', { name: '索引记录', exact: true })
    .click()
  await page.getByRole('button', { name: '全部重新解析', exact: true }).click()
  const submitted = page.waitForResponse(
    (r) => r.url().endsWith('/reindex') && r.request().method() === 'POST',
  )
  await page
    .getByRole('dialog')
    .getByRole('button', { name: '确认启动', exact: true })
    .click()
  const response = await submitted
  if (response.status() !== 202) throw new Error('Reindex was not asynchronous')
  const value = (await response.json()) as { data: Schemas['JobData'] }
  await api.waitJob(value.data.id)
  await expect(page.getByText('任务已完成。', { exact: true })).toBeVisible()
  return value.data
}
