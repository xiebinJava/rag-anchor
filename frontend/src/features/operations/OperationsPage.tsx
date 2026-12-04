import {
  Button,
  DataTable,
  FeedbackState,
  InlineNotice,
  PageHeader,
  StatusBadge,
  SurfaceCard,
  type TableColumn,
} from '@/components/ui'
import { usePolling, useResource } from '@/features/knowledge-bases/useResource'
import { ApiError, apiRequest } from '@/lib/api/client'
import type { components } from '@/lib/api/generated'

type Status = components['schemas']['OpsStatusData']
type Queue = components['schemas']['WorkerQueueHealth'] & { label: string }

const columns: TableColumn<Queue>[] = [
  { key: 'role', label: '队列', render: (row) => row.label },
  {
    key: 'workers',
    label: '可用 Worker',
    render: (row) => `${row.available_workers} / ${row.total_workers}`,
  },
  { key: 'queued', label: '待处理', render: (row) => row.queued },
  {
    key: 'blocked',
    label: '缺少兼容 Worker',
    render: (row) => row.blocked ?? '—',
  },
  { key: 'scheduled', label: '计划等待', render: (row) => row.scheduled },
  {
    key: 'waiting',
    label: '可领取任务最长等待',
    render: (row) =>
      row.oldest_claimable_wait_seconds == null
        ? '—'
        : `${row.oldest_claimable_wait_seconds} 秒`,
  },
  {
    key: 'outcomes',
    label: '近 24 小时成功 / 失败',
    render: (row) => `${row.succeeded_last_24h} / ${row.failed_last_24h}`,
  },
  {
    key: 'alerts',
    label: '告警',
    render: (row) => (
      <div className="form-actions">
        {row.alerts.length === 0 ? (
          <StatusBadge tone={row.enabled ? 'success' : 'neutral'}>
            {row.enabled ? '正常' : '未启用'}
          </StatusBadge>
        ) : (
          row.alerts.map((alert) => (
            <StatusBadge key={alert} tone="warning">
              {alert === 'worker_unavailable'
                ? 'Worker 不可用'
                : '任务等待过久'}
            </StatusBadge>
          ))
        )}
      </div>
    ),
  },
]

function loadStatus(signal: AbortSignal) {
  return apiRequest<Status>({ path: '/admin/ops/status', auth: true, signal })
}

function retainSnapshot(error: Error) {
  if (!(error instanceof ApiError)) return false
  const { status, code } = error
  return status === undefined
    ? code === undefined
    : status === 408 || status === 429 || status >= 500
}

export function OperationsPage() {
  const result = useResource('queue-status', loadStatus, 0, retainSnapshot)
  usePolling(result, true, 15_000)
  const queues = result.data?.queues
  const ordinary = queues?.ordinary
  const evaluation = queues?.evaluation
  return (
    <>
      <PageHeader
        title="运行状态"
        actions={
          <Button loading={result.loading} onClick={result.reload}>
            刷新
          </Button>
        }
      />
      {result.error && queues && (
        <InlineNotice>暂时无法刷新，当前显示上次成功读取的数据。</InlineNotice>
      )}
      {result.error && !queues ? (
        <FeedbackState
          kind="error"
          title="暂时无法加载队列状态"
          action={<Button onClick={result.reload}>重试</Button>}
        />
      ) : ordinary && evaluation ? (
        <SurfaceCard>
          <DataTable
            caption="Worker 与任务队列"
            items={[
              { ...ordinary, label: '普通任务' },
              { ...evaluation, label: '评测与评分' },
            ]}
            columns={columns}
            rowKey={(row) => row.label}
          />
        </SurfaceCard>
      ) : result.data ? (
        <FeedbackState kind="empty" title="当前服务未提供队列统计" />
      ) : (
        <FeedbackState kind="loading" title="正在加载队列状态…" />
      )}
    </>
  )
}
