import { ChunkText } from './ChunkText'
import { useCallback, useEffect, useId, useRef, useState } from 'react'
import { useParams, useSearchParams } from 'react-router-dom'
import { DocumentIndexAction } from './DocumentIndexAction'
import { useDocumentIndexLocks } from './useDocumentIndexLocks'
import { ArrowLeft } from 'lucide-react'
import { ApiError } from '@/lib/api/client'
import { importErrorMessage } from './AsyncImportPanel'
import {
  Button,
  ButtonLink,
  FeedbackState,
  InlineNotice,
  Pagination,
  Select,
  StatusBadge,
  SurfaceCard,
} from '@/components/ui'
import {
  downloadRevisionPdf,
  getChunks,
  getDocument,
  REVISION_CHUNK_PAGE_SIZE,
  type DocumentDetail,
  type DocumentItem,
  type ReparsedDocument,
  type Revision,
} from './api'
import { DocumentReparseCandidateActions } from './DocumentReparseCandidateActions'
import { DocumentActions } from './DocumentActions'
import { EditDocumentTags } from './DocumentTags'
import { DocumentChunkConfigComparison } from './DocumentChunkConfigComparison'
import { SearchablePdfDownload } from './SearchablePdfDownload'
import { useKnowledgeBaseDetail } from './KnowledgeBaseDetailLayout'
import {
  DomainStatus,
  formatDate,
  formatSourceLocation,
  safeHttpUrl,
  sourceLabel,
} from './presentation'
import { useResource } from './useResource'
import { parsePageOffset, usePageBounds } from './pagination'
import styles from './KnowledgeBaseDetail.module.css'

type ReadState = 'loading' | 'error' | 'loaded'

export function DocumentPage() {
  const { documentId = '' } = useParams()
  const { kb, base, refreshVersion, canWrite } = useKnowledgeBaseDetail()
  const load = useCallback(
    (signal: AbortSignal) => getDocument(documentId, signal),
    [documentId],
  )
  const resource = useResource(`document:${documentId}`, load, refreshVersion)
  const readState: ReadState =
    !resource.current || resource.loading
      ? 'loading'
      : resource.error
        ? 'error'
        : 'loaded'
  if (!resource.data)
    return (
      <FeedbackState
        kind={resource.error ? 'error' : 'loading'}
        title={resource.error ? '文档不存在或暂时无法加载' : '正在加载文档…'}
        action={
          resource.error ? (
            <Button onClick={resource.reload}>重试</Button>
          ) : undefined
        }
      />
    )
  if (resource.data.document.knowledge_base_id !== kb.id)
    return (
      <FeedbackState
        kind="error"
        title="此文档不属于当前知识库"
        action={<ButtonLink to={`${base}/documents`}>返回文档</ButtonLink>}
      />
    )
  return (
    <>
      <ButtonLink to={`${base}/documents`} variant="ghost">
        <ArrowLeft size={16} aria-hidden="true" />
        返回文档列表
      </ButtonLink>
      <DocumentContent
        key={documentId}
        detail={resource.data}
        disabled={!canWrite || readState !== 'loaded'}
        readState={readState}
        onReload={resource.reload}
        onTagsSaved={(updated) =>
          resource.updateData((detail) => ({ ...detail, document: updated }))
        }
        onWithdrawn={(revisionId, reparseId) =>
          resource.updateData((detail) => ({
            ...detail,
            revisions: detail.revisions.map((revision) =>
              revision.id === revisionId && revision.reparse_id === reparseId
                ? { ...revision, status: 'inactive', reparse_id: null }
                : revision,
            ),
          }))
        }
        onRetired={(updated) =>
          resource.updateData((detail) => ({
            ...detail,
            document: updated,
            revisions: detail.revisions.map((revision) => ({
              ...revision,
              reparse_id: null,
              status:
                updated.retirement_status === 'soft_deleted' ||
                revision.status === 'purged'
                  ? 'purged'
                  : 'inactive',
            })),
          }))
        }
      />
    </>
  )
}
function DocumentContent({
  detail,
  disabled,
  readState,
  onReload,
  onTagsSaved,
  onWithdrawn,
  onRetired,
}: {
  detail: DocumentDetail
  disabled: boolean
  readState: ReadState
  onReload: () => void
  onTagsSaved: (updated: DocumentItem) => void
  onWithdrawn: (revisionId: string, reparseId: string) => void
  onRetired: (updated: DocumentItem) => void
}) {
  const { kb, base, refreshAll } = useKnowledgeBaseDetail()
  const indexLocks = useDocumentIndexLocks(kb.id)
  const [notice, setNotice] = useState('')
  const [staged, setStaged] = useState<ReparsedDocument | null>(null)
  const versionPickerId = useId()
  const document = detail.document
  const [params, setParams] = useSearchParams()
  const revisionId = params.get('revision')
  const chunkId = params.get('chunk')
  const active = detail.revisions.find(
    (item) => item.id === document.active_revision_id,
  )
  const candidate = detail.revisions.find(
    (item) => item.status === 'ready' && item.reparse_id,
  )
  const revision =
    revisionId === null
      ? (active ?? detail.revisions[0])
      : detail.revisions.find((item) => item.id === revisionId)
  const indexTarget =
    revision?.status === 'ready' && revision.id === document.ready_revision_id
      ? { document_id: document.id, revision_id: revision.id }
      : null
  const documentPath = base + '/documents/' + encodeURIComponent(document.id)
  const canReplace =
    !disabled &&
    document.source_type === 'upload' &&
    active?.status === 'active'
  const invalidReference =
    (revisionId !== null && !revision) ||
    (chunkId !== null &&
      (!revisionId ||
        !chunkId ||
        active?.status !== 'active' ||
        revision?.status === 'purged'))
  useEffect(() => {
    if (staged) {
      if (readState !== 'loaded') return
      const result = detail.revisions.find(
        (item) => item.id === staged.revision_id,
      )
      if (
        result?.reparse_id === staged.reparse_id ||
        result?.status === 'active'
      ) {
        setParams({ revision: staged.revision_id })
        window.document.getElementById(versionPickerId)?.focus()
      } else {
        setNotice('本次生成的候选已变更，请核对文档版本。')
      }
      setStaged(null)
      return
    }
    if (revisionId !== null || chunkId !== null || !revision) return
    const next = new URLSearchParams(params)
    next.set('revision', revision.id)
    setParams(next, { replace: true })
  }, [
    revisionId,
    chunkId,
    revision,
    params,
    setParams,
    staged,
    detail.revisions,
    readState,
    versionPickerId,
  ])

  const reparseId = revision?.status === 'ready' ? revision.reparse_id : null
  const url = safeHttpUrl(detail.document.source_url)
  return (
    <section className={styles.content}>
      <div className={styles.sectionHeading}>
        <div className={styles.documentHeading}>
          <div className={styles.actions}>
            <h2>{document.title}</h2>
            <DomainStatus
              status={
                document.retirement_status ?? document.active_revision_status
              }
            />
          </div>
          <p>
            {sourceLabel(detail.document.source_type)} · 更新于{' '}
            {formatDate(detail.document.updated_at)}
            {url && (
              <>
                {' '}
                ·{' '}
                <a
                  className="ui-text-link"
                  href={url}
                  target="_blank"
                  rel="noopener noreferrer"
                >
                  打开来源
                </a>
              </>
            )}
          </p>
        </div>
        <div className={styles.actions}>
          {canReplace && (
            <ButtonLink to={documentPath + '/update'}>上传新版</ButtonLink>
          )}
          <DocumentActions
            document={document}
            disabled={disabled}
            onResult={(updated, message) => {
              onRetired(updated)
              setNotice(message)
            }}
          />
        </div>
      </div>
      <EditDocumentTags
        document={document}
        disabled={disabled || Boolean(document.retirement_status)}
        onSaved={(updated) => {
          onTagsSaved(updated)
          setNotice('文档标签已保存。')
        }}
        onReload={onReload}
      />
      {notice && <InlineNotice>{notice}</InlineNotice>}
      {readState === 'error' && (
        <InlineNotice
          tone="danger"
          action={<Button onClick={onReload}>重试刷新文档</Button>}
        >
          {staged ? '待发布版本已生成，详情刷新失败。' : '刷新文档失败。'}
        </InlineNotice>
      )}
      {staged && readState === 'loading' && (
        <InlineNotice>正在加载待发布版本…</InlineNotice>
      )}
      {invalidReference ? (
        <FeedbackState
          kind="error"
          title="引用的文档版本或分片不可用"
          action={
            <Button onClick={() => setParams({}, { replace: true })}>
              查看可用版本
            </Button>
          }
        />
      ) : !revision ? (
        <FeedbackState kind="empty" title="暂无文档版本" />
      ) : (
        <>
          <SurfaceCard>
            <div className={styles.versionBar}>
              <Select
                id={versionPickerId}
                label="文档版本"
                value={revision.id}
                options={detail.revisions.map((item) => {
                  const timestamp = formatDate(item.created_at)
                  let label = timestamp
                  if (item.id === document.active_revision_id)
                    label += ' · 当前活跃版本'
                  else if (item.status === 'ready') label += ' · 待发布'
                  return { value: item.id, label }
                })}
                onChange={(event) =>
                  setParams({ revision: event.target.value })
                }
              />
              <DomainStatus status={revision.status} />
              {revision.has_searchable_pdf &&
                !document.retirement_status &&
                kb.status === 'active' && (
                  <SearchablePdfDownload
                    key={document.id + ':' + revision.id}
                    load={(signal) =>
                      downloadRevisionPdf(document.id, revision.id, signal)
                    }
                  />
                )}
              {indexTarget && (
                <DocumentIndexAction
                  key={indexTarget.revision_id}
                  document={document}
                  disabled={disabled}
                  revisionId={indexTarget.revision_id}
                  uncertain={indexLocks.isLocked(indexTarget)}
                  onUncertainChange={(value) =>
                    indexLocks.mark([indexTarget], value)
                  }
                />
              )}
              {document.ready_revision_id &&
                document.ready_revision_id !== revision.id && (
                  <Button
                    onClick={() =>
                      setParams({ revision: document.ready_revision_id! })
                    }
                  >
                    查看待解析版本
                  </Button>
                )}
              {candidate && candidate.id !== revision.id && (
                <Button onClick={() => setParams({ revision: candidate.id })}>
                  查看待发布版本
                </Button>
              )}
            </div>
            <p className={styles.muted}>
              {revision.chunk_count.toLocaleString('zh-CN')} 个分片
            </p>
            <details className={styles.technical}>
              <summary>技术信息与本版本配置</summary>
              <p>
                文档版本 ID：<code>{revision.id}</code>
              </p>
              <p>
                配置标识：<code>{revision.chunk_config_hash}</code>
              </p>
              {revision.config_replayable && revision.chunk_config_json && (
                <pre>
                  {JSON.stringify(
                    {
                      ...revision.chunk_config_json,
                      ...revision.exact_chunk_sizes,
                    },
                    null,
                    2,
                  )}
                </pre>
              )}
            </details>
          </SurfaceCard>
          {reparseId && (
            <DocumentReparseCandidateActions
              key={reparseId}
              documentId={document.id}
              revisionId={revision.id}
              reparseId={reparseId}
              disabled={disabled}
              onWithdrawn={() => {
                onWithdrawn(revision.id, reparseId)
                refreshAll()
                setNotice('已撤回待发布版本。')
                window.document.getElementById(versionPickerId)?.focus()
              }}
              onRefresh={refreshAll}
            />
          )}
          <DocumentChunkConfigComparison
            revision={revision}
            reparse={
              revision.id === document.active_revision_id &&
              document.source_type === 'upload'
                ? {
                    documentId: document.id,
                    status: detail.reparse_status,
                    pendingConfigHash: candidate?.chunk_config_hash,
                    disabled: disabled || staged !== null,
                    onStaged: (result) => {
                      setNotice('')
                      setStaged(result)
                      refreshAll()
                    },
                  }
                : undefined
            }
          />
          {revisionId !== null && (
            <RevisionChunks
              key={revision.id}
              revision={revision}
              chunkId={chunkId}
              cloud={detail.document.source_type === 'cloud_docs'}
            />
          )}
        </>
      )}
    </section>
  )
}
function RevisionChunks({
  revision,
  chunkId,
  cloud,
}: {
  revision: Revision
  chunkId: string | null
  cloud: boolean
}) {
  const { refreshVersion } = useKnowledgeBaseDetail()
  const [params, setParams] = useSearchParams()
  const offset = parsePageOffset(params.get('offset'), REVISION_CHUNK_PAGE_SIZE)
  const load = useCallback(
    async (signal: AbortSignal) => {
      const page = await getChunks(revision.id, offset, signal)
      if (
        page.revision_id !== revision.id ||
        page.items.some((item) => item.revision_id !== revision.id)
      ) {
        throw new Error('分片响应与所选文档版本不一致')
      }
      return page
    },
    [revision.id, offset],
  )
  const resource = useResource(
    `chunks:${revision.id}:${offset}`,
    load,
    refreshVersion,
    !cloud,
  )
  function updateOffset(nextOffset: number, replace = false) {
    const next = new URLSearchParams(params)
    if (nextOffset) next.set('offset', String(nextOffset))
    else next.delete('offset')
    if (!replace) next.delete('chunk')
    setParams(next, { replace })
  }

  const correctingOffset = usePageBounds(
    offset,
    REVISION_CHUNK_PAGE_SIZE,
    !resource.loading && !resource.error ? resource.data?.total : undefined,
    (nextOffset) => updateOffset(nextOffset, true),
  )
  const accessError =
    resource.error instanceof ApiError &&
    resource.error.reason?.startsWith('source_')
  const page = correctingOffset || accessError ? null : resource.data
  const locatedId = page?.items.find((chunk) => chunk.id === chunkId)?.id
  const targetHeading = useRef<HTMLHeadingElement>(null)
  useEffect(() => {
    if (!locatedId || !targetHeading.current) return
    targetHeading.current.focus({ preventScroll: true })
    targetHeading.current.scrollIntoView({ block: 'center' })
  }, [locatedId])
  return (
    <section className={styles.content} aria-label="文档分片">
      <div className={styles.sectionHeading}>
        <div>
          <h2>分片预览</h2>
          <p>服务端保存的分片原文，按原始顺序展示。</p>
        </div>
      </div>
      {page && resource.error && (
        <InlineNotice
          tone="danger"
          action={<Button onClick={resource.reload}>重试</Button>}
        >
          刷新分片失败，当前显示上次加载的数据。
        </InlineNotice>
      )}
      {chunkId &&
        page &&
        !resource.loading &&
        !resource.error &&
        !locatedId && (
          <InlineNotice tone="danger">
            未找到引用的分片，请核对文档版本与原文。
          </InlineNotice>
        )}
      {!page ? (
        <FeedbackState
          kind={resource.error ? 'error' : 'loading'}
          title={
            accessError
              ? importErrorMessage(resource.error)
              : resource.error
                ? '分片加载失败'
                : '正在加载分片…'
          }
          action={
            resource.error ? (
              <Button onClick={resource.reload}>重试</Button>
            ) : undefined
          }
        />
      ) : !page.items.length ? (
        <FeedbackState kind="empty" title="该版本没有可展示的分片" />
      ) : (
        page.items.map((chunk) => {
          const highlighted = chunk.id === locatedId
          return (
            <SurfaceCard key={chunk.id} highlighted={highlighted}>
              <div className={styles.chunkHeading}>
                <h3
                  ref={highlighted ? targetHeading : undefined}
                  tabIndex={highlighted ? -1 : undefined}
                >
                  分片 {chunk.position + 1}
                </h3>
                <div className={styles.actions}>
                  {highlighted && <StatusBadge tone="info">已定位</StatusBadge>}
                  <span className={`ui-number ${styles.muted}`}>
                    {chunk.token_count} tokens
                  </span>
                </div>
              </div>
              {chunk.metadata.source_location != null && (
                <p className={styles.muted}>
                  {formatSourceLocation(chunk.metadata.source_location)}
                </p>
              )}
              <ChunkText
                content={chunk.content}
                label={`分片 ${chunk.position + 1} 原文`}
              />
            </SurfaceCard>
          )
        })
      )}
      {page && page.total > 0 && (
        <Pagination
          label="分片分页"
          total={page.total}
          offset={offset}
          limit={REVISION_CHUNK_PAGE_SIZE}
          loading={resource.loading}
          onChange={updateOffset}
        />
      )}
    </section>
  )
}
