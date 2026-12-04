import { test, expect, reply, KB, NOW } from './helpers/mockApi'
import type { components } from '../src/lib/api/generated'

type Schemas = components['schemas']
const kb = '/api/v1/admin/knowledge-bases/42'
const consoleKb = '/console/knowledge-bases/42'
const history = '/api/v1/admin/ask-conversations'

test('D05 resumes an in-progress saved turn after browser refresh', async ({
  page,
  api,
}) => {
  const conversation = {
    id: 'saved-history',
    knowledge_base_id: KB.id,
    title: '试验会话',
    version: 1,
    created_at: NOW,
    updated_at: NOW,
    expires_at: NOW,
  } satisfies Schemas['ConversationData']
  const turn = {
    id: 'saved-turn',
    client_turn_id: 'client-turn',
    sequence: 1,
    status: 'running',
    question: '本周如何发布？',
  } satisfies Schemas['TurnData']
  let complete = false
  api.on('GET', history, (route) =>
    reply(route, { items: [conversation], next_cursor: null, enabled: true }),
  )
  api.on('GET', history + '/saved-history', (route) =>
    reply(route, conversation),
  )
  api.on('GET', history + '/saved-history/turns', (route) =>
    reply(route, {
      items: [
        complete
          ? {
              ...turn,
              status: 'no_answer',
              answer: { no_answer: true, answer: null, citations: [] },
            }
          : turn,
      ],
      has_more: false,
    }),
  )
  await api.login('/console/ask/history?conversation=saved-history')
  await expect(
    page.getByRole('status').filter({ hasText: '正在生成回答' }),
  ).toBeVisible()
  complete = true
  await page.reload()
  await expect(
    page.getByText('当前知识库没有找到能回答这个问题的内容。'),
  ).toBeVisible()
  expect(
    api.requests.filter(
      (request) => request.method === 'POST' && request.path.endsWith('/turns'),
    ),
  ).toHaveLength(0)
})

test('D06 pilot controls keep a library closed without an approved report', async ({
  page,
  api,
}) => {
  api.on('GET', kb + '/query-pilot', (route) =>
    reply(route, {
      enabled: false,
      eligible: false,
      configured_enabled: false,
      epoch: 0,
      stage_version: 'auto-subqueries-v1',
      report_id: null,
      policy_digest: null,
    }),
  )
  await api.login(consoleKb + '/retrieval')
  await page.getByRole('button', { name: '查看试用状态' }).click()
  await expect(page.getByText('当前知识库暂无有效的试用验收报告')).toBeVisible()
  await expect(page.getByRole('button', { name: '开启试用' })).toHaveCount(0)
})

test('D07 saves an approved Feishu schedule and submits a manual run', async ({
  page,
  api,
}) => {
  const available: Schemas['ScheduleData'] = {
    enabled: false,
    available: true,
    version: 0,
    interval_minutes: 60,
    adopt_existing: false,
    next_run_at: null,
    last_success_at: null,
    blocked_until: null,
    paused_reason: null,
    active_job_id: null,
  }
  let readsAfterLaunch = 0
  let finishRefresh: () => void = () => {}
  const slowRefresh = new Promise<void>((resolve) => {
    finishRefresh = resolve
  })
  api.on('GET', kb + '/cloud-sync-schedule', async (route) => {
    if (available.active_job_id && ++readsAfterLaunch === 2) {
      await slowRefresh
      available.active_job_id = null
    }
    return reply(route, available)
  })
  api.on('GET', kb + '/cloud-sync-runs', (route) =>
    reply(route, { items: [], has_more: false }),
  )
  api.on('PUT', kb + '/cloud-sync-schedule', (route) => {
    expect(route.request().postDataJSON()).toEqual({
      enabled: true,
      interval_minutes: 30,
      adopt_existing: false,
      expected_version: 0,
    })
    Object.assign(available, {
      enabled: true,
      interval_minutes: 30,
      next_run_at: NOW,
      version: 1,
    })
    return reply(route, available)
  })
  api.on('POST', kb + '/cloud-sync-runs', (route) => {
    expect(route.request().postDataJSON()).toEqual({
      client_request_id: expect.any(String),
    })
    available.active_job_id = 'cloud-synthetic'
    return reply(
      route,
      { run_id: 'run-synthetic', job_id: 'cloud-synthetic' },
      202,
    )
  })
  await page.clock.install()
  await api.login(consoleKb + '/cloud-sync')
  await page.getByLabel('同步间隔（分钟）').fill('30')
  await page.getByRole('checkbox', { name: '启用定时同步' }).check()
  await page.getByRole('button', { name: '保存计划' }).click()
  await expect(page.getByText(/^下次运行/)).toBeVisible()
  await page.getByRole('button', { name: '立即同步' }).click()
  await expect(page.getByText('有一个同步任务正在执行或排队。')).toBeVisible()
  try {
    await page.clock.runFor(3100)
    await expect.poll(() => readsAfterLaunch).toBe(2)
    await page.clock.runFor(3400)
    expect(readsAfterLaunch).toBe(2)
  } finally {
    finishRefresh()
  }
  await expect(page.getByRole('button', { name: '立即同步' })).toBeEnabled()
})
