import { test, expect, reply, KB, DOCUMENT, preview } from './helpers/mockApi'

const scope = '/api/v1/admin'
const workspace = '/console/knowledge-bases/' + KB.id

test('C batch upload confirms valid previews and retries only the failed file', async ({
  page,
  api,
}) => {
  const capabilities = scope + '/document-imports/capabilities'
  const previews = scope + '/document-previews'
  const importPath = scope + '/document-imports/pdf-draft'
  const textPreview = preview()
  let textFailed = false
  let pdfCommitted = false
  api.on('GET', capabilities, (route) =>
    reply(route, {
      file_formats: ['pdf'],
      max_file_bytes: 10 * 1024,
      link_bindings: [],
    }),
  )
  api.on('POST', previews, (route) => {
    const broken = route.request().postData()?.includes('later.txt')
    if (broken && !textFailed) {
      textFailed = true
      return reply(route, null, 422, '文件暂时无法预览')
    }
    return reply(
      route,
      broken
        ? {
            ...textPreview,
            preview_id: 'later-preview',
            title: '后续文档',
            filename: 'later.txt',
          }
        : { ...textPreview, filename: 'first.md' },
    )
  })
  api.on('POST', scope + '/document-imports/file', (route) =>
    reply(route, { import_id: 'pdf-draft', job_id: 'pdf-job' }, 202),
  )
  api.on('GET', importPath, (route) =>
    reply(route, {
      import_id: 'pdf-draft',
      job_id: 'pdf-job',
      knowledge_base_id: KB.id,
      title: '扫描手册',
      filename: 'scan.pdf',
      status: pdfCommitted ? 'committed' : 'preview_ready',
      expires_at: textPreview.expires_at,
      preview_fingerprint: 'f'.repeat(64),
      chunk_count: 2,
      token_count: 25,
      pdf_ocr: {
        engine: 'fixture',
        recognized_pages: [1],
        candidate_pages: [1, 2],
        unread_pages: [2],
      },
      has_searchable_pdf: true,
      receipt: pdfCommitted
        ? {
            document_id: 'pdf-doc',
            revision_id: 'pdf-revision',
            chunk_count: 2,
          }
        : null,
    }),
  )
  api.on('GET', importPath + '/chunks', (route) =>
    reply(route, {
      items: [
        {
          position: 0,
          content: 'Recognized scan text.',
          token_count: 3,
          heading_path: [],
          structure_type: 'paragraph',
          source_location: { kind: 'pdf', page_start: 1, page_end: 1 },
        },
      ],
      limit: 10,
      offset: 0,
      total: 1,
    }),
  )
  api.on('POST', importPath + '/commit', (route) => {
    pdfCommitted = true
    return reply(route, null, 503, 'Write response unavailable')
  })
  for (const [id, title] of [
    [textPreview.preview_id, textPreview.title],
    ['later-preview', '后续文档'],
  ]) {
    api.on('POST', previews + '/' + id + '/commit', (route) =>
      reply(route, {
        ...DOCUMENT,
        document_id: 'doc-' + id,
        knowledge_base_id: KB.id,
        revision_id: 'rev-' + id,
        title,
        chunk_count: 1,
      }),
    )
  }

  await page.setViewportSize({ width: 375, height: 812 })
  await api.login(workspace + '/upload')
  if ((await page.locator('html').getAttribute('data-theme')) !== 'dark')
    await page.getByRole('button', { name: /切换.*模式/ }).click()

  await page.getByRole('link', { name: '批量上传', exact: true }).click()
  await expect(page.getByText('单个文件最大 10 KiB。')).toBeVisible()
  await page.getByLabel('选择文件', { exact: true }).setInputFiles([
    {
      name: 'first.md',
      mimeType: 'text/markdown',
      buffer: Buffer.from('# First'),
    },
    { name: 'later.txt', mimeType: 'text/plain', buffer: Buffer.from('Later') },
    {
      name: 'scan.pdf',
      mimeType: 'application/pdf',
      buffer: Buffer.from('%PDF-1.7'),
    },
    {
      name: 'unsupported.bin',
      mimeType: 'application/octet-stream',
      buffer: Buffer.from('x'),
    },
  ])
  const first = page.getByRole('row', { name: /first\.md/ })
  const broken = page.getByRole('row', { name: /later\.txt/ })
  const pdf = page.getByRole('row', { name: /scan\.pdf/ })
  const invalid = page.getByRole('row', { name: /unsupported\.bin/ })
  await expect(invalid).toContainText('不支持此文件格式')
  expect(
    await page.evaluate(
      () => document.documentElement.scrollWidth - window.innerWidth,
    ),
  ).toBeLessThanOrEqual(1)

  await page.getByRole('button', { name: '检查文件', exact: true }).click()
  await expect(broken).toContainText('文件暂时无法预览')
  await expect(pdf).toContainText('预览就绪')
  await first.getByRole('button', { name: '查看预览' }).click()
  const dialog = page.getByRole('dialog', { name: '分片预览' })
  await expect(dialog).toContainText('Synthetic ORBITAL_ACCEPTANCE')
  await dialog.getByRole('button', { name: '关闭', exact: true }).click()

  await expect(pdf).toContainText('未识别页码为第 2 页')
  await pdf.getByRole('button', { name: '查看预览' }).click()
  await expect(dialog.getByText('第 1 页', { exact: true })).toBeVisible()
  await expect(dialog.getByText('未识别页码为第 2 页。')).toBeVisible()
  await expect(
    dialog.getByRole('button', { name: '下载文字版 PDF' }),
  ).toBeVisible()
  await dialog.getByRole('button', { name: '关闭', exact: true }).click()

  await page.getByRole('button', { name: '确认入库（2）' }).click()
  await expect(first).toContainText('已入库，待启动解析')
  await expect(pdf).toContainText('入库结果尚未确认')
  await pdf.getByRole('button', { name: '核对状态' }).click()
  await expect(pdf).toContainText('已入库，待启动解析')

  await broken.getByRole('button', { name: '重新检查' }).click()
  await page.getByRole('button', { name: '确认入库（1）' }).click()
  await expect(broken).toContainText('已入库，待启动解析')
  expect(
    api.requests.filter(
      (request) =>
        request.path === previews + '/' + textPreview.preview_id + '/commit',
    ),
  ).toHaveLength(1)
  expect(
    api.requests.filter((request) => request.path === importPath + '/commit'),
  ).toHaveLength(1)
})

test('C uncertain binary confirmation keeps the original import even after expiry', async ({
  page,
  api,
}) => {
  const root = scope + '/document-imports'
  const id = 'original-file'
  const importPath = root + '/' + id
  const expiry = preview().expires_at
  const fingerprint = 'a'.repeat(64)
  let status = 'preview_ready'
  let commits = 0
  api.on('GET', root + '/capabilities', (route) =>
    reply(route, {
      file_formats: ['docx'],
      max_file_bytes: 10 * 1024,
      link_bindings: [],
    }),
  )
  api.on('POST', root + '/file', (route) =>
    reply(route, { import_id: id, job_id: 'original-job' }, 202),
  )
  api.on('GET', importPath, (route) =>
    reply(route, {
      import_id: id,
      knowledge_base_id: KB.id,
      input_type: 'file',
      status,
      expires_at: expiry,
      preview_fingerprint: fingerprint,
      chunk_count: 2,
    }),
  )
  api.on('POST', importPath + '/commit', (route) => {
    expect(route.request().postDataJSON()).toEqual({
      preview_fingerprint: fingerprint,
    })
    commits++
    return commits === 1
      ? reply(route, null, 503, 'Write response unavailable')
      : reply(route, { reason: 'import_expired' }, 409, 'Preview expired')
  })

  await page.clock.install()
  await api.login(workspace + '/upload')
  await page.getByRole('link', { name: '批量上传', exact: true }).click()
  await page.getByLabel('选择文件', { exact: true }).setInputFiles({
    name: 'original.docx',
    mimeType:
      'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
    buffer: Buffer.from('Word fixture'),
  })
  await page.getByRole('button', { name: '检查文件', exact: true }).click()
  await page.getByRole('button', { name: '确认入库（1）' }).click()
  const row = page.getByRole('row', { name: /original\.docx/ })
  const check = row.getByRole('button', { name: '核对状态' })
  await check.click()
  await expect(row).toContainText('入库结果尚未确认')
  await page.clock.fastForward(61_000)
  status = 'expired'
  await check.click()
  await expect(row).toContainText('入库结果尚未确认')
  await expect(row.getByRole('button', { name: '重新检查' })).toHaveCount(0)
  await row.getByRole('button', { name: '确认原入库' }).click()
  await expect(row.getByRole('button', { name: '重新检查' })).toBeEnabled()
  expect(commits).toBe(2)
  expect(
    api.requests.filter(({ path }) => path === root + '/file'),
  ).toHaveLength(1)
})

test('C batch upload pauses unsent files when the knowledge base becomes read-only', async ({
  page,
  api,
}) => {
  const previews = scope + '/document-previews'
  const template = preview()
  let release: () => void = () => {}
  const delayed = new Promise<void>((resolve) => {
    release = resolve
  })
  let summaryFails = false
  api.on('GET', scope + '/knowledge-bases/' + KB.id, (route) =>
    summaryFails
      ? reply(route, null, 503, 'Summary unavailable')
      : reply(route, KB),
  )
  api.on('GET', scope + '/document-imports/capabilities', (route) =>
    reply(route, {
      file_formats: [],
      max_file_bytes: 10 * 1024,
      link_bindings: [],
    }),
  )
  api.on('POST', previews, (route) => {
    const title = route.request().postData()?.includes('first.txt')
      ? 'first'
      : 'second'
    return reply(route, { ...template, preview_id: title, title })
  })
  api.on('POST', previews + '/first/commit', async (route) => {
    await delayed
    return reply(route, { ...DOCUMENT, document_id: 'first-doc' })
  })
  api.on('POST', previews + '/second/commit', (route) =>
    reply(route, { ...DOCUMENT, document_id: 'second-doc' }),
  )

  await api.login(workspace + '/upload')
  await page.getByRole('link', { name: '批量上传', exact: true }).click()
  await page.getByLabel('选择文件', { exact: true }).setInputFiles(
    ['first', 'second'].map((name) => ({
      name: name + '.txt',
      mimeType: 'text/plain',
      buffer: Buffer.from(name),
    })),
  )
  await page.getByRole('button', { name: '检查文件', exact: true }).click()
  const sent = page.waitForRequest(
    (request) =>
      request.method() === 'POST' &&
      new URL(request.url()).pathname === previews + '/first/commit',
  )
  await page.getByRole('button', { name: '确认入库（2）' }).click()
  try {
    await sent
    summaryFails = true
    await page.getByRole('button', { name: '刷新', exact: true }).click()
    await expect(page.getByText(/刷新知识库失败/)).toBeVisible()
  } finally {
    release()
  }
  await expect(page.getByRole('row', { name: /first\.txt/ })).toContainText(
    '已入库',
  )
  await expect(page.getByText(/批量操作已暂停/)).toBeVisible()
  expect(
    api.requests.filter(({ path }) => path === previews + '/second/commit'),
  ).toHaveLength(0)
  summaryFails = false
  await page.getByRole('button', { name: '刷新', exact: true }).click()
  await page.getByRole('button', { name: '确认入库（1）' }).click()
  await expect(page.getByRole('row', { name: /second\.txt/ })).toContainText(
    '已入库',
  )
  expect(
    api.requests.filter(({ path }) => path === previews + '/first/commit'),
  ).toHaveLength(1)
})

test('C batch upload can cancel a running OCR import and waits for the terminal result', async ({
  page,
  api,
}) => {
  const root = scope + '/document-imports'
  const id = 'pdf-in-ocr'
  const importPath = root + '/' + id
  let status = 'parsing'
  api.on('GET', root + '/capabilities', (route) =>
    reply(route, {
      file_formats: ['pdf'],
      max_file_bytes: 10 * 1024,
      link_bindings: [],
    }),
  )
  api.on('POST', root + '/file', (route) =>
    reply(route, { import_id: id, job_id: 'ocr-job' }, 202),
  )
  api.on('GET', importPath, (route) =>
    reply(route, {
      import_id: id,
      knowledge_base_id: KB.id,
      input_type: 'file',
      status,
      processing_phase: 'ocr',
    }),
  )
  api.on('POST', importPath + '/cancel', (route) => {
    status = 'cancel_requested'
    return reply(route, { status })
  })

  await api.login(workspace + '/upload')
  await page.getByRole('link', { name: '批量上传', exact: true }).click()
  await page.getByLabel('选择文件', { exact: true }).setInputFiles({
    name: 'cancel-ocr.pdf',
    mimeType: 'application/pdf',
    buffer: Buffer.from('%PDF-1.7'),
  })
  await page.getByRole('button', { name: '检查文件', exact: true }).click()
  const row = page.getByRole('row', { name: /cancel-ocr\.pdf/ })
  await expect(row).toContainText('正在识别扫描页')
  await row.getByRole('button', { name: '取消解析' }).click()
  await expect(row).toContainText('正在取消')
  await expect(row.getByRole('button', { name: '取消解析' })).toHaveCount(0)
  status = 'cancelled'
  await expect(row).toContainText('导入已取消')
  await expect(
    page.getByRole('button', { name: '确认入库（0）' }),
  ).toBeDisabled()
  expect(
    api.requests.filter(({ path }) => path === importPath + '/cancel'),
  ).toHaveLength(1)
})
