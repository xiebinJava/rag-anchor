import { test, expect } from './helpers/fixtures'
import { login } from './helpers/liveApi'
import type { components } from '../src/lib/api/generated'

type Schemas = components['schemas']

test('B05 live diagnostics use the published snapshot of the current library', async ({
  page,
}) => {
  const api = await login(page)
  const library = await api.create()
  const published = await api.prepareDocument(library.id)
  const otherLibrary = await api.create()
  const otherDocument = await api.prepareDocument(otherLibrary.id)
  for (const kb of [library, otherLibrary]) await api.rebuildIndex(kb.id)
  const ready = await api.prepareDocument(library.id)
  expect(
    (
      await api.get<Schemas['DocumentDetailData']>(
        '/documents/' + ready.document_id,
      )
    ).revisions.find((revision) => revision.id === ready.revision_id)?.status,
  ).toBe('ready')
  const other = await api.query(otherLibrary.id)
  expect(other.citations.map((citation) => citation.document_id)).toEqual([
    otherDocument.document_id,
  ])

  const workspace = '/console/knowledge-bases/' + library.id
  await page.goto(workspace + '/retrieval')
  await page.getByLabel('问题', { exact: true }).fill('ORBITAL_ACCEPTANCE')
  const inspected = page.waitForResponse(
    (response) =>
      response.url().endsWith('/api/v1/admin/retrieval/inspect') &&
      response.request().method() === 'POST',
  )
  await page.getByRole('button', { name: '开始测试', exact: true }).click()
  const response = await inspected
  expect(response.status()).toBe(200)
  const { data } = (await response.json()) as {
    data: Schemas['RetrievalInspectData']
  }
  expect(data.items.map((item) => item.document_id)).toEqual([
    published.document_id,
  ])
  expect(data.citations.map((citation) => citation.revision_id)).toEqual([
    published.revision_id,
  ])

  const hits = page.getByRole('region', { name: '命中分片', exact: true })
  await expect(hits).toContainText('ORBITAL_ACCEPTANCE')
  await hits.getByRole('link', { name: '定位分片', exact: true }).click()
  const chunk = page.getByLabel('分片 1 原文', { exact: true })
  await expect(chunk).toContainText('ORBITAL_ACCEPTANCE')
  await expect(page.getByLabel('文档版本', { exact: true })).toHaveValue(
    published.revision_id,
  )
  expect(new URL(page.url()).searchParams.get('chunk')).toBe(
    data.citations[0].chunk_id,
  )
  await page.reload()
  await expect(chunk).toContainText('ORBITAL_ACCEPTANCE')
  await expect(
    page.getByRole('heading', { name: '分片 1', exact: true }),
  ).toBeFocused()
})
