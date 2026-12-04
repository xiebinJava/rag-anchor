import {
  Button,
  DataTable,
  InlineNotice,
  SurfaceCard,
  type TableColumn,
} from '@/components/ui'
import { DomainStatus } from '@/features/knowledge-bases/presentation'
import type { components } from '@/lib/api/generated'
import type { RunCase, RunData } from './runApi'
import styles from './EvaluationPage.module.css'

type ScoreMean = components['schemas']['ScoreMean']
type CaseScores = components['schemas']['CaseScores']
type MetricScore = components['schemas']['MetricScore']

export const scoringLabels = {
  faithfulness: '忠实度',
  answer_correctness: '答案正确性',
}

const reasons: Record<string, string> = {
  not_applicable: '应无答案题',
  answer_unavailable: '无可评分回答',
  source_unavailable: '原文不可读',
  no_statements: '未提取到可评事实',
  invalid_score: '评分输出无效',
  scoring_timeout: '评分超时',
  scoring_error: '评分调用失败',
  scoring_worker_unavailable: '等待评分 Worker 超时',
  scoring_worker_error: '评分任务执行失败',
  lease_expired: '评分任务租约已结束',
}

const actionLabels = {
  start: '开始评分',
  retry: '重试评分',
  rescore: '按新配置评分',
}

export function scoreValue(value: number | null | undefined) {
  return value?.toFixed(3) ?? '—'
}

export function ScoringMean({ score }: { score: ScoreMean }) {
  return (
    <div className={styles.evidence}>
      <strong>{scoreValue(score.mean)}</strong>
      <span>
        {score.applicable
          ? '覆盖 ' + score.scored + '/' + score.applicable
          : '无适用题目'}
      </span>
    </div>
  )
}

function scoreDescription(metric: MetricScore) {
  return metric.value != null
    ? scoreValue(metric.value)
    : (reasons[metric.reason ?? ''] ?? '未评分')
}

export function ScoringCase({
  scores,
}: {
  scores: CaseScores | null | undefined
}) {
  if (!scores) return '—'
  if (scores.faithfulness.reason === 'not_applicable') return '应无答案题'
  return (
    <div className={styles.evidence}>
      <span>忠实度 {scoreDescription(scores.faithfulness)}</span>
      <span>答案正确性 {scoreDescription(scores.answer_correctness)}</span>
    </div>
  )
}

export const scoringColumn: TableColumn<RunCase> = {
  key: 'scoring',
  label: 'RAGAS 评分',
  render: (item) =>
    'user_input' in item ? <ScoringCase scores={item.scoring} /> : '—',
}

export function ScoringResults({
  run,
  submitting,
  disabled,
  error,
  submit,
}: {
  run: RunData
  submitting: boolean
  disabled: boolean
  error: string | null
  submit: () => void
}) {
  const scoring = run.scoring
  const action = run.scoring_action
  const columns: TableColumn<[string, ScoreMean]>[] = [
    {
      key: 'metric',
      label: '指标',
      render: ([key]) =>
        scoringLabels[key as keyof typeof scoringLabels] ?? key,
    },
    {
      key: 'score',
      label: '平均分及覆盖',
      render: ([, score]) => <ScoringMean score={score} />,
    },
  ]
  return (
    <SurfaceCard className={styles.form} aria-label="RAGAS 评分">
      <h2>RAGAS 评分</h2>
      {scoring ? (
        <>
          <dl className={styles.runFacts}>
            <div>
              <dt>评分状态</dt>
              <dd>
                <DomainStatus status={scoring.status} />
              </dd>
            </div>
            <div>
              <dt>评审模型</dt>
              <dd>
                <span>{scoring.configuration.judge_model}</span> ·{' '}
                {scoring.configuration.judge_version}
              </dd>
            </div>
            <div>
              <dt>评测工具</dt>
              <dd>RAGAS {scoring.configuration.ragas_version}</dd>
            </div>
          </dl>
          {scoring.status === 'pending' && (
            <InlineNotice>正在等待评分 Worker</InlineNotice>
          )}
          {scoring.rules_outdated && (
            <InlineNotice>这批分数使用旧版评分规则。</InlineNotice>
          )}
          {scoring.reason && (
            <InlineNotice>
              {reasons[scoring.reason] ?? '评分尚未完成'}
            </InlineNotice>
          )}
          <DataTable
            caption="RAGAS 指标"
            columns={columns}
            items={Object.entries(scoring.metrics)}
            rowKey={([key]) => key}
          />
        </>
      ) : !run.scoring_enabled ? (
        <InlineNotice>尚未启用 RAGAS 评分。</InlineNotice>
      ) : !action ? (
        <InlineNotice>本轮没有可用于评分的有答案题。</InlineNotice>
      ) : null}
      {error && <InlineNotice tone="danger">{error}</InlineNotice>}
      {action && (
        <div>
          <Button onClick={submit} loading={submitting} disabled={disabled}>
            {actionLabels[action]}
          </Button>
        </div>
      )}
    </SurfaceCard>
  )
}
