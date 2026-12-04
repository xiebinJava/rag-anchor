import { useCallback, useEffect, useRef, useState } from 'react'
import {
  Button,
  ButtonLink,
  FeedbackState,
  InlineNotice,
  Pagination,
  SurfaceCard,
} from '@/components/ui'
import { ApiError } from '@/lib/api/client'
import {
  cancelDocumentImport,
  commitDocumentImport,
  downloadImportPdf,
  getDocument,
  getImportChunks,
  getImportStatus,
  type DocumentImportStatus,
} from './api'
import { useKnowledgeBaseDetail } from './KnowledgeBaseDetailLayout'
import { formatDate, formatSourceLocation, safeHttpUrl } from './presentation'
import { errorMessage, isUncertainWrite } from './requestErrors'
import { SearchablePdfDownload } from './SearchablePdfDownload'
import { usePolling, useResource } from './useResource'
import styles from './KnowledgeBaseDetail.module.css'

const running = new Set(['queued', 'parsing', 'cancel_requested'])
const invalidTextEncoding = '不是 UTF-8 编码。请另存为 UTF-8 后重新上传。'
const importMessages: Record<string, string> = {
  queued: '等待后台解析',
  parsing: '正在后台解析',
  cancel_requested: '已请求取消，等待任务停止',
  cancelled: '导入已取消',
  expired: '预览已过期，请重新上传文件。',
  invalid_document: '文件结构无效或内容损坏。',
  invalid_text_encoding: '文件' + invalidTextEncoding,
  empty_document: '文件中没有可索引的文字。',
  encrypted_document: '文件已加密，请上传解密后的版本。',
  ocr_required: 'PDF 需要 OCR，请上传带文字层的版本。',
  ocr_signed_pdf: '检测到 PDF 数字签名。请上传未签名的扫描件或带文字层的版本。',
  ocr_no_text: '扫描页中未识别到可用文字。请检查扫描清晰度后重新上传。',
  ocr_timeout: '扫描识别时间超过限制，请分拆 PDF 后重试。',
  ocr_input_too_large: '原始 PDF 超过识别服务的大小限制，请分拆 PDF 后重试。',
  ocr_output_too_large: '文字版 PDF 超过大小限制，请分拆 PDF 后重试。',
  ocr_unavailable: '扫描识别服务暂不可用，请稍后重新上传。',
  ocr_failed: '无法生成可用的文字版 PDF，请检查文件后重新上传。',
  parse_limit: '文件超过解析的资源限制。',
  processing_failed: '解析失败，请重新上传文件。',
  preview_stale: '预览已变化，请刷新后重新确认。',
  replacement_changed: '文档的生效或待解析版本已变化，请核对后重新选择文件。',
  replacement_unavailable: '当前文档无法上传新版，请返回文档查看状态。',
  replacement_pending: '已有其他待发布版本，请先到文档详情处理。',
  import_not_ready: '当前导入状态无法完成此操作。',
  import_expired: '预览已过期，请重新上传文件。',
  file_too_large: '文件超过大小限制。',
  import_disabled: '当前知识库尚未启用此导入方式。',
  import_workers_unavailable: '后台导入服务暂未就绪，请稍后重试。',
  request_key_conflict: '导入内容已变化，请重新选择导入内容。',
  source_access_revoked: '来源文档的访问权限已撤销。',
  source_out_of_scope: '此链接不属于已授权的知识空间。',
  source_unavailable: '云文档暂时无法读取，请稍后重试。',
  source_changed: '来源内容已更新，请重新生成分片预览。',
  source_revision_purged: '此文档版本已被删除，无法恢复。',
}

export function importFailureMessage(reason: string | null | undefined) {
  return (
    importMessages[reason ?? 'processing_failed'] ??
    importMessages.processing_failed
  )
}

export function importErrorMessage(error: unknown): string {
  return error instanceof ApiError && error.reason
    ? (importMessages[error.reason] ?? errorMessage(error))
    : errorMessage(error)
}

function isTransientStatusError(error: unknown) {
  return (
    isUncertainWrite(error) ||
    (error instanceof ApiError && error.status === 429)
  )
}

export function AsyncImportPanel({
  importId,
  replacementDocumentId,
  writeAllowed = true,
  startOver,
}: {
  importId: string
  replacementDocumentId?: string
  writeAllowed?: boolean
  startOver: (mode: 'file' | 'link', fileError?: string) => void
}) {
  const { kb, canWrite, refreshAll, refreshVersion } = useKnowledgeBaseDetail()
  const [pending, setPending] = useState<'commit' | 'cancel' | null>(null)
  const [error, setError] = useState('')
  const [confirmed, setConfirmed] = useState<DocumentImportStatus | null>(null)
  const [replacementBlocked, setReplacementBlocked] = useState(false)
  const [sourceFailure, setSourceFailure] = useState<ApiError | null>(null)
  const recoverableFailure = useRef<ApiError | null>(null)
  const action = useRef<AbortController | null>(null)
  const load = useCallback(
    async (signal: AbortSignal) => {
      const recovery = recoverableFailure.current
      let status: DocumentImportStatus
      try {
        status = await getImportStatus(importId, signal)
      } catch (failure) {
        if (!signal.aborted && !isTransientStatusError(failure))
          setConfirmed(null)
        throw failure
      }
      if (
        recovery &&
        recovery === recoverableFailure.current &&
        !signal.aborted &&
        status.status === 'preview_ready' &&
        status.knowledge_base_id === kb.id
      ) {
        recoverableFailure.current = null
        setSourceFailure((current) => (current === recovery ? null : current))
      }
      return status
    },
    [importId, kb.id],
  )
  const resource = useResource(
    `import:${kb.id}:${importId}`,
    load,
    refreshVersion,
    replacementDocumentId ? isTransientStatusError : false,
  )
  const serverItem =
    resource.data?.knowledge_base_id === kb.id &&
    resource.data.import_id === importId &&
    resource.data.replacement?.document_id === replacementDocumentId
      ? resource.data
      : null
  // A status read started before confirmation can still report the old preview.
  const item =
    confirmed &&
    (!resource.error || isTransientStatusError(resource.error)) &&
    (serverItem?.status === 'preview_ready' || !resource.data)
      ? confirmed
      : serverItem
  const state = item?.status
  const encodingFailed =
    item?.status === 'failed' && item.failure_reason === 'invalid_text_encoding'
  const failureMessage =
    encodingFailed && item.filename
      ? '文件「' + item.filename + '」' + invalidTextEncoding
      : importFailureMessage(item?.failure_reason)
  const inputType = item?.input_type ?? (item?.source_url ? 'link' : 'file')
  const sourceUrl = item?.source_url ? safeHttpUrl(item.source_url) : null
  const startOverLabel = inputType === 'link' ? '重新导入链接' : '重新选择文件'
  const reset = () =>
    startOver(inputType, encodingFailed ? failureMessage : undefined)
  const poll = Boolean(
    state && running.has(state) && !resource.loading && !resource.error,
  )
  usePolling(resource, poll)

  const accessBlocked = Boolean(sourceFailure)
  const showPreview =
    state === 'preview_ready' &&
    !resource.error &&
    !accessBlocked &&
    (inputType !== 'link' || !resource.loading)

  useEffect(() => () => action.current?.abort(), [])
  const expiresAt = item?.expires_at
  useEffect(() => {
    if (state !== 'preview_ready' || !expiresAt) return
    const wait = Date.parse(expiresAt) - Date.now()
    const timer = window.setTimeout(resource.reload, Math.max(0, wait))
    return () => window.clearTimeout(timer)
  }, [expiresAt, resource.reload, state])

  async function submit(kind: 'commit' | 'cancel') {
    if (action.current || !item || resource.error) return
    if (kind === 'cancel' && !canCancel) return
    const fingerprint = item.preview_fingerprint
    if (
      kind === 'commit' &&
      (!canWrite ||
        !writeAllowed ||
        replacementBlocked ||
        !fingerprint ||
        !showPreview ||
        resource.loading ||
        Date.parse(item.expires_at) <= Date.now())
    )
      return
    const controller = new AbortController()
    action.current = controller
    setPending(kind)
    setError('')
    try {
      if (kind === 'commit' && fingerprint) {
        const accepted = await commitDocumentImport(
          importId,
          fingerprint,
          controller.signal,
        )
        if (!controller.signal.aborted) {
          if (
            replacementDocumentId &&
            accepted.document_id === replacementDocumentId
          )
            setConfirmed({ ...item, status: 'committed', receipt: accepted })
          refreshAll()
        }
      } else {
        await cancelDocumentImport(importId, controller.signal)
      }
    } catch (cause) {
      if (!controller.signal.aborted) {
        if (
          kind === 'commit' &&
          cause instanceof ApiError &&
          cause.reason?.startsWith('source_')
        ) {
          recoverableFailure.current =
            cause.reason === 'source_unavailable' ? cause : null
          setSourceFailure(cause)
        } else {
          if (
            cause instanceof ApiError &&
            cause.reason?.startsWith('replacement_')
          )
            setReplacementBlocked(true)
          setError(
            isUncertainWrite(cause)
              ? '操作结果待确认，正在刷新导入状态。'
              : importErrorMessage(cause),
          )
        }
      }
    } finally {
      action.current = null
      if (!controller.signal.aborted) {
        setPending(null)
        resource.reload()
      }
    }
  }
  const receipt =
    state === 'committed' &&
    (!replacementDocumentId ||
      item?.receipt?.document_id === replacementDocumentId)
      ? item?.receipt
      : null
  const actionMessage =
    error || (sourceFailure ? importErrorMessage(sourceFailure) : '')
  const canManageImport = !replacementDocumentId || (canWrite && writeAllowed)
  const canCancel = Boolean(
    state &&
      ['queued', 'parsing', 'preview_ready'].includes(state) &&
      canManageImport,
  )
  const accessError =
    resource.error instanceof ApiError &&
    resource.error.reason?.startsWith('source_')
  const terminal = Boolean(
    state && ['expired', 'failed', 'cancelled'].includes(state),
  )
  return (
    <section className={styles.content}>
      <div className={styles.sectionHeading}>
        <h2>
          {replacementDocumentId
            ? '上传新版'
            : inputType === 'link'
              ? '导入云文档'
              : '上传文档'}
        </h2>
      </div>
      {actionMessage && !receipt && !resource.error && (
        <InlineNotice tone="danger">{actionMessage}</InlineNotice>
      )}
      {resource.error && (
        <InlineNotice
          tone="danger"
          action={
            <Button
              onClick={() => {
                setError('')
                resource.reload()
              }}
            >
              刷新导入状态
            </Button>
          }
        >
          {importErrorMessage(resource.error)}
        </InlineNotice>
      )}
      {!item && (
        <FeedbackState
          kind={resource.error || resource.data ? 'error' : 'loading'}
          title={
            resource.error || resource.data
              ? '无法读取当前知识库的导入记录'
              : '正在读取导入状态…'
          }
          action={
            canManageImport ? (
              <Button
                onClick={() => startOver(accessError ? 'link' : inputType)}
              >
                {accessError ? '重新导入链接' : startOverLabel}
              </Button>
            ) : undefined
          }
        />
      )}
      {item && !receipt && (
        <SurfaceCard>
          <div className={styles.content}>
            <h3>{item.title}</h3>
            {showPreview ? (
              <>
                <dl className={styles.previewStats}>
                  <div>
                    <dt>{inputType === 'link' ? '来源' : '文件'}</dt>
                    <dd>
                      {sourceUrl ? (
                        <a
                          className="ui-text-link"
                          href={sourceUrl}
                          target="_blank"
                          rel="noopener noreferrer"
                        >
                          打开来源
                        </a>
                      ) : (
                        item.filename
                      )}
                    </dd>
                  </div>
                  <div>
                    <dt>分片数</dt>
                    <dd>{item.chunk_count ?? '—'}</dd>
                  </div>
                  <div>
                    <dt>Token 数</dt>
                    <dd>{item.token_count ?? '—'}</dd>
                  </div>
                </dl>
                <p className={styles.muted}>
                  预览有效期至 {formatDate(item.expires_at)}
                </p>
                {replacementDocumentId && (
                  <p className={styles.muted}>
                    {item.replacement?.ready_revision_id &&
                      '确认入库后，本次上传会接替当前待解析版本。'}
                    发布成功前，当前生效版本继续用于问答。
                  </p>
                )}
                <ImportOcrDetails ocr={item.pdf_ocr} />
                {(item.warnings ?? []).map((warning, index) => (
                  <InlineNotice key={index}>{warning}</InlineNotice>
                ))}
              </>
            ) : state !== 'preview_ready' ? (
              <p role="status">
                {state === 'failed'
                  ? failureMessage
                  : state === 'parsing' && item.processing_phase === 'ocr'
                    ? '正在识别文字'
                    : (importMessages[state ?? ''] ?? '正在读取导入状态')}
              </p>
            ) : null}
            <div className={styles.actions}>
              {showPreview && item.has_searchable_pdf && (
                <SearchablePdfDownload
                  key={importId}
                  load={(signal) => downloadImportPdf(importId, signal)}
                  disabled={
                    !canWrite ||
                    Boolean(pending) ||
                    Date.parse(item.expires_at) <= Date.now()
                  }
                />
              )}
              {canCancel && (
                <Button
                  loading={pending === 'cancel'}
                  disabled={Boolean(pending) || Boolean(resource.error)}
                  onClick={() => void submit('cancel')}
                >
                  {state === 'preview_ready' ? '丢弃预览' : '取消解析'}
                </Button>
              )}
              {showPreview && (
                <Button
                  variant="primary"
                  loading={pending === 'commit'}
                  disabled={
                    !canWrite ||
                    !writeAllowed ||
                    replacementBlocked ||
                    Boolean(pending) ||
                    resource.loading ||
                    Boolean(resource.error)
                  }
                  onClick={() => void submit('commit')}
                >
                  确认入库
                </Button>
              )}
              {canManageImport &&
                (terminal || accessBlocked || replacementBlocked) && (
                  <Button onClick={reset}>{startOverLabel}</Button>
                )}
            </div>
          </div>
        </SurfaceCard>
      )}
      {receipt && item && <ImportComplete item={item} receipt={receipt} />}
      {showPreview && <ImportChunks importId={importId} />}
    </section>
  )
}

export function ImportOcrDetails({
  ocr,
}: {
  ocr: DocumentImportStatus['pdf_ocr']
}) {
  if (!ocr) return null
  return (
    <>
      <p className={styles.muted}>
        已识别 {ocr.recognized_pages.length} / {ocr.candidate_pages.length}{' '}
        个扫描页。
      </p>
      {ocr.unread_pages.length > 0 && (
        <InlineNotice>
          未识别页码为第 {ocr.unread_pages.join('、')} 页。
        </InlineNotice>
      )}
    </>
  )
}

export function ImportChunks({ importId }: { importId: string }) {
  const [offset, setOffset] = useState(0)
  const load = useCallback(
    (signal: AbortSignal) => getImportChunks(importId, offset, signal),
    [importId, offset],
  )
  const { refreshVersion } = useKnowledgeBaseDetail()
  const chunks = useResource(
    `import:${importId}:${offset}`,
    load,
    refreshVersion,
    false,
  )
  if (chunks.error || !chunks.data)
    return (
      <FeedbackState
        kind={chunks.error ? 'error' : 'loading'}
        title={
          chunks.error ? importErrorMessage(chunks.error) : '正在加载分片…'
        }
        action={
          chunks.error ? (
            <Button onClick={chunks.reload}>重试</Button>
          ) : undefined
        }
      />
    )
  return (
    <>
      {chunks.data.items.map((chunk) => (
        <SurfaceCard key={chunk.position}>
          <div className={styles.chunkHeading}>
            <h3>分片 {chunk.position + 1}</h3>
            <span className="ui-number">{chunk.token_count} tokens</span>
          </div>
          <p className={styles.muted}>
            {formatSourceLocation(chunk.source_location)}
          </p>
          <pre
            className={styles.chunkText}
            tabIndex={0}
            aria-label={`分片 ${chunk.position + 1} 预览`}
          >
            {chunk.content}
          </pre>
        </SurfaceCard>
      ))}
      <Pagination
        label="预览分片分页"
        total={chunks.data.total}
        offset={offset}
        limit={10}
        onChange={setOffset}
        loading={chunks.loading}
      />
    </>
  )
}

function ImportComplete({
  item,
  receipt,
}: {
  item: DocumentImportStatus
  receipt: NonNullable<DocumentImportStatus['receipt']>
}) {
  const { base, refreshVersion } = useKnowledgeBaseDetail()
  const load = useCallback(
    (signal: AbortSignal) => getDocument(receipt.document_id, signal),
    [receipt.document_id],
  )
  const doc = useResource(
    `import-document:${receipt.document_id}`,
    load,
    refreshVersion,
  )
  const docPath = base + '/documents/' + encodeURIComponent(receipt.document_id)
  const revisionPath = (id: string) =>
    docPath + '?revision=' + encodeURIComponent(id)
  const link = revisionPath(receipt.revision_id)
  if (item.replacement) {
    const document = doc.data?.document
    const verified =
      doc.current &&
      !doc.loading &&
      !doc.error &&
      document?.id === receipt.document_id &&
      document.knowledge_base_id === item.knowledge_base_id
        ? document
        : null
    const retirement = verified?.retirement_status
    const active = retirement ? null : verified?.active_revision_id
    const ready = retirement ? null : verified?.ready_revision_id
    const published = active === receipt.revision_id
    const waiting = ready === receipt.revision_id
    const superseded = Boolean((active || ready) && !published && !waiting)
    const nextReady = ready && !waiting ? ready : null
    let heading = '新版已入库'
    if (retirement === 'inactive') heading = '文档已停用'
    else if (retirement === 'soft_deleted') heading = '文档已软删除'
    else if (published) heading = '新版已发布'
    else if (superseded) heading = '该版本已被接替'

    return (
      <SurfaceCard className={styles.success}>
        <h2>{heading}</h2>
        <p>
          “{item.title}”已生成 {receipt.chunk_count} 个分片。
          {waiting && '前往新版启动解析，发布成功后问答才会使用新版。'}
        </p>
        {doc.current && !doc.loading && !verified && (
          <InlineNotice
            tone="danger"
            action={<Button onClick={doc.reload}>重试读取文档状态</Button>}
          >
            暂时无法确认当前文档版本。
          </InlineNotice>
        )}
        <div className={styles.actions}>
          {retirement === 'soft_deleted' ? (
            <ButtonLink to={base + '/documents'}>返回文档列表</ButtonLink>
          ) : (
            <ButtonLink
              variant={superseded ? 'secondary' : 'primary'}
              to={link}
            >
              {retirement || superseded ? '查看历史版本' : '查看新版'}
            </ButtonLink>
          )}
          {nextReady ? (
            <ButtonLink variant="primary" to={revisionPath(nextReady)}>
              查看当前待解析版本
            </ButtonLink>
          ) : (
            superseded &&
            active && (
              <ButtonLink variant="primary" to={revisionPath(active)}>
                查看当前生效版本
              </ButtonLink>
            )
          )}
        </div>
      </SurfaceCard>
    )
  }
  const published =
    doc.data?.document.active_revision_id === receipt.revision_id
  return (
    <SurfaceCard className={styles.success}>
      <h2>{published ? '文档已发布' : '文档已入库，待启动解析'}</h2>
      <p>
        “{item.title}”已生成 {receipt.chunk_count} 个分片。
        {!published &&
          '到文档列表为这篇文档点击「启动解析」，发布成功后即可检索。'}
      </p>
      <div className={styles.actions}>
        <ButtonLink to={link}>查看文档</ButtonLink>
        {!published && (
          <ButtonLink variant="primary" to={`${base}/documents`}>
            前往文档列表
          </ButtonLink>
        )}
      </div>
    </SurfaceCard>
  )
}
