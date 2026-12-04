import { test, expect, reply, KB, DOCUMENT, JOB } from './helpers/mockApi'

const scope = '/api/v1/admin/knowledge-bases/' + KB.id
const workspace = '/console/knowledge-bases/' + KB.id
const start = scope + '/documents/publish-index'
const reader = scope + '/document-index-jobs'

test('C batch starts explicit revisions, restores the group, cancels only pending and retries only failed', async ({
  page,
  api,
}) => {
  const documents = ['瓷器手册', '焊接规程', '仓库安全'].map((title, i) => ({
    ...DOCUMENT,
    id: 'doc-' + i,
    title,
    ready_revision_id: 'ready-' + i,
  }))
  const targets = documents.map((doc) => ({
    document_id: doc.id,
    revision_id: doc.ready_revision_id,
  }))
  const jobs = ['succeeded', 'failed', 'pending'].map((status, i) => ({
    job: {
      ...JOB,
      id: 'batch-' + i,
      kind: 'publish_document_index',
      document_id: documents[i].id,
      target_revision_id: documents[i].ready_revision_id,
      status,
      error_message: status === 'failed' ? 'EmbeddingProviderError' : null,
    },
    title: documents[i].title,
  }))
  api.on('GET', scope + '/documents', (route) =>
    reply(route, {
      items: [
        ...documents,
        {
          ...DOCUMENT,
          id: 'retired',
          title: '旧手册',
          retirement_status: 'inactive',
          ready_revision_id: 'obsolete',
        },
      ],
      total: 4,
      offset: 0,
      limit: 20,
    }),
  )
  let submits = 0
  api.on('POST', start, (route) => {
    const received = route.request().postDataJSON()
    submits++
    const src = submits === 1 ? targets : [targets[1]]
    expect(received).toEqual({ targets: src })
    if (submits === 2) {
      jobs.push({
        ...jobs[1],
        job: {
          ...jobs[1].job,
          id: 'batch-retry',
          status: 'succeeded',
          error_message: null,
        },
      })
    }
    return reply(
      route,
      {
        items: src.map((target, i) => ({
          ...target,
          job_id: submits === 1 ? 'batch-' + i : 'batch-retry',
          error: null,
        })),
      },
      202,
    )
  })
  api.on('GET', reader, (route) => {
    const ids = new URL(route.request().url()).searchParams.getAll('job_id')
    return reply(route, {
      items: jobs.filter((row) => ids.includes(row.job.id)),
    })
  })
  api.on('POST', '/api/v1/admin/jobs/batch-2/cancel', (route) => {
    jobs[2].job.status = 'cancelled'
    return reply(route, jobs[2].job)
  })

  await api.login(workspace + '/documents')
  const firstCheckbox = page.getByRole('checkbox', { name: '选择 瓷器手册' })
  await firstCheckbox.focus()
  await page.keyboard.press('Space')
  await expect(firstCheckbox).toBeChecked()
  await page.keyboard.press('Space')
  await expect(firstCheckbox).not.toBeChecked()

  await expect(
    page.getByRole('checkbox', { name: '选择 旧手册' }),
  ).toBeDisabled()
  await page.getByRole('button', { name: '选中本页' }).click()
  await page.getByRole('button', { name: '批量启动解析' }).click()
  await page
    .getByRole('dialog', { name: '批量启动解析' })
    .getByRole('button', { name: '确认启动' })
    .click()
  await expect(
    page.getByRole('heading', { name: '批量解析任务' }),
  ).toBeVisible()
  await page.reload()
  const group = page.getByRole('table', { name: '批量解析结果' })
  await expect(group.getByRole('row', { name: /瓷器手册/ })).toContainText(
    '成功',
  )
  await expect(group.getByRole('row', { name: /焊接规程/ })).toContainText(
    '失败',
  )

  await page.getByRole('button', { name: '取消未完成任务' }).click()
  await page
    .getByRole('dialog', { name: '取消未完成任务' })
    .getByRole('button', { name: '确认取消' })
    .click()
  await expect(group.getByRole('row', { name: /仓库安全/ })).toContainText(
    '已取消',
  )
  await page.getByRole('button', { name: '重试失败项' }).click()
  await page
    .getByRole('dialog', { name: '重试失败项' })
    .getByRole('button', { name: '确认重试' })
    .click()
  await expect(group.getByRole('row', { name: /焊接规程/ })).toContainText(
    '成功',
  )
  await expect(group.getByRole('row', { name: /瓷器手册/ })).toContainText(
    '成功',
  )
  expect(submits).toBe(2)
})

test('C task group navigation and unconfirmed retry keep their original scope', async ({
  page,
  api,
}) => {
  const jobs = [
    {
      job: {
        ...JOB,
        id: 'a',
        kind: 'publish_document_index',
        document_id: 'doc-a',
        target_revision_id: 'rev-a',
        status: 'pending',
      },
      title: '任务组 A 排队文档',
    },
    {
      job: {
        ...JOB,
        id: 'failed',
        kind: 'publish_document_index',
        document_id: 'doc-failed',
        target_revision_id: 'rev-failed',
        status: 'failed',
      },
      title: '任务组 A 失败文档',
    },
    {
      job: {
        ...JOB,
        id: 'b',
        kind: 'publish_document_index',
        document_id: 'doc-b',
        target_revision_id: 'rev-b',
        status: 'pending',
      },
      title: '任务组 B 排队文档',
    },
  ]
  api.on('GET', reader, (route) => {
    const ids = new URL(route.request().url()).searchParams.getAll('job_id')
    return reply(route, {
      items: jobs.filter((row) => ids.includes(row.job.id)),
    })
  })
  api.on('POST', start, (route) =>
    reply(route, null, 503, 'Unknown submission'),
  )
  const groupA = workspace + '/jobs?batch_job=a&batch_job=failed'
  const groupB = workspace + '/jobs?batch_job=b'
  await api.login(groupA)

  const cancel = page.getByRole('button', { name: '取消未完成任务' })
  await cancel.click()
  await expect(
    page.getByRole('dialog', { name: '取消未完成任务' }),
  ).toBeVisible()

  async function switchGroup(path: string) {
    await page.evaluate((target) => {
      window.history.pushState(window.history.state, '', target)
      window.dispatchEvent(
        new PopStateEvent('popstate', { state: window.history.state }),
      )
    }, path)
  }
  await switchGroup(groupB)
  await expect(page.getByRole('dialog')).toHaveCount(0)
  await expect(
    page.getByRole('row', { name: /任务组 B 排队文档/ }),
  ).toBeVisible()
  expect(
    api.requests.filter(({ path }) => path.endsWith('/cancel')),
  ).toHaveLength(0)

  await switchGroup(groupA)
  const retry = page.getByRole('button', { name: '重试失败项' })
  await retry.click()
  await page
    .getByRole('dialog', { name: '重试失败项' })
    .getByRole('button', { name: '确认重试' })
    .click()
  await expect(page.getByText(/重试结果尚未确认/)).toBeVisible()
  await expect(retry).toBeDisabled()
  await page.reload()
  await expect(page.getByText(/重试结果尚未确认/)).toBeVisible()
  await expect(retry).toBeDisabled()
  await page.getByRole('button', { name: '已核对，解除锁定' }).click()
  await expect(retry).toBeEnabled()
})

test('C retry response preserves the current task filter and page for the same group', async ({
  page,
  api,
}) => {
  const failed = {
    ...JOB,
    id: 'before',
    kind: 'publish_document_index',
    document_id: 'doc-a',
    target_revision_id: 'rev-a',
    status: 'failed',
  }
  const retried = { ...failed, id: 'after', status: 'pending' }
  let release: () => void = () => {}
  const delayed = new Promise<void>((resolve) => {
    release = resolve
  })
  api.on('GET', reader, (route) => {
    const id = new URL(route.request().url()).searchParams.get('job_id')
    return reply(route, {
      items: [{ job: id === 'after' ? retried : failed, title: '复试手册' }],
    })
  })
  api.on('GET', '/api/v1/admin/jobs', (route) =>
    reply(route, { items: [failed], total: 80, offset: 20, limit: 20 }),
  )
  api.on('POST', start, async (route) => {
    await delayed
    return reply(
      route,
      {
        items: [
          { document_id: 'doc-a', revision_id: 'rev-a', job_id: 'after' },
        ],
      },
      202,
    )
  })

  const jobsPath = workspace + '/jobs?batch_job=before'
  await api.login(jobsPath + '&status=failed')
  const sent = page.waitForRequest(
    (request) =>
      request.method() === 'POST' && new URL(request.url()).pathname === start,
  )
  await page.getByRole('button', { name: '重试失败项' }).click()
  await page
    .getByRole('dialog', { name: '重试失败项' })
    .getByRole('button', { name: '确认重试' })
    .click()
  try {
    await sent
    await page.evaluate((target) => {
      window.history.pushState(window.history.state, '', target)
      window.dispatchEvent(
        new PopStateEvent('popstate', { state: window.history.state }),
      )
    }, jobsPath + '&status=running&offset=20')
    await expect(page.getByLabel('任务状态')).toHaveValue('running')
  } finally {
    release()
  }
  await expect(page).toHaveURL(/batch_job=after/)
  await expect(page.getByLabel('任务状态')).toHaveValue('running')
  expect(new URL(page.url()).searchParams.get('offset')).toBe('20')
})

test('C unconfirmed batch start can be reconciled by document name and target revision', async ({
  page,
  api,
}) => {
  const doc = {
    ...DOCUMENT,
    title: '核对手册',
    ready_revision_id: 'target-version-a',
  }
  api.on('GET', scope + '/documents', (route) =>
    reply(route, { items: [doc], total: 1, offset: 0, limit: 20 }),
  )
  api.on('POST', start, (route) =>
    reply(route, null, 503, 'Unknown submission'),
  )
  const job = {
    ...JOB,
    id: 'unknown-receipt',
    kind: 'publish_document_index',
    document_id: doc.id,
    document_title: doc.title,
    target_revision_id: doc.ready_revision_id,
  }
  api.on('GET', '/api/v1/admin/jobs', (route) =>
    reply(route, { items: [job], total: 1, offset: 0, limit: 20 }),
  )
  api.on('GET', '/api/v1/admin/jobs/' + job.id, (route) => reply(route, job))

  await api.login(workspace + '/documents')
  await page.getByRole('checkbox', { name: '选择 核对手册' }).check()
  await page.getByRole('button', { name: '批量启动解析' }).click()
  const dialog = page.getByRole('dialog', { name: '批量启动解析' })
  await dialog.getByRole('button', { name: '确认启动' }).click()
  await dialog.getByRole('link', { name: '查看任务' }).click()
  const row = page
    .getByRole('table', { name: '本知识库任务' })
    .getByRole('row', { name: /核对手册/ })
  await expect(row).toBeVisible()
  await row.getByRole('link', { name: '单篇文档解析' }).click()
  await page.getByText('任务技术信息', { exact: true }).click()
  await expect(
    page.getByText('target-version-a', { exact: true }),
  ).toBeVisible()
})

test('C mobile batch selection has a full-size touch target', async ({
  page,
  api,
}) => {
  api.on('GET', scope + '/documents', (route) =>
    reply(route, {
      items: [{ ...DOCUMENT, ready_revision_id: 'ready-a' }],
      total: 1,
      offset: 0,
      limit: 20,
    }),
  )
  await page.setViewportSize({ width: 375, height: 812 })
  await api.login(workspace + '/documents')
  const target = page
    .getByRole('checkbox', { name: '选择 ' + DOCUMENT.title })
    .locator('xpath=..')
  const bounds = await target.boundingBox()
  expect(bounds?.width).toBeGreaterThanOrEqual(44)
  expect(bounds?.height).toBeGreaterThanOrEqual(44)
})
