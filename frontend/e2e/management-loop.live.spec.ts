import { test, expect } from './helpers/fixtures'
import { randomUUID } from 'node:crypto'
import type { components } from '../src/lib/api/generated'
import {
  login,
  saveConfig,
  upload,
  rebuild,
  A,
  A_HASH,
  B,
  B_HASH,
  MIXED,
} from './helpers/liveApi'
type Schemas = components['schemas']

test('L01 L02 UI upload publishes through independent Worker and becomes queryable', async ({
  page,
}) => {
  const api = await login(page)
  const name = 'Acceptance ' + randomUUID()
  await page.getByRole('button', { name: '创建知识库', exact: true }).click()
  const dialog = page.getByRole('dialog', { name: '创建知识库' })
  await dialog.getByLabel('知识库名称', { exact: true }).fill(name)
  const created = page.waitForResponse(
    (r) =>
      r.url().endsWith('/api/v1/admin/knowledge-bases') &&
      r.request().method() === 'POST',
  )
  await dialog.getByRole('button', { name: '创建知识库', exact: true }).click()
  const response = await created
  expect(response.status()).toBe(200)
  const kb = ((await response.json()) as { data: Schemas['KnowledgeBaseData'] })
    .data
  await page.getByRole('link', { name: '查看' + name, exact: true }).click()
  await saveConfig(page, A)
  expect(
    (
      await api.get<Schemas['ChunkConfigData']>(
        '/knowledge-bases/' + kb.id + '/chunk-config',
      )
    ).chunk_config_hash,
  ).toBe(A_HASH)
  const doc = await upload(page, kb.id, 'a')
  expect(doc.chunk_count).toBe(1)
  const ready = await api.get<Schemas['DocumentDetailData']>(
    '/documents/' + doc.document_id,
  )
  expect(ready.revisions.find((r) => r.id === doc.revision_id)?.status).toBe(
    'ready',
  )
  await api.query(kb.id, 409)
  await rebuild(page, api)
  const published = await api.get<Schemas['KnowledgeBaseData']>(
    '/knowledge-bases/' + kb.id,
  )
  const document = await api.get<Schemas['DocumentDetailData']>(
    '/documents/' + doc.document_id,
  )
  const chunks = await api.get<Schemas['RevisionChunksData']>(
    '/revisions/' + doc.revision_id + '/chunks',
  )
  expect(published.active_index_version_id).toBeTruthy()
  expect(document.document.active_revision_id).toBe(doc.revision_id)
  expect(document.revisions[0].chunk_config_hash).toBe(A_HASH)
  expect(published.chunk_count).toBe(chunks.total)
  expect(published.token_count).toBe(
    chunks.items.reduce((sum, c) => sum + c.token_count, 0),
  )
  await expect(
    page.getByRole('group', { name: '分片', exact: true }),
  ).toContainText(String(chunks.total))
  const result = await api.query(kb.id)
  expect(result.no_answer).toBe(false)
  expect(result.answer).toBeTruthy()
  expect(result.citations).toHaveLength(1)
  expect(result.citations[0].document_id).toBe(doc.document_id)
  expect(chunks.items.map((c) => c.id)).toContain(result.citations[0].chunk_id)
  expect(result.citations[0].snippet).toContain('ORBITAL_ACCEPTANCE')

  await saveConfig(page, B)
  await rebuild(page, api)
  const unchanged = await api.get<Schemas['DocumentDetailData']>(
    '/documents/' + doc.document_id,
  )
  expect(unchanged.document.active_revision_id).toBe(doc.revision_id)
  let versions = await api.get<Schemas['IndexVersionListData']>(
    '/knowledge-bases/' + kb.id + '/index-versions',
  )
  expect(
    versions.items.find((v) => v.status === 'active')?.chunk_config_hash,
  ).toBe(A_HASH)
  const other = await upload(page, kb.id, 'b')
  const beforeMixed = await api.query(kb.id)
  expect(beforeMixed.citations.map((c) => c.document_id)).toEqual([
    doc.document_id,
  ])
  await page
    .getByRole('navigation', { name: '知识库功能' })
    .getByRole('link', { name: '文档', exact: true })
    .click()
  await page
    .getByRole('group', { name: other.title + '的操作', exact: true })
    .getByRole('button', { name: '启动解析', exact: true })
    .click()
  const submitted = page.waitForResponse(
    (r) =>
      r.url().endsWith('/documents/' + other.document_id + '/publish-index') &&
      r.request().method() === 'POST',
  )
  await page
    .getByRole('dialog', { name: '启动解析' })
    .getByRole('button', { name: '确认启动', exact: true })
    .click()
  const publication = await submitted
  expect(publication.status()).toBe(202)
  const { data: job } = (await publication.json()) as {
    data: Schemas['JobData']
  }
  expect(job.kind).toBe('publish_document_index')
  await api.waitJob(job.id)
  await expect(page.getByText('任务已完成。', { exact: true })).toBeVisible()
  const a = await api.get<Schemas['DocumentDetailData']>(
    '/documents/' + doc.document_id,
  )
  const b = await api.get<Schemas['DocumentDetailData']>(
    '/documents/' + other.document_id,
  )
  expect(a.document.active_revision_id).toBe(doc.revision_id)
  expect(b.document.active_revision_id).toBe(other.revision_id)
  expect(a.revisions[0].chunk_config_hash).toBe(A_HASH)
  expect(b.revisions[0].chunk_config_hash).toBe(B_HASH)
  expect(
    (
      await api.get<Schemas['RevisionChunksData']>(
        '/revisions/' + doc.revision_id + '/chunks',
      )
    ).items,
  ).toEqual(chunks.items)
  versions = await api.get<Schemas['IndexVersionListData']>(
    '/knowledge-bases/' + kb.id + '/index-versions',
  )
  expect(
    versions.items.find((v) => v.status === 'active')?.chunk_config_hash,
  ).toBe(MIXED)
  const mixed = await api.query(kb.id)
  expect(mixed.no_answer).toBe(false)
  expect(mixed.citations.length).toBeGreaterThan(0)
  for (const citation of mixed.citations)
    expect([doc.document_id, other.document_id]).toContain(citation.document_id)
})

test('L03 empty default index is no-answer and an unindexed new library is 409', async ({
  page,
}) => {
  const api = await login(page)
  const empty = await api.query('default')
  expect(empty).toEqual({ answer: null, citations: [], no_answer: true })
  const kb = await api.create()
  await api.query(kb.id, 409)
})

test('L04 a new UI login context reads committed configuration, document, index and job', async ({
  page,
  browser,
}) => {
  const api = await login(page)
  // Explicit public-API preparation; L01/L02 cover business writes through the UI.
  const kb = await api.create()
  const doc = await api.prepareDocument(kb.id)
  const job = await api.rebuildIndex(kb.id)
  await page.goto(
    '/console/knowledge-bases/' + kb.id + '/documents/' + doc.document_id,
  )
  await expect(page.getByLabel('分片 1 原文', { exact: true })).toContainText(
    'ORBITAL_ACCEPTANCE',
  )
  await page.reload()
  await expect(page.getByLabel('分片 1 原文', { exact: true })).toContainText(
    'ORBITAL_ACCEPTANCE',
  )
  await page.context().close()
  const fresh = await browser.newContext({ baseURL: process.env.E2E_BASE_URL })
  try {
    const tab = await fresh.newPage()
    const renewed = await login(tab)
    await tab.goto(
      '/console/knowledge-bases/' + kb.id + '/documents/' + doc.document_id,
    )
    await expect(tab.getByLabel('分片 1 原文', { exact: true })).toContainText(
      'ORBITAL_ACCEPTANCE',
    )
    expect(
      (
        await renewed.get<Schemas['ChunkConfigData']>(
          '/knowledge-bases/' + kb.id + '/chunk-config',
        )
      ).chunk_config_hash,
    ).toBe(A_HASH)
    expect(
      (
        await renewed.get<Schemas['DocumentDetailData']>(
          '/documents/' + doc.document_id,
        )
      ).document.active_revision_id,
    ).toBe(doc.revision_id)
    const versions = await renewed.get<Schemas['IndexVersionListData']>(
      '/knowledge-bases/' + kb.id + '/index-versions',
    )
    expect(versions.items.some((v) => v.status === 'active')).toBe(true)
    expect(
      (await renewed.get<Schemas['JobData']>('/jobs/' + job.id)).status,
    ).toBe('succeeded')
    await tab
      .getByRole('navigation', { name: '知识库功能' })
      .getByRole('link', { name: '分片配置', exact: true })
      .click()
    await expect(
      tab.getByLabel('目标大小（tokens）', { exact: true }),
    ).toHaveValue('256')
    await tab
      .getByRole('navigation', { name: '知识库功能' })
      .getByRole('link', { name: '索引记录', exact: true })
      .click()
    await expect(
      tab.getByRole('table', { name: '知识库索引记录' }),
    ).toContainText('已生效')
    await tab
      .getByRole('navigation', { name: '知识库功能' })
      .getByRole('link', { name: '任务', exact: true })
      .click()
    await expect(
      tab.getByRole('table', { name: '本知识库任务' }),
    ).toContainText('成功')
  } finally {
    await fresh.close()
  }
})
