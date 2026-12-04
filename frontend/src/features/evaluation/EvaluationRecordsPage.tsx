import { useCallback } from 'react'
import { Link, useSearchParams } from 'react-router-dom'
import {
  Button,
  DataTable,
  FeedbackState,
  PageHeader,
  Pagination,
  Select,
  SurfaceCard,
  type TableColumn,
} from '@/components/ui'
import {
  parsePageOffset,
  usePageBounds,
} from '@/features/knowledge-bases/pagination'
import {
  formatDate,
  DomainStatus,
} from '@/features/knowledge-bases/presentation'
import { useKnowledgeBases } from '@/features/knowledge-bases/useKnowledgeBases'
import { useResource } from '@/features/knowledge-bases/useResource'
import { EvaluationTabs } from './EvaluationTabs'
import { listRuns, type RunData, type RunListFilter } from './runApi'
import styles from './EvaluationPage.module.css'

const pageSize = 20
const statuses = [
  { value: '', label: '全部状态' },
  { value: 'pending', label: '待处理' },
  { value: 'running', label: '执行中' },
  { value: 'succeeded', label: '已完成' },
  { value: 'failed', label: '失败' },
  { value: 'cancelled', label: '已取消' },
]
const columns: TableColumn<RunData>[] = [
  {
    key: 'dataset',
    label: '评测集',
    className: styles.longCell,
    render: (item) => (
      <div className={styles.evidence}>
        <Link
          className="ui-text-link"
          to={'/evaluation/runs/' + encodeURIComponent(item.run_id)}
        >
          {item.dataset_name}
        </Link>
        <span>第 {item.dataset_version_number} 版</span>
      </div>
    ),
  },
  {
    key: 'library',
    label: '知识库',
    className: styles.longCell,
    render: (item) => item.knowledge_base_name,
  },
  {
    key: 'progress',
    label: '进度',
    render: (item) => item.completed_count + ' / ' + item.case_count,
  },
  {
    key: 'errors',
    label: '执行错误',
    render: (item) => item.execution_error_count,
  },
  {
    key: 'status',
    label: '状态',
    render: (item) => <DomainStatus status={item.status} />,
  },
  {
    key: 'created',
    label: '发起时间',
    className: 'ui-table__nowrap',
    render: (item) => formatDate(item.created_at),
  },
]

export function EvaluationRecordsPage() {
  const libraries = useKnowledgeBases()
  const [params, setParams] = useSearchParams()
  const rawStatus = params.get('status') ?? ''
  const status = (
    statuses.some((item) => item.value === rawStatus) ? rawStatus : ''
  ) as RunListFilter['status']
  const dataset = params.get('dataset_id') ?? ''
  const library = params.get('knowledge_base_id') ?? ''
  const offset = parsePageOffset(params.get('offset'), pageSize)
  const load = useCallback(
    (signal: AbortSignal) =>
      listRuns(
        {
          limit: pageSize,
          offset,
          dataset_id: dataset || undefined,
          knowledge_base_id: library || undefined,
          status: status || undefined,
        },
        signal,
      ),
    [dataset, library, status, offset],
  )
  const result = useResource(params.toString(), load, 0, false)

  const update = useCallback(
    (key: string, value: string | number, replace = false) => {
      setParams(
        (previous) => {
          const next = new URLSearchParams(previous)
          if (key !== 'offset') next.delete('offset')
          if (value) next.set(key, String(value))
          else next.delete(key)
          return next
        },
        { replace },
      )
    },
    [setParams],
  )
  const correctPage = useCallback(
    (value: number) => update('offset', value, true),
    [update],
  )
  const loading = !result.current || result.loading
  const correctingOffset = usePageBounds(
    offset,
    pageSize,
    !loading && !result.error ? result.data?.total : undefined,
    correctPage,
  )
  return (
    <section className={styles.workspace} aria-label="评测记录">
      <EvaluationTabs />
      <PageHeader
        title="评测记录"
        actions={<Button onClick={result.reload}>刷新</Button>}
      />
      <div className={styles.toolbar}>
        <Select
          label="知识库"
          value={library}
          options={[
            { value: '', label: '全部知识库' },
            ...libraries.items.map((item) => ({
              value: item.id,
              label: item.name,
            })),
          ]}
          onChange={(event) => update('knowledge_base_id', event.target.value)}
        />
        <Select
          label="任务状态"
          value={status ?? ''}
          options={statuses}
          onChange={(event) => update('status', event.target.value)}
        />
        {dataset && (
          <Button onClick={() => update('dataset_id', '')}>查看全部题集</Button>
        )}
      </div>
      {result.error ? (
        <FeedbackState
          kind="error"
          title="评测记录加载失败"
          action={<Button onClick={result.reload}>重试</Button>}
        />
      ) : correctingOffset || !result.data ? (
        <FeedbackState
          kind="loading"
          title={correctingOffset ? '正在返回有效页码…' : '正在加载评测记录'}
        />
      ) : (
        <>
          {result.data.items.length ? (
            <DataTable
              caption="评测记录"
              items={result.data.items}
              columns={columns}
              rowKey={(item) => item.run_id}
              loading={loading}
            />
          ) : (
            <SurfaceCard>
              <FeedbackState kind="empty" title="暂无符合条件的评测" />
            </SurfaceCard>
          )}
          {(result.data.total > pageSize || offset > 0) && (
            <Pagination
              total={result.data.total}
              offset={offset}
              limit={pageSize}
              label="评测记录分页"
              loading={loading}
              onChange={(value) => update('offset', value)}
            />
          )}
        </>
      )}
    </section>
  )
}
