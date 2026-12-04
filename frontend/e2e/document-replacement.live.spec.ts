import { test, expect } from './helpers/fixtures'
import { login } from './helpers/liveApi'
import type { components } from '../src/lib/api/generated'

type Schemas = components['schemas']

test('L document replacement preserves live answers until publication and keeps historical citations', async ({
  page,
}) => {
  const api = await login(page)
  const library = await api.create()
  const base = '/console/knowledge-bases/' + library.id
  const policyQuestion = 'orbitalretention records remain available'
  const stockQuestion =
    'harborinventory contains the synthetic station code ZEBRA'

  async function upload(filename: string, content: string) {
    await page.goto(base + '/upload')
    await page.getByLabel('选择文档', { exact: true }).setInputFiles({
      name: filename,
      mimeType: 'text/markdown',
      buffer: Buffer.from(content),
    })
    await page.getByRole('button', { name: '生成分片预览' }).click()
    const sent = page.waitForResponse(
      (response) =>
        response.url().endsWith('/commit') &&
        response.request().method() === 'POST',
    )
    await page.getByRole('button', { name: '确认入库', exact: true }).click()
    const response = await sent
    expect(response.status()).toBe(200)
    return (
      (await response.json()) as { data: Schemas['UploadedDocumentData'] }
    ).data
  }

  const original = await upload(
    'retention.md',
    '# Retention policy\n\norbitalretention records remain available for 14 days.',
  )
  const other = await upload(
    'stock.md',
    '# Inventory\n\nharborinventory contains the synthetic station code ZEBRA.',
  )
  await api.rebuildIndex(library.id)
  const document = base + '/documents/' + original.document_id

  async function query(question: string) {
    return api.request<Schemas['QueryData']>('POST', '/api/v1/query', {
      knowledge_base_id: library.id,
      question,
      top_k: 1,
    })
  }
  async function openPolicyCitation(text: string, revisionId: string) {
    await page.getByRole('link', { name: '知识问答', exact: true }).click()
    await page.getByLabel('知识库', { exact: true }).selectOption(library.id)
    await page.getByLabel('你的问题', { exact: true }).fill(policyQuestion)
    const asked = page.waitForResponse(
      (response) =>
        response.url().endsWith('/api/v1/admin/query') &&
        response.request().method() === 'POST',
    )
    await page.getByRole('button', { name: '提问', exact: true }).click()
    const response = await asked
    expect(response.ok()).toBe(true)
    const { data } = (await response.json()) as { data: Schemas['QueryData'] }
    expect(data.answer).toContain(text)
    expect(data.citations[0].document_id).toBe(original.document_id)
    await page.getByRole('button', { name: /查看原文/ }).click()
    await expect(page.getByText('已定位', { exact: true })).toBeVisible()
    expect(new URL(page.url()).searchParams.get('revision')).toBe(revisionId)
    await expect(page.getByLabel('分片 1 原文')).toContainText(text)
    return page.url()
  }

  const originalCitation = await openPolicyCitation(
    '14 days',
    original.revision_id,
  )
  const otherCitation = (await query(stockQuestion)).citations[0]
  expect(otherCitation.document_id).toBe(other.document_id)
  await page.getByRole('link', { name: '上传新版', exact: true }).click()

  async function requestPreview(buffer: Buffer) {
    await page.getByLabel('选择文档', { exact: true }).setInputFiles({
      name: 'policy-second-edition.md',
      mimeType: 'text/markdown',
      buffer,
    })
    await page.getByRole('button', { name: '生成分片预览' }).click()
  }
  await requestPreview(Buffer.from([0xff, 0x00]))
  await expect(page.getByText('文件结构无效或内容损坏。')).toBeVisible()
  expect((await query(policyQuestion)).answer).toContain('14 days')
  expect((await query(stockQuestion)).citations[0]).toEqual(otherCitation)
  await page.getByRole('button', { name: '重新选择文件' }).click()

  await requestPreview(
    Buffer.from(
      '# Updated policy\n\norbitalretention records remain available for 30 days.',
    ),
  )
  await expect(
    page.getByText(/records remain available for 30 days/),
  ).toBeVisible()
  await page.getByRole('button', { name: '确认入库' }).click()
  await expect(page.getByRole('heading', { name: '新版已入库' })).toBeVisible()

  const updated = await api.get<Schemas['DocumentDetailData']>(
    '/documents/' + original.document_id,
  )
  const pending = updated.document.ready_revision_id
  expect(pending).toBeTruthy()
  expect(updated.document.active_revision_id).toBe(original.revision_id)
  const list = await api.get<Schemas['DocumentListData']>(
    '/knowledge-bases/' + library.id + '/documents',
  )
  expect(list.total).toBe(2)
  await api.rebuildIndex(library.id)
  expect((await query(policyQuestion)).answer).toContain('14 days')

  await page.getByRole('link', { name: '查看新版' }).click()
  await expect(page.getByLabel('文档版本')).toHaveValue(pending!)
  expect(new URL(page.url()).pathname).toBe(document)
  await page.getByRole('button', { name: '启动解析', exact: true }).click()
  const submitted = page.waitForResponse(
    (response) =>
      response.url().endsWith('/publish-index') &&
      response.request().method() === 'POST',
  )
  await page.getByRole('button', { name: '确认启动' }).click()
  const publication = await submitted
  expect(publication.status()).toBe(202)
  const { data: job } = (await publication.json()) as {
    data: Schemas['JobData']
  }
  await api.waitJob(job.id)
  await expect(page.getByText('任务已完成。', { exact: true })).toBeVisible()

  await openPolicyCitation('30 days', pending!)
  expect((await query(stockQuestion)).citations[0]).toEqual(otherCitation)
  await page.goto(originalCitation)
  await expect(page.getByLabel('分片 1 原文')).toContainText('14 days')
})
