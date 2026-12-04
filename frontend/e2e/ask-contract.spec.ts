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
const askPath = '/console/ask'
const queryPath = '/api/v1/admin/query'
const locatorPath =
  '/api/v1/admin/knowledge-bases/42/documents/doc-a/chunks/older-12'
const indexed = { ...KB, active_index_version_id: 'index-current' }
const emptyLibrary = {
  ...indexed,
  id: 'default',
  name: 'Default library',
  document_count: 0,
}
const question = '多久内可以提交？'
const citation = {
  document_id: DOCUMENT.id,
  chunk_id: 'older-12',
  position: 12,
  title: DOCUMENT.title,
  source_url: DOCUMENT.source_url,
  snippet: '历史版本要求五个工作日内提交。',
} satisfies Schemas['Citation']
const answer = {
  answer: '五个工作日内可以提交。',
  citations: [citation],
  no_answer: false,
} satisfies Schemas['QueryData']

function mockLibraries(api: MockApi) {
  api.on('GET', '/api/v1/admin/knowledge-bases', (route) =>
    reply(route, [
      indexed,
      emptyLibrary,
      { ...KB, id: 'pending', name: 'Pending library' },
    ]),
  )
  api.on('GET', '/api/v1/admin/knowledge-bases/42', (route) =>
    reply(route, indexed),
  )
}

test('D01 asks a selected library and opens the cited historical revision', async ({
  page,
  api,
}) => {
  mockLibraries(api)
  const requests: unknown[] = []
  api.on('POST', queryPath, (route) => {
    const body = route.request().postDataJSON() as Schemas['QueryRequest']
    requests.push(body)
    expect(route.request().headers().authorization).toMatch(/^Bearer /)
    return reply(
      route,
      body.knowledge_base_id === 'default'
        ? { answer: null, citations: [], no_answer: true }
        : answer,
    )
  })
  api.on('GET', locatorPath, (route) => {
    expect(route.request().headers().authorization).toMatch(/^Bearer /)
    return reply(route, {
      knowledge_base_id: KB.id,
      document_id: DOCUMENT.id,
      revision_id: 'older-revision',
      chunk_id: citation.chunk_id,
      position: 12,
    } satisfies Schemas['CitationLocationData'])
  })
  api.on('GET', '/api/v1/admin/documents/doc-a', (route) =>
    reply(route, {
      document: {
        ...DOCUMENT,
        active_revision_id: 'current-revision',
        active_revision_status: 'active',
      },
      revisions: ['older-revision', 'current-revision'].map((id) => ({
        id,
        status: id === 'current-revision' ? 'active' : 'inactive',
        content_hash: 'fixture',
        chunk_count: 13,
        created_at: NOW,
        chunk_config_hash: 'fixture',
        config_replayable: false,
      })),
      active_index_version_id: 'index-current',
      active_index_status: 'active',
    } satisfies Schemas['DocumentDetailData']),
  )
  api.on('GET', '/api/v1/admin/revisions/older-revision/chunks', (route) => {
    expect(new URL(route.request().url()).searchParams.get('offset')).toBe('10')
    return reply(route, {
      revision_id: 'older-revision',
      total: 13,
      offset: 10,
      limit: 10,
      items: [
        {
          id: citation.chunk_id,
          revision_id: 'older-revision',
          position: 12,
          content: citation.snippet,
          token_count: 11,
          metadata: {},
        },
      ],
    } satisfies Schemas['RevisionChunksData'])
  })

  await api.login()
  await page.getByRole('link', { name: '知识问答', exact: true }).click()
  await expect(page).toHaveURL(new RegExp(askPath + '$'))
  const library = page.getByLabel('知识库', { exact: true })
  await expect(library.locator('option[value="pending"]')).toBeDisabled()
  await library.selectOption(KB.id)
  await page.getByLabel('你的问题', { exact: true }).fill(question)
  expect(requests).toEqual([])
  const submit = page.getByRole('button', { name: '提问', exact: true })
  await submit.click()
  await expect(page.getByText(answer.answer, { exact: true })).toBeVisible()
  await page.getByRole('button', { name: /查看原文/ }).click()
  await expect(page).toHaveURL(
    /\/documents\/doc-a\?revision=older-revision&chunk=older-12&offset=10$/,
  )
  await expect(page.getByText('已定位', { exact: true })).toBeVisible()
  await expect(page.getByLabel('分片 13 原文')).toHaveText(citation.snippet)

  await page.goBack()
  await expect(page.getByText(answer.answer, { exact: true })).toBeVisible()
  await expect(library).toHaveValue(KB.id)
  await library.selectOption('default')
  await expect(page.getByText(answer.answer, { exact: true })).toHaveCount(0)
  await expect(page.getByLabel('你的问题', { exact: true })).toHaveValue(
    question,
  )
  await submit.click()
  await expect(
    page.getByText('当前知识库没有找到能回答这个问题的内容。'),
  ).toBeVisible()
  await expect(page.getByRole('button', { name: /查看原文/ })).toHaveCount(0)
  expect(requests).toEqual([
    { question, knowledge_base_id: KB.id, top_k: 5 },
    { question, knowledge_base_id: 'default', top_k: 5 },
  ])
})

test('D02 reports provider and citation failures in the question workspace', async ({
  page,
  api,
}) => {
  mockLibraries(api)
  let attempt = 0
  api.on('POST', queryPath, (route) =>
    ++attempt === 1
      ? reply(route, null, 502, 'answer_provider_error')
      : reply(route, answer),
  )
  api.on('GET', locatorPath, (route) =>
    reply(route, null, 404, 'resource_not_found'),
  )
  await api.login(askPath)
  await page.getByLabel('知识库', { exact: true }).selectOption(KB.id)
  const field = page.getByLabel('你的问题', { exact: true })
  await field.fill(question)
  const submit = page.getByRole('button', { name: '提问', exact: true })
  await submit.click()
  await expect(page.getByRole('alert')).toContainText('模型服务暂不可用')
  await expect(field).toHaveValue(question)
  await submit.click()
  await page.getByRole('button', { name: /查看原文/ }).click()
  await expect(page.getByRole('alert')).toContainText(
    '这条引用的原文已不可查看',
  )
  await expect(page).toHaveURL(new RegExp(askPath + '$'))
  await expect(page.getByText(answer.answer, { exact: true })).toBeVisible()
})

function mockCitedHistory(api: MockApi, archived: boolean) {
  const latest = {
    id: 'current-revision',
    status: 'active',
    content_hash: 'fixture',
    chunk_count: 1,
    created_at: NOW,
    chunk_config_hash: 'fixture',
    config_replayable: false,
  }
  api.on('GET', '/api/v1/admin/documents/doc-a', (route) =>
    reply(route, {
      document: {
        ...DOCUMENT,
        active_revision_id: latest.id,
        active_revision_status: 'active',
      },
      revisions: [
        {
          ...latest,
          id: 'older-revision',
          status: archived ? 'purged' : 'inactive',
        },
        latest,
      ],
      active_index_version_id: indexed.active_index_version_id,
      active_index_status: 'active',
    } satisfies Schemas['DocumentDetailData']),
  )
  api.on('GET', '/api/v1/admin/revisions/older-revision/chunks', (route) =>
    reply(route, {
      revision_id: 'older-revision',
      total: 13,
      offset: 10,
      limit: 10,
      items: [
        {
          id: citation.chunk_id,
          revision_id: 'older-revision',
          position: citation.position,
          content: citation.snippet,
          token_count: 11,
          metadata: {},
        },
      ],
    }),
  )
}

test('browser Back during retirement clears the cached answer and keeps the draft', async ({
  page,
  api,
}) => {
  mockLibraries(api)
  mockCitedHistory(api, false)
  let retired = false
  let replyAfterBack: () => void = () => {}
  api.on('POST', queryPath, (route) =>
    reply(
      route,
      retired ? { answer: null, citations: [], no_answer: true } : answer,
    ),
  )
  api.on('GET', locatorPath, (route) =>
    reply(route, {
      knowledge_base_id: KB.id,
      document_id: DOCUMENT.id,
      revision_id: 'older-revision',
      chunk_id: citation.chunk_id,
      position: citation.position,
    }),
  )
  api.on('DELETE', '/api/v1/admin/documents/doc-a', async (route) => {
    retired = true
    await new Promise<void>((resolve) => {
      replyAfterBack = resolve
    })
    await reply(route, {
      ...DOCUMENT,
      retirement_status: 'soft_deleted',
    }).catch(() => {}) // The browser can cancel the response after the write commits.
  })

  await api.login(askPath)
  await page.getByLabel('知识库', { exact: true }).selectOption(KB.id)
  const field = page.getByLabel('你的问题', { exact: true })
  await field.fill(question)
  await page.getByRole('button', { name: '提问', exact: true }).click()
  await expect(page.getByText(answer.answer, { exact: true })).toBeVisible()
  await page.getByRole('button', { name: /查看原文/ }).click()
  await expect(page.getByText('已定位', { exact: true })).toBeVisible()
  await page.getByRole('button', { name: '软删除', exact: true }).click()
  await page.getByRole('button', { name: '确认软删除', exact: true }).click()
  await expect.poll(() => retired).toBe(true)
  await page.goBack()
  replyAfterBack()
  await expect(field).toHaveValue(question)
  await expect(
    page.getByRole('heading', { name: '回答', exact: true }),
  ).toHaveCount(0)
  await expect(page.getByRole('button', { name: /查看原文/ })).toHaveCount(0)
  await page.getByRole('button', { name: '提问', exact: true }).click()
  await expect(
    page.getByText('当前知识库没有找到能回答这个问题的内容。'),
  ).toBeVisible()
})

test('a purged revision cannot open as a citation after the document is republished', async ({
  page,
  api,
}) => {
  mockLibraries(api)
  mockCitedHistory(api, true)
  await api.login(
    '/console/knowledge-bases/42/documents/doc-a?revision=older-revision&chunk=older-12&offset=10',
  )
  await expect(
    page.getByText('引用的文档版本或分片不可用', { exact: true }),
  ).toBeVisible()
  await expect(page.getByText('已定位', { exact: true })).toHaveCount(0)
  expect(
    api.requests.filter(({ path }) => path.includes('/revisions/')),
  ).toEqual([])
})

test('asks only from confirmed documents across pages and supports clearing the scope', async ({
  page,
  api,
}) => {
  mockLibraries(api)
  await page.setViewportSize({ width: 390, height: 844 })
  const second = { ...DOCUMENT, id: 'doc-b', title: 'Blue manual' }
  const third = { ...DOCUMENT, id: 'doc-c', title: 'Copper policy' }
  api.on('GET', '/api/v1/admin/knowledge-bases/42/documents', (route) => {
    const params = new URL(route.request().url()).searchParams
    const offset = Number(params.get('offset'))
    const limit = Number(params.get('limit'))
    expect(params.get('status')).toBe('active')
    const query = params.get('query')
    return reply(route, {
      items: query ? [third] : offset ? [second] : [DOCUMENT],
      offset,
      limit,
      total: query ? 1 : limit + 1,
    })
  })
  const restricted: Schemas['ScopedConsoleQueryRequest'][] = []
  const unrestricted: unknown[] = []
  const noAnswer = { answer: null, citations: [], no_answer: true }
  api.on('POST', queryPath + '/scoped', (route) => {
    restricted.push(
      route.request().postDataJSON() as Schemas['ScopedConsoleQueryRequest'],
    )
    if (restricted.length === 2)
      return reply(route, null, 409, 'document_scope_unavailable')
    if (restricted.length === 3)
      return route.fulfill({ status: 404, json: { detail: 'Not Found' } })
    return reply(route, noAnswer)
  })
  api.on('POST', queryPath, (route) => {
    unrestricted.push(route.request().postDataJSON())
    return reply(route, noAnswer)
  })
  await api.login(askPath)
  await page.getByLabel('知识库', { exact: true }).selectOption(KB.id)
  const open = page.getByRole('button', { name: '选择文档', exact: true })
  await open.click()
  const picker = page.getByRole('dialog', { name: '选择文档' })
  await picker.getByRole('checkbox', { name: DOCUMENT.title }).check()
  await picker.getByRole('button', { name: '下一页' }).click()
  await picker.getByRole('checkbox', { name: second.title }).check()
  await picker.getByRole('searchbox', { name: '搜索文档名称' }).fill('Copper')
  await expect(
    picker.getByRole('checkbox', { name: third.title }),
  ).toBeVisible()
  await picker.getByRole('button', { name: '确认选择' }).click()
  await expect(page.getByText('已选 2 份文档', { exact: true })).toBeVisible()
  await open.click()
  await expect(
    picker.getByRole('checkbox', { name: DOCUMENT.title }),
  ).toBeChecked()
  await picker.getByRole('checkbox', { name: DOCUMENT.title }).uncheck()
  await page.keyboard.press('Escape')
  await expect(open).toBeFocused()
  await page.getByLabel('你的问题').fill(question)
  const submit = page.getByRole('button', { name: '提问', exact: true })
  await submit.click()
  await expect(
    page.getByText('所选文档中没有找到能回答这个问题的内容。'),
  ).toBeVisible()
  expect(restricted[0].document_ids).toEqual([DOCUMENT.id, second.id])
  await submit.click()
  await expect(
    page.getByText('部分所选文档已不可用，请重新选择文档。'),
  ).toBeVisible()
  await submit.click()
  await expect(page.getByText('限定文档问答暂不可用。')).toBeVisible()
  expect(unrestricted).toHaveLength(0)
  await page.getByRole('button', { name: '清除已选' }).click()
  await expect(page.getByText('全部文档', { exact: true })).toBeVisible()
  await submit.click()
  await expect(
    page.getByText('当前知识库没有找到能回答这个问题的内容。'),
  ).toBeVisible()
  expect(unrestricted[0]).not.toHaveProperty('document_ids')
  await page.getByLabel('知识库', { exact: true }).selectOption('default')
  await expect(
    page.getByRole('heading', { name: '回答', exact: true }),
  ).toHaveCount(0)
})

test('scoped picker distinguishes same-title sources and keeps keyboard focus as pages shrink', async ({
  page,
  api,
}) => {
  mockLibraries(api)
  await page.setViewportSize({ width: 390, height: 844 })
  const cloud = {
    ...DOCUMENT,
    id: 'cloud-handbook',
    source_type: 'cloud_docs',
  }
  let shrank = false
  api.on('GET', '/api/v1/admin/knowledge-bases/42/documents', (route) => {
    const params = new URL(route.request().url()).searchParams
    const offset = Number(params.get('offset'))
    const limit = Number(params.get('limit'))
    if (offset) shrank = true
    return reply(route, {
      items: offset ? [] : [DOCUMENT, cloud],
      offset,
      limit,
      total: shrank ? limit : limit + 1,
    })
  })
  await api.login(askPath)
  await page.getByLabel('知识库', { exact: true }).selectOption(KB.id)
  const open = page.getByRole('button', { name: '选择文档', exact: true })
  await open.click()
  const picker = page.getByRole('dialog', { name: '选择文档', exact: true })
  const options = picker.getByRole('checkbox', {
    name: DOCUMENT.title,
    exact: true,
  })
  await expect(options).toHaveCount(2)
  await expect(options.first()).toHaveAccessibleDescription(/上传/)
  await expect(options.last()).toHaveAccessibleDescription(/飞书|云文档/)
  const next = picker.getByRole('button', { name: '下一页' })
  await next.focus()
  await page.keyboard.press('Enter')
  await expect(options).toHaveCount(2)
  expect(shrank).toBe(true)
  await expect(picker.getByText('暂无可选文档')).toHaveCount(0)
  const results = picker.getByRole('group', { name: '可选文档', exact: true })
  await expect(results).toBeFocused()
  await options.last().check()
  const disclosure = picker.getByText('查看已勾选文档', { exact: true })
  const box = await disclosure.boundingBox()
  expect(box?.height ?? 0).toBeGreaterThanOrEqual(44)
  await disclosure.click()
  const retained = picker.getByRole('checkbox', {
    name: '保留 ' + DOCUMENT.title,
    exact: true,
  })
  await expect(retained).toHaveAccessibleDescription(/飞书|云文档/)
  await retained.focus()
  await page.keyboard.press('Space')
  await expect(results).toBeFocused()
  await expect(
    picker.getByRole('button', { name: '使用全部文档' }),
  ).toBeVisible()
  await options.last().check()
  await picker.getByRole('button', { name: '确认选择' }).click()
  const clear = page.getByRole('button', { name: '清除已选', exact: true })
  await clear.focus()
  await page.keyboard.press('Enter')
  await expect(open).toBeFocused()
  await expect(page.getByText('全部文档', { exact: true })).toBeVisible()
})

test('tag filtering selects published matches across pages without falling back to the library', async ({
  page,
  api,
}) => {
  mockLibraries(api)
  const matching = Array.from({ length: 21 }, (_, index) => ({
    ...DOCUMENT,
    id: 'policy-' + index,
    title: 'Policy ' + index,
    tags: ['policy'],
  }))
  const emojiTag = '🔎'.repeat(21)
  const unrelated = { ...DOCUMENT, id: 'unrelated', title: 'Unrelated manual' }
  api.on('GET', '/api/v1/admin/knowledge-bases/42/documents', (route) => {
    const params = new URL(route.request().url()).searchParams
    const limit = Number(params.get('limit'))
    expect(params.get('published_only')).toBe('true')
    const tag = params.get('tag')
    const oldServer = tag === 'unsupported'
    const requestedTag = tag === 'wrong-echo' ? 'policy' : tag
    const docs =
      requestedTag === 'policy'
        ? matching
        : tag === 'duplicate'
          ? [matching[0], matching[0]].map((doc) => ({
              ...doc,
              tags: ['duplicate'],
            }))
          : tag === emojiTag
            ? [{ ...DOCUMENT, tags: [emojiTag] }]
            : !tag || oldServer
              ? [unrelated]
              : []
    return reply(route, {
      items: docs.slice(0, limit),
      offset: 0,
      limit,
      total: docs.length,
      requested_tag: oldServer ? undefined : requestedTag,
      applied_tag: oldServer ? undefined : requestedTag,
    })
  })
  api.on('POST', queryPath + '/scoped', (route) => {
    const body = route
      .request()
      .postDataJSON() as Schemas['ScopedConsoleQueryRequest']
    expect(body.document_ids).toEqual(matching.map((doc) => doc.id))
    return reply(route, { answer: null, citations: [], no_answer: true })
  })
  await api.login(askPath)
  await page.getByLabel('知识库', { exact: true }).selectOption(KB.id)
  await page.getByRole('button', { name: '选择文档', exact: true }).click()
  const picker = page.getByRole('dialog', { name: '选择文档' })
  const filter = picker.getByRole('searchbox', { name: '按标签筛选' })
  for (const rejected of ['unsupported', 'wrong-echo', 'duplicate']) {
    await filter.fill(rejected)
    await expect(picker.getByText('文档加载失败')).toBeVisible()
    await expect(
      picker.getByRole('button', { name: '确认选择' }),
    ).toBeDisabled()
    await expect(
      picker.getByRole('button', { name: /仅选中匹配的/ }),
    ).toHaveCount(0)
  }
  await filter.fill('🔎'.repeat(41))
  await expect(picker.getByText('标签最多 40 个字符。')).toBeVisible()
  await expect(picker.getByRole('button', { name: '确认选择' })).toBeDisabled()
  await filter.fill(emojiTag)
  await expect(filter).toHaveValue(emojiTag)
  await expect(
    picker.getByRole('checkbox', { name: DOCUMENT.title }),
  ).toBeVisible()
  await filter.fill('missing')
  await expect(picker.getByText('未找到匹配文档')).toBeVisible()
  await expect(picker.getByRole('button', { name: '确认选择' })).toBeDisabled()
  await filter.fill('policy')
  await expect(
    picker.getByRole('checkbox', { name: unrelated.title }),
  ).toHaveCount(0)
  await expect(
    picker.getByRole('checkbox', { name: 'Policy 20', exact: true }),
  ).toHaveCount(0)
  await picker.getByRole('button', { name: '仅选中匹配的 21 份文档' }).click()
  await expect(picker.getByText('已勾选 21 份')).toBeVisible()
  await picker.getByRole('button', { name: '确认选择' }).click()
  await expect(page.getByText('已选 21 份文档', { exact: true })).toBeVisible()
  await page.getByLabel('你的问题').fill(question)
  await page.getByRole('button', { name: '提问', exact: true }).click()
  await expect(
    page.getByText('所选文档中没有找到能回答这个问题的内容。'),
  ).toBeVisible()
  expect(api.requests.filter(({ path }) => path === queryPath)).toHaveLength(0)
})
