import { test, expect, reply, CONFIG } from './helpers/mockApi'

test('C04 uncertain config save stays locked until explicit successful readback', async ({
  page,
  api,
}) => {
  let writes = 0
  api.on(
    'PUT',
    '/api/v1/admin/knowledge-bases/42/chunk-config',
    async (route) => {
      writes++
      await reply(route, null, 503, 'Temporary failure')
    },
  )
  await api.login('/console/knowledge-bases/42/chunking')
  await page.getByLabel('目标大小（tokens）', { exact: true }).fill('256')
  await page.getByRole('button', { name: '保存分片配置' }).click()
  await expect(
    page.getByText('保存结果尚未确认', { exact: false }),
  ).toBeVisible()
  await expect(
    page.getByRole('button', { name: '保存分片配置' }),
  ).toBeDisabled()
  api.on('GET', '/api/v1/admin/knowledge-bases/42/chunk-config', (route) =>
    reply(route, null, 503, 'Readback unavailable'),
  )
  await page.getByRole('button', { name: '重新读取配置' }).click()
  await expect(
    page.getByText('Readback unavailable', { exact: true }),
  ).toBeVisible()
  await expect(
    page.getByRole('button', { name: '保存分片配置' }),
  ).toBeDisabled()
  api.on('GET', '/api/v1/admin/knowledge-bases/42/chunk-config', (route) =>
    reply(route, {
      ...CONFIG,
      chunk_config_hash: 'confirmed-256',
      chunk_config: { ...CONFIG.chunk_config, target_tokens: 256 },
    }),
  )
  await page.getByRole('button', { name: '重新读取配置' }).click()
  await expect(
    page.getByLabel('目标大小（tokens）', { exact: true }),
  ).toHaveValue('256')
  await expect(
    page.getByText('已重新读取服务端配置，请核对后再修改。', { exact: true }),
  ).toBeVisible()
  await page.getByLabel('目标大小（tokens）', { exact: true }).fill('128')
  await expect(page.getByRole('button', { name: '保存分片配置' })).toBeEnabled()
  expect(writes).toBe(1)
})

test('C05 unknown rebuild stays locked after closing and reopening confirmation', async ({
  page,
  api,
}) => {
  let writes = 0
  api.on('POST', '/api/v1/admin/knowledge-bases/42/reindex', async (route) => {
    writes++
    await reply(route, null, 503, 'Temporary failure')
  })
  await api.login('/console/knowledge-bases/42/indexes')
  const open = page.getByRole('button', {
    name: '全部重新解析',
    exact: true,
  })
  await open.click()
  const dialog = page.getByRole('dialog', {
    name: '全部重新解析',
    exact: true,
  })
  const confirm = dialog.getByRole('button', { name: '确认启动', exact: true })
  await expect(dialog).toContainText('全部可索引文档的分片重新生成向量')
  await confirm.click()
  await expect(
    page.getByText('上次索引提交结果尚未确认', { exact: false }),
  ).toBeVisible()
  await expect(confirm).toBeDisabled()
  await page.keyboard.press('Escape')
  await expect(page.getByRole('dialog')).not.toBeVisible()
  await open.click()
  await expect(confirm).toBeDisabled()
  await expect(
    dialog.getByRole('link', { name: '查看任务', exact: true }),
  ).toBeVisible()
  expect(writes).toBe(1)
})
