import {
  test,
  expect,
  reply,
  CONFIG,
  DOCUMENT,
  JOB,
  KB,
  NOW,
  type MockApi,
} from './helpers/mockApi'

const library = '/api/v1/admin/knowledge-bases/42'
const document = '/api/v1/admin/documents/doc-a'
const base = '/console/knowledge-bases/42'
const detail = base + '/documents/doc-a'
const active = {
  id: 'active-revision',
  status: 'active',
  content_hash: 'same-source',
  chunk_config_hash: 'old-config',
  chunk_config_json: { ...CONFIG.chunk_config, target_tokens: 256 },
  chunk_count: 1,
  created_at: NOW,
  config_replayable: true,
}
const candidate = {
  ...active,
  id: 'candidate-revision',
  status: 'ready',
  chunk_config_hash: CONFIG.chunk_config_hash,
  chunk_config_json: CONFIG.chunk_config,
  reparse_id: 'candidate-approval',
}

function serveVersions(api: MockApi, options: { inactive?: boolean } = {}) {
  let staged = false
  let failRefresh = false
  api.on('GET', library, (route) =>
    reply(route, {
      ...KB,
      status: staged && options.inactive ? 'inactive' : 'active',
    }),
  )
  api.on('GET', document, (route) => {
    if (staged && failRefresh) {
      failRefresh = false
      return reply(route, null, 503, 'Synthetic document read error')
    }
    return reply(route, {
      document: {
        ...DOCUMENT,
        active_revision_id: active.id,
        active_revision_status: 'active',
      },
      reparse_status:
        staged && options.inactive ? 'knowledge_base_inactive' : 'available',
      revisions: [
        active,
        staged
          ? candidate
          : { ...candidate, status: 'inactive', reparse_id: null },
      ],
      active_index_version_id: 'index-current',
      active_index_status: 'active',
    })
  })
  api.on('POST', document + '/reparse', (route) => {
    staged = true
    failRefresh = !options.inactive
    return reply(route, {
      document_id: DOCUMENT.id,
      revision_id: candidate.id,
      reparse_id: candidate.reparse_id,
      status: 'ready',
      chunk_count: 1,
    })
  })
  for (const { id } of [active, candidate]) {
    api.on('GET', '/api/v1/admin/revisions/' + id + '/chunks', (route) =>
      reply(route, {
        revision_id: id,
        total: 0,
        offset: 0,
        limit: 10,
        items: [],
      }),
    )
  }
}

for (const inactive of [false, true]) {
  test(`selects a freshly loaded reparse candidate after ${inactive ? 'the library becomes read-only' : 'retrying a failed refresh'}`, async ({
    page,
    api,
  }) => {
    serveVersions(api, { inactive })
    await api.login(detail)
    const picker = page.getByLabel('文档版本', { exact: true })
    await page
      .getByRole('button', { name: '按当前配置重新解析', exact: true })
      .click()
    await page
      .getByRole('button', { name: '确认重新解析', exact: true })
      .click()

    if (inactive) {
      await expect(
        page.getByText(/此知识库已停用，可以查看已有内容/),
      ).toBeVisible()
    } else {
      await expect(
        page.getByText('待发布版本已生成，详情刷新失败。', { exact: true }),
      ).toBeVisible()
      await expect(picker).toHaveValue(active.id)
      await expect(
        page.getByText('正在加载待发布版本…', { exact: true }),
      ).toHaveCount(0)
      await page
        .getByRole('button', { name: '重试刷新文档', exact: true })
        .click()
    }

    await expect(picker).toHaveValue(candidate.id)
    await expect(
      page.getByText('正在加载待发布版本…', { exact: true }),
    ).toHaveCount(0)
    await expect(page.getByText(/该版本待发布。请检查/)).toBeVisible()
    if (inactive) {
      await expect(
        page.getByRole('link', { name: '前往索引发布' }),
      ).toHaveCount(0)
      await expect(
        page.getByRole('button', { name: '撤回待发布版本' }),
      ).toHaveCount(0)
    }
  })
}

test('withdraws a candidate even when defaults match the active revision', async ({
  page,
  api,
}) => {
  serveVersions(api)
  let withdrawn = false
  api.on('GET', library + '/chunk-config', (route) =>
    reply(route, {
      ...CONFIG,
      chunk_config: active.chunk_config_json,
      chunk_config_hash: active.chunk_config_hash,
    }),
  )
  api.on('GET', document, (route) =>
    reply(route, {
      document: {
        ...DOCUMENT,
        active_revision_id: active.id,
        active_revision_status: 'active',
      },
      reparse_status: 'available',
      revisions: [
        active,
        withdrawn
          ? { ...candidate, status: 'inactive', reparse_id: null }
          : candidate,
      ],
      active_index_version_id: 'index-current',
      active_index_status: 'active',
    }),
  )
  api.on(
    'POST',
    document + '/reparse/' + candidate.reparse_id + '/withdraw',
    (route) => {
      withdrawn = true
      return reply(route, { revision_id: candidate.id, status: 'inactive' })
    },
  )
  await api.login(detail)
  await expect(page.getByText('参数一致', { exact: true })).toBeVisible()
  await expect(
    page.getByRole('button', { name: '按当前配置重新解析' }),
  ).toHaveCount(0)
  await page.getByRole('button', { name: '查看待发布版本' }).click()
  await page.getByRole('button', { name: '撤回待发布版本' }).click()
  await page.getByRole('button', { name: '确认撤回' }).click()
  await expect(
    page.getByText('已撤回待发布版本。', { exact: true }),
  ).toBeVisible()
  await expect(page.getByLabel('文档版本', { exact: true })).toHaveValue(
    candidate.id,
  )
  await expect(page.getByRole('link', { name: '前往索引发布' })).toHaveCount(0)
  expect(withdrawn).toBe(true)
})

test('retries publishing the same candidate from the failed job', async ({
  page,
  api,
}) => {
  const failed = { ...JOB, status: 'failed', reparse_id: candidate.reparse_id }
  api.on('GET', '/api/v1/admin/jobs/' + JOB.id, (route) => reply(route, failed))
  api.on('GET', library + '/index-versions', (route) =>
    reply(route, { total: 0, offset: 0, limit: 20, items: [] }),
  )
  api.on('POST', library + '/reindex', (route) => {
    expect(route.request().postDataJSON()).toEqual({
      reparse_id: candidate.reparse_id,
    })
    return reply(route, { ...failed, status: 'pending', id: 'retry-job' }, 202)
  })
  api.on('GET', '/api/v1/admin/jobs/retry-job', (route) =>
    reply(route, { ...failed, status: 'succeeded', id: 'retry-job' }),
  )
  await api.login(base + '/jobs?job=' + JOB.id)
  await page.getByRole('link', { name: '重试发布此版本' }).click()
  await page.getByRole('button', { name: '发布此版本', exact: true }).click()
  await page.getByRole('button', { name: '确认发布', exact: true }).click()
  await expect(page).toHaveURL(/\/jobs\?job=retry-job$/)
  await expect(page.getByText('任务已完成。', { exact: true })).toBeVisible()
})
