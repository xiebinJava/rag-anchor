import { fileURLToPath } from 'node:url'
import { test, expect } from './helpers/fixtures'
import { login, rebuild } from './helpers/liveApi'
import type { components } from '../src/lib/api/generated'

type Schemas = components['schemas']
const files = [
  {
    file: 'import-sample.xlsx',
    search: 'XLSX_IMPORT_ACCEPTANCE',
    location: '验收表 · A1',
  },
  {
    file: 'import-sample.pdf',
    search: 'PDF_IMPORT_ACCEPTANCE',
    location: '第 1–2 页',
  },
  {
    file: 'import-sample.docx',
    search: 'DOCX_IMPORT_ACCEPTANCE',
    location: '第 1 段',
  },
]

for (const sample of files) {
  test(`L06 binary file publishes and resolves its source ${sample.file}`, async ({
    page,
  }) => {
    const api = await login(page)
    const library = await api.create()
    const workspace = '/console/knowledge-bases/' + library.id
    await page.goto(workspace + '/upload')
    const input = page.getByLabel('选择文档', { exact: true })
    await expect(input).toHaveAttribute(
      'accept',
      new RegExp('\\.' + sample.file.split('.').at(-1)),
    )
    await input.setInputFiles(
      fileURLToPath(new URL('./fixtures-data/' + sample.file, import.meta.url)),
    )
    const enqueued = page.waitForResponse(
      (response) =>
        response.url().endsWith('/admin/document-imports/file') &&
        response.request().method() === 'POST',
    )
    await page.getByRole('button', { name: '生成分片预览' }).click()
    const queued = await enqueued
    expect(queued.status()).toBe(202)
    const { data } = (await queued.json()) as {
      data: Schemas['ImportAcceptedData']
    }
    const preview = page.getByLabel('分片 1 预览', { exact: true })
    await expect(preview).toContainText(sample.search)
    await expect(page.getByText(sample.location, { exact: true })).toBeVisible()
    await page.reload()
    await expect(preview).toContainText(sample.search)
    const committed = page.waitForResponse((response) =>
      response
        .url()
        .endsWith('/document-imports/' + data.import_id + '/commit'),
    )
    await page.getByRole('button', { name: '确认入库', exact: true }).click()
    const result = await committed
    expect(result.status()).toBe(200)
    const receipt = (
      (await result.json()) as { data: Schemas['ImportReceipt'] }
    ).data
    await page.getByRole('link', { name: '查看文档', exact: true }).click()
    await expect(page.getByLabel('文档版本', { exact: true })).toHaveValue(
      receipt.revision_id,
    )
    await api.query(library.id, 409)
    await rebuild(page, api)
    await page.getByRole('link', { name: '召回测试', exact: true }).click()
    await page.getByLabel('问题', { exact: true }).fill(sample.search)
    await page.getByRole('button', { name: '开始测试', exact: true }).click()
    const hits = page.getByRole('region', { name: '命中分片', exact: true })
    await expect(hits).toContainText(sample.search)
    await hits.getByRole('link', { name: '定位分片', exact: true }).click()
    await expect(page.getByText(sample.location, { exact: true })).toBeVisible()
    await expect(page.getByLabel('分片 1 原文', { exact: true })).toContainText(
      sample.search,
    )
  })
}
