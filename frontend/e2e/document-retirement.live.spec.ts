import type { Page } from '@playwright/test'
import { test, expect } from './helpers/fixtures'
import { login, rebuild, upload } from './helpers/liveApi'
import type { components } from '../src/lib/api/generated'

type Schemas = components['schemas']

async function inspect(page: Page, question: string) {
  await page.getByLabel('问题', { exact: true }).fill(question)
  const received = page.waitForResponse(
    (response) =>
      response.url().endsWith('/api/v1/admin/retrieval/inspect') &&
      response.request().method() === 'POST',
  )
  await page.getByRole('button', { name: '开始测试', exact: true }).click()
  const response = await received
  expect(response.status()).toBe(200)
  await expect(
    page.getByRole('heading', { name: '测试结果', exact: true }),
  ).toBeVisible()
  return ((await response.json()) as { data: Schemas['RetrievalInspectData'] })
    .data
}

async function ask(page: Page, library: string, question: string) {
  const select = page.getByLabel('知识库', { exact: true })
  if ((await select.inputValue()) !== library)
    await select.selectOption(library)
  await page.getByLabel('你的问题', { exact: true }).fill(question)
  const received = page.waitForResponse(
    (response) =>
      /\/api\/v1\/admin\/query(?:\/scoped)?$/.test(response.url()) &&
      response.request().method() === 'POST',
  )
  await page.getByRole('button', { name: '提问', exact: true }).click()
  const response = await received
  expect(response.status()).toBe(200)
  await expect(
    page.getByRole('heading', { name: '回答', exact: true }),
  ).toBeVisible()
  return ((await response.json()) as { data: Schemas['QueryData'] }).data
}

test('document retirement excludes both actions from live retrieval and answer citations', async ({
  page,
}) => {
  const api = await login(page)
  const library = await api.create()
  const first = await upload(page, library.id, 'a')
  const second = await upload(page, library.id, 'b')
  await rebuild(page, api)
  const knowledgeBase = '/knowledge-bases/' + library.id
  const workspace = '/console' + knowledgeBase
  const summary = () => api.get<Schemas['KnowledgeBaseData']>(knowledgeBase)
  const originalIndex = (await summary()).active_index_version_id
  const tabs = page.getByRole('navigation', {
    name: '知识库功能',
    exact: true,
  })
  const askLink = page.getByRole('link', { name: '知识问答', exact: true })
  const firstMarker = 'ORBITAL_ACCEPTANCE'
  // The live harness uses hash-based embeddings. Query the exact saved text for
  // stable positive controls rather than relying on semantic similarity.
  const firstChunkText = async (id: string) =>
    (
      await api.get<Schemas['RevisionChunksData']>(
        '/revisions/' + id + '/chunks',
      )
    ).items[0].content
  const firstQuestion = await firstChunkText(first.revision_id)
  const secondQuestion = await firstChunkText(second.revision_id)

  await askLink.click()
  await page.getByLabel('知识库', { exact: true }).selectOption(library.id)
  await page.getByRole('button', { name: '选择文档', exact: true }).click()
  const picker = page.getByRole('dialog', { name: '选择文档', exact: true })
  await picker
    .getByRole('checkbox', { name: second.title, exact: true })
    .check()
  await picker.getByRole('button', { name: '确认选择', exact: true }).click()
  // This question has an exact match in the excluded document. The fake
  // answerer echoes its top candidate, so it must instead cite the scope.
  const scoped = await ask(page, library.id, firstQuestion)
  expect(scoped.citations.map((citation) => citation.document_id)).toEqual([
    second.document_id,
  ])
  await page.getByRole('button', { name: /查看原文/ }).click()
  await expect(page.getByLabel('分片 1 原文', { exact: true })).toContainText(
    secondQuestion,
  )
  await askLink.click()
  await expect(page.getByText('已选 1 份文档', { exact: true })).toBeVisible()
  await page.getByRole('button', { name: '清除已选', exact: true }).click()
  const blue = await ask(page, library.id, secondQuestion)
  expect(blue.citations.map((citation) => citation.document_id)).toEqual([
    second.document_id,
  ])
  const amber = await ask(page, library.id, firstQuestion)
  expect(amber.citations.map((citation) => citation.document_id)).toEqual([
    first.document_id,
  ])
  const citationPath = (citation: Schemas['QueryData']['citations'][number]) =>
    '/api/v1/admin' +
    knowledgeBase +
    '/documents/' +
    citation.document_id +
    '/chunks/' +
    citation.chunk_id
  await page.getByRole('button', { name: /查看原文/ }).click()
  await expect(page.getByLabel('分片 1 原文', { exact: true })).toContainText(
    firstQuestion,
  )
  const oldReference = page.url()

  await tabs.getByRole('link', { name: '召回测试', exact: true }).click()
  const diagnostics = await inspect(page, firstQuestion)
  expect(diagnostics.items.map((item) => item.document_id)).toContain(
    first.document_id,
  )
  expect(diagnostics.items.map((item) => item.document_id)).toContain(
    second.document_id,
  )
  expect(
    diagnostics.citations.map((citation) => citation.document_id),
  ).toContain(first.document_id)

  await tabs.getByRole('link', { name: '文档', exact: true }).click()
  const firstRow = page.getByRole('row').filter({
    has: page.getByRole('link', { name: first.title, exact: true }),
  })
  await firstRow.getByRole('button', { name: '停用', exact: true }).click()
  const deactivate = page.getByRole('dialog', {
    name: '停用文档',
    exact: true,
  })
  await deactivate
    .getByRole('button', { name: '确认停用', exact: true })
    .click()
  await expect(firstRow.getByText('已停用', { exact: true })).toBeVisible()
  await expect(
    firstRow.getByRole('button', { name: '停用', exact: true }),
  ).toHaveCount(0)
  await page
    .getByLabel('文档版本状态', { exact: true })
    .selectOption('inactive')
  await expect(page.getByRole('row')).toHaveCount(2)
  await expect(firstRow).toBeVisible()
  expect((await summary()).active_index_version_id).toBe(originalIndex)

  await tabs.getByRole('link', { name: '召回测试', exact: true }).click()
  await expect(page.getByLabel('问题', { exact: true })).toHaveValue(
    firstQuestion,
  )
  await expect(
    page.getByRole('heading', { name: '测试结果', exact: true }),
  ).toHaveCount(0)
  const afterDeactivate = await inspect(page, firstQuestion)
  expect(afterDeactivate.items.map((item) => item.document_id)).toEqual([
    second.document_id,
  ])
  expect(
    afterDeactivate.citations.map((citation) => citation.document_id),
  ).toEqual([second.document_id])
  await askLink.click()
  await expect(page.getByLabel('你的问题', { exact: true })).toHaveValue(
    firstQuestion,
  )
  await expect(
    page.getByRole('heading', { name: '回答', exact: true }),
  ).toHaveCount(0)
  const answerAfterDeactivate = await ask(page, library.id, firstQuestion)
  expect(
    answerAfterDeactivate.citations.map((citation) => citation.document_id),
  ).toEqual([second.document_id])
  expect(answerAfterDeactivate.answer).not.toContain(firstMarker)
  await api.request('GET', citationPath(amber.citations[0]), undefined, 404)
  await page.goto(oldReference)
  await expect(
    page.getByText('引用的文档版本或分片不可用', { exact: true }),
  ).toBeVisible()
  await page.getByRole('button', { name: '查看可用版本', exact: true }).click()
  await expect(page.getByLabel('分片 1 原文', { exact: true })).toContainText(
    firstQuestion,
  )

  await tabs.getByRole('link', { name: '文档', exact: true }).click()
  const secondTitle = page.getByRole('link', {
    name: second.title,
    exact: true,
  })
  await secondTitle.click()
  await expect(
    page.getByRole('heading', { name: second.title, exact: true }),
  ).toBeVisible()
  await page.getByRole('button', { name: '软删除', exact: true }).click()
  await page
    .getByRole('dialog', { name: '软删除文档', exact: true })
    .getByRole('button', { name: '确认软删除', exact: true })
    .click()
  await expect(
    page.getByText('已软删除', { exact: true }).first(),
  ).toBeVisible()
  await api.request('GET', citationPath(blue.citations[0]), undefined, 404)
  await page.getByRole('link', { name: '返回文档列表', exact: true }).click()
  await expect(firstRow).toBeVisible()
  await expect(secondTitle).toHaveCount(0)
  const includeDeleted = page.getByRole('checkbox', {
    name: '包含已软删除',
    exact: true,
  })
  await includeDeleted.click()
  await expect(includeDeleted).toBeChecked()
  const secondRow = page.getByRole('row').filter({ has: secondTitle })
  await expect(secondRow.getByText('已软删除', { exact: true })).toBeVisible()
  await expect(secondRow.getByRole('button')).toHaveCount(0)
  await page.getByLabel('文档版本状态', { exact: true }).selectOption('purged')
  const documents = page.getByRole('table', { name: '知识库文档' })
  await expect(secondRow).toBeVisible()
  await expect(documents.getByRole('row')).toHaveCount(2)
  await expect(firstRow).toHaveCount(0)
  await secondTitle.click()
  await expect(page.getByLabel('分片 1 原文', { exact: true })).toContainText(
    secondQuestion,
  )
  expect(await summary()).toMatchObject({
    document_count: 1,
    chunk_count: 0,
    token_count: 0,
    active_index_version_id: originalIndex,
  })

  for (const afterRebuild of [false, true]) {
    if (afterRebuild) {
      await page.goto(workspace + '/documents')
      await rebuild(page, api)
      expect((await summary()).active_index_version_id).not.toBe(originalIndex)
    }
    await page.goto(workspace + '/retrieval')
    for (const question of [firstQuestion, secondQuestion]) {
      expect(await inspect(page, question)).toMatchObject({
        items: [],
        citations: [],
        no_match: true,
        no_answer: true,
      })
    }
    await expect(page.getByText('未命中分片', { exact: true })).toBeVisible()
    await askLink.click()
    for (const question of [firstQuestion, secondQuestion]) {
      expect(await ask(page, library.id, question)).toMatchObject({
        citations: [],
        no_answer: true,
        answer: null,
      })
      await expect(
        page.getByText('当前知识库没有找到能回答这个问题的内容。', {
          exact: true,
        }),
      ).toBeVisible()
      await expect(page.getByRole('button', { name: /查看原文/ })).toHaveCount(
        0,
      )
    }
  }
})
