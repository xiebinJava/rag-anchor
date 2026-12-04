import { useEffect, useRef, useState, type FormEvent } from 'react'
import { Link } from 'react-router-dom'
import { Search } from 'lucide-react'
import {
  Button,
  ButtonLink,
  FeedbackState,
  InlineNotice,
  Input,
  StatusBadge,
  SurfaceCard,
  Textarea,
} from '@/components/ui'
import { ApiError } from '@/lib/api/client'
import { inspectRetrieval, type RetrievalInspection } from './api'
import { useKnowledgeBaseDetail } from './KnowledgeBaseDetailLayout'
import { referencePath } from './referencePath'
import { formatCount } from './presentation'
import { validationFieldErrors } from './requestErrors'
import detail from './KnowledgeBaseDetail.module.css'
import styles from './RetrievalPage.module.css'
import { QueryPilotPanel } from './QueryPilotPanel'

const questionLimit = 2000
const parameters = [
  { name: 'top_k', label: '返回条数', maximum: 5 },
  { name: 'candidate_k', label: '每路候选数', maximum: 50 },
] as const
type FieldName = 'question' | (typeof parameters)[number]['name']
type FieldErrors = Partial<Record<FieldName, string>>

type Failure = { title: string; description: string; showIndexLink?: boolean }
type Run = { status: 'running' } | { status: 'error'; failure: Failure }

function describeFailure(error: unknown): Failure {
  if (error instanceof ApiError) {
    if (error.code === 40901)
      return {
        title: '索引未就绪',
        description: '请检查知识库是否活跃且已有发布的索引。',
        showIndexLink: true,
      }
    if (error.code === 50302)
      return {
        title: '索引暂不可用',
        description: '请在索引记录检查当前版本。',
        showIndexLink: true,
      }
    if (error.code === 50201 || error.code === 50202)
      return { title: '模型服务暂不可用', description: '请稍后重新提交。' }
    if (error.status === 404)
      return { title: '知识库不可用', description: '请刷新知识库详情。' }
    if (error.status === 429)
      return { title: '请求过于频繁', description: '请稍后再进行召回测试。' }
    if (error.validationIssues.length)
      return { title: '召回参数有误', description: '请检查问题和候选参数。' }
  }
  return {
    title: '召回测试失败',
    description: '请检查服务连接后重新提交。',
  }
}

export function RetrievalPage() {
  const { kb, base, canWrite, retrieval, setRetrieval } =
    useKnowledgeBaseDetail()
  const { draft, completed } = retrieval
  const indexVersionId = kb.active_index_version_id ?? null
  const previousIndex =
    completed &&
    (completed.indexVersionId !== indexVersionId || kb.status !== 'active')
  const [run, setRun] = useState<Run | null>(null)
  const [fieldErrors, setFieldErrors] = useState<FieldErrors>({})
  const pending = useRef<AbortController | null>(null)
  useEffect(() => () => pending.current?.abort(), [])

  const unavailable =
    kb.status !== 'active'
      ? '此知识库已停用，无法进行召回测试。'
      : !canWrite
        ? '等待知识库详情成功加载后再测试。'
        : !kb.active_index_version_id
          ? '此知识库尚未建立索引。请先发布索引，再运行召回测试。'
          : ''
  const running = run?.status === 'running'
  const indexLink = <ButtonLink to={`${base}/indexes`}>查看索引记录</ButtonLink>

  function updateField(field: FieldName, value: string) {
    setRetrieval((current) => ({
      ...current,
      draft: { ...current.draft, [field]: value },
    }))
    setFieldErrors((current) =>
      current[field] ? { ...current, [field]: undefined } : current,
    )
  }

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (unavailable || pending.current) return
    const form = event.currentTarget
    const question = draft.question.trim()
    const numbers = {
      top_k: Number(draft.top_k),
      candidate_k: Number(draft.candidate_k),
    }
    const errors: FieldErrors = {}
    if (!question) errors.question = '请输入问题。'
    else if (Array.from(question).length > questionLimit)
      errors.question = '问题最多 2000 个字符。'
    for (const { name, maximum } of parameters) {
      const value = numbers[name]
      if (!Number.isInteger(value) || value < 1 || value > maximum)
        errors[name] = `请输入 1–${maximum} 之间的整数。`
    }
    setFieldErrors(errors)
    const invalid = Object.keys(errors)[0]
    if (invalid) {
      const field = form.elements.namedItem(invalid)
      if (field instanceof HTMLElement) field.focus()
      return
    }

    const controller = new AbortController()
    pending.current = controller
    setRun({ status: 'running' })
    try {
      const result = await inspectRetrieval(
        { question, ...numbers, knowledge_base_id: kb.id },
        controller.signal,
      )
      if (!controller.signal.aborted) {
        setRetrieval((current) => ({
          ...current,
          completed: { question, result, indexVersionId },
        }))
        setRun(null)
      }
    } catch (error) {
      if (!controller.signal.aborted) {
        setFieldErrors(validationFieldErrors(error))
        setRun({ status: 'error', failure: describeFailure(error) })
      }
    } finally {
      pending.current = null
    }
  }

  return (
    <section className={detail.content} aria-labelledby="retrieval-heading">
      <div className={detail.sectionHeading}>
        <div>
          <h2 id="retrieval-heading">召回测试</h2>
          <p>检查当前知识库的命中分片、排序和回答引用。</p>
        </div>
      </div>
      {unavailable && (
        <InlineNotice
          action={
            canWrite && !kb.active_index_version_id ? indexLink : undefined
          }
        >
          {unavailable}
        </InlineNotice>
      )}
      <SurfaceCard>
        <form
          className={detail.content}
          onSubmit={(event) => void submit(event)}
          aria-busy={running}
          noValidate
        >
          <Textarea
            name="question"
            label="问题"
            placeholder="输入想在当前知识库验证的问题"
            codePointLimit={questionLimit}
            value={draft.question}
            error={fieldErrors.question}
            onChange={(event) =>
              updateField('question', event.currentTarget.value)
            }
            disabled={running}
            showCount
            required
          />
          <div className={styles.parameters}>
            {parameters.map(({ name, label, maximum }) => (
              <Input
                key={name}
                name={name}
                label={label}
                type="number"
                min={1}
                max={maximum}
                step={1}
                inputMode="numeric"
                value={draft[name]}
                error={fieldErrors[name]}
                onChange={(event) =>
                  updateField(name, event.currentTarget.value)
                }
                disabled={running}
                required
              />
            ))}
          </div>
          <div className={styles.actions}>
            <Button
              type="submit"
              variant="primary"
              loading={running}
              disabled={Boolean(unavailable)}
            >
              {!running && <Search size={16} aria-hidden="true" />}
              开始测试
            </Button>
          </div>
        </form>
      </SurfaceCard>
      <QueryPilotPanel key={kb.id} knowledgeBaseId={kb.id} />
      {running && <FeedbackState kind="loading" title="正在运行召回测试…" />}
      {run?.status === 'error' && (
        <FeedbackState
          kind="error"
          title={run.failure.title}
          description={run.failure.description}
          action={run.failure.showIndexLink ? indexLink : undefined}
        />
      )}
      {!run && completed && (
        <>
          {previousIndex && (
            <InlineNotice>
              索引状态已变化，下方保留上次测试结果。可在索引就绪后重新测试。
            </InlineNotice>
          )}
          <InspectionResults
            base={base}
            question={completed.question}
            result={completed.result}
          />
        </>
      )}
    </section>
  )
}

function InspectionResults({
  base,
  question,
  result,
}: {
  base: string
  question: string
  result: RetrievalInspection
}) {
  return (
    <>
      <SurfaceCard
        className={detail.content}
        aria-labelledby="retrieval-result"
      >
        <div className={detail.sectionHeading}>
          <div>
            <h3 id="retrieval-result">测试结果</h3>
            <p className={detail.breakWord}>{question}</p>
          </div>
        </div>
        <dl className={styles.stats}>
          <div>
            <dt>命中分片</dt>
            <dd>{formatCount(result.items.length)}</dd>
          </div>
          <div>
            <dt>融合候选数</dt>
            <dd>{formatCount(result.total_candidates)}</dd>
          </div>
          <div>
            <dt>诊断耗时</dt>
            <dd>{formatCount(result.latency_ms)} ms</dd>
          </div>
        </dl>
        <details className={styles.diagnostics}>
          <summary>检索与 Embedding 信息</summary>
          <dl className={styles.metadata}>
            {[
              ['检索器版本', result.retriever_version],
              ['Embedding 服务', result.embedding_provider],
              ['Embedding 模型', result.embedding_model_key],
              ['Embedding 版本', result.embedding_version],
            ].map(
              ([label, value]) =>
                value && (
                  <div key={label}>
                    <dt>{label}</dt>
                    <dd>{value}</dd>
                  </div>
                ),
            )}
          </dl>
        </details>
      </SurfaceCard>
      {result.no_match ? (
        <FeedbackState
          kind="empty"
          title="未命中分片"
          description="可以换一种问法，或检查文档是否已发布到索引。"
        />
      ) : (
        <>
          <section className={detail.content} aria-labelledby="retrieval-hits">
            <div className={detail.sectionHeading}>
              <h3 id="retrieval-hits">命中分片</h3>
            </div>
            {result.items.map((hit) => (
              <SurfaceCard key={hit.chunk_id} className={detail.content}>
                <div className={detail.sectionHeading}>
                  <div>
                    <h4 className={styles.hitTitle}>{hit.title}</h4>
                    <p>分片 {formatCount(hit.position + 1)}</p>
                  </div>
                  <div className={styles.hitBadges}>
                    <StatusBadge tone="info">第 {hit.rank} 名</StatusBadge>
                    <span className={detail.muted}>
                      融合分 {hit.score.toFixed(6)}
                    </span>
                    <StatusBadge tone={hit.cited ? 'success' : 'neutral'}>
                      {hit.cited ? '已引用' : '未引用'}
                    </StatusBadge>
                  </div>
                </div>
                <pre
                  className={detail.chunkText}
                  tabIndex={0}
                  aria-label={`${hit.title}分片 ${hit.position + 1} 原文`}
                >
                  {hit.snippet}
                </pre>
                <div className={styles.hitActions}>
                  <ButtonLink to={referencePath(base, hit)}>
                    定位分片
                  </ButtonLink>
                </div>
              </SurfaceCard>
            ))}
          </section>
          <SurfaceCard
            className={detail.content}
            aria-labelledby="retrieval-answer"
          >
            <div className={detail.sectionHeading}>
              <h3 id="retrieval-answer">回答与引用</h3>
            </div>
            {result.no_answer ? (
              <InlineNotice>已命中分片，但证据不足以生成回答。</InlineNotice>
            ) : (
              <p className={styles.answer}>{result.answer}</p>
            )}
            {result.citations.length > 0 && (
              <ol className={styles.citations}>
                {result.citations.map((citation) => (
                  <li key={citation.chunk_id}>
                    <Link
                      className={`ui-text-link ${styles.citationLink}`}
                      to={referencePath(base, citation)}
                    >
                      <span>
                        {citation.title} · 分片{' '}
                        {formatCount(citation.position + 1)}
                      </span>
                    </Link>
                  </li>
                ))}
              </ol>
            )}
          </SurfaceCard>
        </>
      )}
    </>
  )
}
