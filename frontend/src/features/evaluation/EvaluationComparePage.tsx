import { useCallback, useState, type FormEvent } from 'react'
import { Link, useSearchParams } from 'react-router-dom'
import {
  Button,
  DataTable,
  FeedbackState,
  InlineNotice,
  PageHeader,
  Pagination,
  Select,
  StatusBadge,
  SurfaceCard,
  type TableColumn,
} from '@/components/ui'
import { usePageBounds } from '@/features/knowledge-bases/pagination'
import { formatDate } from '@/features/knowledge-bases/presentation'
import { useResource } from '@/features/knowledge-bases/useResource'
import { EvaluationTabs } from './EvaluationTabs'
import {
  formatPercent,
  rateLabels,
  retrievalStrategyLabel,
} from './metricPresentation'
import {
  compareEvaluations,
  listRuns,
  type Comparison,
  type ComparisonCase,
  type Rate,
} from './runApi'
import {
  ScoringCase,
  ScoringMean,
  scoreValue,
  scoringLabels,
} from './ScoringResults'
import { EvaluationDocumentScope } from './EvaluationDocumentScope'
import styles from './EvaluationPage.module.css'

const reasons: Record<string, string> = {
  cross_library_observation: '跨库观测',
  run_not_completed: '至少一轮未正常完成',
  source_restricted: '存在受限来源',
  dataset_changed: '题集版本或内容不同',
  retrieval_parameters_changed: '检索参数不同',
  evaluation_rules_changed: '检索或评分规则已变化',
  retrieval_versions_unverified: '历史运行缺少各路检索器版本',
  access_scope_changed: '运行时的有效授权范围不同',
  corpus_changed: '评测语料不同',
  ambiguous_corpus: '存在无法唯一配对的文档',
  same_chunk_configuration: '实际发布配置相同',
  strategy_corpus_changed: '检索策略对照要求使用同一已发布索引',
  no_applicable_cases: '无适用题目',
  incomplete_stage_coverage: '阶段覆盖不足',
  different_metric_cases: '两侧指标分母题目不一致',
  embedding_identity_unverified: '向量部署版本待核实',
  embedding_identity_changed: '向量部署版本已变化',
  answer_configuration_changed: '回答提示词或参数已变化',
  answer_configuration_unverified: '网关实际使用的提示词与参数待核实',
  answer_identity_unverified: '回答部署版本待核实',
  answer_identity_changed: '回答部署版本已变化',
  scoring_missing: '一侧尚未评分',
  scoring_configuration_changed: '评分配置不同',
  scoring_not_completed: '评分尚未完成',
  scoring_coverage_incomplete: '评分覆盖不足',
  scoring_identity_changed: '评分实际模型版本不同',
  scoring_identity_unverified: '评分实际模型版本待核实',
}
const labels: Record<string, string> = rateLabels
function RateCell({ value }: { value: Rate }) {
  return (
    <div className={styles.evidence}>
      <strong>
        {value.value === null
          ? '—'
          : formatPercent(value.value) +
            ' · ' +
            value.numerator +
            '/' +
            value.denominator}
      </strong>
      <span>
        {value.applicable
          ? '覆盖 ' +
            value.denominator +
            '/' +
            value.applicable +
            ' · ' +
            formatPercent(value.coverage)
          : '无适用题目'}
      </span>
    </div>
  )
}
function CaseResult({
  item,
  runId,
}: {
  item: ComparisonCase['baseline']
  runId: string
}) {
  if (!item) return '—'
  if (!('hits' in item))
    return <StatusBadge tone="warning">来源受限</StatusBadge>
  const caseId = item.case_id
  function evidencePath(chunkId: string) {
    return (
      '/evaluation/runs/' +
      encodeURIComponent(runId) +
      '?' +
      new URLSearchParams({ case_id: caseId, chunk_id: chunkId }).toString()
    )
  }
  return (
    <div className={styles.evidence}>
      <EvaluationDocumentScope documentIds={item.document_ids} />
      <span>
        {item.retrieval_status === 'succeeded'
          ? item.evidence_rank
            ? '证据第 ' + item.evidence_rank + ' 名'
            : item.expected_no_answer
              ? '应无答案'
              : '未进前 K'
          : '召回未完成'}
      </span>
      {item.reference && (
        <div>
          <strong>参考答案</strong>
          <div>{item.reference}</div>
        </div>
      )}
      <div>
        <strong>实际回答</strong>
        <div>{item.answer ?? (item.no_answer === true ? '无答案' : '—')}</div>
      </div>
      {item.scoring && <ScoringCase scores={item.scoring} />}
      {item.citation_chunk_ids.map((chunkId, index) => (
        <Link key={chunkId} className="ui-text-link" to={evidencePath(chunkId)}>
          查看引用 {index + 1}
        </Link>
      ))}
      {item.hits.length > 0 && (
        <details>
          <summary>查看全部 {item.hits.length} 条召回证据</summary>
          <div className={styles.evidence}>
            {item.hits.map((hit) => (
              <Link
                key={hit.chunk_id}
                className="ui-text-link"
                to={evidencePath(hit.chunk_id)}
              >
                查看第 {hit.rank} 名原文
              </Link>
            ))}
          </div>
        </details>
      )}
    </div>
  )
}

function CompareReport({ report }: { report: Comparison }) {
  const [offset, setOffset] = useState(0)
  const perPage = 20
  const summary =
    report.kind === 'controlled'
      ? '同库分片配置对比'
      : report.kind === 'cross_library'
        ? '跨库观测'
        : '运行观测'
  const metrics = Object.entries(report.metrics)
  const metricColumns: TableColumn<(typeof metrics)[number]>[] = [
    { key: 'metric', label: '指标', render: ([key]) => labels[key] ?? key },
    {
      key: 'baseline',
      label: '基线 A',
      render: ([, metric]) => <RateCell value={metric.baseline} />,
    },
    {
      key: 'candidate',
      label: '候选 B',
      render: ([, metric]) => <RateCell value={metric.candidate} />,
    },
    {
      key: 'delta',
      label: 'B − A',
      render: ([, metric]) =>
        metric.delta === null
          ? (reasons[metric.reason ?? ''] ?? '—')
          : (metric.delta > 0 ? '+' : '') +
            (metric.delta * 100).toFixed(1) +
            ' 个百分点',
    },
  ]
  const scoreMetrics = Object.entries(report.scoring_metrics ?? {})
  const scoreColumns: TableColumn<(typeof scoreMetrics)[number]>[] = [
    {
      key: 'metric',
      label: '指标',
      render: ([key]) =>
        scoringLabels[key as keyof typeof scoringLabels] ?? key,
    },
    {
      key: 'baseline',
      label: '基线 A',
      render: ([, metric]) => <ScoringMean score={metric.baseline} />,
    },
    {
      key: 'candidate',
      label: '候选 B',
      render: ([, metric]) => <ScoringMean score={metric.candidate} />,
    },
    {
      key: 'delta',
      label: 'B − A',
      render: ([, metric]) =>
        metric.delta === null
          ? (reasons[metric.reason ?? ''] ?? '—')
          : (metric.delta > 0 ? '+' : '') + scoreValue(metric.delta),
    },
  ]
  const columns: TableColumn<ComparisonCase>[] = [
    {
      key: 'id',
      label: '题号',
      className: styles.caseId,
      render: (item) => (
        <div className={styles.evidence}>
          <strong>{item.case_id}</strong>
          {item.deteriorated && (
            <StatusBadge tone="warning">排名下降</StatusBadge>
          )}
        </div>
      ),
    },
    {
      key: 'question',
      label: '问题',
      className: styles.longCell,
      render: (item) => {
        const available = [item.baseline, item.candidate].find(
          (row) => row && 'user_input' in row,
        )
        return available && 'user_input' in available
          ? available.user_input
          : '来源受限'
      },
    },
    {
      key: 'baseline',
      label: '基线 A',
      className: styles.longCell,
      render: (item) => (
        <CaseResult item={item.baseline} runId={report.baseline.run_id} />
      ),
    },
    {
      key: 'candidate',
      label: '候选 B',
      className: styles.longCell,
      render: (item) => (
        <CaseResult item={item.candidate} runId={report.candidate.run_id} />
      ),
    },
  ]
  return (
    <>
      <SurfaceCard className={styles.form}>
        <h2>{summary}</h2>
        <dl className={styles.runFacts}>
          <div>
            <dt>基线 A</dt>
            <dd>
              {report.baseline.knowledge_base_name} ·{' '}
              {retrievalStrategyLabel(report.baseline.retrieval_strategy)} ·{' '}
              {formatDate(report.baseline.created_at)}
            </dd>
          </div>
          <div>
            <dt>候选 B</dt>
            <dd>
              {report.candidate.knowledge_base_name} ·{' '}
              {retrievalStrategyLabel(report.candidate.retrieval_strategy)} ·{' '}
              {formatDate(report.candidate.created_at)}
            </dd>
          </div>
        </dl>
        {report.reasons.length > 0 && (
          <InlineNotice>
            {report.reasons
              .map((reason) => reasons[reason] ?? reason)
              .join(' · ')}
          </InlineNotice>
        )}
      </SurfaceCard>
      <DataTable
        caption="评测指标"
        items={metrics}
        columns={metricColumns}
        rowKey={([key]) => key}
      />
      {scoreMetrics.length > 0 && (
        <SurfaceCard className={styles.form}>
          <h2>RAGAS 评分对比</h2>
          <dl className={styles.runFacts}>
            {(
              [
                ['基线 A', report.baseline],
                ['候选 B', report.candidate],
              ] as const
            ).map(([label, run]) => (
              <div key={label}>
                <dt>{label}</dt>
                <dd>
                  {run.scoring
                    ? run.scoring.configuration.judge_model +
                      ' · ' +
                      run.scoring.configuration.judge_version +
                      ' · RAGAS ' +
                      run.scoring.configuration.ragas_version
                    : '尚未评分'}
                </dd>
              </div>
            ))}
          </dl>
          <DataTable
            caption="RAGAS 指标对比"
            items={scoreMetrics}
            columns={scoreColumns}
            rowKey={([key]) => key}
          />
        </SurfaceCard>
      )}
      <SurfaceCard className={styles.form}>
        <h2>实际发布</h2>
        <DataTable
          caption="逐文档发布配置"
          items={report.documents}
          rowKey={(item) =>
            item.baseline?.document_id ??
            item.candidate?.document_id ??
            item.name
          }
          columns={[
            { key: 'doc', label: '文档', render: (item) => item.name },
            {
              key: 'baseline',
              label: 'A 分片配置',
              render: (item) =>
                item.baseline
                  ? item.baseline.chunk_config_hash.slice(0, 12) +
                    ' · ' +
                    item.baseline.chunk_count +
                    ' 片'
                  : '—',
            },
            {
              key: 'candidate',
              label: 'B 分片配置',
              render: (item) =>
                item.candidate
                  ? item.candidate.chunk_config_hash.slice(0, 12) +
                    ' · ' +
                    item.candidate.chunk_count +
                    ' 片'
                  : '—',
            },
            {
              key: 'change',
              label: '变化',
              render: (item) =>
                item.configuration_changed ? (
                  <StatusBadge tone="info">配置变化</StatusBadge>
                ) : (
                  '—'
                ),
            },
          ]}
        />
      </SurfaceCard>
      <DataTable
        caption="逐题对比"
        items={report.cases.slice(offset, offset + perPage)}
        columns={columns}
        rowKey={(item) => item.case_id}
      />
      {report.cases.length > perPage && (
        <Pagination
          total={report.cases.length}
          offset={offset}
          limit={perPage}
          onChange={setOffset}
          label="逐题对比分页"
        />
      )}
    </>
  )
}

function ComparedRuns({ a, b }: { a: string; b: string }) {
  const load = useCallback(
    (signal: AbortSignal) => compareEvaluations(a, b, signal),
    [a, b],
  )
  const result = useResource(JSON.stringify([a, b]), load, 0, false)
  if (result.error)
    return (
      <FeedbackState
        kind="error"
        title="无法读取对比，请核对运行及访问权限"
        action={<Button onClick={result.reload}>重试</Button>}
      />
    )
  if (!result.data)
    return <FeedbackState kind="loading" title="正在核对评测结果" />
  return <CompareReport report={result.data} />
}

function CompareSelection({
  baseline,
  candidate,
  onCompare,
}: {
  baseline: string
  candidate: string
  onCompare: (baseline: string, candidate: string) => void
}) {
  const pair = JSON.stringify([baseline, candidate])
  const [draft, setDraft] = useState<{
    pair: string
    a: string
    b: string
  } | null>(null)
  const a = draft?.pair === pair ? draft.a : baseline
  const b = draft?.pair === pair ? draft.b : candidate
  const [offset, setOffset] = useState(0)
  const pageSize = 100
  const load = useCallback(
    (signal: AbortSignal) => listRuns({ offset, limit: pageSize }, signal),
    [offset],
  )
  const runs = useResource(String(offset), load, 0, false)
  const total = runs.data?.total
  const correctingOffset = usePageBounds(offset, pageSize, total, setOffset)
  const options = [
    { value: '', label: '选择评测运行', disabled: true },
    ...(runs.data?.items ?? []).map((item) => ({
      value: item.run_id,
      label:
        item.dataset_name +
        ' · ' +
        item.knowledge_base_name +
        ' · ' +
        formatDate(item.created_at),
    })),
  ]
  for (const { value, label } of [
    { value: a, label: '已选基线 A' },
    { value: b, label: '已选候选 B' },
  ])
    if (value && !options.some((item) => item.value === value))
      options.push({ value, label })

  function compare(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (!a || !b || a === b) return
    // The browser may return before the newly requested report has rendered.
    setDraft(null)
    onCompare(a, b)
  }
  return (
    <>
      <form className={styles.toolbar} onSubmit={compare}>
        <Select
          label="基线 A"
          value={a}
          options={options}
          onChange={(event) => setDraft({ pair, a: event.target.value, b })}
        />
        <Select
          label="候选 B"
          value={b}
          options={options}
          onChange={(event) => setDraft({ pair, a, b: event.target.value })}
        />
        <Button type="submit" variant="primary" disabled={!a || !b || a === b}>
          查看对比
        </Button>
      </form>
      {runs.error && (
        <InlineNotice
          tone="danger"
          action={<Button onClick={runs.reload}>重试</Button>}
        >
          加载评测记录失败。
        </InlineNotice>
      )}
      {total !== undefined && total > pageSize && !correctingOffset && (
        <Pagination
          total={total}
          offset={offset}
          limit={pageSize}
          loading={runs.loading}
          label="可选评测分页"
          onChange={setOffset}
        />
      )}
    </>
  )
}

export function EvaluationComparePage() {
  const [params, setParams] = useSearchParams()
  const baseline = params.get('baseline_run_id') ?? ''
  const candidate = params.get('candidate_run_id') ?? ''
  const pairKey = JSON.stringify([baseline, candidate])
  return (
    <section className={styles.workspace} aria-label="评测对比">
      <EvaluationTabs />
      <PageHeader title="评测对比" />
      <CompareSelection
        baseline={baseline}
        candidate={candidate}
        onCompare={(a, b) =>
          setParams({ baseline_run_id: a, candidate_run_id: b })
        }
      />
      {baseline && candidate && baseline !== candidate && (
        <ComparedRuns key={pairKey} a={baseline} b={candidate} />
      )}
    </section>
  )
}
