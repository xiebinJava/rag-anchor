import { randomUUID } from 'node:crypto'
import { fileURLToPath } from 'node:url'
import { test, expect } from './helpers/fixtures'
import { B, login } from './helpers/liveApi'
import type { components } from '../src/lib/api/generated'

const sheet = fileURLToPath(
  new URL('./fixtures-data/evaluation-cases.xlsx', import.meta.url),
)
const runApiPath = '**/api/v1/admin/evaluation/runs'

test('evaluation deployment smoke', async ({ page }) => {
  const api = await login(page)
  const library = await api.create()
  const source = await api.prepareDocument(library.id)
  await api.rebuildIndex(library.id)
  const emptyLibrary = await api.create()
  await api.rebuildIndex(emptyLibrary.id)
  await page.getByRole('link', { name: '质量评测', exact: true }).click()
  await page.getByRole('button', { name: '导入评测集' }).click()
  const importer = page.getByRole('dialog', { name: '导入评测集' })
  const name = 'Synthetic evaluation ' + randomUUID()
  await importer.getByLabel('评测集名称').fill(name)
  await importer.getByLabel('标注知识库').selectOption(library.id)
  await importer.getByLabel('评测文件').setInputFiles(sheet)
  await importer.getByRole('button', { name: '校验表格' }).click()
  await expect(importer.getByText('校验通过，共 2 道题')).toBeVisible()
  await importer.getByRole('button', { name: '确认导入' }).click()
  await expect(page.getByRole('heading', { name, exact: true })).toBeVisible()
  const datasetUrl = page.url()
  await page.getByRole('button', { name: '发起评测' }).click()
  const starter = page.getByRole('dialog', { name: '发起评测' })
  await expect(starter.getByLabel('目标知识库')).toHaveValue(library.id)
  await starter.getByLabel('目标知识库').selectOption(emptyLibrary.id)
  await starter.getByRole('button', { name: '预检' }).click()
  await expect(
    starter.getByRole('list', { name: '预检未匹配的题目' }),
  ).toContainText('目标知识库没有匹配的已发布文档')
  await starter.getByLabel('目标知识库').selectOption(library.id)
  await starter.getByRole('button', { name: '预检' }).click()
  await expect(
    starter.getByText('预检通过，共 2 道题，覆盖 1 份已发布文档。'),
  ).toBeVisible()

  let firstKey = ''
  let timeoutReturned = false
  await page.route(runApiPath, async (route) => {
    const body = route.request().postDataJSON() as { submission_key: string }
    if (firstKey === '') {
      const response = await route.fetch()
      expect(response.status()).toBe(202)
      firstKey = body.submission_key
      await route.abort('failed')
      return
    }
    expect(body.submission_key).toBe(firstKey)
    if (!timeoutReturned) {
      const response = await route.fetch()
      expect(response.status()).toBe(202)
      timeoutReturned = true
      await route.fulfill({ status: 408, body: 'request timed out' })
      return
    }
    await route.continue()
  })
  await starter.getByRole('button', { name: '确认运行' }).click()
  await expect(starter.getByText(/提交结果未确认/)).toBeVisible()
  await starter.getByRole('button', { name: '关闭', exact: true }).click()
  await page.getByRole('button', { name: '发起评测' }).click()
  await expect(starter.getByText(/提交结果未确认/)).toBeVisible()
  await starter.getByRole('button', { name: '重试确认' }).click()
  await expect(starter.getByRole('button', { name: '重试确认' })).toBeEnabled()
  await expect(starter.getByText(/提交结果未确认/)).toBeVisible()
  await starter.getByRole('button', { name: '重试确认' }).click()
  await page.waitForURL(/\/console\/evaluation\/runs\/[a-f0-9]+$/)
  await page.unroute(runApiPath)
  await expect(page.getByText('2 / 2 道题')).toBeVisible({ timeout: 20_000 })
  await expect(page.getByText('证据第 1 名', { exact: true })).toBeVisible()
  await expect(page.getByText('1 条引用').first()).toBeVisible()
  const summary = page.getByRole('table', { name: '本轮指标' })
  const evidenceRate = summary.getByRole('row').filter({
    has: page.getByRole('cell', { name: '完整证据命中率' }),
  })
  await expect(evidenceRate).toContainText('100% · 1/1')
  const answerLatency = summary.getByRole('row').filter({
    has: page.getByRole('cell', { name: '生成耗时' }),
  })
  await expect(answerLatency).toContainText(/P50 .+ ms · P95 .+ ms/)
  await expect(answerLatency).toContainText('2 个样本')

  const url = page.url()
  const baselineId = new URL(url).pathname.split('/').at(-1)!
  await page.reload()
  await expect(page.getByRole('heading', { name, exact: true })).toBeVisible()
  expect(page.url()).toBe(url)
  await expect(page.getByText('2 / 2 道题')).toBeVisible()
  await page.getByRole('link', { name: '查看第 1 名原文' }).first().click()
  const evidence = page.getByRole('dialog', { name: '分片原文' })
  await expect(evidence.getByText(/ORBITAL_ACCEPTANCE/)).toBeVisible()
  await page.reload()
  await expect(evidence.getByText(/ORBITAL_ACCEPTANCE/)).toBeVisible()
  await evidence.getByRole('button', { name: '关闭', exact: true }).click()
  await page.getByRole('link', { name: '返回评测记录', exact: true }).click()
  await page.getByLabel('任务状态').selectOption('succeeded')
  await expect(page.getByRole('link', { name, exact: true })).toBeVisible()

  type Schemas = components['schemas']
  const base = '/api/v1/admin'
  const docPath = base + '/documents/' + source.document_id
  const config = await api.request<Schemas['ChunkConfigData']>(
    'PUT',
    base + '/knowledge-bases/' + library.id + '/chunk-config',
    B,
  )
  const current = await api.request<Schemas['DocumentDetailData']>(
    'GET',
    docPath,
  )
  const staged = await api.request<Schemas['ReparsedDocumentData']>(
    'POST',
    docPath + '/reparse',
    {
      expected_active_revision_id: current.document.active_revision_id,
      expected_chunk_config_hash: config.chunk_config_hash,
    },
  )
  const index = await api.request<Schemas['JobData']>(
    'POST',
    base + '/knowledge-bases/' + library.id + '/reindex',
    { reparse_id: staged.reparse_id },
    202,
  )
  await api.waitJob(index.id)
  await page.goto(datasetUrl)
  await page.getByRole('button', { name: '发起评测' }).click()
  await starter.getByRole('button', { name: '预检' }).click()
  await starter.getByRole('button', { name: '确认运行' }).click()
  await page.waitForURL(/\/console\/evaluation\/runs\/[a-f0-9]+$/)
  const candidateId = new URL(page.url()).pathname.split('/').at(-1)!
  expect(candidateId).not.toBe(baselineId)
  await expect(page.getByText('2 / 2 道题')).toBeVisible({ timeout: 20_000 })
  await page.getByRole('link', { name: '运行对比', exact: true }).click()
  await page.getByLabel('基线 A').selectOption(baselineId)
  await page.getByLabel('候选 B').selectOption(candidateId)
  await page.getByRole('button', { name: '查看对比' }).click()
  await expect(
    page.getByRole('heading', { name: '同库分片配置对比' }),
  ).toBeVisible()
  await expect(page.getByText('配置变化', { exact: true })).toBeVisible()
  const cases = page.getByRole('table', { name: '逐题对比' })
  await expect(
    cases.getByText('参考答案', { exact: true }).first(),
  ).toBeVisible()
  await page.getByLabel('基线 A').selectOption(candidateId)
  await page.getByLabel('候选 B').selectOption(baselineId)
  const reversedReport = page.waitForResponse((response) => {
    const url = new URL(response.url())
    return (
      response.ok() &&
      url.pathname === '/api/v1/admin/evaluation/compare' &&
      url.searchParams.get('baseline_run_id') === candidateId &&
      url.searchParams.get('candidate_run_id') === baselineId
    )
  })
  await page.getByRole('button', { name: '查看对比' }).click()
  await expect(page).toHaveURL(
    (url) =>
      url.searchParams.get('baseline_run_id') === candidateId &&
      url.searchParams.get('candidate_run_id') === baselineId,
  )
  await reversedReport
  await expect(page.getByRole('table', { name: '评测指标' })).toBeVisible()
  await expect(page.getByRole('combobox', { name: '基线 A' })).toHaveCount(1)
  await page.goBack()
  await expect(page).toHaveURL(
    (url) =>
      url.searchParams.get('baseline_run_id') === baselineId &&
      url.searchParams.get('candidate_run_id') === candidateId,
  )
  await expect(page.getByLabel('基线 A')).toHaveValue(baselineId)
  await expect(page.getByLabel('候选 B')).toHaveValue(candidateId)
  await cases
    .getByRole('link', { name: '查看引用 1', exact: true })
    .first()
    .click()
  await expect(evidence.getByText(/ORBITAL_ACCEPTANCE/)).toBeVisible()
  await page.goBack()
  await page.setViewportSize({ width: 390, height: 844 })
  await page.getByRole('button', { name: '切换深色模式' }).click()
  await expect(
    page.getByRole('heading', { name: '评测对比', exact: true }),
  ).toBeVisible()
  expect(
    await page.evaluate(() => document.documentElement.scrollWidth),
  ).toBeLessThanOrEqual(390)
})
