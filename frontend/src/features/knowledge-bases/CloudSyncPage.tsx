import { useCallback, useEffect, useRef, useState } from 'react'
import {
  Button,
  Checkbox,
  DataTable,
  FeedbackState,
  InlineNotice,
  Input,
  SurfaceCard,
  type TableColumn,
} from '@/components/ui'
import { ApiError, apiRequest } from '@/lib/api/client'
import type { components } from '@/lib/api/generated'
import { cancelJob } from './api'
import { useKnowledgeBaseDetail } from './KnowledgeBaseDetailLayout'
import { formatDate } from './presentation'
import { usePolling, useResource } from './useResource'
import detail from './KnowledgeBaseDetail.module.css'

type Schemas = components['schemas']
type Schedule = Schemas['ScheduleData']
type Run = Schemas['CloudSyncRunData']
const pageSize = 20

function SyncSettings({
  status,
  saving,
  save,
}: {
  status: Schedule
  saving: boolean
  save: (body: Schemas['ScheduleUpdate']) => void
}) {
  const [minutes, setMinutes] = useState(String(status.interval_minutes))
  const [enabled, setEnabled] = useState(status.enabled)
  const [adopt, setAdopt] = useState(status.adopt_existing)
  const [error, setError] = useState('')
  return (
    <SurfaceCard className={detail.content}>
      <h3>同步计划</h3>
      <form
        className={detail.content}
        onSubmit={(event) => {
          event.preventDefault()
          const value = Number(minutes)
          if (!Number.isInteger(value) || value < 15 || value > 1440) {
            setError('请输入 15 到 1440 之间的整数。')
            return
          }
          save({
            enabled,
            interval_minutes: value,
            adopt_existing: adopt,
            expected_version: status.version,
          })
        }}
      >
        <Input
          label="同步间隔（分钟）"
          type="number"
          min={15}
          max={1440}
          value={minutes}
          disabled={saving}
          error={error || undefined}
          onChange={(event) => {
            setMinutes(event.target.value)
            setError('')
          }}
        />
        <Checkbox
          label="启用定时同步"
          checked={enabled}
          disabled={saving}
          onChange={(event) => setEnabled(event.target.checked)}
        />
        <Checkbox
          label="接管同一范围内已导入的飞书文档"
          checked={adopt}
          disabled={saving}
          onChange={(event) => setAdopt(event.target.checked)}
        />
        <div className={detail.formFooter}>
          <span>
            {status.next_run_at
              ? '下次运行 ' + formatDate(status.next_run_at)
              : '定时同步已暂停'}
          </span>
          <Button type="submit" loading={saving}>
            保存计划
          </Button>
        </div>
      </form>
    </SurfaceCard>
  )
}

export function CloudSyncPage() {
  const { kb } = useKnowledgeBaseDetail()
  const base = `/admin/knowledge-bases/${encodeURIComponent(kb.id)}`
  const schedulePath = base + '/cloud-sync-schedule'
  const runsPath = base + '/cloud-sync-runs'
  const [offset, setOffset] = useState(0)
  const fetchStatus = useCallback(
    (signal: AbortSignal) =>
      apiRequest<Schedule>({ path: schedulePath, auth: true, signal }),
    [schedulePath],
  )
  const status = useResource(schedulePath, fetchStatus, 0, false)
  const hasScope = Boolean(status.data)
  const fetchRuns = useCallback(
    (signal: AbortSignal) =>
      hasScope
        ? apiRequest<Schemas['CloudSyncRunPage']>({
            path: runsPath,
            auth: true,
            params: { offset, limit: pageSize },
            signal,
          })
        : Promise.resolve(null),
    [runsPath, offset, hasScope],
  )
  const runs = useResource(`${runsPath}-${offset}`, fetchRuns, 0, false)
  const active = status.data?.active_job_id
  usePolling(status, Boolean(active))
  const runsInProgress = runs.data?.items.some(
    (run) => run.status === 'pending' || run.status === 'running',
  )
  usePolling(runs, Boolean(active || runsInProgress))
  const request = useRef<AbortController | null>(null)
  const key = useRef<{ id: string; retry?: string }>()
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  useEffect(() => () => request.current?.abort(), [])

  async function execute(action: (signal: AbortSignal) => Promise<unknown>) {
    if (request.current) return
    const controller = new AbortController()
    request.current = controller
    setBusy(true)
    setError('')
    try {
      await action(controller.signal)
    } catch (failure) {
      if (!controller.signal.aborted) {
        setError(
          failure instanceof ApiError && failure.status === 503
            ? '同步暂不可用。请检查 Worker 状态或稍后重试。'
            : '同步状态可能已变化。请核对后重试。',
        )
      }
    } finally {
      request.current = null
      if (!controller.signal.aborted) {
        status.reload()
        runs.reload()
        setBusy(false)
      }
    }
  }

  function launch(retry?: string) {
    if (!key.current || key.current.retry !== retry)
      key.current = { id: crypto.randomUUID(), retry }
    const current = key.current
    void execute(async (signal) => {
      await apiRequest<Schemas['RunReceipt']>({
        path: runsPath,
        auth: true,
        method: 'POST',
        signal,
        data: {
          client_request_id: current.id,
          retry_run_id: retry,
        } satisfies Schemas['SyncLaunch'],
      })
      if (!signal.aborted) {
        key.current = undefined
        setOffset(0)
      }
    })
  }

  const columns: TableColumn<Run>[] = [
    {
      key: 'started',
      label: '开始时间',
      render: (run) => formatDate(run.started_at),
    },
    {
      key: 'trigger',
      label: '触发方式',
      render: (run) => (run.trigger === 'scheduled' ? '定时' : '手动'),
    },
    {
      key: 'scan',
      label: '目录扫描',
      render: (run) => (run.scan_complete ? '完整' : '未完成'),
    },
    {
      key: 'result',
      label: '结果',
      render: (run) =>
        `完成 ${run.success_count} · 跳过 ${run.skip_count} · 失败 ${run.fail_count}`,
    },
    {
      key: 'status',
      label: '状态',
      render: (run) =>
        ({
          pending: '排队中',
          running: '执行中',
          succeeded: '成功',
          failed: run.success_count ? '部分完成' : '失败',
          cancelled: '已取消',
        })[run.status] ?? run.status,
    },
    {
      key: 'action',
      label: '操作',
      render: (run) =>
        ['failed', 'cancelled'].includes(run.status) &&
        status.data?.available ? (
          <Button
            disabled={busy || Boolean(active)}
            onClick={() => launch(run.id)}
          >
            重试
          </Button>
        ) : null,
    },
  ]

  return (
    <section className={detail.content} aria-labelledby="cloud-sync-title">
      <div className={detail.sectionHeading}>
        <div>
          <h2 id="cloud-sync-title">飞书知识源同步</h2>
          <p>按已批准的 Wiki 范围检查和发布文档更新。</p>
        </div>
        {status.data?.available && (
          <Button
            variant="primary"
            disabled={busy || Boolean(active)}
            onClick={() => launch()}
          >
            立即同步
          </Button>
        )}
      </div>
      {status.loading && !status.data ? (
        <FeedbackState kind="loading" title="正在加载同步设置…" />
      ) : status.error instanceof ApiError && status.error.status === 404 ? (
        <FeedbackState kind="empty" title="当前知识库暂无已批准的飞书知识源" />
      ) : !status.data ? (
        <FeedbackState
          kind="error"
          title="暂时无法加载同步设置"
          action={<Button onClick={status.reload}>重试</Button>}
        />
      ) : (
        <>
          {!status.data.available && (
            <InlineNotice>
              当前没有可执行同步的 Worker，或部署尚未启用同步。
            </InlineNotice>
          )}
          {status.data.blocked_until &&
            Date.parse(status.data.blocked_until) > Date.now() && (
              <InlineNotice>
                飞书已限流，最早可在 {formatDate(status.data.blocked_until)}{' '}
                后重试。
              </InlineNotice>
            )}
          {status.data.paused_reason === 'source_access_revoked' && (
            <InlineNotice tone="danger">
              飞书授权已失效，计划暂停。
            </InlineNotice>
          )}
          <SyncSettings
            key={status.data.version}
            status={status.data}
            saving={busy}
            save={(body) =>
              void execute((signal) =>
                apiRequest({
                  path: schedulePath,
                  method: 'PUT',
                  data: body,
                  auth: true,
                  signal,
                }),
              )
            }
          />
          {active && (
            <InlineNotice
              action={
                <Button
                  disabled={busy}
                  onClick={() =>
                    void execute((signal) => cancelJob(active, signal))
                  }
                >
                  取消同步
                </Button>
              }
            >
              有一个同步任务正在执行或排队。
            </InlineNotice>
          )}
          <SurfaceCard className={detail.content}>
            <h3>同步记录</h3>
            {runs.error ? (
              <InlineNotice
                tone="danger"
                action={<Button onClick={runs.reload}>重试</Button>}
              >
                暂时无法读取同步记录。
              </InlineNotice>
            ) : (
              <DataTable
                columns={columns}
                items={runs.data?.items ?? []}
                rowKey={(run) => run.id}
                caption="飞书同步记录"
              />
            )}
            <div className={detail.formFooter}>
              <Button
                disabled={offset === 0 || runs.loading}
                onClick={() => setOffset(Math.max(0, offset - pageSize))}
              >
                上一页
              </Button>
              <Button
                disabled={!runs.data?.has_more || runs.loading}
                onClick={() => setOffset(offset + pageSize)}
              >
                下一页
              </Button>
            </div>
          </SurfaceCard>
        </>
      )}
      {error && <InlineNotice tone="danger">{error}</InlineNotice>}
    </section>
  )
}
