import { useCallback, useState } from 'react'
import { ArrowLeft, RefreshCw } from 'lucide-react'
import { Link, useParams, useSearchParams } from 'react-router-dom'
import {
  Button,
  ButtonLink,
  DataTable,
  FeedbackState,
  InlineNotice,
  Modal,
  PageHeader,
  Pagination,
  StatusBadge,
  SurfaceCard,
  type TableColumn,
} from '@/components/ui'
import {
  DomainStatus,
  formatDate,
} from '@/features/knowledge-bases/presentation'
import { usePolling, useResource } from '@/features/knowledge-bases/useResource'
import { ApiError } from '@/lib/api/client'
import {
  cancelRun,
  readRunCases,
  submitScoring,
  type RunCase,
  type RunData,
} from './runApi'
import { EvaluationTabs } from './EvaluationTabs'
import { ScoringResults, scoringColumn } from './ScoringResults'
import { EvidenceDialog } from './EvidenceDialog'
import {
  formatPercent,
  rateLabels,
  retrievalStrategyLabel,
} from './metricPresentation'
import { EvaluationDocumentScope } from './EvaluationDocumentScope'
import styles from './EvaluationPage.module.css'

const pageSize = 20
const stages: Record<string, string> = {
  pending: '待执行',
  started: '执行中',
  succeeded: '完成',
  skipped: '已跳过',
  failed: '失败',
  unknown: '调用结果未确认',
  not_run: '未执行',
}
const results: Record<string, string> = {
  completed_with_errors: '已完成，部分阶段有执行错误。',
  evaluation_document_scope_unavailable:
    '限定范围内有文档已停用、删除或未发布，评测已终止。',
  evaluation_snapshot_changed: '发布快照或来源权限已改变，评测已终止。',
  evaluation_embedding_identity_mismatch:
    '构建索引与查询使用的向量模型版本不一致，评测已终止。',
  evaluation_model_changed: '本轮观测到的模型部署版本发生变化，评测已终止。',
  evaluation_execution_failed: '执行异常，已保存可用结果。',
  evaluation_no_valid_results: '本轮未取得可用的阶段结果。',
  evaluation_worker_unavailable: '等待兼容 Worker 超时。',
  evaluation_lease_expired: '任务租约已耗尽，已保留可用结果。',
}

function retainEvaluationProgress(error: Error) {
  if (!(error instanceof ApiError)) return false
  const { status, code } = error
  return status === undefined
    ? code === undefined
    : status === 408 || status === 429 || status >= 500
}

type MetricRow = { label: string; value: string; coverage: string }
const metricColumns: TableColumn<MetricRow>[] = [
  { key: 'label', label: '指标', render: (item) => item.label },
  { key: 'value', label: '结果', render: (item) => item.value },
  { key: 'coverage', label: '覆盖或样本', render: (item) => item.coverage },
]
const rateKeys = Object.keys(rateLabels) as (keyof typeof rateLabels)[]

function RunMetrics({ metrics }: { metrics: RunData['metrics'] }) {
  const rates = rateKeys.flatMap((key) => {
    const rate = metrics[key]
    if (!rate || (key === 'citation_evidence_hit' && rate.applicable === 0))
      return []
    return [
      {
        label: rateLabels[key],
        value:
          rate.value === null
            ? '—'
            : formatPercent(rate.value) +
              ' · ' +
              rate.numerator +
              '/' +
              rate.denominator,
        coverage:
          rate.applicable === 0
            ? '无适用题目'
            : rate.denominator +
              '/' +
              rate.applicable +
              ' · ' +
              formatPercent(rate.coverage),
      },
    ]
  })
  const latencies = [
    { label: '召回耗时', metric: metrics.retrieval_latency },
    { label: '生成耗时', metric: metrics.answer_latency },
  ].map(({ label, metric: { p50_ms: p50, p95_ms: p95, samples } }) => ({
    label,
    value:
      p50 === null || p95 === null
        ? '—'
        : 'P50 ' + Math.round(p50) + ' ms · P95 ' + Math.round(p95) + ' ms',
    coverage: samples + ' 个样本',
  }))
  return (
    <SurfaceCard className={styles.form}>
      <h2>评测汇总</h2>
      <DataTable
        caption="本轮指标"
        columns={metricColumns}
        items={[...rates, ...latencies]}
        rowKey={(item) => item.label}
      />
    </SurfaceCard>
  )
}

function evidenceLink(caseId: string, chunkId: string) {
  return {
    search:
      '?' +
      new URLSearchParams({ case_id: caseId, chunk_id: chunkId }).toString(),
  }
}

const columns: TableColumn<RunCase>[] = [
  {
    key: 'case',
    label: '题号',
    className: styles.caseId,
    render: (item) => item.case_id,
  },
  {
    key: 'question',
    label: '问题与参考答案',
    className: styles.longCell,
    render: (item) =>
      'user_input' in item ? (
        <div className={styles.evidence}>
          <strong>{item.user_input}</strong>
          <EvaluationDocumentScope documentIds={item.document_ids} />
          <span>
            {item.reference ?? (item.expected_no_answer ? '应无答案' : '—')}
          </span>
        </div>
      ) : (
        <StatusBadge tone="warning">标注或命中来源不可用</StatusBadge>
      ),
  },
  {
    key: 'retrieval',
    label: '召回',
    className: styles.longCell,
    render: (item) => (
      <div className={styles.evidence}>
        <span>{stages[item.retrieval_status] ?? item.retrieval_status}</span>
        {'hits' in item && item.retrieval_status === 'succeeded' && (
          <>
            {(item.retrieval_query_count ?? 0) > 1 && (
              <span>原问题 + 2 个子问题</span>
            )}
            {item.required_evidence?.length ? (
              <>
                <span>
                  命中{' '}
                  {
                    item.required_evidence.filter(
                      (evidence) => evidence.rank != null,
                    ).length
                  }
                  {' / '}
                  {item.required_evidence.length} 条必需证据
                </span>
                <ol className={styles.feedbackList}>
                  {item.required_evidence.map((evidence) => (
                    <li
                      key={JSON.stringify([
                        evidence.expected_document,
                        evidence.evidence_anchor,
                      ])}
                    >
                      <div className={styles.evidence}>
                        <strong>{evidence.expected_document}</strong>
                        <span>{evidence.evidence_anchor}</span>
                        {evidence.matched_anchor &&
                          evidence.matched_anchor !==
                            evidence.evidence_anchor && (
                            <span>
                              命中等价原文 · {evidence.matched_anchor}
                            </span>
                          )}
                        <span>
                          {evidence.rank != null
                            ? '第 ' + evidence.rank + ' 名'
                            : evidence.candidate_rank != null
                              ? '候选第 ' +
                                evidence.candidate_rank +
                                ' 名，未进入最终结果'
                              : item.retrieval_query_count != null
                                ? '候选未命中'
                                : '未命中'}
                          {' · '}
                          {evidence.cited == null
                            ? '待校验引用'
                            : evidence.cited
                              ? '已引用'
                              : '未引用'}
                        </span>
                        {evidence.chunk_id && evidence.rank != null && (
                          <Link
                            className="ui-text-link"
                            to={evidenceLink(item.case_id, evidence.chunk_id)}
                          >
                            {evidence.matched_anchor && evidence.cited
                              ? '查看引用原文'
                              : '查看证据原文'}
                          </Link>
                        )}
                      </div>
                    </li>
                  ))}
                </ol>
              </>
            ) : (
              <span>
                {item.evidence_rank
                  ? '证据第 ' + item.evidence_rank + ' 名'
                  : item.expected_no_answer
                    ? '应无答案'
                    : '未命中原文依据'}
              </span>
            )}
            <span>{item.hits.length} 条命中</span>
            {item.hits.map((hit) => (
              <Link
                key={hit.chunk_id}
                className="ui-text-link"
                to={evidenceLink(item.case_id, hit.chunk_id)}
              >
                查看第 {hit.rank} 名原文
              </Link>
            ))}
          </>
        )}
      </div>
    ),
  },
  {
    key: 'answer',
    label: '实际回答',
    className: styles.longCell,
    render: (item) => (
      <div className={styles.evidence}>
        {'answer' in item && (item.answer || item.no_answer) ? (
          <>
            <span>{item.answer ?? '无答案'}</span>
            {item.generation_status === 'skipped' && <span>已跳过生成</span>}
            <span>{item.citation_chunk_ids.length} 条引用</span>
            {item.citation_chunk_ids.map((chunk, index) => (
              <Link
                key={chunk}
                className="ui-text-link"
                to={evidenceLink(item.case_id, chunk)}
              >
                查看引用 {index + 1}
              </Link>
            ))}
          </>
        ) : (
          <span>
            {stages[item.generation_status] ?? item.generation_status}
          </span>
        )}
      </div>
    ),
  },
]

function RunDetail({ id }: { id: string }) {
  const [params, setParams] = useSearchParams()
  const evidenceCase = params.get('case_id')
  const evidenceChunk = params.get('chunk_id')
  const [offset, setOffset] = useState(0)
  const [confirming, setConfirming] = useState(false)
  const [cancelling, setCancelling] = useState(false)
  const [cancelError, setCancelError] = useState(false)
  const [scoringSubmitting, setScoringSubmitting] = useState(false)
  const [scoringError, setScoringError] = useState<string | null>(null)
  const load = useCallback(
    async (signal: AbortSignal) => {
      const cases = await readRunCases(id, offset, pageSize, signal)
      return { run: cases.run, cases }
    },
    [id, offset],
  )
  const result = useResource(
    id + ':' + offset,
    load,
    0,
    retainEvaluationProgress,
  )
  const data = result.data
  const working = data && ['pending', 'running'].includes(data.run.status)
  const scoringWorking = ['pending', 'running'].includes(
    data?.run.scoring?.status ?? '',
  )
  usePolling(result, Boolean((working || scoringWorking) && !result.loading))

  async function score() {
    if (!data || result.error || scoringSubmitting) return
    setScoringSubmitting(true)
    setScoringError(null)
    try {
      await submitScoring(id, data.run.scoring?.job_id)
    } catch (error) {
      setScoringError(
        error instanceof ApiError && error.status === 503
          ? '评分 Worker 或原文暂不可用，请稍后重试。'
          : '无法提交评分，请刷新确认任务状态。',
      )
    } finally {
      result.reload()
      setScoringSubmitting(false)
    }
  }

  async function cancel() {
    if (!data) return
    setCancelling(true)
    setCancelError(false)
    try {
      await cancelRun(data.run.job_id)
      setConfirming(false)
    } catch {
      setCancelError(true)
    } finally {
      setCancelling(false)
      result.reload()
    }
  }

  return (
    <section aria-label="评测详情" className={styles.workspace}>
      <EvaluationTabs />
      <div>
        <ButtonLink to="/evaluation/runs" variant="ghost">
          <ArrowLeft size={16} aria-hidden="true" /> 返回评测记录
        </ButtonLink>
      </div>
      <PageHeader
        title={data?.run.dataset_name ?? '评测详情'}
        description={
          data
            ? data.run.knowledge_base_name +
              ' · 第 ' +
              data.run.dataset_version_number +
              ' 版 · ' +
              retrievalStrategyLabel(data.run.retrieval_strategy)
            : undefined
        }
        actions={
          <>
            <Button
              onClick={result.reload}
              loading={result.loading && data !== null}
            >
              <RefreshCw size={16} aria-hidden="true" /> 刷新
            </Button>
            {working && !data.run.cancellation_requested && (
              <Button
                disabled={Boolean(result.error)}
                onClick={() => {
                  setCancelError(false)
                  setConfirming(true)
                }}
              >
                取消评测
              </Button>
            )}
          </>
        }
      />
      {result.error && !data ? (
        <FeedbackState
          kind="error"
          title={
            result.error instanceof ApiError && result.error.status === 403
              ? '当前无法访问评测来源'
              : '无法加载评测详情'
          }
          action={<Button onClick={result.reload}>重试</Button>}
        />
      ) : !data ? (
        <FeedbackState kind="loading" title="正在加载评测" />
      ) : (
        <>
          {result.error && (
            <InlineNotice>暂时无法刷新，已保留上次确认的进度。</InlineNotice>
          )}
          <SurfaceCard className={styles.form}>
            <dl className={styles.runFacts}>
              <div>
                <dt>任务状态</dt>
                <dd>
                  <DomainStatus status={data.run.status} />
                </dd>
              </div>
              <div>
                <dt>已完成</dt>
                <dd>
                  {data.run.completed_count} / {data.run.case_count} 道题
                </dd>
              </div>
              <div>
                <dt>执行错误</dt>
                <dd>{data.run.execution_error_count} 道题</dd>
              </div>
              <div>
                <dt>发起时间</dt>
                <dd>{formatDate(data.run.created_at)}</dd>
              </div>
            </dl>
            {data.run.waiting_reason === 'waiting_for_compatible_worker' && (
              <InlineNotice>等待兼容的评测 Worker。</InlineNotice>
            )}
            {data.run.cancellation_requested && working && (
              <InlineNotice>已请求取消。</InlineNotice>
            )}
            {data.run.terminal_reason && results[data.run.terminal_reason] && (
              <InlineNotice>{results[data.run.terminal_reason]}</InlineNotice>
            )}
          </SurfaceCard>
          <RunMetrics metrics={data.run.metrics} />
          {(data.run.status === 'succeeded' || data.run.scoring) && (
            <ScoringResults
              run={data.run}
              submit={score}
              submitting={scoringSubmitting || result.loading}
              disabled={Boolean(result.error)}
              error={scoringError}
            />
          )}
          <DataTable
            caption="逐题评测"
            columns={data.run.scoring ? [...columns, scoringColumn] : columns}
            items={data.cases.items}
            rowKey={(item) => item.case_id}
            loading={result.loading}
          />
          {data.cases.total > pageSize && (
            <Pagination
              total={data.cases.total}
              offset={offset}
              limit={pageSize}
              onChange={setOffset}
            />
          )}
        </>
      )}
      {evidenceCase && evidenceChunk && data && (
        <EvidenceDialog
          runId={id}
          caseId={evidenceCase}
          chunkId={evidenceChunk}
          restricted={data.cases.items.some(
            (item) =>
              item.case_id === evidenceCase && item.status === 'restricted',
          )}
          onClose={() => setParams({}, { replace: true })}
        />
      )}
      {confirming && data && (
        <Modal
          open
          title="取消评测"
          onClose={() => setConfirming(false)}
          dismissible={!cancelling}
          footer={
            <>
              <Button
                disabled={cancelling}
                onClick={() => setConfirming(false)}
              >
                继续运行
              </Button>
              <Button
                variant="danger"
                loading={cancelling}
                onClick={() => void cancel()}
              >
                确认取消
              </Button>
            </>
          }
        >
          <p>取消后可查看已保存的结果。</p>
          {cancelError && (
            <InlineNotice tone="danger">
              无法确认取消结果，请刷新任务状态。
            </InlineNotice>
          )}
        </Modal>
      )}
    </section>
  )
}

export function EvaluationRunPage() {
  const { runId = '' } = useParams()
  return <RunDetail id={runId} key={runId} />
}
