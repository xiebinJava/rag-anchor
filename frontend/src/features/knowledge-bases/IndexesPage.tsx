import { useCallback, useEffect, useRef, useState } from 'react'
import { useNavigate, useSearchParams } from 'react-router-dom'
import { RefreshCw } from 'lucide-react'
import {
  Button,
  ButtonLink,
  DataTable,
  FeedbackState,
  InlineNotice,
  Modal,
  Pagination,
} from '@/components/ui'
import { listIndexes, reindexKnowledgeBase } from './api'
import { useKnowledgeBaseDetail } from './KnowledgeBaseDetailLayout'
import { DomainStatus, formatDate } from './presentation'
import { useResource } from './useResource'
import { usePageBounds } from './pagination'
import { errorMessage, isUncertainWrite } from './requestErrors'
import styles from './KnowledgeBaseDetail.module.css'

export function IndexesPage() {
  const { kb, base, refreshVersion, canWrite, refreshAll } =
    useKnowledgeBaseDetail()
  const [offset, setOffset] = useState(0)
  const [params] = useSearchParams()
  const reparseId = params.get('reparse')
  const publishingReparse = reparseId !== null
  const title = publishingReparse ? '发布此版本' : '全部重新解析'
  const [confirm, setConfirm] = useState<{ reparseId: string | null } | null>(
    null,
  )
  const [pending, setPending] = useState(false)
  const [error, setError] = useState('')
  const [uncertain, setUncertain] = useState(false)
  const navigate = useNavigate()
  const request = useRef<AbortController | null>(null)
  useEffect(() => () => request.current?.abort(), [])
  const load = useCallback(
    (signal: AbortSignal) => listIndexes(kb.id, offset, signal),
    [kb.id, offset],
  )
  const resource = useResource(
    `indexes:${kb.id}:${offset}`,
    load,
    refreshVersion,
  )
  usePageBounds(
    offset,
    20,
    !resource.loading && !resource.error ? resource.data?.total : undefined,
    setOffset,
  )
  async function rebuild() {
    if (
      request.current ||
      !canWrite ||
      uncertain ||
      confirm?.reparseId !== reparseId
    )
      return
    const controller = new AbortController()
    request.current = controller
    setPending(true)
    setError('')
    try {
      const job = await reindexKnowledgeBase(
        kb.id,
        controller.signal,
        confirm.reparseId,
      )
      if (!controller.signal.aborted) {
        setConfirm(null)
        navigate(`${base}/jobs?job=${encodeURIComponent(job.id)}`)
      }
    } catch (error) {
      if (!controller.signal.aborted) {
        setUncertain(isUncertainWrite(error))
        setError(errorMessage(error))
        refreshAll()
      }
    } finally {
      request.current = null
      if (!controller.signal.aborted) setPending(false)
    }
  }
  return (
    <section className={styles.content}>
      <div className={styles.sectionHeading}>
        <div>
          <h2>索引记录</h2>
          <p>完整知识库的索引版本、模型及发布状态。</p>
        </div>
        <Button
          disabled={
            !canWrite ||
            reparseId === '' ||
            (kb.document_count === 0 && !kb.active_index_version_id)
          }
          onClick={() => {
            if (!uncertain) setError('')
            setConfirm({ reparseId })
          }}
        >
          <RefreshCw size={16} aria-hidden="true" />
          {title}
        </Button>
      </div>
      <InlineNotice>
        {publishingReparse
          ? '此任务会将已确认的文档版本纳入新索引。索引发布成功后，召回和问答会使用新分片。'
          : '全部重新解析会使用已保存的分片重建整库索引。单篇文档可在文档列表启动解析。'}
      </InlineNotice>
      {uncertain && (
        <InlineNotice tone="danger">
          上次索引提交结果尚未确认，已暂停再次提交。请先到任务页核对结果。
          <ButtonLink to={`${base}/jobs`}>查看任务</ButtonLink>
        </InlineNotice>
      )}
      {resource.error && resource.data && (
        <InlineNotice tone="danger">
          刷新索引记录失败，当前显示上次加载的数据。
        </InlineNotice>
      )}
      {!resource.data ? (
        <FeedbackState
          kind={resource.error ? 'error' : 'loading'}
          title={resource.error ? '索引记录加载失败' : '正在加载索引记录…'}
          action={
            resource.error ? (
              <Button onClick={resource.reload}>重试</Button>
            ) : undefined
          }
        />
      ) : offset > 0 && offset >= resource.data.total ? (
        <FeedbackState kind="loading" title="正在返回有效页码…" />
      ) : !resource.data.items.length ? (
        <FeedbackState
          kind="empty"
          title="还没有索引版本"
          description="文档入库后，可在文档列表启动解析，也可在此建立整库索引。"
        />
      ) : (
        <DataTable
          caption="知识库索引记录"
          items={resource.data.items}
          rowKey={(item) => item.id}
          loading={resource.loading}
          columns={[
            {
              key: 'status',
              label: '状态',
              render: (item) => (
                <DomainStatus
                  status={
                    item.id === kb.active_index_version_id
                      ? 'active'
                      : item.status
                  }
                />
              ),
            },
            { key: 'model', label: '模型', render: (item) => item.model_key },
            {
              key: 'embedding',
              label: 'Embedding 版本',
              render: (item) => (
                <span className={styles.breakWord}>
                  {item.embedding_version}
                </span>
              ),
            },
            {
              key: 'created',
              label: '创建时间',
              className: 'ui-table__nowrap',
              render: (item) => formatDate(item.created_at),
            },
            {
              key: 'technical',
              label: '标识',
              render: (item) => (
                <details className={styles.technical}>
                  <summary>技术信息</summary>
                  <p>
                    索引 ID：<code>{item.id}</code>
                  </p>
                  <p>
                    配置标识：<code>{item.chunk_config_hash}</code>
                  </p>
                </details>
              ),
            },
          ]}
        />
      )}
      {resource.data && resource.data.total > 0 && (
        <Pagination
          total={resource.data.total}
          offset={offset}
          limit={20}
          onChange={setOffset}
          loading={resource.loading}
        />
      )}
      <Modal
        open={confirm?.reparseId === reparseId}
        title={title}
        dismissible={!pending}
        onClose={() => setConfirm(null)}
        footer={
          <>
            <Button disabled={pending} onClick={() => setConfirm(null)}>
              取消
            </Button>
            <Button
              variant="primary"
              loading={pending}
              disabled={uncertain || !canWrite}
              onClick={() => void rebuild()}
            >
              {publishingReparse ? '确认发布' : '确认启动'}
            </Button>
          </>
        }
      >
        <div className={styles.content}>
          {error && (
            <InlineNotice tone="danger">
              {error}
              {uncertain ? (
                <ButtonLink to={`${base}/jobs`}>查看任务</ButtonLink>
              ) : publishingReparse ? (
                <ButtonLink to={`${base}/documents`}>查看文档</ButtonLink>
              ) : null}
            </InlineNotice>
          )}
          <p>
            {publishingReparse
              ? `将为“${kb.name}”构建包含此文档新版本的索引。构建失败时，可以回到任务页重试发布。`
              : `将为“${kb.name}”内全部可索引文档的分片重新生成向量，并发布新索引。`}
          </p>
          <p className={styles.muted}>
            构建可能消耗时间和模型额度。您可以在任务页查看进度和结果。
          </p>
        </div>
      </Modal>
    </section>
  )
}
