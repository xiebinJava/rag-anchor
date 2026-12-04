import { test, expect, reply, KB, DOCUMENT, JOB, NOW } from './helpers/mockApi'

test('C uncertain document submission stays locked when filters hide its revision', async ({
  page,
  api,
}) => {
  const path = '/api/v1/admin/documents/' + DOCUMENT.id + '/publish-index'
  let revision = 'first-ready'
  api.on('GET', '/api/v1/admin/knowledge-bases/42/documents', (route) => {
    const params = new URL(route.request().url()).searchParams
    const items = params.get('query')
      ? []
      : [{ ...DOCUMENT, ready_revision_id: revision }]
    return reply(route, { items, total: items.length, offset: 0, limit: 20 })
  })
  api.on('POST', path, (route) => {
    expect(route.request().postDataJSON()).toEqual({
      revision_id: 'first-ready',
    })
    return reply(route, null, 503, 'Temporary failure')
  })

  await api.login('/console/knowledge-bases/42/documents?status=ready')
  const row = page.getByRole('row', { name: /Amber handbook/ })
  await expect(row).toContainText('待建立索引')
  const start = row.getByRole('button', { name: '启动解析', exact: true })
  const dialog = page.getByRole('dialog', { name: '启动解析' })
  const confirm = dialog.getByRole('button', { name: '确认启动', exact: true })
  await start.click()
  await confirm.click()
  await expect(dialog.getByRole('alert')).toContainText('提交结果尚未确认')
  await dialog.getByRole('button', { name: '取消', exact: true }).click()

  const search = page.getByLabel('搜索文档', { exact: true })
  const submit = page.getByRole('button', { name: '查询', exact: true })
  await search.fill('no matching title')
  await submit.click()
  await expect(page.getByText('没有匹配的文档', { exact: true })).toBeVisible()
  await search.fill('')
  await submit.click()
  await start.click()
  await expect(confirm).toBeDisabled()
  await expect(dialog.getByRole('link', { name: '查看任务' })).toBeVisible()
  expect(api.requests.filter((request) => request.path === path)).toHaveLength(
    1,
  )

  await dialog.getByRole('button', { name: '取消', exact: true }).click()
  revision = 'second-ready'
  await page.getByRole('button', { name: '刷新', exact: true }).click()
  await start.click()
  await expect(confirm).toBeEnabled()
})

test('C document row starts a single target job and explains incompatible vectors', async ({
  page,
  api,
}) => {
  const path = '/api/v1/admin/documents/' + DOCUMENT.id + '/publish-index'
  const job = {
    ...JOB,
    kind: 'publish_document_index',
    document_id: DOCUMENT.id,
  }
  api.on('GET', '/api/v1/admin/knowledge-bases/42/documents', (route) =>
    reply(route, {
      items: [
        DOCUMENT,
        {
          ...DOCUMENT,
          id: 'doc-b',
          title: 'Retired document',
          retirement_status: 'inactive',
        },
      ],
      total: 2,
      offset: 0,
      limit: 20,
    }),
  )
  api.on('POST', path, (route) => reply(route, job, 202))
  api.on('GET', '/api/v1/admin/jobs/job-a', (route) =>
    reply(route, {
      ...job,
      status: 'failed',
      error_message: 'DocumentIndexRequiresRebuild',
    }),
  )
  await api.login('/console/knowledge-bases/42/documents')
  await expect(
    page
      .getByRole('group', { name: 'Retired document的操作' })
      .getByRole('button', { name: '启动解析', exact: true }),
  ).toBeDisabled()
  await page
    .getByRole('group', { name: 'Amber handbook的操作' })
    .getByRole('button', { name: '启动解析', exact: true })
    .click()
  const dialog = page.getByRole('dialog', { name: '启动解析', exact: true })
  await expect(dialog).toContainText('只为“Amber handbook”的分片生成向量')
  await dialog.getByRole('button', { name: '确认启动', exact: true }).click()
  await expect(page).toHaveURL(/\/jobs\?job=job-a$/)
  await expect(
    page.getByRole('heading', { name: '当前任务 · 单篇文档解析' }),
  ).toBeVisible()
  await expect(page.getByRole('alert')).toContainText('全部重新解析')
  await page.getByRole('link', { name: '前往索引记录', exact: true }).click()
  await expect(
    page.getByRole('button', { name: '全部重新解析', exact: true }),
  ).toBeVisible()
  expect(
    api.requests
      .filter(
        (request) =>
          request.method === 'POST' && request.path.includes('/admin/'),
      )
      .map((request) => request.path),
  ).toEqual([path])
})

test('C06 pagination clamps public URL bounds and preserves document filters', async ({
  page,
  api,
}) => {
  api.on('GET', '/api/v1/admin/knowledge-bases/42/documents', (route) => {
    const params = new URL(route.request().url()).searchParams
    return reply(route, {
      items: Number(params.get('offset')) > 20 ? [] : [DOCUMENT],
      total: 21,
      offset: Number(params.get('offset')),
      limit: 20,
    })
  })
  await api.login(
    '/console/knowledge-bases/42/documents?q=Amber&status=none&deleted=true&offset=999',
  )
  await expect(page).toHaveURL(/offset=20/)
  const request = api.requests
    .filter((r) => r.path.endsWith('/documents'))
    .at(-1)!
  expect(request.params.get('status')).toBe('')
  expect(request.params.get('include_soft_deleted')).toBe('true')
  expect(request.params.get('query')).toBe('Amber')
  await expect(page.getByLabel('搜索文档', { exact: true })).toHaveValue(
    'Amber',
  )
  await page.getByLabel('文档版本状态', { exact: true }).selectOption('active')
  await expect(page).not.toHaveURL(/offset=/)
  await expect
    .poll(() =>
      api.requests
        .filter((r) => r.path.endsWith('/documents'))
        .at(-1)
        ?.params.get('offset'),
    )
    .toBe('0')
  await page.goto('/console/knowledge-bases/42/documents?offset=-20')
  await expect(
    page.getByRole('link', { name: 'Amber handbook', exact: true }),
  ).toBeVisible()
  expect(
    api.requests
      .filter((r) => r.path.endsWith('/documents'))
      .at(-1)!
      .params.get('offset'),
  ).toBe('0')
})

test('C07 task selection keeps filters, refreshes and never overlaps slow polling', async ({
  page,
  api,
}) => {
  await page.clock.install()
  let calls = 0
  let active = 0
  let maxActive = 0
  let slow = false
  let release: () => void = () => {}
  let status = 'running'
  let cancel: string | null = null
  api.on('GET', '/api/v1/admin/jobs', (route) => {
    const params = new URL(route.request().url()).searchParams
    return reply(route, {
      items: [JOB],
      total: 21,
      offset: Number(params.get('offset')),
      limit: 20,
    })
  })
  api.on('GET', '/api/v1/admin/jobs/job-a', async (route) => {
    calls++
    active++
    maxActive = Math.max(maxActive, active)
    if (slow)
      await new Promise<void>((resolve) => {
        release = resolve
      })
    await reply(route, {
      ...JOB,
      status,
      cancel_requested_at: cancel,
      finished_at: status === 'succeeded' ? NOW : null,
    })
    active--
  })
  await api.login('/console/knowledge-bases/42/jobs?status=running&offset=20')
  await page
    .getByRole('table', { name: '本知识库任务' })
    .getByRole('link', { name: '重建知识库索引', exact: true })
    .click()
  await expect(page).toHaveURL(/status=running&offset=20&job=job-a/)
  await expect(page.getByText('任务仍在处理中', { exact: false })).toBeVisible()
  cancel = NOW
  await page.getByRole('button', { name: '刷新', exact: true }).click()
  await expect(
    page.getByText('已请求取消，正在等待任务结束。', { exact: true }),
  ).toBeVisible()
  expect(new URL(page.url()).searchParams.get('offset')).toBe('20')
  slow = true
  const before = calls
  await page.clock.runFor(3100)
  await expect.poll(() => calls).toBeGreaterThan(before)
  await page.clock.runFor(10_000)
  expect(maxActive).toBe(1)
  expect(active).toBe(1)
  slow = false
  status = 'succeeded'
  release()
  await expect(page.getByText('任务已完成。', { exact: true })).toBeVisible()
  await expect.poll(() => active).toBe(0)
  // List polling can refresh the selected detail once; after publication all reads settle.
  api.on('GET', '/api/v1/admin/jobs', (route) =>
    reply(route, {
      items: [{ ...JOB, status: 'succeeded' }],
      total: 21,
      offset: 20,
      limit: 20,
    }),
  )
  await page.getByRole('button', { name: '刷新', exact: true }).click()
  await expect(
    page.getByRole('button', { name: '刷新', exact: true }),
  ).toBeEnabled()
  const finished = calls
  await page.clock.runFor(10_000)
  expect(calls).toBe(finished)
})

for (const scenario of ['inactive', 'refresh-error', 'missing'] as const) {
  test(
    'C08 ' + scenario + ' library prevents writes after refresh',
    async ({ page, api }) => {
      await api.login('/console/knowledge-bases/42/chunking')
      await page.getByLabel('目标大小（tokens）', { exact: true }).fill('256')
      if (scenario === 'inactive')
        api.on('GET', '/api/v1/admin/knowledge-bases/42', (route) =>
          reply(route, { ...KB, status: 'inactive' }),
        )
      else
        api.on('GET', '/api/v1/admin/knowledge-bases/42', (route) =>
          reply(
            route,
            null,
            scenario === 'missing' ? 404 : 503,
            'Library unavailable',
          ),
        )
      await page.getByRole('button', { name: '刷新', exact: true }).click()
      if (scenario === 'missing')
        await expect(
          page.getByRole('heading', { name: '知识库不存在', exact: true }),
        ).toBeVisible()
      else {
        await expect(
          page.getByRole('button', { name: '保存分片配置' }),
        ).toBeDisabled()
        await expect(
          page.getByRole('button', { name: '上传文档', exact: true }),
        ).toBeDisabled()
      }
      expect(
        api.requests.filter(
          (r) =>
            ['POST', 'PUT'].includes(r.method) &&
            r.path.startsWith('/api/v1/admin'),
        ),
      ).toEqual([])
    },
  )
}
test('C08 cross-library document and job content are never rendered', async ({
  page,
  api,
}) => {
  api.on('GET', '/api/v1/admin/documents/foreign-doc', (route) =>
    reply(route, {
      document: {
        ...DOCUMENT,
        knowledge_base_id: '99',
        title: 'FOREIGN_SECRET_CONTENT',
      },
      revisions: [],
      active_index_version_id: null,
      active_index_status: null,
    }),
  )
  api.on('GET', '/api/v1/admin/jobs/foreign-job', (route) =>
    reply(route, {
      ...JOB,
      knowledge_base_id: '99',
      error_message: 'FOREIGN_SECRET_CONTENT',
    }),
  )
  await api.login('/console/knowledge-bases/42/documents/foreign-doc')
  await expect(
    page.getByText('此文档不属于当前知识库', { exact: true }),
  ).toBeVisible()
  await expect(page.getByText('FOREIGN_SECRET_CONTENT')).toHaveCount(0)
  await page.goto('/console/knowledge-bases/42/jobs?job=foreign-job')
  await expect(
    page.getByText('此任务不属于当前知识库', { exact: true }),
  ).toBeVisible()
  await expect(page.getByText('FOREIGN_SECRET_CONTENT')).toHaveCount(0)
})

for (const terminal of ['succeeded', 'failed', 'cancelled']) {
  test(
    'C07 failed polling pauses and explicit retry can reach ' + terminal,
    async ({ page, api }) => {
      await page.clock.install()
      let calls = 0
      let recovered = false
      api.on('GET', '/api/v1/admin/jobs/job-a', async (route) => {
        calls++
        if (calls > 1 && !recovered)
          await reply(route, null, 503, 'Temporary polling error')
        else
          await reply(route, {
            ...JOB,
            status: recovered ? terminal : 'pending',
          })
      })
      await api.login('/console/knowledge-bases/42/jobs?job=job-a')
      await expect(
        page.getByText('任务仍在处理中', { exact: false }),
      ).toBeVisible()
      await page.clock.runFor(3100)
      await expect(
        page.getByText('自动更新已暂停。', { exact: false }),
      ).toBeVisible()
      const paused = calls
      await page.clock.runFor(10_000)
      expect(calls).toBe(paused)
      recovered = true
      await page.getByRole('button', { name: '重试', exact: true }).click()
      await expect(
        page.getByText(
          terminal === 'succeeded'
            ? '任务已完成。'
            : terminal === 'failed'
              ? '任务执行失败，详情见下方原因。'
              : '任务已取消。',
          { exact: true },
        ),
      ).toBeVisible()
      await expect(
        page.getByRole('button', { name: '刷新', exact: true }),
      ).toBeEnabled()
      const finished = calls
      await page.clock.runFor(10_000)
      expect(calls).toBe(finished)
    },
  )
}
test('C07 top refresh replaces persisted chunk content and summary statistics', async ({
  page,
  api,
}) => {
  let changed = false
  api.on('GET', '/api/v1/admin/documents/doc-a', (route) =>
    reply(route, {
      document: {
        ...DOCUMENT,
        active_revision_id: 'revision-a',
        active_revision_status: 'active',
      },
      revisions: [
        {
          id: 'revision-a',
          status: 'active',
          content_hash: 'content-a',
          chunk_count: 1,
          created_at: NOW,
          chunk_config_hash: 'config-a',
          chunk_config_json: null,
          config_replayable: false,
        },
      ],
      active_index_version_id: 'index-a',
      active_index_status: 'active',
    }),
  )
  api.on('GET', '/api/v1/admin/revisions/revision-a/chunks', (route) =>
    reply(route, {
      revision_id: 'revision-a',
      total: 1,
      offset: 0,
      limit: 10,
      items: [
        {
          id: 'chunk-a',
          revision_id: 'revision-a',
          position: 0,
          content: changed
            ? 'Refreshed synthetic content'
            : 'Initial synthetic content',
          token_count: 4,
          metadata: {},
        },
      ],
    }),
  )
  api.on('GET', '/api/v1/admin/knowledge-bases/42', (route) =>
    reply(route, {
      ...KB,
      chunk_count: changed ? 1 : 0,
      token_count: changed ? 4 : 0,
    }),
  )
  await api.login('/console/knowledge-bases/42/documents/doc-a')
  await expect(page.getByLabel('分片 1 原文', { exact: true })).toHaveText(
    'Initial synthetic content',
  )
  changed = true
  await page.getByRole('button', { name: '刷新', exact: true }).click()
  await expect(page.getByLabel('分片 1 原文', { exact: true })).toHaveText(
    'Refreshed synthetic content',
  )
  await expect(
    page.getByRole('group', { name: 'Token 数', exact: true }),
  ).toContainText('4')
})

test('document retirement waits for confirmation and refreshes an unconfirmed write', async ({
  page,
  api,
}) => {
  await page.setViewportSize({ width: 390, height: 844 })
  const path = '/api/v1/admin/documents/doc-a'
  let retired = false
  let release: () => void = () => {}
  api.on('DELETE', path, async (route) => {
    await new Promise<void>((resolve) => {
      release = resolve
    })
    retired = true
    await reply(route, null, 503, 'Response after commit was lost')
  })
  api.on('GET', '/api/v1/admin/knowledge-bases/42/documents', (route) => {
    const includeDeleted =
      new URL(route.request().url()).searchParams.get(
        'include_soft_deleted',
      ) === 'true'
    const items = retired
      ? includeDeleted
        ? [{ ...DOCUMENT, retirement_status: 'soft_deleted' }]
        : []
      : [DOCUMENT]
    return reply(route, { items, total: items.length, offset: 0, limit: 20 })
  })

  await api.login('/console/knowledge-bases/42/documents')
  const remove = page.getByRole('button', { name: '软删除', exact: true })
  const dialog = page.getByRole('dialog', { name: '软删除文档', exact: true })
  const writes = () =>
    api.requests.filter(
      (request) => request.method === 'DELETE' && request.path === path,
    )
  await remove.click()
  await expect(dialog).toBeVisible()
  await expect(dialog).toContainText('从召回和问答引用中移除')
  await page.keyboard.press('Escape')
  await expect(dialog).toBeHidden()
  expect(writes()).toHaveLength(0)
  await expect(remove).toBeFocused()
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBe(
    390,
  )

  await remove.click()
  const confirm = dialog.getByRole('button', {
    name: '确认软删除',
    exact: true,
  })
  await confirm.click()
  await expect.poll(() => writes().length).toBe(1)
  await expect(confirm).toBeDisabled()
  await page.keyboard.press('Escape')
  await expect(dialog).toBeVisible()
  release()
  await expect(dialog.getByRole('alert')).toContainText('尚未确认操作结果')
  await expect(confirm).toHaveCount(0)
  await dialog.getByRole('button', { name: '关闭并刷新', exact: true }).click()
  await expect(
    page.getByRole('link', { name: DOCUMENT.title, exact: true }),
  ).toHaveCount(0)
  const includeDeleted = page.getByRole('checkbox', {
    name: '包含已软删除',
    exact: true,
  })
  await includeDeleted.click()
  await expect(includeDeleted).toBeChecked()
  const row = page.getByRole('row').filter({ hasText: DOCUMENT.title })
  await expect(row.getByText('已软删除', { exact: true })).toBeVisible()
  await expect(row.getByRole('button')).toHaveCount(0)
  expect(writes()).toHaveLength(1)
})

test('a confirmed soft delete removes the row even if its list refresh fails', async ({
  page,
  api,
}) => {
  let deleted = false
  api.on('DELETE', '/api/v1/admin/documents/doc-a', (route) => {
    deleted = true
    return reply(route, { ...DOCUMENT, retirement_status: 'soft_deleted' })
  })
  api.on('GET', '/api/v1/admin/knowledge-bases/42/documents', (route) =>
    deleted
      ? reply(route, null, 503, 'Document list unavailable')
      : reply(route, {
          items: [
            {
              ...DOCUMENT,
              active_revision_id: 'rev-a',
              active_revision_status: 'active',
            },
          ],
          total: 1,
          offset: 0,
          limit: 20,
        }),
  )

  await api.login('/console/knowledge-bases/42/documents')
  const link = page.getByRole('link', { name: DOCUMENT.title, exact: true })
  await expect(link).toBeVisible()
  await page.getByRole('button', { name: '软删除', exact: true }).click()
  await page.getByRole('button', { name: '确认软删除', exact: true }).click()
  await expect(page.getByRole('alert')).toContainText('刷新失败')
  await expect(
    page.getByText(`“${DOCUMENT.title}”已软删除。`, { exact: true }),
  ).toBeVisible()
  await expect(link).toHaveCount(0)
})

test('a confirmed retirement updates the document detail even if its refresh fails', async ({
  page,
  api,
}) => {
  let retired = false
  api.on('POST', '/api/v1/admin/documents/doc-a/deactivate', (route) => {
    retired = true
    return reply(route, { ...DOCUMENT, retirement_status: 'inactive' })
  })
  api.on('GET', '/api/v1/admin/documents/doc-a', (route) =>
    retired
      ? reply(route, null, 503, 'Document unavailable')
      : reply(route, {
          document: {
            ...DOCUMENT,
            active_revision_id: 'rev-a',
            active_revision_status: 'active',
          },
          revisions: [
            {
              id: 'rev-a',
              status: 'active',
              content_hash: 'hash-a',
              chunk_count: 1,
              created_at: NOW,
              chunk_config_hash: 'config-a',
              config_replayable: false,
            },
          ],
          active_index_version_id: 'index-a',
          active_index_status: 'active',
        }),
  )
  api.on('GET', '/api/v1/admin/revisions/rev-a/chunks', (route) =>
    reply(route, {
      revision_id: 'rev-a',
      total: 1,
      offset: 0,
      limit: 10,
      items: [
        {
          id: 'chunk-a',
          revision_id: 'rev-a',
          position: 0,
          content: 'Saved text',
          token_count: 2,
          metadata: {},
        },
      ],
    }),
  )

  await api.login('/console/knowledge-bases/42/documents/doc-a?revision=rev-a')
  await expect(page.getByLabel('分片 1 原文')).toHaveText('Saved text')
  await page.getByRole('button', { name: '停用', exact: true }).click()
  await page.getByRole('button', { name: '确认停用', exact: true }).click()
  await expect(page.getByRole('alert')).toContainText('刷新文档失败')
  await expect(page.getByText('已生效', { exact: true })).toHaveCount(0)
  await expect(page.getByText('已停用', { exact: true })).toHaveCount(2)
  await expect(page.getByLabel('分片 1 原文')).toHaveText('Saved text')
})

test('tag editor focuses invalid input and verifies an uncertain save before retrying', async ({
  page,
  api,
}) => {
  const documentPath = '/api/v1/admin/documents/' + DOCUMENT.id
  let tags: string[] = []
  let saves = 0
  api.on('GET', documentPath, (route) =>
    reply(route, {
      document: { ...DOCUMENT, tags },
      revisions: [],
      active_index_version_id: null,
      active_index_status: null,
    }),
  )
  api.on('PUT', documentPath + '/tags', (route) => {
    saves += 1
    expect(route.request().postDataJSON()).toEqual({
      tags: ['verified'],
      expected_tags: [],
    })
    tags = ['verified']
    return reply(route, null, 503, 'Unconfirmed response')
  })

  await api.login('/console/knowledge-bases/42/documents/' + DOCUMENT.id)
  const edit = page.getByRole('button', { name: '编辑标签' })
  await edit.click()
  const dialog = page.getByRole('dialog', { name: '编辑文档标签' })
  const field = dialog.getByRole('textbox', { name: '文档标签' })
  await field.fill('🔎'.repeat(41))
  await dialog.getByRole('button', { name: '保存标签' }).focus()
  await page.keyboard.press('Enter')
  await expect(field).toBeFocused()
  expect(saves).toBe(0)

  await field.fill('verified')
  await dialog.getByRole('button', { name: '保存标签' }).click()
  await expect(
    dialog.getByText('保存结果未确认，请先刷新文档核对标签。'),
  ).toBeVisible()
  await expect(dialog.getByRole('button', { name: '保存标签' })).toHaveCount(0)
  await dialog.getByRole('button', { name: '取消' }).click()
  await edit.click()
  await expect(field).toBeDisabled()
  await dialog.getByRole('button', { name: '刷新文档' }).click()
  await expect(page.getByText('verified', { exact: true })).toBeVisible()
  await edit.click()
  await expect(field).toBeEnabled()
  await expect(field).toHaveValue('verified')
  expect(saves).toBe(1)
})

test('document list searches using the complete saved Unicode tag', async ({
  page,
  api,
}) => {
  const tag = '🔎'.repeat(21)
  api.on('GET', '/api/v1/admin/knowledge-bases/42/documents', (route) => {
    const requestedTag = new URL(route.request().url()).searchParams.get('tag')
    return reply(route, {
      items:
        !requestedTag || requestedTag === tag
          ? [{ ...DOCUMENT, tags: [tag] }]
          : [],
      total: !requestedTag || requestedTag === tag ? 1 : 0,
      offset: 0,
      limit: 20,
      requested_tag: requestedTag,
      applied_tag: requestedTag,
    })
  })
  await api.login('/console/knowledge-bases/42/documents')
  const filter = page.getByRole('searchbox', { name: '按标签筛选' })
  await filter.fill(tag)
  await page.getByRole('button', { name: '查询', exact: true }).click()
  await expect(filter).toHaveValue(tag)
  await expect(page.getByRole('link', { name: DOCUMENT.title })).toBeVisible()
  await expect
    .poll(() => api.requests.some(({ params }) => params.get('tag') === tag))
    .toBe(true)
})
