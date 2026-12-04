import { expect, reply, test } from './helpers/mockApi'

test('keeps the last queue snapshot during a transient refresh failure', async ({
  api,
  page,
}) => {
  const queue = {
    enabled: true,
    available_workers: 1,
    total_workers: 1,
    queued: 2,
    scheduled: 0,
    blocked: 1,
    oldest_wait_seconds: 8,
    oldest_claimable_wait_seconds: 4,
    succeeded_last_24h: 0,
    failed_last_24h: 0,
    alerts: ['worker_unavailable'],
  }
  let status = 200
  api.on('GET', '/api/v1/admin/ops/status', (route) =>
    reply(route, { queues: { ordinary: queue, evaluation: queue } }, status),
  )
  await api.login()
  await page.getByRole('link', { name: '运行状态' }).click()
  const table = page.getByRole('table', { name: 'Worker 与任务队列' })
  await expect(table).toBeVisible()
  await expect(table.getByText('4 秒', { exact: true })).toHaveCount(2)
  await expect(table.getByText('Worker 不可用')).toHaveCount(2)
  status = 503
  await page.getByRole('button', { name: '刷新' }).click()
  const stale = page.getByText('暂时无法刷新，当前显示上次成功读取的数据。')
  await expect(stale).toBeVisible()
  await expect(table).toBeVisible()

  status = 200
  await page.getByRole('button', { name: '刷新' }).click()
  await expect(stale).toHaveCount(0)
  await expect(table).toBeVisible()

  status = 403
  await page.getByRole('button', { name: '刷新' }).click()
  await expect(table).toHaveCount(0)
  await expect(page.getByText('暂时无法加载队列状态')).toBeVisible()
})
