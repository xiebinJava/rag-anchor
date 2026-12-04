import { test, expect, reply, MockApi } from './helpers/mockApi'

test('C01 anonymous deep link and current-session 401 return to login', async ({
  page,
  api,
}) => {
  await page.goto('/console/knowledge-bases/42/documents')
  await expect(page.getByRole('heading', { name: '管理员登录' })).toBeVisible()
  expect(
    api.requests.filter((item) => item.path.startsWith('/api/v1/admin')),
  ).toEqual([])
  await api.login()
  const refresh = page.getByRole('button', { name: '刷新知识库', exact: true })
  await expect(refresh).toBeEnabled()
  api.on('GET', '/api/v1/admin/knowledge-bases', (route) =>
    reply(route, null, 401, 'Authentication required'),
  )
  await refresh.click()
  await expect(page.getByRole('heading', { name: '管理员登录' })).toBeVisible()
  const fresh = await page.context().browser()!.newContext()
  try {
    const tab = await fresh.newPage()
    const freshApi = new MockApi(tab)
    await freshApi.install()
    await tab.goto(
      new URL('/console/knowledge-bases/42/documents', page.url()).href,
    )
    await expect(tab.getByRole('heading', { name: '管理员登录' })).toBeVisible()
    expect(
      freshApi.requests.filter((item) => item.path.startsWith('/api/v1/admin')),
    ).toEqual([])
    expect(freshApi.unexpected).toEqual([])
  } finally {
    await fresh.close()
  }
})
