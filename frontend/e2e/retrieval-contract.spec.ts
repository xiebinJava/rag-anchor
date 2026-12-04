import {
  test,
  expect,
  reply,
  KB,
  DOCUMENT,
  NOW,
  type MockApi,
} from './helpers/mockApi'
import type { components } from '../src/lib/api/generated'

type Schemas = components['schemas']
const inspectPath = '/api/v1/admin/retrieval/inspect'
const retrievalPath = '/console/knowledge-bases/42/retrieval'
const publishedLibrary = { ...KB, active_index_version_id: 'index-a' }
const hit = {
  document_id: DOCUMENT.id,
  revision_id: 'revision-a',
  title: DOCUMENT.title,
  source_url: DOCUMENT.source_url,
  chunk_id: 'chunk-a-11',
  position: 11,
  snippet: '提交期限为 5 个工作日。<em>合成文本</em>',
} satisfies Schemas['DiagnosticCitationData']
const result = {
  answer: '提交期限为 5 个工作日。',
  citations: [hit],
  no_answer: false,
  items: [{ ...hit, score: 0.032258, rank: 1, cited: true }],
  retriever_version: 'hybrid-rrf-v1',
  total_candidates: 7,
  no_match: false,
  candidate_k: 12,
  top_k: 2,
  latency_ms: 12.5,
  embedding_provider: 'fake',
  embedding_model_key: 'fixture-embedding',
  embedding_version: 'fixture-v1',
} satisfies Schemas['RetrievalInspectData']

const documentPath = '/console/knowledge-bases/42/documents/doc-a'
const currentRevision = 'current-revision'

function mockDocument(
  api: MockApi,
  activeRevision: () => string = () => currentRevision,
) {
  const revisionIds = [hit.revision_id, currentRevision]
  api.on('GET', '/api/v1/admin/documents/doc-a', (route) => {
    const active = activeRevision()
    return reply(route, {
      document: { ...DOCUMENT, active_revision_id: active },
      revisions: revisionIds.map((id) => ({
        id,
        status: id === active ? 'active' : 'inactive',
        content_hash: 'content-fixture',
        chunk_count: 13,
        created_at: NOW,
        chunk_config_hash: 'config-fixture',
        config_replayable: false,
      })),
      active_index_version_id: 'index-a',
      active_index_status: 'active',
    } satisfies Schemas['DocumentDetailData'])
  })
  for (const revision of revisionIds) {
    api.on(
      'GET',
      '/api/v1/admin/revisions/' + revision + '/chunks',
      (route) => {
        const offset = Number(
          new URL(route.request().url()).searchParams.get('offset'),
        )
        return reply(route, {
          revision_id: revision,
          offset,
          total: 13,
          limit: 10,
          items: Array.from(
            { length: Math.max(0, Math.min(10, 13 - offset)) },
            (_, index) => {
              const position = offset + index
              const target =
                revision === hit.revision_id && position === hit.position
              return {
                id: target ? hit.chunk_id : revision + '-chunk-' + position,
                revision_id: revision,
                position,
                content: target ? hit.snippet : revision + ' original text',
                token_count: 11,
                metadata: {},
              }
            },
          ),
        } satisfies Schemas['RevisionChunksData'])
      },
    )
  }
}

test('B01 opens the scoped diagnostics and submits only on request', async ({
  page,
  api,
}) => {
  const requests: unknown[] = []
  api.on('GET', '/api/v1/admin/knowledge-bases/42', (route) =>
    reply(route, publishedLibrary),
  )
  api.on('POST', inspectPath, (route) => {
    requests.push(route.request().postDataJSON())
    return reply(route, result)
  })
  await api.login('/console/knowledge-bases/42/documents')
  const tab = page
    .getByRole('navigation', { name: '知识库功能' })
    .getByRole('link', { name: '召回测试', exact: true })
  await expect(tab).toBeVisible()
  await tab.click()
  await expect(page).toHaveURL(new RegExp(retrievalPath + '$'))
  await page.getByLabel('问题', { exact: true }).fill('  几天内要提交？  ')
  await page.getByLabel('返回条数', { exact: true }).fill('2')
  await page.getByLabel('每路候选数', { exact: true }).fill('12')
  expect(requests).toEqual([])
  await page.getByRole('button', { name: '开始测试', exact: true }).click()
  const evidence = page.getByRole('region', { name: '命中分片', exact: true })
  await expect(
    evidence.getByRole('heading', { name: DOCUMENT.title }),
  ).toBeVisible()
  await expect(evidence).toContainText(hit.snippet)
  await expect(evidence).toContainText('第 1 名')
  await expect(evidence).toContainText('融合分 0.032258')
  await expect(evidence).toContainText('已引用')
  await expect(evidence.locator('em')).toHaveCount(0)
  await expect(page.getByText('12.5 ms', { exact: true })).toBeVisible()
  const answer = page.getByRole('region', { name: '回答与引用', exact: true })
  await expect(answer).toContainText(result.answer)
  await expect(
    answer.getByRole('link', { name: /Amber handbook/ }),
  ).toBeVisible()
  expect(requests).toEqual([
    {
      question: '几天内要提交？',
      top_k: 2,
      candidate_k: 12,
      knowledge_base_id: KB.id,
    },
  ])
})

test('B02 a reference opens the exact historical chunk beyond the first page', async ({
  page,
  api,
}) => {
  api.on('GET', '/api/v1/admin/knowledge-bases/42', (route) =>
    reply(route, publishedLibrary),
  )
  api.on('POST', inspectPath, (route) => reply(route, result))
  mockDocument(api)
  await api.login(retrievalPath)
  await page.getByLabel('问题', { exact: true }).fill('多久提交？')
  await page.getByRole('button', { name: '开始测试', exact: true }).click()
  await page
    .getByRole('region', { name: '回答与引用', exact: true })
    .getByRole('link', { name: /Amber handbook/ })
    .click()

  const selected = page.getByLabel('文档版本', { exact: true })
  await expect(selected).toHaveValue(hit.revision_id)
  const chunk = page.getByLabel('分片 12 原文', { exact: true })
  await expect(chunk).toHaveText(hit.snippet)
  const focused = page.getByRole('heading', { name: '分片 12', exact: true })
  await expect(focused).toBeFocused()
  await expect(page.getByText('已定位', { exact: true })).toBeVisible()

  await page.reload()
  await expect(selected).toHaveValue(hit.revision_id)
  await expect(chunk).toHaveText(hit.snippet)
  await expect(focused).toBeFocused()
  await selected.selectOption(currentRevision)
  await expect(page.getByText('已定位', { exact: true })).toHaveCount(0)
  expect(new URL(page.url()).searchParams.has('chunk')).toBe(false)

  await page.goto(
    '/console/knowledge-bases/42/documents/doc-a?revision=unowned-revision&chunk=chunk-b',
  )
  await expect(
    page.getByRole('heading', { name: '引用的文档版本或分片不可用' }),
  ).toBeVisible()
  expect(
    api.requests.some((request) =>
      request.path.includes('/revisions/unowned-revision/'),
    ),
  ).toBe(false)
  await page.getByRole('button', { name: '查看可用版本' }).click()
  await expect(selected).toHaveValue(currentRevision)

  await page.goto(
    '/console/knowledge-bases/42/documents/doc-a?revision=revision-a&chunk=missing-chunk&offset=10',
  )
  await expect(
    page.getByText('未找到引用的分片，请核对文档版本与原文。'),
  ).toBeVisible()
  await expect(page.getByText('已定位', { exact: true })).toHaveCount(0)

  await page.addInitScript(() => {
    new MutationObserver((records) => {
      for (const record of records) {
        for (const node of record.addedNodes) {
          if (
            /未找到引用的分片|该版本没有可展示的分片/.test(
              node.textContent ?? '',
            )
          ) {
            document.documentElement.setAttribute(
              'data-reported-incorrect-page',
              'true',
            )
          }
        }
      }
    }).observe(document, { childList: true, subtree: true })
  })
  await page.goto(
    documentPath + '?revision=revision-a&chunk=chunk-a-11&offset=20',
  )
  await expect(chunk).toHaveText(hit.snippet)
  await expect(page).toHaveURL(/offset=10$/)
  await expect(page.locator('html')).not.toHaveAttribute(
    'data-reported-incorrect-page',
    'true',
  )
})

test('B03 invalid fields and diagnostic outcomes stay distinct', async ({
  page,
  api,
}) => {
  api.on('GET', '/api/v1/admin/knowledge-bases/42', (route) =>
    reply(route, publishedLibrary),
  )
  let sent = 0
  let finish: () => void = () => {}
  api.on('POST', inspectPath, async (route) => {
    sent++
    await new Promise<void>((resolve) => {
      finish = resolve
    })
    await reply(route, {
      ...result,
      answer: null,
      citations: [],
      no_answer: true,
      items: [],
      no_match: true,
      total_candidates: 0,
    })
  })
  await api.login(retrievalPath)
  const question = page.getByLabel('问题', { exact: true })
  const returned = page.getByLabel('返回条数', { exact: true })
  const candidates = page.getByLabel('每路候选数', { exact: true })
  const submit = page.getByRole('button', { name: '开始测试', exact: true })
  await question.fill('   ')
  await returned.fill('6')
  await candidates.fill('1.5')
  await submit.click()
  await expect(question).toHaveAttribute('aria-invalid', 'true')
  await expect(returned).toHaveAttribute('aria-invalid', 'true')
  await expect(candidates).toHaveAttribute('aria-invalid', 'true')
  await expect(question).toBeFocused()
  expect(sent).toBe(0)

  await question.fill('几天内要提交？')
  await returned.fill('3')
  await candidates.fill('20')
  await submit.click()
  await expect(submit).toBeDisabled()
  await expect.poll(() => sent).toBe(1)
  await expect(
    page.getByRole('heading', { name: '正在运行召回测试…' }),
  ).toBeVisible()
  finish()
  await expect(page.getByRole('heading', { name: '未命中分片' })).toBeVisible()

  api.on('POST', inspectPath, (route) =>
    reply(route, {
      ...result,
      no_answer: true,
      answer: null,
      citations: [],
      items: [{ ...result.items[0], cited: false }],
    }),
  )
  await submit.click()
  await expect(
    page.getByText('已命中分片，但证据不足以生成回答。'),
  ).toBeVisible()
  await expect(
    page.getByRole('region', { name: '命中分片', exact: true }),
  ).toBeVisible()
  await expect(page.getByRole('heading', { name: '未命中分片' })).toHaveCount(0)

  for (const failure of [
    { status: 409, code: 40901, msg: 'index_not_ready', title: '索引未就绪' },
    {
      status: 502,
      code: 50202,
      msg: 'answer_provider_error',
      title: '模型服务暂不可用',
    },
  ]) {
    api.on('POST', inspectPath, (route) =>
      route.fulfill({
        status: failure.status,
        json: {
          code: failure.code,
          msg: failure.msg,
          trace_id: 'synthetic-diagnostic-trace',
          data: null,
        },
      }),
    )
    await submit.click()
    await expect(
      page.getByRole('heading', { name: failure.title, exact: true }),
    ).toBeVisible()
    await expect(page.getByRole('heading', { name: '未命中分片' })).toHaveCount(
      0,
    )
  }

  api.on('POST', inspectPath, (route) =>
    reply(route, null, 401, 'unauthorized'),
  )
  await submit.click()
  await expect(page).toHaveURL(/\/console\/login$/)
})

test('B04 readiness and narrow layouts follow shared input and navigation behavior', async ({
  page,
  api,
}) => {
  const longText = 'SyntheticToken'.repeat(64)
  const longHit = { ...hit, title: longText, snippet: longText }
  let published = false
  let sent = 0
  api.on('GET', '/api/v1/admin/knowledge-bases/42', (route) =>
    reply(route, published ? publishedLibrary : KB),
  )
  api.on('POST', inspectPath, (route) => {
    sent++
    return reply(route, {
      ...result,
      items: [
        {
          ...result.items[0],
          ...longHit,
          chunk_id: 'long-chunk',
        },
        { ...result.items[0], rank: 2 },
      ],
      citations: [hit, { ...longHit, chunk_id: 'long-chunk' }],
    })
  })
  await api.login(retrievalPath)
  const start = page.getByRole('button', { name: '开始测试', exact: true })
  await expect(start).toBeDisabled()
  await expect(
    page.getByRole('link', { name: '查看索引记录', exact: true }),
  ).toBeVisible()
  expect(sent).toBe(0)
  published = true
  const refresh = page.getByRole('button', { name: '刷新', exact: true })
  await refresh.click()
  await expect(start).toBeEnabled()
  const question = page.getByLabel('问题', { exact: true })
  await question.fill('合成问题')
  await start.click()
  const evidence = page.getByRole('region', { name: '命中分片', exact: true })
  await expect(evidence).toBeVisible()
  await refresh.click()
  await expect(start).toBeEnabled()
  expect(sent).toBe(1)

  for (const width of [375, 320]) {
    await page.setViewportSize({ width, height: 812 })
    for (const theme of ['light', 'dark']) {
      if ((await page.locator('html').getAttribute('data-theme')) !== theme)
        await page.getByRole('button', { name: /切换.*模式/ }).click()
      await question.focus()
      await expect(question).toHaveCSS('border-top-width', '1px')
      await expect(question).toHaveCSS('box-shadow', 'none')
      await expect(question).toHaveCSS('outline-style', 'none')
      const disclosure = page
        .locator('summary')
        .filter({ hasText: '检索与 Embedding 信息' })
      const citation = page
        .getByRole('region', { name: '回答与引用', exact: true })
        .getByRole('link', { name: /Amber handbook/ })
      for (const action of [start, disclosure, citation]) {
        expect((await action.boundingBox())!.height).toBeGreaterThanOrEqual(44)
      }
      const overflow = await page
        .getByRole('main')
        .evaluate((element) => element.scrollWidth - element.clientWidth)
      expect(overflow, theme + ' theme at ' + width + 'px').toBeLessThanOrEqual(
        1,
      )
    }
  }
})

test('B06 evidence round trip preserves the run and a changed index marks it as previous', async ({
  api,
  page,
}) => {
  let indexChanged = false
  let submitted = 0
  api.on('GET', '/api/v1/admin/knowledge-bases/42', (route) =>
    reply(
      route,
      indexChanged
        ? {
            ...publishedLibrary,
            active_index_version_id: 'index-b',
            document_count: 2,
          }
        : publishedLibrary,
    ),
  )
  api.on('POST', inspectPath, (route) => {
    submitted++
    return reply(route, {
      ...result,
      answer: submitted === 1 ? '原索引的答复' : '更新后的答复',
    })
  })
  mockDocument(api)
  await api.login(retrievalPath)
  const question = page.getByLabel('问题', { exact: true })
  const topK = page.getByLabel('返回条数', { exact: true })
  const candidateK = page.getByLabel('每路候选数', { exact: true })
  const submit = page.getByRole('button', { name: '开始测试', exact: true })
  const answer = page.getByRole('region', { name: '回答与引用', exact: true })
  await question.fill('核对提交规定')
  await topK.fill('2')
  await candidateK.fill('12')
  await submit.click()
  await expect(answer).toContainText('原索引的答复')
  await answer.getByRole('link', { name: /Amber handbook/ }).click()
  await expect(page.getByLabel('分片 12 原文', { exact: true })).toHaveText(
    hit.snippet,
  )
  await page.goBack()
  await expect(question).toHaveValue('核对提交规定')
  await expect(topK).toHaveValue('2')
  await expect(candidateK).toHaveValue('12')
  await expect(answer).toContainText('原索引的答复')
  expect(submitted).toBe(1)

  indexChanged = true
  await page.getByRole('button', { name: '刷新', exact: true }).click()
  await expect(
    page.getByRole('group', { name: '文档', exact: true }),
  ).toContainText('2')
  const staleNotice = page.getByText(/索引状态已变化.*上次测试结果/)
  await expect(staleNotice).toBeVisible()
  await expect(answer).toContainText('原索引的答复')
  expect(submitted).toBe(1)
  await submit.click()
  await expect(answer).toContainText('更新后的答复')
  await expect(staleNotice).toHaveCount(0)
  expect(submitted).toBe(2)

  const another = {
    ...publishedLibrary,
    id: '43',
    name: 'Other synthetic library',
  }
  api.on('GET', '/api/v1/admin/knowledge-bases', (route) =>
    reply(route, [publishedLibrary, another]),
  )
  api.on('GET', '/api/v1/admin/knowledge-bases/43', (route) =>
    reply(route, another),
  )
  api.on('GET', '/api/v1/admin/knowledge-bases/43/documents', (route) =>
    reply(route, { items: [], total: 0, offset: 0, limit: 20 }),
  )
  await page.getByRole('link', { name: '返回知识库', exact: true }).click()
  await page
    .getByRole('link', { name: '查看' + another.name, exact: true })
    .click()
  await page
    .getByRole('navigation', { name: '知识库功能' })
    .getByRole('link', { name: '召回测试' })
    .click()
  await expect(question).toHaveValue('')
  await expect(answer).toHaveCount(0)
  expect(submitted).toBe(2)
})

test('B07 document pagination and refresh stay on the initially viewed revision', async ({
  api,
  page,
}) => {
  let activeRevision = hit.revision_id
  mockDocument(api, () => activeRevision)
  await api.login(documentPath)
  const select = page.getByLabel('文档版本', { exact: true })
  const secondPage = page.getByLabel('分片 12 原文', { exact: true })
  await expect(select).toHaveValue(hit.revision_id)
  await page.getByRole('button', { name: '下一页', exact: true }).click()
  await expect(secondPage).toHaveText(hit.snippet)
  activeRevision = currentRevision
  const fetchedNew = page.waitForResponse((response) =>
    response.url().endsWith('/api/v1/admin/documents/doc-a'),
  )
  await page.getByRole('button', { name: '刷新', exact: true }).click()
  const { data } = (await (await fetchedNew).json()) as {
    data: Schemas['DocumentDetailData']
  }
  expect(data.document.active_revision_id).toBe(currentRevision)
  await expect(select.locator('option:checked')).not.toContainText(
    '当前活跃版本',
  )
  await expect(select).toHaveValue(hit.revision_id)
  await expect(secondPage).toHaveText(hit.snippet)
  await page.reload()
  await expect(select).toHaveValue(hit.revision_id)
  await expect(secondPage).toHaveText(hit.snippet)
})

test('B08 the question counter and validation use the API Unicode limit without truncating', async ({
  api,
  page,
}) => {
  const requests: Schemas['RetrievalInspectRequest'][] = []
  api.on('GET', '/api/v1/admin/knowledge-bases/42', (route) =>
    reply(route, publishedLibrary),
  )
  api.on('POST', inspectPath, (route) => {
    requests.push(route.request().postDataJSON())
    return reply(route, result)
  })
  await api.login(retrievalPath)
  const input = page.getByLabel('问题', { exact: true })
  const submit = page.getByRole('button', { name: '开始测试', exact: true })
  const valid = '😀'.repeat(1000) + 'Where is the policy?'
  await input.focus()
  await page.keyboard.insertText(valid)
  await expect(page.getByText('1020 / 2000', { exact: true })).toBeVisible()
  await submit.click()
  await expect(
    page.getByRole('region', { name: '回答与引用', exact: true }),
  ).toBeVisible()
  expect(requests.map((request) => request.question)).toEqual([valid])

  const tooLong = '😀'.repeat(2001)
  await input.fill(tooLong)
  await expect(page.getByText('2001 / 2000', { exact: true })).toBeVisible()
  await submit.click()
  await expect(input).toHaveAttribute('aria-invalid', 'true')
  await expect(page.getByText('问题最多 2000 个字符。')).toBeVisible()
  expect(requests).toHaveLength(1)
})
