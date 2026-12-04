import { useCallback, useEffect, useMemo, useRef } from 'react'
import { Link, useSearchParams } from 'react-router-dom'
import {
  Button,
  ButtonLink,
  DataTable,
  FeedbackState,
  InlineNotice,
  Pagination,
  Select,
  SurfaceCard,
} from '@/components/ui'
import { getJob, listJobs, type Job } from './api'
import { useKnowledgeBaseDetail } from './KnowledgeBaseDetailLayout'
import { DomainStatus, formatDate, jobLabel } from './presentation'
import { usePolling, useResource } from './useResource'
import { parsePageOffset, usePageBounds } from './pagination'
import { errorMessage } from './requestErrors'
import styles from './KnowledgeBaseDetail.module.css'

import { BatchJobTracker } from './BatchJobTracker'
import {
  activeJobStatuses,
  documentPageSize,
  jobErrorMessage,
  terminalJobStatuses,
} from './jobStatus'

const options = [
  { value: '', label: '全部任务状态' },
  { value: 'pending', label: '待处理' },
  { value: 'running', label: '执行中' },
  { value: 'succeeded', label: '成功' },
  { value: 'failed', label: '失败' },
  { value: 'cancelled', label: '已取消' },
]

export function JobsPage() {
  const { kb, base, refreshVersion, refreshAll } = useKnowledgeBaseDetail()
  const [params, setParams] = useSearchParams()
  const selectedJob = params.get('job') || ''
  const batchJobIds = useMemo(
    () =>
      Array.from(
        new Set(
          params
            .getAll('batch_job')
            .filter((id) => id.length > 0 && id.length <= 128),
        ),
      ).slice(0, documentPageSize),
    [params],
  )
  const status = options.some((item) => item.value === params.get('status'))
    ? params.get('status')!
    : ''
  const offset = parsePageOffset(params.get('offset'), 20)
  const load = useCallback(
    (signal: AbortSignal) => listJobs(kb.id, status, offset, signal),
    [kb.id, status, offset],
  )
  const resource = useResource(
    `jobs:${kb.id}:${status}:${offset}`,
    load,
    refreshVersion,
  )
  const correctPage = useCallback(
    (next: number) => {
      setParams(
        (previous) => {
          const value = new URLSearchParams(previous)
          if (next) value.set('offset', String(next))
          else value.delete('offset')
          return value
        },
        { replace: true },
      )
    },
    [setParams],
  )
  usePageBounds(
    offset,
    20,
    !resource.loading && !resource.error ? resource.data?.total : undefined,
    correctPage,
  )
  function jobPath(id: string) {
    const value = new URLSearchParams(params)
    value.set('job', id)
    return `${base}/jobs?${value.toString()}`
  }
  usePolling(
    resource,
    !resource.loading &&
      !resource.error &&
      Boolean(
        resource.data?.items.some((item) => activeJobStatuses.has(item.status)),
      ),
  )
  return (
    <section className={styles.content}>
      <div className={styles.sectionHeading}>
        <div>
          <h2>任务</h2>
          <p>查看本知识库的索引与同步任务，进行中的任务每 3 秒更新。</p>
        </div>
        <div className={styles.statusFilter}>
          <Select
            label="任务状态"
            hideLabel
            options={options}
            value={status}
            onChange={(event) =>
              setParams((previous) => {
                const next = new URLSearchParams(previous)
                next.set('status', event.target.value)
                next.delete('offset')
                return next
              })
            }
          />
        </div>
      </div>
      {batchJobIds.length > 0 && <BatchJobTracker jobIds={batchJobIds} />}
      {selectedJob && (
        <JobTracker
          key={selectedJob}
          id={selectedJob}
          onFinished={refreshAll}
        />
      )}
      {resource.error && resource.data && (
        <InlineNotice tone="danger">
          刷新任务失败，已暂停自动更新。
          <Button onClick={resource.reload}>重试</Button>
        </InlineNotice>
      )}
      {!resource.data ? (
        <FeedbackState
          kind={resource.error ? 'error' : 'loading'}
          title={resource.error ? '任务加载失败' : '正在加载任务…'}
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
          title="暂无任务"
          description="文档解析、索引重建和知识源同步任务会显示在这里。"
        />
      ) : (
        <DataTable
          caption="本知识库任务"
          items={resource.data.items}
          rowKey={(item) => item.id}
          loading={resource.loading}
          columns={[
            {
              key: 'task',
              label: '任务',
              render: (item) => (
                <Link className="ui-text-link" to={jobPath(item.id)}>
                  {item.reparse_id ? '发布重新解析版本' : jobLabel(item.kind)}
                </Link>
              ),
            },
            {
              key: 'document',
              label: '文档',
              render: (item) => <JobDocument job={item} base={base} />,
            },
            {
              key: 'status',
              label: '状态',
              render: (item) => <DomainStatus status={item.status} />,
            },
            {
              key: 'created',
              label: '创建时间',
              className: 'ui-table__nowrap',
              render: (item) => formatDate(item.created_at),
            },
            {
              key: 'finished',
              label: '结束时间',
              className: 'ui-table__nowrap',
              render: (item) => formatDate(item.finished_at),
            },
            {
              key: 'error',
              label: '结果说明',
              render: (item) =>
                item.cancel_requested_at && activeJobStatuses.has(item.status)
                  ? '已请求取消，等待任务结束'
                  : jobErrorMessage(item) || '—',
            },
          ]}
        />
      )}
      {resource.data && resource.data.total > 0 && (
        <Pagination
          total={resource.data.total}
          offset={offset}
          limit={20}
          onChange={(next) =>
            setParams((previous) => {
              const value = new URLSearchParams(previous)
              value.set('offset', String(next))
              return value
            })
          }
          loading={resource.loading}
        />
      )}
    </section>
  )
}
function JobDocument({ job, base }: { job: Job; base: string }) {
  if (!job.document_id) return '—'
  return (
    <Link
      className="ui-text-link"
      to={base + '/documents/' + encodeURIComponent(job.document_id)}
    >
      {job.document_title || '查看文档'}
    </Link>
  )
}

function JobTracker({
  id,
  onFinished,
}: {
  id: string
  onFinished: () => void
}) {
  const { kb, base, canWrite, refreshVersion } = useKnowledgeBaseDetail()
  const load = useCallback((signal: AbortSignal) => getJob(id, signal), [id])
  const resource = useResource('job:' + id, load, refreshVersion)
  const job = resource.data
  const belongs = job?.knowledge_base_id === kb.id
  usePolling(
    resource,
    belongs &&
      !resource.loading &&
      !resource.error &&
      Boolean(job && activeJobStatuses.has(job.status)),
  )
  const reported = useRef(false)
  useEffect(() => {
    if (
      job &&
      belongs &&
      terminalJobStatuses.has(job.status) &&
      !reported.current
    ) {
      reported.current = true
      onFinished()
    }
  }, [job, belongs, onFinished])
  if (!job)
    return (
      <FeedbackState
        kind={resource.error ? 'error' : 'loading'}
        title={resource.error ? '任务暂时无法加载' : '正在读取任务…'}
        action={
          resource.error ? (
            <Button onClick={resource.reload}>重试</Button>
          ) : undefined
        }
      />
    )
  if (!belongs)
    return <FeedbackState kind="error" title="此任务不属于当前知识库" />
  return (
    <SurfaceCard>
      <div className={styles.sectionHeading}>
        <h3>
          当前任务 · {job.reparse_id ? '发布重新解析版本' : jobLabel(job.kind)}
        </h3>
        <DomainStatus status={job.status} />
      </div>
      {resource.error && (
        <InlineNotice tone="danger">
          {errorMessage(resource.error)} 自动更新已暂停。
          <Button onClick={resource.reload}>重试</Button>
        </InlineNotice>
      )}
      <p className={styles.muted}>
        {resource.error
          ? '当前显示最近一次成功读取的任务状态，请重试以获取最新结果。'
          : job.cancel_requested_at && activeJobStatuses.has(job.status)
            ? '已请求取消，正在等待任务结束。'
            : activeJobStatuses.has(job.status)
              ? '任务仍在处理中，页面会自动更新；关闭页面不影响后台任务。'
              : job.status === 'succeeded'
                ? '任务已完成。'
                : job.status === 'failed'
                  ? '任务执行失败，详情见下方原因。'
                  : job.status === 'cancelled'
                    ? '任务已取消。'
                    : '暂时无法识别任务状态，请刷新核对。'}
      </p>
      {job.error_message && (
        <InlineNotice
          tone={activeJobStatuses.has(job.status) ? 'info' : 'danger'}
        >
          {jobErrorMessage(job)}
          {job.error_message === 'DocumentIndexRequiresRebuild' && canWrite && (
            <ButtonLink to={`${base}/indexes`}>前往索引记录</ButtonLink>
          )}
        </InlineNotice>
      )}
      {job.reparse_id &&
        canWrite &&
        !resource.error &&
        (job.status === 'failed' || job.status === 'cancelled') && (
          <div className={styles.actions}>
            <ButtonLink
              to={`${base}/indexes?reparse=${encodeURIComponent(job.reparse_id)}`}
            >
              重试发布此版本
            </ButtonLink>
          </div>
        )}
      {job.document_id && (
        <p>
          文档 <JobDocument job={job} base={base} />
        </p>
      )}
      <div className={styles.jobTimes}>
        <span>创建：{formatDate(job.created_at)}</span>
        <span>开始：{formatDate(job.started_at)}</span>
        <span>结束：{formatDate(job.finished_at)}</span>
      </div>
      <details className={styles.technical}>
        <summary>任务技术信息</summary>
        <code>{job.id}</code>
        {job.target_revision_id && (
          <p>
            目标版本 <code>{job.target_revision_id}</code>
          </p>
        )}
        <p>
          尝试次数：{job.attempt} / {job.max_attempts}
        </p>
      </details>
    </SurfaceCard>
  )
}
