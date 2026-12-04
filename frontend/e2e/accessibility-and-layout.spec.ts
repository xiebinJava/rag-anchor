import { test, expect, reply, DOCUMENT, KB, NOW } from './helpers/mockApi'

test('C09 dialog focus, safe text/links and responsive themes follow shared standards', async ({
  page,
  api,
}) => {
  const errors: string[] = []
  page.on('pageerror', (error) => errors.push(error.name))
  await api.login()
  const create = page.getByRole('button', { name: '创建知识库', exact: true })
  await create.click()
  const dialog = page.getByRole('dialog', { name: '创建知识库' })
  const name = dialog.getByLabel('知识库名称', { exact: true })
  await name.fill('Synthetic library')
  await name.focus()
  await name.hover()
  await expect(name).toHaveCSS('border-top-width', '1px')
  await expect(name).toHaveCSS('border-top-color', 'rgb(10, 93, 194)')
  await expect(name).toHaveCSS('box-shadow', 'none')
  await expect(name).toHaveCSS('outline-style', 'none')
  const description = dialog.getByLabel('知识库描述', { exact: true })
  await description.focus()
  await expect(description).toHaveCSS('box-shadow', 'none')
  await expect(description).toHaveCSS('outline-style', 'none')
  await page.keyboard.press('Escape')
  await expect(dialog).not.toBeVisible()
  await expect(create).toBeFocused()
  const raw =
    '<img src=x onerror="document.body.dataset.executed=1"> ORBITAL_ACCEPTANCE'
  let source = 'javascript:alert(1)'
  api.on('GET', '/api/v1/admin/documents/doc-a', (route) =>
    reply(route, {
      document: {
        ...DOCUMENT,
        title: raw,
        source_url: source,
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
          content: raw,
          token_count: 8,
          metadata: {},
        },
      ],
    }),
  )
  await page.goto('/console/knowledge-bases/42/documents/doc-a')
  await expect(page.getByLabel('分片 1 原文', { exact: true })).toHaveText(raw)
  expect(await page.locator('[onerror]').count()).toBe(0)
  expect(await page.locator('body').getAttribute('data-executed')).toBeNull()
  await expect(page.getByRole('link', { name: '打开来源' })).toHaveCount(0)
  for (const value of [
    'https://example.org/source',
    'http://example.org/source',
  ]) {
    source = value
    await page.reload()
    const link = page.getByRole('link', { name: '打开来源' })
    await expect(link).toHaveAttribute('href', value)
    await expect(link).toHaveAttribute('target', '_blank')
    await expect(link).toHaveAttribute('rel', 'noopener noreferrer')
  }
  for (const value of [
    'data:text/html,synthetic',
    'file:///synthetic.md',
    'upload://synthetic',
  ]) {
    source = value
    await page.reload()
    await expect(page.getByLabel('分片 1 原文', { exact: true })).toBeVisible()
    await expect(page.getByRole('link', { name: '打开来源' })).toHaveCount(0)
  }
  const summary = page
    .locator('summary')
    .filter({ hasText: '技术信息与本版本配置' })
  await summary.focus()
  await page.keyboard.press('Enter')
  await expect(
    page.getByText('历史配置不可回放，仅保留配置标识', { exact: false }),
  ).toBeVisible()
  for (const width of [375, 320]) {
    await page.setViewportSize({ width, height: 812 })
    for (const theme of ['light', 'dark']) {
      const current = await page.locator('html').getAttribute('data-theme')
      if (current !== theme)
        await page.getByRole('button', { name: /切换.*模式/ }).click()
      for (const path of [
        'documents',
        'documents/doc-a',
        'upload',
        'chunking',
        'indexes',
        'jobs',
      ]) {
        await page.goto('/console/knowledge-bases/' + KB.id + '/' + path)
        await expect(
          page.getByRole('heading', { name: KB.name, exact: true }),
        ).toBeVisible()
        const overflow = await page.evaluate(
          () => document.documentElement.scrollWidth - window.innerWidth,
        )
        expect(overflow, theme + ' ' + width + ' ' + path).toBeLessThanOrEqual(
          1,
        )
      }
      await page.goto('/console/knowledge-bases/42/chunking')
      const target = page.getByLabel('目标大小（tokens）', { exact: true })
      await target.focus()
      await expect(target).toHaveCSS('box-shadow', 'none')
      await expect(target).toHaveCSS('outline-style', 'none')
      expect((await target.boundingBox())!.height).toBeGreaterThanOrEqual(44)
    }
  }
  expect(errors).toEqual([])
})
