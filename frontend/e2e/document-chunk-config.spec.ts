import {
  test,
  expect,
  reply,
  CONFIG,
  DOCUMENT,
  NOW,
  type MockApi,
} from './helpers/mockApi'

const detailPath = '/console/knowledge-bases/42/documents/doc-a'
const configPath = '/api/v1/admin/knowledge-bases/42/chunk-config'
const roundedMaxTokens = 2 ** 53

function mockVersions(api: MockApi) {
  const current = {
    id: 'revision-current',
    status: 'active',
    content_hash: 'synthetic-content',
    chunk_config_hash: CONFIG.chunk_config_hash,
    chunk_config_json: CONFIG.chunk_config,
    chunk_count: 0,
    created_at: NOW,
    config_replayable: true,
  }
  const revisions = [
    current,
    {
      ...current,
      id: 'revision-tuned',
      status: 'inactive',
      chunk_config_hash: 'tuned-config',
      chunk_config_json: {
        ...CONFIG.chunk_config,
        target_tokens: 256,
        overlap_tokens: 32,
      },
    },
    {
      ...current,
      id: 'revision-legacy',
      status: 'inactive',
      chunk_config_json: null,
      config_replayable: false,
    },
    {
      ...current,
      id: 'revision-unverified',
      status: 'inactive',
      chunk_config_hash: 'unverified-config',
      config_replayable: false,
    },
    {
      ...current,
      id: 'revision-large-max',
      status: 'inactive',
      chunk_config_json: {
        ...CONFIG.chunk_config,
        max_tokens: roundedMaxTokens,
      },
      exact_chunk_sizes: { max_tokens: '9007199254740993' },
    },
  ]
  api.on('GET', '/api/v1/admin/documents/doc-a', (route) =>
    reply(route, {
      document: {
        ...DOCUMENT,
        active_revision_id: current.id,
        active_revision_status: current.status,
      },
      revisions,
      active_index_version_id: 'index-current',
      active_index_status: 'active',
    }),
  )
  for (const revision of revisions) {
    api.on('GET', `/api/v1/admin/revisions/${revision.id}/chunks`, (route) =>
      reply(route, {
        revision_id: revision.id,
        total: 0,
        offset: 0,
        limit: 10,
        items: [],
      }),
    )
  }
}

test('compares the selected document revision with the knowledge base default', async ({
  page,
  api,
}) => {
  mockVersions(api)
  await api.login(detailPath)
  const comparison = page.getByRole('table', { name: '分片配置对照' })
  const version = page.getByLabel('文档版本', { exact: true })
  const target = comparison.getByRole('row').filter({ hasText: '目标大小' })
  const values = target.getByRole('cell')
  await expect(comparison.getByRole('columnheader')).toHaveText([
    '参数',
    '所选版本',
    '知识库默认',
  ])
  await expect(values).toHaveText(['目标大小', '512 tokens', '512 tokens'])
  await expect(page.getByText('参数一致', { exact: true })).toBeVisible()
  await expect(comparison.getByText('有差异', { exact: true })).toHaveCount(0)

  await version.selectOption('revision-tuned')
  await expect(values.nth(1)).toHaveText('256 tokens')
  await expect(values.nth(2)).toHaveText('512 tokens')
  await expect(target.getByText('有差异', { exact: true })).toBeVisible()
  await expect(comparison.getByText('有差异', { exact: true })).toHaveCount(2)
  const strategy = comparison.getByRole('row').filter({ hasText: '切分策略' })
  await expect(strategy.getByRole('cell')).toHaveText([
    '切分策略',
    '按文档结构',
    '按文档结构',
  ])

  await page.setViewportSize({ width: 320, height: 812 })
  await page.getByRole('button', { name: /切换.*模式/ }).click()
  await expect(page.locator('html')).toHaveAttribute('data-theme', 'dark')
  await expect(target.getByText('有差异', { exact: true })).toBeVisible()
  expect(
    await page.evaluate(
      () => document.documentElement.scrollWidth - innerWidth,
    ),
  ).toBeLessThanOrEqual(1)

  for (const id of ['revision-legacy', 'revision-unverified']) {
    await version.selectOption(id)
    await expect(page).toHaveURL(new RegExp(`revision=${id}$`))
    await expect(page.getByText(/配置不可回放/)).toBeVisible()
    await expect(values.nth(1)).toHaveText('—')
    await expect(values.nth(2)).toHaveText('512 tokens')
    await expect(comparison.getByText('有差异', { exact: true })).toHaveCount(0)
  }
  await expect(page.getByText('参数一致', { exact: true })).toHaveCount(0)

  expect(
    api.requests
      .filter(({ path }) => path === configPath)
      .map(({ method }) => method),
  ).toEqual(['GET'])
})

test('preserves the saved revision and labels old default values when a refresh fails', async ({
  page,
  api,
}) => {
  mockVersions(api)
  let failure = true
  let targetTokens = 512
  let releaseRetry!: () => void
  const pendingRetry = new Promise<void>((resolve) => {
    releaseRetry = resolve
  })
  api.on('GET', configPath, async (route) => {
    if (targetTokens === 640) await pendingRetry
    return failure
      ? reply(route, null, 503, 'Default configuration unavailable')
      : reply(route, {
          ...CONFIG,
          chunk_config: { ...CONFIG.chunk_config, target_tokens: targetTokens },
        })
  })
  await api.login(detailPath)
  const comparison = page.getByRole('table', { name: '分片配置对照' })
  const target = comparison.getByRole('row').filter({ hasText: '目标大小' })
  const values = target.getByRole('cell')
  await expect(page.getByRole('alert')).toContainText('知识库默认配置加载失败')
  await expect(values.nth(1)).toHaveText('512 tokens')
  await expect(values.nth(2)).toHaveText('—')

  failure = false
  await page.getByRole('button', { name: '重试', exact: true }).click()
  await expect(page.getByText('参数一致', { exact: true })).toBeVisible()

  failure = true
  await page.getByRole('button', { name: '刷新', exact: true }).click()
  await expect(page.getByRole('alert')).toContainText('上次读取的默认值')
  await expect(values.nth(1)).toHaveText('512 tokens')
  await expect(values.nth(2)).toHaveText('512 tokens')
  await expect(page.getByText('参数一致', { exact: true })).toHaveCount(0)

  failure = false
  targetTokens = 640
  try {
    await page.getByRole('button', { name: '重试', exact: true }).click()
    const loadingNotice = page
      .getByRole('status')
      .filter({ hasText: '正在读取知识库默认配置' })
    await expect(loadingNotice).toContainText('表中显示上次读取的默认值。')
    await expect(values.nth(2)).toHaveText('512 tokens')
    await expect(target.getByText('有差异', { exact: true })).toHaveCount(0)
  } finally {
    releaseRetry()
  }
  await expect(values.nth(2)).toHaveText('640 tokens')
  await expect(target.getByText('有差异', { exact: true })).toBeVisible()
})

test('preserves the keyboard position across failed and successful retries', async ({
  page,
  api,
}) => {
  mockVersions(api)
  let failure = true
  let reads = 0
  let releaseRetry!: () => void
  const pendingRetry = new Promise<void>((resolve) => {
    releaseRetry = resolve
  })
  api.on('GET', configPath, async (route) => {
    reads += 1
    if (reads === 2) await pendingRetry
    return failure
      ? reply(route, null, 503, 'Default configuration unavailable')
      : reply(route, CONFIG)
  })
  await api.login(detailPath)
  const retry = page.getByRole('button', { name: '重试', exact: true })
  const comparisonHeading = page.getByRole('heading', {
    name: '分片配置对照',
  })
  await retry.focus()
  try {
    await page.keyboard.press('Enter')
    await expect(
      page.getByRole('status').filter({ hasText: '正在读取知识库默认配置' }),
    ).toBeVisible()
    await expect(comparisonHeading).toBeFocused()
  } finally {
    releaseRetry()
  }
  await expect(retry).toBeFocused()
  failure = false
  await page.keyboard.press('Enter')
  await expect(page.getByText('参数一致', { exact: true })).toBeVisible()
  await expect(comparisonHeading).toBeFocused()
  expect(reads).toBe(3)
})

test('compares adjacent saved integer values without browser rounding', async ({
  page,
  api,
}) => {
  mockVersions(api)
  let exactDefault: string | undefined = '9007199254740992'
  api.on('GET', configPath, (route) =>
    reply(route, {
      ...CONFIG,
      chunk_config: { ...CONFIG.chunk_config, max_tokens: roundedMaxTokens },
      exact_chunk_sizes: exactDefault && { max_tokens: exactDefault },
    }),
  )
  await api.login(detailPath + '?revision=revision-large-max')
  const maximum = page
    .getByRole('table', { name: '分片配置对照' })
    .getByRole('row')
    .filter({ hasText: '最大大小' })
  const values = maximum.getByRole('cell')
  await expect(values.nth(1)).toHaveText('9,007,199,254,740,993 tokens')
  await expect(values.nth(2)).toHaveText('9,007,199,254,740,992 tokens')
  await expect(maximum.getByText('有差异', { exact: true })).toBeVisible()
  await page.getByText('技术信息与本版本配置', { exact: true }).click()
  await expect(page.locator('pre')).toContainText(
    '"max_tokens": "9007199254740993"',
  )

  exactDefault = '9007199254740993'
  await page.getByRole('button', { name: '刷新', exact: true }).click()
  await expect(values.nth(2)).toHaveText('9,007,199,254,740,993 tokens')
  await expect(page.getByText('参数一致', { exact: true })).toBeVisible()

  exactDefault = undefined
  await page.getByRole('button', { name: '刷新', exact: true }).click()
  await expect(values.nth(2)).toHaveText('超出显示精度')
  await expect(maximum.getByText('有差异', { exact: true })).toHaveCount(0)
  await expect(page.getByText('参数一致', { exact: true })).toHaveCount(0)
})
