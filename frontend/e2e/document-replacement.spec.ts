import {
  test,
  expect,
  reply,
  CONFIG,
  DOCUMENT,
  KB,
  NOW,
} from './helpers/mockApi'

const prefix = '/api/v1/admin'
const workspace = '/console/knowledge-bases/' + KB.id
const documentPath = workspace + '/documents/' + DOCUMENT.id
const resource = prefix + '/documents/' + DOCUMENT.id
const importPath = prefix + '/document-imports/replacement'
const uploadPath = documentPath + '/update'
const replacementPath =
  prefix +
  '/knowledge-bases/' +
  KB.id +
  '/documents/' +
  DOCUMENT.id +
  '/replacement-imports'
const publishedDocument = {
  ...DOCUMENT,
  active_revision_id: 'original-version',
  active_revision_status: 'active',
}
const replacementStatus = {
  import_id: 'replacement',
  job_id: 'import-job',
  knowledge_base_id: KB.id,
  filename: 'updated.md',
  title: DOCUMENT.title,
  input_type: 'file',
  replacement: {
    document_id: DOCUMENT.id,
    active_revision_id: 'original-version',
  },
  expires_at: new Date(Date.now() + 60000).toISOString(),
  chunk_count: 1,
}

test('C uploads a new file from document detail and returns to its staged revision', async ({
  page,
  api,
}) => {
  const active = {
    id: 'original-version',
    status: 'active',
    content_hash: 'first-source',
    chunk_config_hash: CONFIG.chunk_config_hash,
    chunk_config_json: CONFIG.chunk_config,
    chunk_count: 1,
    created_at: NOW,
    config_replayable: true,
  }
  const next = { ...active, id: 'new-version', status: 'ready' }
  const source = {
    ...DOCUMENT,
    active_revision_id: active.id,
    active_revision_status: 'active',
  }
  let committed = false
  let superseded = false
  const newerRevision = { ...next, id: 'newest-version' }
  api.on('GET', resource, (route) =>
    reply(route, {
      document: {
        ...source,
        ready_revision_id: superseded
          ? newerRevision.id
          : committed
            ? next.id
            : null,
      },
      revisions: superseded
        ? [newerRevision, { ...next, status: 'inactive' }, active]
        : committed
          ? [next, active]
          : [active],
      reparse_status: 'available',
    }),
  )
  for (const id of [active.id, next.id]) {
    api.on('GET', prefix + '/revisions/' + id + '/chunks', (route) =>
      reply(route, {
        revision_id: id,
        items: [],
        limit: 10,
        offset: 0,
        total: 0,
      }),
    )
  }
  api.on('GET', prefix + '/document-imports/capabilities', (route) =>
    reply(route, {
      file_formats: [],
      max_file_bytes: 10240,
      link_bindings: [],
    }),
  )
  api.on('POST', replacementPath, (route) => {
    expect(route.request().postData()).toMatch(
      /name="expected_active_revision_id"\r\n\r\noriginal-version/,
    )
    return reply(route, { import_id: 'replacement', job_id: 'import-job' }, 202)
  })
  const receipt = {
    document_id: DOCUMENT.id,
    revision_id: next.id,
    chunk_count: 1,
  }
  api.on('GET', importPath, (route) =>
    reply(route, {
      import_id: 'replacement',
      job_id: 'import-job',
      status: committed ? 'committed' : 'preview_ready',
      knowledge_base_id: KB.id,
      filename: 'updated.md',
      title: DOCUMENT.title,
      input_type: 'file',
      replacement: { document_id: DOCUMENT.id, active_revision_id: active.id },
      expires_at: new Date(Date.now() + 60000).toISOString(),
      preview_fingerprint: 'a'.repeat(64),
      chunk_count: 1,
      receipt: committed ? receipt : null,
    }),
  )
  api.on('GET', importPath + '/chunks', (route) =>
    reply(route, {
      items: [
        { position: 0, content: 'Retention is 30 days.', token_count: 5 },
      ],
      limit: 10,
      offset: 0,
      total: 1,
    }),
  )
  api.on('POST', importPath + '/commit', (route) => {
    committed = true
    return reply(route, receipt)
  })

  await page.setViewportSize({ width: 375, height: 812 })
  await api.login(documentPath)
  await page.getByRole('link', { name: '上传新版', exact: true }).click()
  await expect(page.getByRole('heading', { name: '上传新版' })).toBeVisible()
  await page.getByLabel('选择文档', { exact: true }).setInputFiles({
    name: 'updated.md',
    mimeType: 'text/markdown',
    buffer: Buffer.from('# Storage\n\nRetention is 30 days.'),
  })
  await page.getByRole('button', { name: '生成分片预览' }).click()
  await expect(page.getByText('Retention is 30 days.')).toBeVisible()
  await page.reload()
  await expect(page.getByText('Retention is 30 days.')).toBeVisible()
  await page.getByRole('button', { name: '确认入库' }).click()
  await page.getByRole('link', { name: '查看新版' }).click()
  await expect(page.getByLabel('文档版本')).toHaveValue(next.id)
  await expect(
    page.getByRole('button', { name: '启动解析', exact: true }),
  ).toBeEnabled()
  expect(new URL(page.url()).pathname).toBe(documentPath)
  superseded = true
  await page.goBack()
  await expect(
    page.getByRole('heading', { name: '该版本已被接替' }),
  ).toBeVisible()
  await expect(
    page.getByRole('link', { name: '查看当前待解析版本' }),
  ).toHaveAttribute('href', documentPath + '?revision=' + newerRevision.id)
})

test('C recovers the original upload receipt after another update and a refresh', async ({
  page,
  api,
}) => {
  const forms: string[] = []
  let pending = 'current-draft'
  let active = 'original-version'
  api.on('GET', resource, (route) =>
    reply(route, {
      document: {
        ...publishedDocument,
        active_revision_id: active,
        ready_revision_id: pending,
      },
      revisions: [],
    }),
  )
  api.on('GET', prefix + '/document-imports/capabilities', (route) =>
    reply(route, {
      file_formats: [],
      max_file_bytes: 10240,
      link_bindings: [],
    }),
  )
  api.on('GET', importPath, (route) =>
    reply(route, { ...replacementStatus, status: 'queued' }),
  )
  api.on('POST', replacementPath, (route) => {
    const body = route.request().postData() ?? ''
    forms.push(body)
    if (forms.length === 1) return reply(route, null, 503, '上传结果暂未确认')
    if (body.includes('name="expected_ready_revision_id"\r\n\r\ncurrent-draft'))
      return reply(
        route,
        { import_id: 'replacement', job_id: 'import-job' },
        202,
      )
    return reply(route, { reason: 'request_key_conflict' }, 409)
  })

  await api.login(uploadPath)
  await page.getByLabel('选择文档').setInputFiles({
    name: 'updated.md',
    mimeType: 'text/markdown',
    buffer: Buffer.from('Archive retention rules.'),
  })
  const submit = page.getByRole('button', { name: '生成分片预览' })
  await submit.click()
  await expect(
    page.getByText('上传结果暂未确认', { exact: true }),
  ).toBeVisible()
  pending = 'another-draft'
  active = 'another-active'
  const updated = page.waitForResponse(
    (response) =>
      new URL(response.url()).pathname === resource && response.ok(),
  )
  await page.getByRole('button', { name: '刷新', exact: true }).click()
  await updated
  const retry = page.getByRole('button', { name: '重试原上传' })
  await expect(retry).toBeEnabled()
  await retry.click()
  await expect(page).toHaveURL(uploadPath + '?import=replacement')
  await expect(page.getByText('等待后台解析')).toBeVisible()
  const requestKey = (body: string) =>
    body.match(/name="request_key"\r\n\r\n([^\r\n]+)/)?.[1]
  expect(forms).toHaveLength(2)
  expect(requestKey(forms[0])).toBeTruthy()
  expect(requestKey(forms[1])).toBe(requestKey(forms[0]))
  expect(forms[1]).toContain(
    'name="expected_active_revision_id"\r\n\r\noriginal-version',
  )
})

test('C an old receipt points to the real pending version and reflects retirement', async ({
  page,
  api,
}) => {
  let retired = false
  api.on('GET', resource, (route) =>
    reply(route, {
      document: retired
        ? {
            ...DOCUMENT,
            retirement_status: 'inactive',
            active_revision_id: null,
            ready_revision_id: null,
          }
        : { ...publishedDocument, ready_revision_id: 'new-draft' },
      revisions: [],
    }),
  )
  api.on('GET', importPath, (route) =>
    reply(route, {
      ...replacementStatus,
      status: 'committed',
      receipt: {
        document_id: DOCUMENT.id,
        revision_id: 'original-version',
        chunk_count: 1,
      },
    }),
  )
  await api.login(uploadPath + '?import=replacement')
  await expect(page.getByRole('heading', { name: '新版已发布' })).toBeVisible()
  await expect(
    page.getByRole('link', { name: '查看当前待解析版本' }),
  ).toHaveAttribute('href', documentPath + '?revision=new-draft')
  retired = true
  await page.getByRole('button', { name: '刷新', exact: true }).click()
  await expect(page.getByRole('heading', { name: '文档已停用' })).toBeVisible()
  await expect(
    page.getByRole('link', { name: '查看历史版本' }),
  ).toHaveAttribute('href', documentPath + '?revision=original-version')
  await expect(
    page.getByRole('link', { name: '查看当前生效版本' }),
  ).toHaveCount(0)
  await expect(
    page.getByRole('link', { name: '查看当前待解析版本' }),
  ).toHaveCount(0)
})

test('C a failed status refresh does not present a stale published state', async ({
  page,
  api,
}) => {
  let failed = false
  let receiptUnavailable = false
  api.on('GET', resource, (route) =>
    failed
      ? reply(route, null, 503)
      : reply(route, { document: publishedDocument, revisions: [] }),
  )
  api.on('GET', importPath, (route) =>
    receiptUnavailable
      ? reply(route, null, 503)
      : reply(route, {
          ...replacementStatus,
          status: 'committed',
          receipt: {
            document_id: DOCUMENT.id,
            revision_id: 'original-version',
            chunk_count: 1,
          },
        }),
  )
  await api.login(uploadPath + '?import=replacement')
  await expect(page.getByRole('heading', { name: '新版已发布' })).toBeVisible()
  failed = true
  await page.getByRole('button', { name: '刷新', exact: true }).click()
  const retry = page.getByRole('button', { name: '重试读取文档状态' })
  await expect(retry).toBeVisible()
  await expect(page.getByRole('heading', { name: '新版已发布' })).toHaveCount(0)
  failed = false
  receiptUnavailable = true
  await retry.click()
  await expect(page.getByRole('heading', { name: '新版已发布' })).toBeVisible()
})

test('C a failed text replacement identifies the file and the required encoding', async ({
  page,
  api,
}) => {
  api.on('GET', resource, (route) =>
    reply(route, { document: publishedDocument, revisions: [] }),
  )
  api.on('GET', importPath, (route) =>
    reply(route, {
      ...replacementStatus,
      status: 'failed',
      failure_reason: 'invalid_text_encoding',
    }),
  )
  await api.login(uploadPath + '?import=replacement')
  await expect(
    page.getByText(
      '文件「updated.md」不是 UTF-8 编码。请另存为 UTF-8 后重新上传。',
    ),
  ).toBeVisible()
  await page.getByRole('button', { name: '重新选择文件' }).click()
  await expect(page.getByLabel('选择文档')).toHaveAccessibleDescription(
    /updated\.md.*UTF-8/,
  )
})

test('C a definite conflict lets the operator reselect the same file with a new request', async ({
  page,
  api,
}) => {
  const forms: string[] = []
  let ready = 'old-draft'
  api.on('GET', resource, (route) =>
    reply(route, {
      document: { ...publishedDocument, ready_revision_id: ready },
      revisions: [],
    }),
  )
  api.on('GET', importPath, (route) =>
    reply(route, { ...replacementStatus, status: 'queued' }),
  )
  api.on('POST', replacementPath, (route) => {
    forms.push(route.request().postData() ?? '')
    if (forms.length === 1) {
      ready = 'new-draft'
      return reply(route, { reason: 'replacement_changed' }, 409)
    }
    return reply(route, { import_id: 'replacement', job_id: 'import-job' }, 202)
  })

  await api.login(uploadPath)
  const file = page.getByLabel('选择文档')
  const source = {
    name: 'updated.md',
    mimeType: 'text/markdown',
    buffer: Buffer.from('Archive retention rules.'),
  }
  const submit = page.getByRole('button', { name: '生成分片预览' })
  await file.setInputFiles(source)
  await submit.click()
  await expect(
    page.getByText('文档的生效或待解析版本已变化，请核对后重新选择文件。'),
  ).toBeVisible()
  await expect(file).toHaveValue('')
  await expect(submit).toBeDisabled()
  await file.setInputFiles(source)
  await expect(submit).toBeEnabled()
  await submit.click()
  await expect(page).toHaveURL(uploadPath + '?import=replacement')
  expect(forms).toHaveLength(2)
  expect(forms[0]).toContain(
    'name="expected_ready_revision_id"\r\n\r\nold-draft',
  )
  expect(forms[1]).toContain(
    'name="expected_ready_revision_id"\r\n\r\nnew-draft',
  )
  const requestKey = (body: string) =>
    body.match(/name="request_key"\r\n\r\n([^\r\n]+)/)?.[1]
  expect(requestKey(forms[0])).toBeTruthy()
  expect(requestKey(forms[1])).toBeTruthy()
  expect(requestKey(forms[1])).not.toBe(requestKey(forms[0]))
})

test('C verifies an accepted upload after the document becomes read-only', async ({
  page,
  api,
}) => {
  let retired = false
  let writes = 0
  let key: string | undefined
  api.on('GET', resource, (route) =>
    reply(route, {
      document: retired
        ? {
            ...DOCUMENT,
            retirement_status: 'inactive',
            ready_revision_id: null,
          }
        : publishedDocument,
      revisions: [],
    }),
  )
  api.on('POST', replacementPath, (route) => {
    writes += 1
    key = route
      .request()
      .postData()
      ?.match(/name="request_key"\r\n\r\n([^\r\n]+)/)?.[1]
    return reply(route, null, 503, '上传结果暂未确认')
  })
  api.on('GET', replacementPath, (route) => {
    expect(key).toBeTruthy()
    expect(new URL(route.request().url()).searchParams.get('request_key')).toBe(
      key,
    )
    return reply(route, { import_id: 'replacement', job_id: 'import-job' })
  })
  api.on('GET', importPath, (route) =>
    reply(route, { ...replacementStatus, status: 'queued' }),
  )
  await api.login(uploadPath)
  await page.getByLabel('选择文档').setInputFiles({
    name: 'updated.md',
    mimeType: 'text/markdown',
    buffer: Buffer.from('Archive retention rules.'),
  })
  await page.getByRole('button', { name: '生成分片预览' }).click()
  await expect(
    page.getByText('上传结果暂未确认', { exact: true }),
  ).toBeVisible()
  await expect(page.getByLabel('选择文档')).toBeDisabled()
  retired = true
  await page.getByRole('button', { name: '刷新', exact: true }).click()
  await expect(page.getByRole('button', { name: '生成分片预览' })).toHaveCount(
    0,
  )
  await page.getByRole('button', { name: '核对上传结果' }).click()
  await expect(page).toHaveURL(uploadPath + '?import=replacement')
  await expect(page.getByText('等待后台解析')).toBeVisible()
  await expect(page.getByRole('button', { name: '取消解析' })).toHaveCount(0)
  expect(writes).toBe(1)
})

test('C keeps the confirmed replacement receipt during a temporary status failure', async ({
  page,
  api,
}) => {
  let committed = false
  let status = 503
  const receipt = {
    document_id: DOCUMENT.id,
    revision_id: 'next-version',
    chunk_count: 1,
  }
  api.on('GET', resource, (route) =>
    reply(route, {
      document: {
        ...publishedDocument,
        ready_revision_id: committed ? receipt.revision_id : null,
      },
      revisions: [],
    }),
  )
  api.on('GET', importPath, (route) =>
    committed && status !== 200
      ? reply(route, null, status, '导入状态暂不可用')
      : reply(route, {
          ...replacementStatus,
          status: 'preview_ready',
          preview_fingerprint: 'f'.repeat(64),
        }),
  )
  api.on('GET', importPath + '/chunks', (route) =>
    reply(route, { items: [], offset: 0, limit: 10, total: 0 }),
  )
  api.on('POST', importPath + '/commit', (route) => {
    committed = true
    return reply(route, receipt)
  })
  await api.login(uploadPath + '?import=replacement')
  await page.getByRole('button', { name: '确认入库' }).click()
  await expect(page.getByText('导入状态暂不可用')).toBeVisible()
  await expect(page.getByRole('link', { name: '查看新版' })).toHaveAttribute(
    'href',
    documentPath + '?revision=' + receipt.revision_id,
  )
  await expect(page.getByRole('button', { name: '重新选择文件' })).toHaveCount(
    0,
  )

  status = 200
  const staleRead = page.waitForResponse(
    (res) => res.ok() && res.url().endsWith(importPath),
  )
  await page.getByRole('button', { name: '刷新导入状态' }).click()
  await staleRead
  await expect(page.getByText('导入状态暂不可用')).toHaveCount(0)
  await expect(page.getByRole('button', { name: '确认入库' })).toHaveCount(0)
  await expect(page.getByRole('link', { name: '查看新版' })).toBeVisible()

  status = 429
  const rateLimit = page.waitForResponse(
    (res) => res.status() === 429 && res.url().endsWith(importPath),
  )
  await page.getByRole('button', { name: '刷新', exact: true }).click()
  await rateLimit
  await expect(page.getByText('导入状态暂不可用')).toBeVisible()
  await expect(page.getByRole('link', { name: '查看新版' })).toBeVisible()

  status = 404
  await page.getByRole('button', { name: '刷新导入状态' }).click()
  await expect(page.getByText('无法读取当前知识库的导入记录')).toBeVisible()
  await expect(page.getByRole('link', { name: '查看新版' })).toHaveCount(0)
})
