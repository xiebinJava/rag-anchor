import { createHash } from 'node:crypto'
import { readFile, writeFile } from 'node:fs/promises'
import { resolve } from 'node:path'
import { fileURLToPath } from 'node:url'
import { test, expect, type Page } from '@playwright/test'
import { login, rebuild, type LiveApi } from './helpers/liveApi'
import type { components } from '../src/lib/api/generated'

type Schemas = components['schemas']
type Sample = {
  library: string
  document: string
  revision: string
  page: number
  original_sha256: string
  searchable_sha256: string
}
const anchor = 'B-120'
const snapshot = () => resolve(process.env.E2E_PRIVATE_DIR!, 'pdf-ocr.json')
const digest = (bytes: Buffer) =>
  createHash('sha256').update(bytes).digest('hex')

async function downloadPdf(page: Page) {
  const result = page.waitForEvent('download')
  await page.getByRole('button', { name: '下载文字版 PDF' }).click()
  const download = await result
  const content = await readFile(await download.path())
  expect(content.subarray(0, 5).toString()).toBe('%PDF-')
  return digest(content)
}

async function openOcrCitation(page: Page, sample: Sample) {
  await page.goto('/console/ask')
  await page.getByLabel('知识库', { exact: true }).selectOption(sample.library)
  await page.getByLabel('你的问题', { exact: true }).fill(anchor)
  await page.getByRole('button', { name: '提问', exact: true }).click()
  await page.getByRole('button', { name: /查看原文/ }).click()
  await expect(page.getByText('已定位', { exact: true })).toBeVisible()
  const url = new URL(page.url())
  expect(url.pathname).toContain('/documents/' + sample.document)
  expect(url.searchParams.get('revision')).toBe(sample.revision)
  const original = page.getByLabel('分片 1 原文', { exact: true })
  await expect(original).toContainText(anchor)
  await expect(original).toContainText(/广\s*州\s*仓\s*库/)
  await expect(
    page.getByText(new RegExp(`第 (?:1–)?${sample.page} 页`), { exact: true }),
  ).toBeVisible()
}

async function importPdf(
  page: Page,
  api: LiveApi,
  file: string,
  physicalPage: number,
): Promise<Sample> {
  const library = await api.create()
  const workspace = '/console/knowledge-bases/' + library.id
  const fixture = fileURLToPath(
    new URL('./fixtures-data/' + file, import.meta.url),
  )
  await page.goto(workspace + '/upload')
  await expect(page.getByText('扫描页将自动识别文字。')).toBeVisible()
  await page.getByLabel('选择文档', { exact: true }).setInputFiles(fixture)
  const accepted = page.waitForResponse((response) =>
    response.url().endsWith('/admin/document-imports/file'),
  )
  await page.getByRole('button', { name: '生成分片预览' }).click()
  const response = await accepted
  expect(response.status()).toBe(202)
  const { data } = (await response.json()) as {
    data: Schemas['ImportAcceptedData']
  }
  const preview = page.getByLabel('分片 1 预览', { exact: true })
  await expect(preview).toContainText(anchor, { timeout: 60_000 })
  if (physicalPage === 2)
    await expect(preview).toContainText('NATIVE TEXT A-713')
  const status = await api.get<Schemas['ImportStatusData']>(
    '/document-imports/' + data.import_id,
  )
  expect(status.pdf_ocr?.recognized_pages).toEqual([physicalPage])
  const searchable = await downloadPdf(page)
  const commit = page.waitForResponse((response) =>
    response.url().endsWith('/document-imports/' + data.import_id + '/commit'),
  )
  await page.getByRole('button', { name: '确认入库', exact: true }).click()
  const committed = await commit
  expect(committed.status()).toBe(200)
  const receipt = (
    (await committed.json()) as { data: Schemas['ImportReceipt'] }
  ).data
  await page.getByRole('link', { name: '查看文档', exact: true }).click()
  expect(await downloadPdf(page)).toBe(searchable)
  await rebuild(page, api)
  await page.getByRole('link', { name: '召回测试', exact: true }).click()
  await page.getByLabel('问题', { exact: true }).fill(anchor)
  await page.getByRole('button', { name: '开始测试', exact: true }).click()
  const hits = page.getByRole('region', { name: '命中分片', exact: true })
  await expect(hits).toContainText(anchor)
  const sample = {
    library: library.id,
    document: receipt.document_id,
    revision: receipt.revision_id,
    page: physicalPage,
    original_sha256: digest(await readFile(fixture)),
    searchable_sha256: searchable,
  }
  await openOcrCitation(page, sample)
  return sample
}

test('OCR deployed PDFs publish searchable attachments and page citations', async ({
  page,
}) => {
  test.setTimeout(150_000)
  await page.addInitScript(() => {
    Reflect.deleteProperty(AbortSignal, 'any')
  })
  const api = await login(page)
  const scan = await importPdf(page, api, 'ocr-scan.pdf', 1)
  const mixed = await importPdf(page, api, 'ocr-mixed.pdf', 2)
  await writeFile(snapshot(), JSON.stringify([scan, mixed]), { mode: 0o600 })
})

test('OCR attachments and citations survive deployment reload', async ({
  page,
}) => {
  await login(page)
  for (const sample of JSON.parse(
    await readFile(snapshot(), 'utf8'),
  ) as Sample[]) {
    await openOcrCitation(page, sample)
    expect(await downloadPdf(page)).toBe(sample.searchable_sha256)
  }
})
