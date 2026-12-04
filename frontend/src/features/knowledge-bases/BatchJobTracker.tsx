import {
  useCallback,
  useEffect,
  useLayoutEffect,
  useRef,
  useState,
} from 'react'
import { Link, useSearchParams } from 'react-router-dom'
import { ApiError } from '@/lib/api/client'
import {
  Button,
  ButtonLink,
  DataTable,
  FeedbackState,
  InlineNotice,
  Modal,
  SurfaceCard,
} from '@/components/ui'
import {
  cancelJob,
  listDocumentIndexJobs,
  publishDocumentIndexes,
  type DocumentIndexJob,
} from './api'
import {
  activeJobStatuses,
  batchJobSearch,
  indexRejectionMessage,
  jobErrorMessage,
  terminalJobStatuses,
} from './jobStatus'
import { useKnowledgeBaseDetail } from './KnowledgeBaseDetailLayout'
import { DomainStatus } from './presentation'
import { errorMessage, isUncertainWrite } from './requestErrors'
import { useDocumentIndexLocks } from './useDocumentIndexLocks'
import { usePolling, useResource } from './useResource'
import styles from './KnowledgeBaseDetail.module.css'

export function BatchJobTracker({ jobIds }: { jobIds: string[] }) {
  const { kb, base, canWrite, refreshAll, refreshVersion } =
    useKnowledgeBaseDetail()
  const [, setParams] = useSearchParams()
  const latestSetParams = useRef(setParams)
  useLayoutEffect(() => {
    latestSetParams.current = setParams
  }, [setParams])
  const indexLocks = useDocumentIndexLocks(kb.id)
  const groupKey = JSON.stringify(jobIds)
  const [decision, setDecision] = useState<{
    group: string
    action: 'cancel' | 'retry'
  } | null>(null)
  const action = decision?.group === groupKey ? decision.action : null
  const [pendingGroup, setPendingGroup] = useState<string | null>(null)
  const saving = pendingGroup === groupKey
  const [feedback, setFeedback] = useState<{
    group: string
    messages: string[]
  } | null>(null)
  const issues = feedback?.group === groupKey ? feedback.messages : []
  const request = useRef<AbortController | null>(null)
  const previousGroup = useRef(groupKey)
  useLayoutEffect(() => {
    if (previousGroup.current !== groupKey) {
      previousGroup.current = groupKey
      setDecision(null)
      setPendingGroup(null)
    }
    return () => {
      request.current?.abort()
      request.current = null
    }
  }, [groupKey])

  function setAction(action: 'cancel' | 'retry' | null) {
    setDecision(action ? { group: groupKey, action } : null)
  }

  const load = useCallback(
    (signal: AbortSignal) => listDocumentIndexJobs(kb.id, jobIds, signal),
    [jobIds, kb.id],
  )
  const resource = useResource(
    JSON.stringify([kb.id, jobIds]),
    load,
    refreshVersion,
  )
  const rows = resource.data
  const cancellable =
    rows?.filter(
      ({ job }) =>
        activeJobStatuses.has(job.status) && !job.cancel_requested_at,
    ) ?? []
  const failed =
    rows?.flatMap(({ job, title }) =>
      job.status === 'failed' && job.document_id && job.target_revision_id
        ? [
            {
              id: job.id,
              title,
              target: {
                document_id: job.document_id,
                revision_id: job.target_revision_id,
              },
            },
          ]
        : [],
    ) ?? []
  const unresolved = failed.filter(({ target }) => indexLocks.isLocked(target))
  const retryable = failed.filter(({ target }) => !indexLocks.isLocked(target))
  const writable =
    canWrite && resource.current && !resource.loading && !resource.error

  usePolling(
    resource,
    !saving &&
      !resource.loading &&
      !resource.error &&
      Boolean(rows?.some(({ job }) => activeJobStatuses.has(job.status))),
  )
  const reported = useRef(new Set<string>())
  useEffect(() => {
    if (resource.error || resource.loading) return
    const finished =
      rows?.filter(
        ({ job }) =>
          terminalJobStatuses.has(job.status) && !reported.current.has(job.id),
      ) ?? []
    if (!finished.length) return
    finished.forEach(({ job }) => reported.current.add(job.id))
    refreshAll()
  }, [rows, resource.error, resource.loading, refreshAll])

  function title(row: DocumentIndexJob) {
    return row.title || '文档已不可用'
  }

  async function submit() {
    if (
      !action ||
      !writable ||
      request.current ||
      (action === 'retry' && !retryable.length)
    )
      return
    const controller = new AbortController()
    request.current = controller
    setPendingGroup(groupKey)
    setFeedback(null)
    let feedbackGroup = groupKey
    const messages: string[] = []
    try {
      if (action === 'cancel') {
        for (const row of cancellable) {
          if (controller.signal.aborted) return
          try {
            await cancelJob(row.job.id, controller.signal)
          } catch (failure) {
            if (controller.signal.aborted) return
            messages.push(
              title(row) +
                ' · ' +
                (isUncertainWrite(failure)
                  ? '取消结果尚未确认，请核对当前状态。'
                  : failure instanceof ApiError && failure.status === 409
                    ? '任务已经结束，请核对最新状态。'
                    : errorMessage(failure)),
            )
          }
        }
      } else {
        const targets = retryable.map(({ target }) => target)
        indexLocks.mark(targets, true)
        const result = await publishDocumentIndexes(
          kb.id,
          targets,
          controller.signal,
        )
        if (controller.signal.aborted) return
        indexLocks.mark(targets, false)
        const replacements = new Map<string, string>()
        result.forEach((item, index) => {
          if (item.job_id) replacements.set(retryable[index].id, item.job_id)
          else if (item.error)
            messages.push(
              (retryable[index].title || '文档已不可用') +
                ' · ' +
                indexRejectionMessage[item.error],
            )
        })
        if (replacements.size) {
          const nextIds = jobIds.map((id) => replacements.get(id) ?? id)
          const next = batchJobSearch(nextIds)
          feedbackGroup = JSON.stringify(nextIds)
          latestSetParams.current(
            (previous) => {
              const params = new URLSearchParams(previous)
              params.delete('batch_job')
              next
                .getAll('batch_job')
                .forEach((id) => params.append('batch_job', id))
              return params
            },
            { replace: true },
          )
        }
      }
    } catch (failure) {
      if (controller.signal.aborted) return
      if (!isUncertainWrite(failure)) {
        if (action === 'retry')
          indexLocks.mark(
            retryable.map(({ target }) => target),
            false,
          )
        messages.push(errorMessage(failure))
      }
    } finally {
      if (request.current === controller) request.current = null
      if (!controller.signal.aborted) {
        setFeedback({ group: feedbackGroup, messages })
        setAction(null)
        setPendingGroup(null)
        resource.reload()
      }
    }
  }

  return (
    <SurfaceCard>
      <div className={styles.content}>
        <div className={styles.sectionHeading}>
          <h3>批量解析任务</h3>
          <div className={styles.actions}>
            <Button
              disabled={!writable || saving || !cancellable.length}
              onClick={() => setAction('cancel')}
            >
              取消未完成任务
            </Button>
            <Button
              disabled={!writable || saving || !retryable.length}
              onClick={() => setAction('retry')}
            >
              重试失败项
            </Button>
          </div>
        </div>
        {resource.error && (
          <InlineNotice tone="danger">
            批量任务刷新失败，已暂停自动更新。
            <Button onClick={resource.reload}>重试刷新</Button>
          </InlineNotice>
        )}
        {unresolved.length > 0 && !saving && (
          <InlineNotice tone="danger">
            {unresolved.length}{' '}
            篇文档的重试结果尚未确认，请先在下方任务列表核对。
            <Button
              disabled={!writable}
              onClick={() =>
                indexLocks.mark(
                  unresolved.map(({ target }) => target),
                  false,
                )
              }
            >
              已核对，解除锁定
            </Button>
          </InlineNotice>
        )}
        {issues.length > 0 && (
          <InlineNotice tone="danger">
            <ul>
              {issues.map((issue, i) => (
                <li key={i}>{issue}</li>
              ))}
            </ul>
          </InlineNotice>
        )}
        {!rows && !resource.error && (
          <FeedbackState kind="loading" title="正在读取批量任务…" />
        )}
        {rows && rows.length < jobIds.length && (
          <InlineNotice>部分任务不属于当前知识库或已不可用。</InlineNotice>
        )}
        {rows && rows.length > 0 && (
          <DataTable
            caption="批量解析结果"
            items={rows}
            rowKey={({ job }) => job.id}
            loading={resource.loading}
            columns={[
              {
                key: 'document',
                label: '文档',
                render: (row) =>
                  row.job.document_id ? (
                    <Link
                      className="ui-text-link"
                      to={
                        base +
                        '/documents/' +
                        encodeURIComponent(row.job.document_id)
                      }
                    >
                      {title(row)}
                    </Link>
                  ) : (
                    title(row)
                  ),
              },
              {
                key: 'status',
                label: '状态',
                render: ({ job }) => <DomainStatus status={job.status} />,
              },
              {
                key: 'detail',
                label: '结果说明',
                render: ({ job }) => (
                  <>
                    {job.cancel_requested_at &&
                    activeJobStatuses.has(job.status)
                      ? '已请求取消，等待任务结束。'
                      : jobErrorMessage(job) || '—'}
                    {job.error_message === 'DocumentIndexRequiresRebuild' && (
                      <ButtonLink to={base + '/indexes'}>
                        前往索引记录
                      </ButtonLink>
                    )}
                  </>
                ),
              },
            ]}
          />
        )}
      </div>
      {action && (
        <Modal
          open
          title={action === 'cancel' ? '取消未完成任务' : '重试失败项'}
          dismissible={!saving}
          onClose={() => setAction(null)}
          footer={
            <>
              <Button disabled={saving} onClick={() => setAction(null)}>
                返回
              </Button>
              <Button
                variant={action === 'cancel' ? 'danger' : 'primary'}
                loading={saving}
                disabled={
                  !writable ||
                  !(action === 'cancel' ? cancellable.length : retryable.length)
                }
                onClick={() => void submit()}
              >
                {action === 'cancel' ? '确认取消' : '确认重试'}
              </Button>
            </>
          }
        >
          {action === 'cancel' ? (
            <p>
              将请求取消 {cancellable.length}{' '}
              个未完成任务。其他批次跟踪的同一任务也会收到取消请求。
            </p>
          ) : (
            <p>为 {retryable.length} 篇失败文档的原版本重新提交解析。</p>
          )}
        </Modal>
      )}
    </SurfaceCard>
  )
}
