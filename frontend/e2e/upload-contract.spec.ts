import type { Page } from '@playwright/test'
import { readFile } from 'node:fs/promises'
import {
  test,
  expect,
  reply,
  KB,
  DOCUMENT,
  NOW,
  preview as samplePreview,
  type MockApi,
} from './helpers/mockApi'

test('C OCR import reports its phase and downloads the selected revision', async ({
  page,
  api,
}) => {
  const root = '/api/v1/admin/document-imports'
  const draft = root + '/ocr-draft'
  const docPath = '/api/v1/admin/documents/doc-a'
  const pdf = Buffer.from('%PDF-1.7\nsynthetic searchable attachment')
  const receipt = {
    document_id: DOCUMENT.id,
    revision_id: 'ocr-version',
    chunk_count: 1,
  }
  let status = 'parsing'
  api.on('GET', root + '/capabilities', (route) =>
    reply(route, {
      file_formats: ['pdf'],
      max_file_bytes: 10 * 1024 * 1024,
      pdf_ocr_enabled: true,
    }),
  )
  api.on('POST', root + '/file', (route) =>
    reply(route, { import_id: 'ocr-draft', job_id: 'ocr-job' }, 202),
  )
  api.on('GET', draft, (route) =>
    reply(route, {
      import_id: 'ocr-draft',
      job_id: 'ocr-job',
      knowledge_base_id: KB.id,
      status,
      processing_phase: status === 'parsing' ? 'ocr' : null,
      title: 'Scan',
      filename: 'scan.pdf',
      expires_at: new Date(Date.now() + 60_000).toISOString(),
      preview_fingerprint: 'b'.repeat(64),
      chunk_count: 1,
      token_count: 10,
      pdf_ocr: {
        engine: 'ocrmypdf/14.0.1+tesseract/5.3.0',
        candidate_pages: [2, 3],
        recognized_pages: [2],
        unread_pages: [3],
      },
      has_searchable_pdf: status === 'preview_ready',
      receipt: status === 'committed' ? receipt : null,
    }),
  )
  api.on('GET', draft + '/chunks', (route) =>
    reply(route, { total: 0, offset: 0, limit: 10, items: [] }),
  )
  api.on('POST', draft + '/commit', (route) => {
    status = 'committed'
    return reply(route, receipt)
  })
  api.on('GET', docPath, (route) =>
    reply(route, {
      document: DOCUMENT,
      revisions: [
        {
          id: receipt.revision_id,
          status: 'ready',
          created_at: NOW,
          chunk_count: 1,
          content_hash: 'example',
          chunk_config_hash: 'example',
          config_replayable: false,
          has_searchable_pdf: true,
        },
      ],
    }),
  )
  api.on('GET', '/api/v1/admin/revisions/ocr-version/chunks', (route) =>
    reply(route, {
      revision_id: receipt.revision_id,
      total: 0,
      offset: 0,
      limit: 10,
      items: [],
    }),
  )
  for (const url of [draft + '/searchable-pdf', docPath + '/searchable-pdf']) {
    api.on('GET', url, async (route) => {
      expect(route.request().headers().authorization).toMatch(
        /^Bearer [a-f0-9]{64}$/,
      )
      if (url.startsWith(docPath))
        expect(
          new URL(route.request().url()).searchParams.get('revision_id'),
        ).toBe(receipt.revision_id)
      await route.fulfill({ contentType: 'application/pdf', body: pdf })
    })
  }
  await api.login('/console/knowledge-bases/42/upload')
  await expect(page.getByText('扫描页将自动识别文字。')).toBeVisible()
  await page.getByLabel('选择文档', { exact: true }).setInputFiles({
    name: 'scan.pdf',
    mimeType: 'application/pdf',
    buffer: pdf,
  })
  await page.getByRole('button', { name: '生成分片预览' }).click()
  await expect(page.getByText('正在识别文字', { exact: true })).toBeVisible()
  await expect(page.getByRole('button', { name: '取消解析' })).toBeVisible()
  status = 'preview_ready'
  await expect(page.getByText('未识别页码为第 3 页。')).toBeVisible()
  await page.getByRole('button', { name: '切换深色模式', exact: true }).click()
  await expect(page.locator('html')).toHaveAttribute('data-theme', 'dark')
  await page.setViewportSize({ width: 375, height: 812 })

  async function download() {
    const pending = page.waitForEvent('download')
    await page.getByRole('button', { name: '下载文字版 PDF' }).press('Enter')
    const file = await pending
    expect(file.suggestedFilename()).toBe('searchable.pdf')
    expect(await readFile(await file.path())).toEqual(pdf)
  }
  await download()
  await page.getByRole('button', { name: '确认入库' }).click()
  await expect(page.getByText('文档已入库，待启动解析')).toBeVisible()
  await page.goto(
    '/console/knowledge-bases/42/documents/doc-a?revision=ocr-version',
  )
  await download()
})

test('C02 file reasons and title/config validation are associated with fields', async ({
  page,
  api,
}) => {
  let reason = 'upload is not valid UTF-8'
  let status = 422
  const maxFileBytes = 1024
  api.on('GET', '/api/v1/admin/document-imports/capabilities', (route) =>
    reply(route, { file_formats: [], max_file_bytes: maxFileBytes }),
  )
  api.on('POST', '/api/v1/admin/document-previews', (route) =>
    reply(
      route,
      { errors: [{ loc: ['body', 'file'], msg: reason, type: 'value_error' }] },
      status,
      'Validation error',
    ),
  )
  await api.login('/console/knowledge-bases/42/upload')
  const file = page.getByLabel('选择文档', { exact: true })
  await expect(file).toHaveAccessibleDescription(/单个文件最大 1 KiB/)
  await file.setInputFiles({
    name: 'large.txt',
    mimeType: 'text/plain',
    buffer: Buffer.alloc(maxFileBytes + 1, 'a'),
  })
  await page.getByRole('button', { name: '生成分片预览' }).click()
  await expect(file).toHaveAccessibleDescription(
    '文件超过大小限制。单个文件最大 1 KiB。',
  )
  expect(
    api.requests.filter(
      (request) => request.path === '/api/v1/admin/document-previews',
    ),
  ).toHaveLength(0)
  await file.setInputFiles({
    name: 'note.md',
    mimeType: 'text/markdown',
    buffer: Buffer.from('# synthetic'),
  })
  await page.getByRole('button', { name: '生成分片预览' }).click()
  await expect(page.getByRole('alert')).toContainText('UTF-8')
  await expect(page.getByLabel('选择文档', { exact: true })).toHaveAttribute(
    'aria-invalid',
    'true',
  )
  reason = 'upload exceeds max size of 2097152 bytes'
  await page.getByRole('button', { name: '生成分片预览' }).click()
  await expect(page.getByRole('alert')).toContainText('2 MB')
  reason = 'request body exceeds max size of 1049600 bytes'
  status = 413
  await page.getByRole('button', { name: '生成分片预览' }).click()
  await expect(file).toHaveAccessibleDescription(
    '文件超过服务器上传限制。单个文件最大 1 KiB。',
  )
  const { preview } = await import('./helpers/mockApi')
  api.on('POST', '/api/v1/admin/document-previews', (route) =>
    reply(route, preview()),
  )
  api.on('POST', '/api/v1/admin/document-previews/preview-a/commit', (route) =>
    reply(
      route,
      {
        errors: [
          { loc: ['body', 'title'], msg: 'title refused', type: 'value_error' },
        ],
      },
      422,
      'Validation error',
    ),
  )
  await page.getByRole('button', { name: '生成分片预览' }).click()
  await page.getByRole('button', { name: '确认入库', exact: true }).click()
  const title = page.getByLabel('文档标题', { exact: true })
  await expect(title).toHaveAttribute('aria-invalid', 'true')
  await expect(title).toHaveAccessibleDescription('title refused')
  await page.getByRole('link', { name: '分片配置', exact: true }).click()
  await expect(
    page.getByRole('heading', { name: '分片配置', exact: true }),
  ).toBeVisible()
  await page.getByLabel('目标大小（tokens）', { exact: true }).fill('256')
  api.on('PUT', '/api/v1/admin/knowledge-bases/42/chunk-config', (route) =>
    reply(
      route,
      {
        errors: [
          {
            loc: ['body', 'target_tokens'],
            msg: 'target refused',
            type: 'value_error',
          },
        ],
      },
      422,
      'Validation error',
    ),
  )
  await page.getByRole('button', { name: '保存分片配置' }).click()
  const target = page.getByLabel('目标大小（tokens）', { exact: true })
  await expect(target).toHaveAttribute('aria-invalid', 'true')
  await expect(target).toHaveAccessibleDescription('target refused')
  const rects = await page
    .getByRole('spinbutton')
    .evaluateAll((elements) =>
      elements.map((e) => e.getBoundingClientRect().top),
    )
  expect(Math.abs(rects[0] - rects[1])).toBeLessThanOrEqual(1)
})

for (const scenario of [
  { name: 'expired', status: 409, msg: 'preview expired', text: '预览已过期' },
  {
    name: 'consumed',
    status: 409,
    msg: 'preview already consumed',
    text: '该预览已经入库',
  },
  {
    name: 'changed',
    status: 409,
    msg: 'content hash mismatch',
    text: '预览内容或配置已变更',
  },
  {
    name: 'inactive',
    status: 409,
    msg: 'knowledge base is not active',
    text: '知识库已停用',
  },
  {
    name: 'missing',
    status: 404,
    msg: 'knowledge base not found',
    text: '知识库不存在',
  },
  {
    name: 'uncertain',
    status: 503,
    msg: 'Temporary failure',
    text: '入库结果尚未确认',
  },
]) {
  test(
    'C03 commit ' + scenario.name + ' never resubmits an uncertain preview',
    async ({ page, api }) => {
      let writes = 0
      api.on(
        'POST',
        '/api/v1/admin/document-previews/preview-a/commit',
        async (route) => {
          writes++
          if (scenario.name === 'inactive')
            api.on('GET', '/api/v1/admin/knowledge-bases/42', (r) =>
              reply(r, { ...KB, status: 'inactive' }),
            )
          if (scenario.name === 'missing')
            api.on('GET', '/api/v1/admin/knowledge-bases/42', (r) =>
              reply(r, null, 404, 'knowledge base not found'),
            )
          await reply(route, null, scenario.status, scenario.msg)
        },
      )
      await api.login('/console/knowledge-bases/42/upload')
      await page.getByLabel('选择文档', { exact: true }).setInputFiles({
        name: 'note.md',
        mimeType: 'text/markdown',
        buffer: Buffer.from('# synthetic'),
      })
      await page.getByRole('button', { name: '生成分片预览' }).click()
      await page.getByRole('button', { name: '确认入库', exact: true }).click()
      await expect(
        page.getByText(scenario.text, { exact: false }).first(),
      ).toBeVisible()
      if (scenario.name !== 'missing')
        await expect(
          page.getByRole('button', { name: '确认入库', exact: true }),
        ).toBeDisabled()
      if (['uncertain', 'consumed'].includes(scenario.name))
        await expect(
          page.getByRole('link', { name: '查看文档列表', exact: true }),
        ).toBeVisible()
      expect(writes).toBe(1)
    },
  )
}

test('C03 locally expired previews disable commit without a write', async ({
  page,
  api,
}) => {
  const { preview } = await import('./helpers/mockApi')
  api.on('POST', '/api/v1/admin/document-previews', (route) =>
    reply(route, {
      ...preview(),
      expires_at: new Date(Date.now() - 1000).toISOString(),
    }),
  )
  await api.login('/console/knowledge-bases/42/upload')
  await page.getByLabel('选择文档', { exact: true }).setInputFiles({
    name: 'note.md',
    mimeType: 'text/markdown',
    buffer: Buffer.from('# synthetic'),
  })
  await page.getByRole('button', { name: '生成分片预览' }).click()
  await expect(
    page.getByRole('button', { name: '确认入库', exact: true }),
  ).toBeDisabled()
  expect(api.requests.filter((r) => r.path.endsWith('/commit'))).toEqual([])
})

test('C10 binary import resumes and opens the confirmed revision', async ({
  page,
  api,
}) => {
  const root = '/api/v1/admin/document-imports'
  const importPath = root + '/draft-a'
  const fingerprint = 'a'.repeat(64)
  const maxFileBytes = 512 * 1024
  let status = 'queued'
  let heldPolls = 0
  let resumeStatus!: () => void
  const pausedStatus = new Promise<void>((resolve) => {
    resumeStatus = resolve
  })
  const receipt = {
    document_id: 'doc-a',
    revision_id: 'revision-b',
    chunk_count: 1,
  }
  api.on('GET', root + '/capabilities', (route) =>
    reply(route, { file_formats: ['docx'], max_file_bytes: maxFileBytes }),
  )
  api.on('POST', root + '/file', (route) =>
    reply(route, { import_id: 'draft-a', job_id: 'parse-a' }, 202),
  )
  api.on('GET', importPath, async (route) => {
    if (status === 'preview_ready') {
      heldPolls += 1
      await pausedStatus
    }
    return reply(route, {
      import_id: 'draft-a',
      job_id: 'parse-a',
      status,
      knowledge_base_id: KB.id,
      filename: 'word-'.repeat(70) + '.docx',
      title: 'Word sample',
      size_bytes: 100,
      expires_at: new Date(Date.now() + 60_000).toISOString(),
      preview_fingerprint: fingerprint,
      chunk_count: 1,
      token_count: 10,
      warnings: [],
      receipt: status === 'committed' ? receipt : null,
    })
  })
  api.on('GET', importPath + '/chunks', (route) =>
    reply(route, {
      total: 1,
      offset: 0,
      limit: 10,
      items: [
        {
          position: 0,
          content: '-12.50%',
          heading_path: ['验收章节'],
          token_count: 10,
          source_location: {
            kind: 'docx',
            section_kind: 'paragraph',
            ordinal: 2,
          },
        },
      ],
    }),
  )
  api.on('POST', importPath + '/commit', (route) => {
    expect(route.request().postDataJSON()).toEqual({
      preview_fingerprint: fingerprint,
    })
    status = 'committed'
    return reply(route, receipt)
  })
  api.on('GET', '/api/v1/admin/documents/doc-a', (route) =>
    reply(route, { document: { active_revision_id: 'revision-a' } }),
  )
  await api.login('/console/knowledge-bases/42/upload')
  await page.clock.install()
  const file = page.getByLabel('选择文档', { exact: true })
  await expect(file).toHaveAttribute('accept', /\.docx/)
  await expect(file).toHaveAccessibleDescription(/单个文件最大 512 KiB/)
  await file.setInputFiles({
    name: 'too-large.docx',
    mimeType:
      'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
    buffer: Buffer.alloc(maxFileBytes + 1),
  })
  await page.getByRole('button', { name: '生成分片预览' }).click()
  await expect(file).toHaveAccessibleDescription(
    '文件超过大小限制。单个文件最大 512 KiB。',
  )
  expect(
    api.requests.filter((request) => request.path === root + '/file'),
  ).toHaveLength(0)
  await file.setInputFiles({
    name: 'word.docx',
    mimeType:
      'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
    buffer: Buffer.from('synthetic'),
  })
  await page.getByRole('button', { name: '生成分片预览' }).click()
  await expect(page).toHaveURL(/import=draft-a/)
  await expect(page.getByText('等待后台解析')).toBeVisible()
  status = 'preview_ready'
  await page.clock.runFor(3100)
  await expect.poll(() => heldPolls).toBe(1)
  await page.clock.runFor(6100)
  resumeStatus()
  await expect(page.getByText('-12.50%', { exact: true })).toBeVisible()
  expect(heldPolls).toBe(1)
  await expect(page.getByText('第 2 段', { exact: true })).toBeVisible()
  for (const width of [320, 375]) {
    await page.setViewportSize({ width, height: 812 })
    await expect(page.getByText('-12.50%', { exact: true })).toBeVisible()
    expect(
      await page.evaluate(() => document.documentElement.scrollWidth),
    ).toBeLessThanOrEqual(width)
  }
  await page.getByRole('button', { name: '切换深色模式', exact: true }).click()
  await expect(
    page.getByRole('button', { name: '切换浅色模式', exact: true }),
  ).toBeVisible()

  await page.reload()
  await expect(page.getByText('-12.50%', { exact: true })).toBeVisible()
  expect(
    api.requests.filter((request) => request.path === root + '/file'),
  ).toHaveLength(1)
  await page.getByRole('button', { name: '确认入库', exact: true }).click()
  await expect(
    page.getByRole('heading', { name: '文档已入库，待启动解析', exact: true }),
  ).toBeVisible()
  await expect(
    page.getByRole('link', { name: '前往文档列表', exact: true }),
  ).toHaveAttribute('href', '/console/knowledge-bases/42/documents')
  await expect(
    page.getByRole('link', { name: '查看文档', exact: true }),
  ).toHaveAttribute(
    'href',
    '/console/knowledge-bases/42/documents/doc-a?revision=revision-b',
  )
})

test('C11 only approved link import opens the new revision and clears revoked text', async ({
  page,
  api,
}) => {
  const imports = '/api/v1/admin/document-imports'
  const importPath = imports + '/cloud-fixture'
  const base = '/api/v1/admin'
  const source = 'https://share.example.test/wiki/sample'
  const content = 'Synthetic cloud text'
  const receipt = {
    document_id: 'doc-cloud',
    revision_id: 'cloud-draft',
    chunk_count: 1,
  }
  let committed = false
  let previewRevoked = false
  let revoked = false
  let firstConfirmation = true
  let rechecking = false
  let resumeVerification!: () => void
  const verification = new Promise<void>((resolve) => {
    resumeVerification = resolve
  })
  api.on('GET', imports + '/capabilities', (r) =>
    reply(r, { file_formats: [], max_file_bytes: 10485760, link_bindings: [] }),
  )
  await api.login('/console/knowledge-bases/42/upload')
  await expect(page.getByRole('button', { name: '云文档链接' })).toHaveCount(0)
  api.on('GET', imports + '/capabilities', (r) =>
    reply(r, {
      file_formats: [],
      max_file_bytes: 10485760,
      link_bindings: [{ binding_id: 'scope-a', link_types: ['wiki'] }],
    }),
  )
  api.on('POST', imports + '/link', (r) => {
    previewRevoked = false
    expect(r.request().postDataJSON()).toMatchObject({
      knowledge_base_id: KB.id,
      binding_id: 'scope-a',
      url: source,
      request_key: expect.any(String),
    })
    return reply(r, { import_id: 'cloud-fixture', job_id: 'queued-a' }, 202)
  })
  api.on('GET', importPath, async (r) => {
    if (rechecking) await verification
    return previewRevoked
      ? reply(r, { reason: 'source_access_revoked' }, 403, 'Access revoked')
      : reply(r, {
          import_id: 'cloud-fixture',
          job_id: 'queued-a',
          status: committed ? 'committed' : 'preview_ready',
          input_type: 'link',
          knowledge_base_id: KB.id,
          expires_at: new Date(Date.now() + 60_000).toISOString(),
          filename: 'Cloud draft',
          title: 'Cloud draft',
          size_bytes: 10,
          preview_fingerprint: 'b'.repeat(64),
          chunk_count: 1,
          token_count: 6,
          receipt: committed ? receipt : null,
          source_url: committed ? null : source,
        })
  })
  const location = { kind: 'cloud_docs', block_ids: ['sample-block'] }
  api.on('GET', importPath + '/chunks', (r) =>
    previewRevoked
      ? reply(r, { reason: 'source_access_revoked' }, 403, 'Access revoked')
      : reply(r, {
          total: 1,
          offset: 0,
          limit: 10,
          items: [
            {
              position: 0,
              content,
              heading_path: [],
              token_count: 6,
              source_location: location,
            },
          ],
        }),
  )
  api.on('POST', importPath + '/commit', (r) => {
    if (firstConfirmation) {
      firstConfirmation = false
      rechecking = true
      return reply(r, { reason: 'source_unavailable' }, 503, 'Temporary outage')
    }
    committed = true
    return reply(r, receipt)
  })
  api.on('GET', base + '/documents/doc-cloud', (r) =>
    reply(r, {
      document: {
        id: receipt.document_id,
        knowledge_base_id: KB.id,
        title: 'Cloud draft',
        source_url: source,
        source_type: 'cloud_docs',
        updated_at: '2026-11-01T00:00:00Z',
        active_revision_id: 'old-cloud',
      },
      revisions: [
        {
          id: 'old-cloud',
          status: 'active',
          chunk_count: 1,
          created_at: '2026-11-01T00:00:00Z',
        },
        {
          id: receipt.revision_id,
          status: 'ready',
          chunk_count: 1,
          created_at: '2026-11-02T00:00:00Z',
        },
      ],
    }),
  )
  api.on('GET', base + '/revisions/cloud-draft/chunks', (r) =>
    revoked
      ? reply(r, { reason: 'source_access_revoked' }, 403, 'Access revoked')
      : reply(r, {
          revision_id: receipt.revision_id,
          total: 1,
          offset: 0,
          limit: 50,
          items: [
            {
              id: 'sample-block',
              revision_id: receipt.revision_id,
              position: 0,
              content,
              token_count: 6,
              metadata: { source_location: location },
            },
          ],
        }),
  )
  await page.reload()
  await page.getByRole('button', { name: '云文档链接' }).click()
  await page.getByLabel('云文档链接', { exact: true }).fill(source)
  await page.getByRole('button', { name: '生成分片预览' }).click()
  await expect(page.getByText(content, { exact: true })).toBeVisible()
  await expect(page.getByRole('link', { name: '打开来源' })).toHaveAttribute(
    'href',
    source,
  )
  previewRevoked = true
  await page.getByRole('button', { name: '刷新', exact: true }).click()
  await expect(page.getByText('来源文档的访问权限已撤销。')).toBeVisible()
  await expect(page.getByText(content, { exact: true })).toHaveCount(0)
  await page.getByRole('button', { name: '重新导入链接' }).click()
  await page.getByLabel('云文档链接', { exact: true }).fill(source)
  await page.getByRole('button', { name: '生成分片预览' }).click()
  await expect(page.getByText(content, { exact: true })).toBeVisible()
  await page.getByRole('button', { name: '确认入库', exact: true }).click()
  await expect(page.getByText('云文档暂时无法读取，请稍后重试。')).toBeVisible()
  await expect(page.getByText(content, { exact: true })).toHaveCount(0)
  await expect(
    page.getByRole('button', { name: '确认入库', exact: true }),
  ).toHaveCount(0)
  resumeVerification()
  await expect(page.getByText(content, { exact: true })).toBeVisible()
  await page.getByRole('button', { name: '确认入库', exact: true }).click()
  await page.getByRole('link', { name: '查看文档', exact: true }).click()
  await expect(page).toHaveURL(/revision=cloud-draft/)
  await expect(page.getByText(content, { exact: true })).toBeVisible()
  revoked = true
  await page.getByRole('button', { name: '刷新', exact: true }).click()
  await expect(page.getByText('来源文档的访问权限已撤销。')).toBeVisible()
  await expect(page.getByText(content, { exact: true })).toHaveCount(0)
})

const textPreviewPath = '/api/v1/admin/document-previews/preview-a'

async function openTextPreview(page: Page, api: MockApi) {
  await api.login('/console/knowledge-bases/42/upload')
  await page.getByLabel('选择文档', { exact: true }).setInputFiles({
    name: 'note.txt',
    mimeType: 'text/plain',
    buffer: Buffer.from('Synthetic preview tuning.'),
  })
  await page.getByRole('button', { name: '生成分片预览', exact: true }).click()
  await expect(page.getByLabel('分片 1 预览', { exact: true })).toBeVisible()
}

test('C12 preview tuning validates changes and submits only the reviewed preview', async ({
  page,
  api,
}) => {
  const original = samplePreview()
  const tunedConfig = {
    target_tokens: 128,
    overlap_tokens: 24,
    min_tokens: 80,
    max_tokens: 800,
    strategy: 'structure',
  }
  let releasePatch!: () => void
  const pendingPatch = new Promise<void>((resolve) => {
    releasePatch = resolve
  })
  api.on('PATCH', textPreviewPath, async (route) => {
    await pendingPatch
    await reply(route, {
      ...original,
      chunk_config: { ...original.chunk_config, ...tunedConfig },
      chunk_config_hash: 'tuned-config',
      chunks: [
        { ...original.chunks[0], content: 'Reviewed synthetic fragment.' },
      ],
    })
  })
  api.on('POST', textPreviewPath + '/commit', (route) =>
    reply(route, {
      document_id: 'doc-tuned',
      title: 'Edited title',
      chunk_count: 1,
    }),
  )

  await openTextPreview(page, api)
  const apply = page.getByRole('button', { name: '重新生成预览', exact: true })
  const commit = page.getByRole('button', { name: '确认入库', exact: true })
  const title = page.getByLabel('文档标题', { exact: true })
  const target = page.getByLabel('目标大小（tokens）', { exact: true })
  const overlap = page.getByLabel('重叠大小（tokens）', { exact: true })
  await expect(apply).toBeDisabled()
  await expect(target).toHaveValue('512')
  await title.fill('Edited title')
  await target.fill('32')
  await expect(commit).toBeDisabled()
  await apply.click()
  await expect(overlap).toHaveAccessibleDescription(
    '重叠大小必须小于目标大小。',
  )
  await expect(overlap).toBeFocused()
  expect(api.requests.filter((request) => request.method === 'PATCH')).toEqual(
    [],
  )
  await page.getByRole('button', { name: '放弃调整', exact: true }).click()
  await expect(target).toHaveValue('512')
  await expect(commit).toBeEnabled()

  await target.fill('128')
  await overlap.fill('24')
  const sent = page.waitForRequest(
    (request) =>
      request.method() === 'PATCH' && request.url().endsWith(textPreviewPath),
  )
  await apply.click()
  try {
    expect((await sent).postDataJSON()).toEqual(tunedConfig)
    await expect(apply).toHaveAttribute('aria-busy', 'true')
    await expect(commit).toBeDisabled()
    await expect(target).toBeDisabled()
  } finally {
    releasePatch()
  }
  await expect(page.getByLabel('分片 1 预览')).toHaveText(
    'Reviewed synthetic fragment.',
  )
  await expect(title).toHaveValue('Edited title')
  const submitted = page.waitForRequest(
    (request) =>
      request.method() === 'POST' &&
      request.url().endsWith(textPreviewPath + '/commit'),
  )
  await commit.click()
  expect((await submitted).postDataJSON()).toEqual({
    title: 'Edited title',
    content_hash: original.content_hash,
    chunk_config_hash: 'tuned-config',
  })
  await expect(
    page.getByRole('heading', { name: '文档已入库，待启动解析', exact: true }),
  ).toBeVisible()
  await page.getByRole('link', { name: '前往文档列表', exact: true }).click()
  await expect(page).toHaveURL(/\/documents$/)
  await expect(
    page.getByRole('button', { name: '启动解析', exact: true }),
  ).toBeEnabled()
})

test('C13 uncertain preview tuning locks the old preview until starting over', async ({
  page,
  api,
}) => {
  api.on('PATCH', textPreviewPath, (route) =>
    reply(route, null, 503, 'Temporary failure'),
  )
  await page.setViewportSize({ width: 375, height: 812 })
  await openTextPreview(page, api)
  const target = page.getByLabel('目标大小（tokens）', { exact: true })
  await target.fill('128')
  await page.getByRole('button', { name: '重新生成预览', exact: true }).click()
  await expect(page.getByRole('alert')).toContainText('更新结果尚未确认')
  await expect(
    page.getByRole('button', { name: '确认入库', exact: true }),
  ).toBeDisabled()
  await expect(target).toBeDisabled()
  await expect(
    page.getByRole('button', { name: '放弃调整', exact: true }),
  ).toBeDisabled()
  await expect(page.getByLabel('分片 1 预览')).toBeVisible()
  const pageFits = await page.evaluate(
    () => document.documentElement.scrollWidth <= window.innerWidth,
  )
  expect(pageFits).toBe(true)
  await page.getByRole('button', { name: '重新选择文件', exact: true }).click()
  await expect(page.getByLabel('选择文档', { exact: true })).toBeVisible()
  expect(
    api.requests.filter((request) => request.method === 'PATCH'),
  ).toHaveLength(1)
  expect(
    api.requests.filter((request) => request.path.endsWith('/commit')),
  ).toEqual([])
})
