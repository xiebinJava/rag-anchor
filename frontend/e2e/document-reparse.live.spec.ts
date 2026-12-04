import { test, expect } from './helpers/fixtures'
import { login, rebuild } from './helpers/liveApi'
import type { components } from '../src/lib/api/generated'

type Schemas = components['schemas']

for (const format of ['md', 'txt'] as const) {
  test(`reparses a published ${format} document and locates citations after publishing`, async ({
    page,
  }) => {
    const api = await login(page)
    const library = await api.create()
    const base = '/console/knowledge-bases/' + library.id
    const adminBase = '/api/v1/admin/knowledge-bases/' + library.id
    const marker = 'orbitalreparse'
    const query = () =>
      api.request<Schemas['QueryData']>('POST', '/api/v1/query', {
        knowledge_base_id: library.id,
        question: marker,
        top_k: 1,
      })
    const paragraph =
      marker +
      ' ' +
      'The catalog records storage locations and labels. '.repeat(20)
    const content =
      format === 'md' ? '# Storage catalog\n\n' + paragraph : paragraph

    await page.goto(base + '/upload')
    await page.getByLabel('选择文档', { exact: true }).setInputFiles({
      name: 'storage-catalog.' + format,
      mimeType: format === 'md' ? 'text/markdown' : 'text/plain',
      buffer: Buffer.from(content),
    })
    await page
      .getByRole('button', { name: '生成分片预览', exact: true })
      .click()
    await expect(page.getByLabel('分片 1 预览')).toContainText(marker)
    const committed = page.waitForResponse(
      (response) =>
        response.url().endsWith('/commit') &&
        response.request().method() === 'POST',
    )
    await page.getByRole('button', { name: '确认入库', exact: true }).click()
    const uploadResponse = await committed
    expect(uploadResponse.status()).toBe(200)
    const { data: original } = (await uploadResponse.json()) as {
      data: Schemas['UploadedDocumentData']
    }
    await rebuild(page, api)
    const oldChunks = await api.get<Schemas['RevisionChunksData']>(
      '/revisions/' + original.revision_id + '/chunks',
    )
    const before = await query()
    expect(
      oldChunks.items.some(
        (chunk) => chunk.id === before.citations[0].chunk_id,
      ),
    ).toBe(true)

    await api.request('PUT', adminBase + '/chunk-config', {
      target_tokens: 40,
      overlap_tokens: 4,
      min_tokens: 8,
      max_tokens: 48,
      strategy: 'structure',
    })
    await page.goto(base + '/documents/' + original.document_id)
    const reparse = page.getByRole('button', {
      name: '按当前配置重新解析',
      exact: true,
    })
    await expect(reparse).toBeEnabled()
    await reparse.click()
    const dialog = page.getByRole('dialog', { name: '重新解析文档' })
    await expect(dialog).toBeVisible()
    await page.keyboard.press('Escape')
    await expect(reparse).toBeFocused()

    const version = page.getByLabel('文档版本', { exact: true })
    async function confirmReparse() {
      const reparsed = page.waitForResponse(
        (response) =>
          response.url().endsWith('/reparse') &&
          response.request().method() === 'POST',
      )
      await dialog
        .getByRole('button', { name: '确认重新解析', exact: true })
        .click()
      const response = await reparsed
      expect(response.status()).toBe(200)
      const { data } = (await response.json()) as {
        data: Schemas['ReparsedDocumentData']
      }
      await expect(version).toHaveValue(data.revision_id)
      return data
    }
    await reparse.click()
    const candidate = await confirmReparse()
    expect(candidate.status).toBe('ready')
    expect(candidate.chunk_count).toBeGreaterThan(original.chunk_count)
    let revisionToPublish = candidate
    if (format === 'md') {
      await api.request('PUT', adminBase + '/chunk-config', {
        target_tokens: 24,
        overlap_tokens: 4,
        min_tokens: 8,
        max_tokens: 32,
        strategy: 'structure',
      })
      await page.getByRole('button', { name: '刷新', exact: true }).click()
      await version.selectOption(original.revision_id)
      await reparse.click()
      await expect(dialog).toContainText('接替同一原文的待发布版本')
      const replacement = await confirmReparse()
      expect(replacement.revision_id).not.toBe(candidate.revision_id)
      expect(replacement.chunk_count).toBeGreaterThan(candidate.chunk_count)
      revisionToPublish = replacement
    }
    await expect(
      page.getByText('该版本待发布。', { exact: false }),
    ).toBeVisible()
    await expect(page.getByLabel('分片 1 原文')).toContainText(marker)
    expect((await query()).citations[0].chunk_id).toBe(
      before.citations[0].chunk_id,
    )

    await api.rebuildIndex(library.id)
    expect((await query()).citations[0].chunk_id).toBe(
      before.citations[0].chunk_id,
    )
    await page.getByRole('link', { name: '前往索引发布', exact: true }).click()
    await page.getByRole('button', { name: '发布此版本', exact: true }).click()
    const submitted = page.waitForResponse(
      (response) =>
        response.url().endsWith('/reindex') &&
        response.request().method() === 'POST',
    )
    await page.getByRole('button', { name: '确认发布', exact: true }).click()
    const publication = await submitted
    expect(publication.status()).toBe(202)
    expect(publication.request().postDataJSON()).toEqual({
      reparse_id: revisionToPublish.reparse_id,
    })
    const { data: job } = (await publication.json()) as {
      data: Schemas['JobData']
    }
    await api.waitJob(job.id)
    await expect(page.getByText('任务已完成。', { exact: true })).toBeVisible()
    await page.getByRole('link', { name: '知识问答', exact: true }).click()
    await page.getByLabel('知识库', { exact: true }).selectOption(library.id)
    await page.getByLabel('你的问题', { exact: true }).fill(marker)
    await page.getByRole('button', { name: '提问', exact: true }).click()
    await page
      .getByRole('button', { name: /查看原文/ })
      .first()
      .click()
    await expect(page.getByText('已定位', { exact: true })).toBeVisible()
    expect(new URL(page.url()).searchParams.get('revision')).toBe(
      revisionToPublish.revision_id,
    )
    await expect(
      page
        .getByLabel(/分片 \d+ 原文/)
        .filter({ hasText: marker })
        .first(),
    ).toBeVisible()
  })
}
