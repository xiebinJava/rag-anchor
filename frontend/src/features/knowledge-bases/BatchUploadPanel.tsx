import {
  useCallback,
  useEffect,
  useLayoutEffect,
  useRef,
  useState,
} from 'react'
import { ApiError } from '@/lib/api/client'
import {
  Button,
  ButtonLink,
  DataTable,
  InlineNotice,
  Input,
  Modal,
  Pagination,
  SurfaceCard,
} from '@/components/ui'
import {
  cancelDocumentImport,
  commitDocumentImport,
  commitPreview,
  createFileImport,
  createPreview,
  getImportCapabilities,
  downloadImportPdf,
  getImportStatus,
  type DocumentImportStatus,
  type Preview,
} from './api'
import {
  ImportChunks,
  ImportOcrDetails,
  importErrorMessage,
  importFailureMessage,
} from './AsyncImportPanel'
import { SearchablePdfDownload } from './SearchablePdfDownload'
import { useKnowledgeBaseDetail } from './KnowledgeBaseDetailLayout'
import {
  isUncertainWrite,
  previewFailure,
  previewFailureMessage,
  validationFieldErrors,
} from './requestErrors'
import { formatFileLimit, textFormats, uploadExtension } from './uploadFiles'
import { usePolling, useResource } from './useResource'
import styles from './KnowledgeBaseDetail.module.css'

const maxFiles = 10
const previewPageSize = 10

type BinaryDraft = {
  type: 'import'
  data: DocumentImportStatus
  fingerprint: string
}
type Draft = { type: 'text'; data: Preview } | BinaryDraft
type Operation = 'prepare' | 'commit' | 'cancel'

type Outcome =
  | { state: 'selected' | 'uploading' | 'committing' | 'cancelling' }
  | { state: 'invalid' | 'unconfirmed'; message: string }
  | { state: 'failed'; message: string; newKey?: boolean }
  | {
      state: 'tracking'
      importId: string
      label: string
      canCancel?: boolean
      confirmation?: BinaryDraft
    }
  | {
      state: 'paused'
      importId: string
      message: string
      confirmation?: BinaryDraft
    }
  | { state: 'ready'; draft: Draft; message?: string }
  | { state: 'saved'; documentId: string }

type UploadEntry = {
  id: string
  file: File
  requestKey: string
  outcome: Outcome
}

function expired(outcome: Outcome, now = Date.now()) {
  return (
    outcome.state === 'ready' &&
    !(Date.parse(outcome.draft.data.expires_at) > now)
  )
}

function checkedImportOutcome(item: DocumentImportStatus): Outcome {
  switch (item.status) {
    case 'queued':
      return {
        state: 'tracking',
        importId: item.import_id,
        label: '等待后台解析',
        canCancel: true,
      }
    case 'parsing':
      return {
        state: 'tracking',
        importId: item.import_id,
        canCancel: true,
        label:
          item.processing_phase === 'ocr' ? '正在识别扫描页' : '正在后台解析',
      }
    case 'cancel_requested':
      return { state: 'tracking', importId: item.import_id, label: '正在取消' }
    case 'preview_ready':
      if (!item.preview_fingerprint)
        throw new Error('Missing preview fingerprint')
      return {
        state: 'ready',
        draft: {
          type: 'import',
          data: item,
          fingerprint: item.preview_fingerprint,
        },
      }
    case 'committed':
      if (!item.receipt?.document_id) throw new Error('Missing import receipt')
      return { state: 'saved', documentId: item.receipt.document_id }
    default:
      return {
        state: 'failed',
        message: importFailureMessage(item.failure_reason || item.status),
        newKey: true,
      }
  }
}

export function BatchUploadPanel() {
  const { kb, base, canWrite, refreshAll, refreshVersion } =
    useKnowledgeBaseDetail()
  const [rows, setRows] = useState<UploadEntry[]>([])
  const [fileError, setFileError] = useState('')
  const [working, setWorking] = useState<Operation | null>(null)
  const [paused, setPaused] = useState(false)
  const [view, setView] = useState<Draft | null>(null)
  const [, setClock] = useState(0)
  const request = useRef<AbortController | null>(null)
  useEffect(() => () => request.current?.abort(), [])

  const load = useCallback(
    (signal: AbortSignal) => getImportCapabilities(kb.id, signal),
    [kb.id],
  )
  const capabilities = useResource(
    'batch-upload:' + kb.id,
    load,
    refreshVersion,
  )
  const readyForWrite =
    canWrite &&
    capabilities.current &&
    !capabilities.error &&
    !capabilities.loading &&
    capabilities.data !== null
  const writable = useRef(readyForWrite)
  useLayoutEffect(() => {
    writable.current = readyForWrite
  }, [readyForWrite])
  const maxBytes = capabilities.data?.max_file_bytes
  const formats = [...textFormats, ...(capabilities.data?.file_formats ?? [])]
  const limit =
    maxBytes === undefined
      ? ''
      : '单个文件最大 ' + formatFileLimit(maxBytes) + '。'
  const ready = rows.filter(
    ({ outcome }) => outcome.state === 'ready' && !expired(outcome),
  )
  const selected = rows.filter(({ outcome }) => outcome.state === 'selected')
  const nextExpiry = Math.min(
    ...ready.map(({ outcome }) =>
      outcome.state === 'ready'
        ? Date.parse(outcome.draft.data.expires_at)
        : Infinity,
    ),
  )
  useEffect(() => {
    if (!Number.isFinite(nextExpiry)) return
    const timer = window.setTimeout(
      () => setClock((value) => value + 1),
      Math.min(Math.max(0, nextExpiry - Date.now()), 2_147_483_647),
    )
    return () => window.clearTimeout(timer)
  }, [nextExpiry])

  const update = useCallback(
    (id: string, outcome: Outcome, requestKey?: string) => {
      setRows((previous) =>
        previous.map((row) =>
          row.id !== id
            ? row
            : { ...row, requestKey: requestKey ?? row.requestKey, outcome },
        ),
      )
    },
    [],
  )

  const updateFromProbe = useCallback(
    (id: string, importId: string, outcome: Outcome) => {
      setRows((previous) =>
        previous.map((row) =>
          row.id === id &&
          row.outcome.state === 'tracking' &&
          row.outcome.importId === importId
            ? { ...row, outcome }
            : row,
        ),
      )
    },
    [],
  )

  function choose(files: File[]) {
    if (!files.length || !readyForWrite) return
    if (files.length > maxFiles) {
      setFileError('一次最多选择 ' + maxFiles + ' 份文件，请重新选择。')
      return
    }
    setFileError('')
    setPaused(false)
    setRows(
      files.map((file): UploadEntry => {
        const extension = uploadExtension(file)
        const issue =
          !extension || !formats.includes(extension)
            ? '不支持此文件格式。'
            : file.size === 0
              ? '文件为空。'
              : maxBytes !== undefined && file.size > maxBytes
                ? '文件超过大小限制。' + limit
                : ''
        const id = crypto.randomUUID()
        return {
          id,
          file,
          requestKey: id,
          outcome: issue
            ? { state: 'invalid', message: issue }
            : { state: 'selected' },
        }
      }),
    )
  }

  async function prepare(row: UploadEntry, signal: AbortSignal) {
    const key =
      (row.outcome.state === 'failed' && row.outcome.newKey) ||
      (row.outcome.state === 'ready' && row.outcome.draft.type === 'import')
        ? crypto.randomUUID()
        : row.requestKey
    update(row.id, { state: 'uploading' }, key)
    try {
      const extension = uploadExtension(row.file)
      const outcome: Outcome =
        extension && textFormats.includes(extension)
          ? await createPreview(kb.id, row.file, signal).then((data) => {
              if (data.knowledge_base_id !== kb.id)
                throw new Error('Invalid upload preview scope')
              return { state: 'ready', draft: { type: 'text', data } }
            })
          : await createFileImport(kb.id, key, row.file, signal).then(
              (accepted) => ({
                state: 'tracking',
                importId: accepted.import_id,
                label: '等待后台解析',
              }),
            )
      if (!signal.aborted) update(row.id, outcome)
    } catch (failure) {
      if (!signal.aborted)
        update(row.id, {
          state: 'failed',
          message:
            validationFieldErrors(failure).file || importErrorMessage(failure),
        })
    }
  }

  async function commit(row: UploadEntry, signal: AbortSignal) {
    const confirmation =
      row.outcome.state === 'paused' ? row.outcome.confirmation : undefined
    const draft =
      row.outcome.state === 'ready' && !expired(row.outcome)
        ? row.outcome.draft
        : confirmation
    if (!draft) return
    update(row.id, { state: 'committing' })
    try {
      let documentId: string
      if (draft.type === 'text') {
        const data = await commitPreview(draft.data, draft.data.title, signal)
        if (data.knowledge_base_id !== kb.id)
          throw new Error('Invalid upload receipt scope')
        documentId = data.document_id
      } else {
        const data = await commitDocumentImport(
          draft.data.import_id,
          draft.fingerprint,
          signal,
        )
        documentId = data.document_id
      }
      if (!documentId) throw new Error('Missing uploaded document ID')
      if (!signal.aborted) update(row.id, { state: 'saved', documentId })
    } catch (failure) {
      if (signal.aborted) return
      if (draft.type === 'import') {
        if (
          failure instanceof ApiError &&
          failure.status === 409 &&
          failure.reason === 'import_expired'
        ) {
          update(row.id, {
            state: 'failed',
            message: importErrorMessage(failure),
            newKey: true,
          })
        } else if (confirmation || isUncertainWrite(failure)) {
          update(row.id, pendingConfirmation(draft))
        } else {
          update(row.id, {
            state: 'paused',
            importId: draft.data.import_id,
            message: importErrorMessage(failure) + ' 请核对状态。',
          })
        }
        return
      }
      const conflict = previewFailure(failure)
      if (isUncertainWrite(failure) || conflict === 'consumed') {
        update(row.id, {
          state: 'unconfirmed',
          message: '入库结果尚未确认，请先查看文档列表，避免重复上传。',
        })
      } else if (
        conflict === 'library_inactive' ||
        conflict === 'library_missing'
      ) {
        update(row.id, {
          state: 'ready',
          draft,
          message: previewFailureMessage(conflict),
        })
      } else {
        update(row.id, {
          state: 'failed',
          message:
            previewFailureMessage(conflict) || importErrorMessage(failure),
        })
      }
    }
  }

  async function cancel(row: UploadEntry, signal: AbortSignal) {
    if (row.outcome.state !== 'tracking' || !row.outcome.canCancel) return
    const { importId } = row.outcome
    update(row.id, { state: 'cancelling' })
    try {
      const result = await cancelDocumentImport(importId, signal)
      if (signal.aborted) return
      update(
        row.id,
        result.status === 'cancelled'
          ? {
              state: 'failed',
              message: importFailureMessage('cancelled'),
              newKey: true,
            }
          : { state: 'tracking', importId, label: '正在取消' },
      )
    } catch (failure) {
      if (!signal.aborted)
        update(row.id, {
          state: 'paused',
          importId,
          message: isUncertainWrite(failure)
            ? '取消结果尚未确认，请核对状态。'
            : importErrorMessage(failure) + ' 请核对状态。',
        })
    }
  }

  async function run(operation: Operation, entries: UploadEntry[]) {
    if (!writable.current || request.current || !entries.length) return
    const controller = new AbortController()
    request.current = controller
    setWorking(operation)
    setPaused(false)
    try {
      for (const row of entries) {
        if (controller.signal.aborted) return
        if (!writable.current) {
          setPaused(true)
          return
        }
        if (operation === 'prepare') await prepare(row, controller.signal)
        else if (operation === 'commit') await commit(row, controller.signal)
        else await cancel(row, controller.signal)
      }
      if (operation === 'commit' && !controller.signal.aborted) refreshAll()
    } finally {
      request.current = null
      if (!controller.signal.aborted) setWorking(null)
    }
  }

  function status(outcome: Outcome) {
    switch (outcome.state) {
      case 'selected':
        return '待检查'
      case 'uploading':
        return '正在上传'
      case 'committing':
        return '正在入库'
      case 'cancelling':
        return '正在提交取消请求'
      case 'saved':
        return '已入库，待启动解析'
      case 'tracking':
        return outcome.label
      case 'ready': {
        if (expired(outcome)) return '预览已过期'
        const unread =
          outcome.draft.type === 'import'
            ? outcome.draft.data.pdf_ocr?.unread_pages
            : undefined
        return [
          '预览就绪',
          (outcome.draft.data.chunk_count ?? 0) + ' 个分片',
          unread?.length ? '未识别页码为第 ' + unread.join('、') + ' 页' : '',
          outcome.message,
        ]
          .filter(Boolean)
          .join(' · ')
      }
      default:
        return outcome.message
    }
  }

  function rowActions(row: UploadEntry) {
    const { outcome } = row
    const disabled = Boolean(working) || !readyForWrite
    if (outcome.state === 'saved')
      return (
        <ButtonLink
          to={base + '/documents/' + encodeURIComponent(outcome.documentId)}
        >
          查看文档
        </ButtonLink>
      )
    if (outcome.state === 'unconfirmed')
      return <ButtonLink to={base + '/documents'}>查看文档列表</ButtonLink>
    if (outcome.state === 'tracking' && outcome.canCancel)
      return (
        <Button disabled={disabled} onClick={() => void run('cancel', [row])}>
          取消解析
        </Button>
      )
    if (outcome.state === 'paused')
      return (
        <div className={styles.actions}>
          <Button
            disabled={Boolean(working)}
            onClick={() =>
              update(row.id, {
                state: 'tracking',
                importId: outcome.importId,
                label: '正在核对状态',
                confirmation: outcome.confirmation,
              })
            }
          >
            核对状态
          </Button>
          {outcome.confirmation && (
            <Button
              disabled={disabled}
              onClick={() => void run('commit', [row])}
            >
              确认原入库
            </Button>
          )}
        </div>
      )
    if (outcome.state === 'failed' || expired(outcome))
      return (
        <Button disabled={disabled} onClick={() => void run('prepare', [row])}>
          重新检查
        </Button>
      )
    if (outcome.state === 'ready')
      return (
        <Button
          disabled={Boolean(working)}
          onClick={() => setView(outcome.draft)}
        >
          查看预览
        </Button>
      )
    return null
  }

  return (
    <section className={styles.content} aria-label="批量上传">
      <div className={styles.sectionHeading}>
        <div>
          <h2>批量上传</h2>
          <p>检查每份文件的分片，再确认入库。</p>
        </div>
        <ButtonLink to={base + '/upload'}>单文件上传</ButtonLink>
      </div>
      {capabilities.error && (
        <InlineNotice tone="danger">
          上传能力暂时无法读取。
          <Button onClick={capabilities.reload}>重新读取</Button>
        </InlineNotice>
      )}
      {paused && (
        <InlineNotice>
          批量操作已暂停，刷新知识库后可继续处理剩余文件。
        </InlineNotice>
      )}
      <SurfaceCard>
        <div className={styles.content}>
          <Input
            label="选择文件"
            type="file"
            multiple
            accept={formats.map((format) => '.' + format).join(',')}
            hint={'每批最多 ' + maxFiles + ' 份文件。' + limit}
            disabled={!readyForWrite || Boolean(working)}
            error={fileError}
            onChange={(event) => {
              choose(Array.from(event.target.files ?? []))
              event.currentTarget.value = ''
            }}
          />
          {rows.length > 0 && (
            <>
              <div className={styles.actions}>
                <Button
                  loading={working === 'prepare'}
                  disabled={
                    !readyForWrite || Boolean(working) || !selected.length
                  }
                  onClick={() => void run('prepare', selected)}
                >
                  检查文件
                </Button>
                <Button
                  variant="primary"
                  loading={working === 'commit'}
                  disabled={!readyForWrite || Boolean(working) || !ready.length}
                  onClick={() => void run('commit', ready)}
                >
                  确认入库（{ready.length}）
                </Button>
                <ButtonLink to={base + '/documents'}>前往文档列表</ButtonLink>
              </div>
              <DataTable
                caption="批量上传结果"
                items={rows}
                rowKey={(row) => row.id}
                columns={[
                  {
                    key: 'file',
                    label: '文件',
                    render: (row) => (
                      <span className={styles.breakWord}>{row.file.name}</span>
                    ),
                  },
                  {
                    key: 'status',
                    label: '状态',
                    render: (row) => status(row.outcome),
                  },
                  {
                    key: 'actions',
                    label: '操作',
                    className: 'ui-table__nowrap',
                    render: rowActions,
                  },
                ]}
              />
              <p className={styles.muted}>
                已入库{' '}
                {rows.filter(({ outcome }) => outcome.state === 'saved').length}{' '}
                / {rows.length}{' '}
                份。离开页面后可在文档列表查看已入库的文档。重新选择文件会开始新的批次。
              </p>
            </>
          )}
        </div>
      </SurfaceCard>
      {rows.map(
        (row) =>
          row.outcome.state === 'tracking' && (
            <ImportProbe
              key={row.id}
              id={row.id}
              importId={row.outcome.importId}
              confirmation={row.outcome.confirmation}
              onResult={updateFromProbe}
            />
          ),
      )}
      {view && <PreviewDialog draft={view} onClose={() => setView(null)} />}
    </section>
  )
}

function pendingConfirmation(draft: BinaryDraft): Outcome {
  return {
    state: 'paused',
    importId: draft.data.import_id,
    confirmation: draft,
    message: '入库结果尚未确认。可以核对状态或确认原入库请求。',
  }
}

function ImportProbe({
  id,
  importId,
  confirmation,
  onResult,
}: {
  id: string
  importId: string
  confirmation?: BinaryDraft
  onResult: (id: string, importId: string, outcome: Outcome) => void
}) {
  const { kb, refreshVersion, refreshAll } = useKnowledgeBaseDetail()
  const load = useCallback(
    async (signal: AbortSignal) => {
      const item = await getImportStatus(importId, signal)
      if (
        item.knowledge_base_id !== kb.id ||
        item.import_id !== importId ||
        item.input_type === 'link'
      )
        throw new Error('Invalid file import scope')
      return checkedImportOutcome(item)
    },
    [importId, kb.id],
  )
  const resource = useResource(importId, load, refreshVersion)
  usePolling(
    resource,
    !resource.loading && resource.data?.state === 'tracking' && !resource.error,
  )
  useEffect(() => {
    if (!resource.current || resource.loading) return
    const outcome = resource.error ? null : resource.data
    if (outcome?.state === 'saved') {
      onResult(id, importId, outcome)
      refreshAll()
    } else if (confirmation) {
      // A status read can race an outstanding commit. Keep the same identity
      // until a receipt or the locked commit endpoint resolves it.
      onResult(id, importId, pendingConfirmation(confirmation))
    } else if (
      resource.error instanceof ApiError &&
      resource.error.status === 404
    ) {
      onResult(id, importId, {
        state: 'failed',
        message: '导入预览已不可用，请重新检查。',
        newKey: true,
      })
    } else if (resource.error) {
      onResult(id, importId, {
        state: 'paused',
        importId,
        message: '状态读取失败，已暂停更新。',
      })
    } else if (outcome) {
      onResult(id, importId, outcome)
    }
  }, [
    resource.current,
    resource.data,
    resource.error,
    resource.loading,
    id,
    importId,
    confirmation,
    onResult,
    refreshAll,
  ])
  return null
}

function PreviewDialog({
  draft,
  onClose,
}: {
  draft: Draft
  onClose: () => void
}) {
  return (
    <Modal
      open
      title="分片预览"
      onClose={onClose}
      footer={<Button onClick={onClose}>关闭</Button>}
    >
      <div className={styles.content}>
        <p className={styles.breakWord}>
          {draft.data.title} · {draft.data.chunk_count ?? 0} 个分片
        </p>
        {draft.data.warnings?.map((warning, i) => (
          <InlineNotice key={i}>{warning}</InlineNotice>
        ))}
        {draft.type === 'import' ? (
          <>
            <ImportOcrDetails ocr={draft.data.pdf_ocr} />
            {draft.data.has_searchable_pdf && (
              <SearchablePdfDownload
                load={(signal) =>
                  downloadImportPdf(draft.data.import_id, signal)
                }
              />
            )}
            <ImportChunks importId={draft.data.import_id} />
          </>
        ) : (
          <TextPreviewChunks preview={draft.data} />
        )}
      </div>
    </Modal>
  )
}

function TextPreviewChunks({ preview }: { preview: Preview }) {
  const [offset, setOffset] = useState(0)
  return (
    <>
      {preview.chunks.slice(offset, offset + previewPageSize).map((chunk) => (
        <SurfaceCard key={chunk.position}>
          <div className={styles.chunkHeading}>
            <h3>分片 {chunk.position + 1}</h3>
            <span className="ui-number">{chunk.token_count} tokens</span>
          </div>
          {chunk.heading_path.length > 0 && (
            <p className={styles.muted}>{chunk.heading_path.join(' / ')}</p>
          )}
          <pre className={styles.chunkText}>{chunk.content}</pre>
        </SurfaceCard>
      ))}
      {preview.chunks.length > previewPageSize && (
        <Pagination
          offset={offset}
          limit={previewPageSize}
          total={preview.chunks.length}
          onChange={setOffset}
        />
      )}
    </>
  )
}
