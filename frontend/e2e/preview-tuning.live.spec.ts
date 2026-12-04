import { test, expect } from './helpers/fixtures'
import { login, rebuild } from './helpers/liveApi'
import type { components } from '../src/lib/api/generated'

type Schemas = components['schemas']
const previewPath = '/api/v1/admin/document-previews'
const tuning = {
  target_tokens: 16,
  overlap_tokens: 3,
  min_tokens: 6,
  max_tokens: 20,
  strategy: 'structure',
}

for (const format of ['md', 'txt'] as const) {
  test(`L07 ${format} preview tuning persists the reviewed chunks and resolves their citation`, async ({
    page,
  }) => {
    const api = await login(page)
    const library = await api.create()
    const defaults = await api.get<Schemas['ChunkConfigData']>(
      '/knowledge-bases/' + library.id + '/chunk-config',
    )
    const marker = `tuning${format}checkpoint`
    const paragraph =
      marker +
      ' ' +
      'Catalog entries record sample labels and storage locations. '.repeat(7)
    const content =
      format === 'md' ? '# Sample catalog\n\n' + paragraph : paragraph
    await page.goto(`/console/knowledge-bases/${library.id}/upload`)
    await page.getByLabel('选择文档', { exact: true }).setInputFiles({
      name: 'sample-catalog.' + format,
      mimeType: format === 'md' ? 'text/markdown' : 'text/plain',
      buffer: Buffer.from(content),
    })
    const created = page.waitForResponse(
      (response) =>
        response.url().endsWith(previewPath) &&
        response.request().method() === 'POST',
    )
    await page
      .getByRole('button', { name: '生成分片预览', exact: true })
      .click()
    const createdResponse = await created
    expect(createdResponse.status()).toBe(200)
    const original = (
      (await createdResponse.json()) as { data: Schemas['PreviewData'] }
    ).data
    await expect(page.getByLabel('分片 1 预览')).toContainText(marker)

    const title = 'Reviewed synthetic catalog'
    await page.getByLabel('文档标题', { exact: true }).fill(title)
    const config = page.getByRole('form', { name: '本次分片参数' })
    for (const [label, value] of [
      ['目标大小', tuning.target_tokens],
      ['重叠大小', tuning.overlap_tokens],
      ['最小大小', tuning.min_tokens],
      ['最大大小', tuning.max_tokens],
    ] as const)
      await config
        .getByLabel(label + '（tokens）', { exact: true })
        .fill(String(value))

    const commit = page.getByRole('button', { name: '确认入库', exact: true })
    await expect(commit).toBeDisabled()
    const currentPath = previewPath + '/' + original.preview_id
    const patched = page.waitForResponse(
      (response) =>
        response.url().endsWith(currentPath) &&
        response.request().method() === 'PATCH',
    )
    await config
      .getByRole('button', { name: '重新生成预览', exact: true })
      .click()
    const patchedResponse = await patched
    expect(patchedResponse.status()).toBe(200)
    expect(patchedResponse.request().postDataJSON()).toEqual(tuning)
    const updated = (
      (await patchedResponse.json()) as { data: Schemas['PreviewData'] }
    ).data
    expect(updated.chunk_count).toBeGreaterThan(original.chunk_count)
    expect(updated.chunk_config_hash).not.toBe(original.chunk_config_hash)
    expect(updated.content_hash).toBe(original.content_hash)
    await expect(page.getByLabel('分片 2 预览')).toHaveText(
      updated.chunks[1].content,
    )
    await expect(page.getByLabel('文档标题', { exact: true })).toHaveValue(
      title,
    )

    const committed = page.waitForResponse(
      (response) =>
        response.url().endsWith(currentPath + '/commit') &&
        response.request().method() === 'POST',
    )
    await commit.click()
    const committedResponse = await committed
    expect(committedResponse.status()).toBe(200)
    const document = (
      (await committedResponse.json()) as {
        data: Schemas['UploadedDocumentData']
      }
    ).data
    expect(document.chunk_config_hash).toBe(updated.chunk_config_hash)
    expect(document.chunk_count).toBe(updated.chunk_count)
    expect(document.title).toBe(title)
    const stored = await api.get<Schemas['RevisionChunksData']>(
      '/revisions/' + document.revision_id + '/chunks',
    )
    expect(stored.items.map((chunk) => chunk.content)).toEqual(
      updated.chunks.map((chunk) => chunk.content),
    )
    expect(
      (
        await api.get<Schemas['ChunkConfigData']>(
          '/knowledge-bases/' + library.id + '/chunk-config',
        )
      ).chunk_config_hash,
    ).toBe(defaults.chunk_config_hash)

    await api.query(library.id, 409)
    await page.getByRole('link', { name: '查看文档', exact: true }).click()
    const comparison = page.getByRole('table', { name: '分片配置对照' })
    const target = comparison.getByRole('row').filter({ hasText: '目标大小' })
    const targetValues = target.getByRole('cell')
    await expect(targetValues.nth(1)).toHaveText(
      `${tuning.target_tokens} tokens`,
    )
    await expect(targetValues.nth(2)).toHaveText(
      `${Number(defaults.chunk_config.target_tokens).toLocaleString('zh-CN')} tokens`,
    )
    await expect(target.getByText('有差异', { exact: true })).toBeVisible()
    await rebuild(page, api)
    await page.getByRole('link', { name: '知识问答', exact: true }).click()
    await page.getByLabel('知识库', { exact: true }).selectOption(library.id)
    await page.getByLabel('你的问题', { exact: true }).fill(marker)
    const answered = page.waitForResponse(
      (response) =>
        response.url().endsWith('/api/v1/admin/query') &&
        response.request().method() === 'POST',
    )
    await page.getByRole('button', { name: '提问', exact: true }).click()
    const answerResponse = await answered
    expect(answerResponse.status()).toBe(200)
    const answer = (
      (await answerResponse.json()) as { data: Schemas['QueryData'] }
    ).data
    const cited = answer.citations.findIndex(
      (citation) =>
        citation.document_id === document.document_id &&
        citation.snippet.includes(marker),
    )
    expect(cited).toBeGreaterThanOrEqual(0)
    const chunk = stored.items.find(
      (item) => item.id === answer.citations[cited].chunk_id,
    )
    if (!chunk)
      throw new Error('Expected a citation to one of the reviewed chunks')
    await page
      .getByRole('button', { name: /查看原文/ })
      .nth(cited)
      .click()
    await expect(page.getByText('已定位', { exact: true })).toBeVisible()
    const location = new URL(page.url())
    expect(location.searchParams.get('revision')).toBe(document.revision_id)
    expect(location.searchParams.get('chunk')).toBe(chunk.id)
    await expect(
      page.getByLabel(`分片 ${chunk.position + 1} 原文`, { exact: true }),
    ).toHaveText(chunk.content)
  })
}
