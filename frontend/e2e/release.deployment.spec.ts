import { test, expect, type Page } from '@playwright/test'
import { randomUUID } from 'node:crypto'
import { readFile, writeFile } from 'node:fs/promises'
import { resolve } from 'node:path'
import type { components } from '../src/lib/api/generated'
import { login, rebuild, upload, type LiveApi } from './helpers/liveApi'

type Schemas = components['schemas']

interface PublishedCitation {
  library: string
  document: string
  index: string
  revision: string
  chunk: string
  path: string
}

const marker = 'ORBITAL_ACCEPTANCE'

async function libraryDetails(api: LiveApi, library: string) {
  return api.get<Schemas['KnowledgeBaseData']>('/knowledge-bases/' + library)
}

async function askAndOpenCitation(page: Page, library: string) {
  await page.getByRole('link', { name: '知识问答', exact: true }).click()
  await page.getByLabel('知识库', { exact: true }).selectOption(library)
  await page.getByLabel('你的问题', { exact: true }).fill(marker)
  const submitted = page.waitForResponse(
    (response) =>
      response.url().endsWith('/api/v1/admin/query') &&
      response.request().method() === 'POST',
  )
  await page.getByRole('button', { name: '提问', exact: true }).click()
  const response = await submitted
  expect(response.status()).toBe(200)
  expect(response.request().postDataJSON()).toEqual({
    knowledge_base_id: library,
    question: marker,
    top_k: 5,
  })
  const result = ((await response.json()) as { data: Schemas['QueryData'] })
    .data
  expect(result.no_answer).toBe(false)
  expect(result.answer).toBeTruthy()
  expect(result.citations).toHaveLength(1)
  const citation = result.citations[0]
  await page.getByRole('button', { name: /查看原文/ }).click()
  await expect(page.getByText('已定位', { exact: true })).toBeVisible()
  const url = new URL(page.url())
  const revision = url.searchParams.get('revision')
  if (!revision) throw new Error('Citation URL has no revision')
  expect(url.searchParams.get('chunk')).toBe(citation.chunk_id)
  const original = page.getByLabel('分片 1 原文', { exact: true })
  await expect(original).toContainText(marker)
  await page.reload()
  await expect(original).toContainText(marker)
  return {
    document: citation.document_id,
    revision,
    chunk: citation.chunk_id,
    path: url.pathname + url.search,
  }
}

async function verifyEmptyLibrary(page: Page) {
  await page.getByRole('link', { name: '知识问答', exact: true }).click()
  await page.getByLabel('知识库', { exact: true }).selectOption('default')
  await page.getByLabel('你的问题', { exact: true }).fill(marker)
  await page.getByRole('button', { name: '提问', exact: true }).click()
  await expect(
    page.getByText('当前知识库没有找到能回答这个问题的内容。'),
  ).toBeVisible()
  await expect(page.getByRole('button', { name: /查看原文/ })).toHaveCount(0)
}

function snapshotPath() {
  return resolve(process.env.E2E_PRIVATE_DIR!, 'citation.json')
}

async function expectSavedCitation(page: Page, saved: PublishedCitation) {
  const { document, revision, chunk, path } = saved
  expect(await askAndOpenCitation(page, saved.library)).toEqual({
    document,
    revision,
    chunk,
    path,
  })
}

async function verifyPublishedCitation(page: Page, api: LiveApi) {
  const saved = JSON.parse(
    await readFile(snapshotPath(), 'utf8'),
  ) as PublishedCitation
  expect(
    (await libraryDetails(api, saved.library)).active_index_version_id,
  ).toBe(saved.index)
  await expectSavedCitation(page, saved)
  await verifyEmptyLibrary(page)
  return saved
}

async function saveCitation(snapshot: PublishedCitation) {
  await writeFile(snapshotPath(), JSON.stringify(snapshot), { mode: 0o600 })
}

test('E02 initial deployed question and citation', async ({ page }) => {
  const api = await login(page)
  await page.getByRole('button', { name: '创建知识库', exact: true }).click()
  const dialog = page.getByRole('dialog', { name: '创建知识库' })
  await dialog
    .getByLabel('知识库名称', { exact: true })
    .fill('Deployment ' + randomUUID())
  const created = page.waitForResponse(
    (response) =>
      response.url().endsWith('/api/v1/admin/knowledge-bases') &&
      response.request().method() === 'POST',
  )
  await dialog.getByRole('button', { name: '创建知识库', exact: true }).click()
  const response = await created
  expect(response.status()).toBe(200)
  const library = (
    (await response.json()) as { data: Schemas['KnowledgeBaseData'] }
  ).data.id
  const document = await upload(page, library, 'a')
  await api.query(library, 409)
  await rebuild(page, api)
  const index = (await libraryDetails(api, library)).active_index_version_id
  if (!index) throw new Error('No published index')
  const citation = await askAndOpenCitation(page, library)
  expect(citation.document).toBe(document.document_id)
  expect(citation.revision).toBe(document.revision_id)
  await verifyEmptyLibrary(page)
  await saveCitation({ library, index, ...citation })
})

test('E03 restart keeps the published citation', async ({ page }) => {
  const api = await login(page)
  const saved = await verifyPublishedCitation(page, api)
  await api.rebuildIndex(saved.library)
  const index = (await libraryDetails(api, saved.library))
    .active_index_version_id
  if (!index || index === saved.index)
    throw new Error('No new index after restart')
  await saveCitation({ ...saved, index })
})

test('E04 restore opens the citation before rebuilding', async ({ page }) => {
  const api = await login(page)
  const saved = await verifyPublishedCitation(page, api)
  await api.rebuildIndex(saved.library)
  const index = (await libraryDetails(api, saved.library))
    .active_index_version_id
  if (!index || index === saved.index)
    throw new Error('No new index on restored Worker')
  await expectSavedCitation(page, saved)
})
