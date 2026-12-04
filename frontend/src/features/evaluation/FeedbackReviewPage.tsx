import { useCallback, useEffect, useRef, useState } from 'react'
import { useNavigate, useSearchParams } from 'react-router-dom'
import {
  Button,
  ButtonLink,
  FeedbackState,
  InlineNotice,
  Input,
  PageHeader,
  Pagination,
  Select,
  SurfaceCard,
  Textarea,
} from '@/components/ui'
import { ApiError, apiRequest } from '@/lib/api/client'
import type { components } from '@/lib/api/generated'
import { referencePath } from '@/features/knowledge-bases/referencePath'
import { useResource } from '@/features/knowledge-bases/useResource'
import { listEvaluationDatasets } from './api'
import { EvaluationTabs } from './EvaluationTabs'
import {
  feedbackCategories,
  feedbackFailure,
  getFeedback,
  getFeedbackDraft,
  listFeedback,
  publishFeedbackDraft,
  reviewFeedback,
  saveFeedbackDraft,
  type Draft,
} from './feedbackApi'
import { EvaluationDocumentScope } from './EvaluationDocumentScope'
import styles from './FeedbackReviewPage.module.css'

type Schemas = components['schemas']
const statusLabels = {
  pending: '待复核',
  draft: '草稿',
  dismissed: '已忽略',
  published: '已发布',
  acknowledged: '有帮助',
}
const pageSize = 20
const emptyEvidence = {
  expected_document: '',
  evidence_anchor: '',
  equivalent_anchors: [],
}

function DraftForm({
  initial,
  libraryId,
}: {
  initial: Draft
  libraryId: string
}) {
  const [draft, setDraft] = useState(initial)
  const [target, setTarget] = useState('')
  const [saved, setSaved] = useState(true)
  const [unavailable, setUnavailable] = useState(false)
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)
  const request = useRef<AbortController | null>(null)
  const loadDatasets = useCallback(
    async (signal: AbortSignal) => {
      const options = []
      for (let offset = 0; ; offset += 100) {
        const page = await listEvaluationDatasets(offset, 100, signal)
        options.push(
          ...page.items.filter(
            (item) =>
              item.latest_version.source_knowledge_base_id === libraryId,
          ),
        )
        if (offset + page.items.length >= page.total || !page.items.length)
          return options
      }
    },
    [libraryId],
  )
  const datasets = useResource(libraryId, loadDatasets, 0, false)
  const selected = datasets.data?.find((item) => item.id === target)

  useEffect(() => () => request.current?.abort(), [])

  function update(values: Partial<Draft>) {
    setDraft((before) => ({ ...before, ...values }))
    setSaved(false)
  }

  async function write(publish: boolean) {
    if (
      request.current ||
      (publish && (!selected || !saved || draft.requires_reannotation))
    )
      return
    const pending = new AbortController()
    request.current = pending
    setBusy(true)
    setError('')
    try {
      if (publish && selected) {
        const result = await publishFeedbackDraft(
          draft.id,
          {
            dataset_id: selected.id,
            base_version_id: selected.latest_version.id,
            expected_draft_revision: draft.revision,
          },
          pending.signal,
        )
        if (!pending.signal.aborted)
          update({ published_version_id: result.version_id })
      } else {
        const result = await saveFeedbackDraft(
          draft.id,
          {
            expected_revision: draft.revision,
            question: draft.question,
            reference: draft.reference,
            expected_no_answer: draft.expected_no_answer,
            evidence: draft.evidence,
          },
          pending.signal,
        )
        if (!pending.signal.aborted) {
          setDraft(result)
          setSaved(true)
        }
      }
    } catch (failure) {
      if (!pending.signal.aborted) {
        setError(feedbackFailure(failure))
        if (
          failure instanceof ApiError &&
          [403, 404].includes(failure.status ?? 0)
        )
          setUnavailable(true)
      }
    } finally {
      request.current = null
      if (!pending.signal.aborted) setBusy(false)
    }
  }

  if (unavailable) return <InlineNotice tone="danger">{error}</InlineNotice>
  if (draft.published_version_id)
    return <InlineNotice>已发布到新的评测集版本。</InlineNotice>
  const evidence = draft.evidence ?? []
  return (
    <SurfaceCard className={styles.section}>
      <h2>评测题草稿</h2>
      <div>
        <strong>原提问范围</strong>
        <EvaluationDocumentScope documentIds={draft.document_ids} />
      </div>
      {draft.requires_reannotation && (
        <InlineNotice>
          旧草稿的证据身份无法确认。请重新填写参考答案和依据。
        </InlineNotice>
      )}
      <Textarea
        label="题目"
        rows={2}
        codePointLimit={2000}
        value={draft.question}
        disabled={busy}
        onChange={(event) => update({ question: event.target.value })}
      />
      <Select
        label="预期结果"
        value={
          draft.expected_no_answer == null
            ? ''
            : String(draft.expected_no_answer)
        }
        disabled={busy}
        onChange={(event) => {
          const value = event.target.value
          update(
            value === 'true'
              ? { expected_no_answer: true, reference: '', evidence: [] }
              : { expected_no_answer: value === '' ? null : false },
          )
        }}
        options={[
          { value: '', label: '待确认' },
          { value: 'false', label: '有依据可答' },
          { value: 'true', label: '应无答案' },
        ]}
      />
      {draft.expected_no_answer === false && (
        <>
          <Textarea
            label="参考答案"
            rows={3}
            codePointLimit={8000}
            value={draft.reference ?? ''}
            disabled={busy}
            onChange={(event) => update({ reference: event.target.value })}
          />
          {evidence.map((group, index) => (
            <fieldset key={index} className={styles.evidence}>
              <legend>证据 {index + 1}</legend>
              <Input
                label="已发布的文档名称"
                maxLength={512}
                value={group.expected_document}
                disabled={busy}
                onChange={(event) =>
                  update({
                    evidence: evidence.map((item, number) =>
                      number === index
                        ? { ...item, expected_document: event.target.value }
                        : item,
                    ),
                  })
                }
              />
              <Textarea
                label="原文依据"
                rows={2}
                codePointLimit={2000}
                value={group.evidence_anchor}
                disabled={busy}
                onChange={(event) =>
                  update({
                    evidence: evidence.map((item, number) =>
                      number === index
                        ? { ...item, evidence_anchor: event.target.value }
                        : item,
                    ),
                  })
                }
              />
              <Textarea
                label="等价原文（选填，每行一条，最多四条）"
                rows={2}
                value={group.equivalent_anchors?.join('\n') ?? ''}
                disabled={busy}
                onChange={(event) =>
                  update({
                    evidence: evidence.map((item, number) =>
                      number === index
                        ? {
                            ...item,
                            equivalent_anchors: event.target.value.split('\n'),
                          }
                        : item,
                    ),
                  })
                }
              />
              <Button
                disabled={busy}
                onClick={() =>
                  update({
                    evidence: evidence.filter((_, number) => number !== index),
                  })
                }
              >
                移除证据
              </Button>
            </fieldset>
          ))}
          <div>
            <Button
              disabled={busy || evidence.length >= 5}
              onClick={() => update({ evidence: [...evidence, emptyEvidence] })}
            >
              添加证据
            </Button>
          </div>
        </>
      )}
      <div className={styles.actions}>
        <Button
          disabled={saved}
          loading={busy}
          onClick={() => void write(false)}
        >
          保存草稿
        </Button>
      </div>
      {saved && !draft.requires_reannotation && draft.revision > 1 && (
        <p role="status">草稿已保存</p>
      )}
      {datasets.error ? (
        <InlineNotice tone="danger">
          评测集加载失败。 <Button onClick={datasets.reload}>重试</Button>
        </InlineNotice>
      ) : (
        <Select
          label="目标评测集"
          value={target}
          disabled={busy || datasets.loading}
          onChange={(event) => setTarget(event.target.value)}
          options={[
            { value: '', label: '请选择同一知识库的评测集' },
            ...(datasets.data ?? []).map((item) => ({
              value: item.id,
              label: `${item.name} · 版本 ${item.latest_version.version_number}`,
            })),
          ]}
        />
      )}
      {selected && (
        <p>
          将在版本 {selected.latest_version.version_number} 的基础上追加一题。
        </p>
      )}
      {error && <InlineNotice tone="danger">{error}</InlineNotice>}
      <div className={styles.actions}>
        <Button
          variant="primary"
          loading={busy}
          disabled={!saved || !selected || draft.requires_reannotation}
          onClick={() => void write(true)}
        >
          发布新版本
        </Button>
      </div>
    </SurfaceCard>
  )
}

function FeedbackDetail({ id }: { id: string }) {
  const navigate = useNavigate()
  const [pending, setPending] = useState(false)
  const [unavailable, setUnavailable] = useState(false)
  const [error, setError] = useState('')
  const request = useRef<AbortController | null>(null)
  const read = useCallback(
    (signal: AbortSignal) => getFeedback(id, signal),
    [id],
  )
  const detail = useResource(id, read, 0, false)
  const feedback = detail.data
  const draftId = feedback?.draft_id
  const loadDraft = useCallback(
    (signal: AbortSignal) =>
      draftId ? getFeedbackDraft(draftId, signal) : Promise.resolve(null),
    [draftId],
  )
  const draft = useResource(draftId ?? '', loadDraft, 0, false)

  useEffect(() => () => request.current?.abort(), [])

  async function execute(action: (signal: AbortSignal) => Promise<void>) {
    if (request.current) return
    const controller = new AbortController()
    request.current = controller
    setPending(true)
    setError('')
    try {
      await action(controller.signal)
    } catch (failure) {
      if (!controller.signal.aborted) {
        setError(feedbackFailure(failure))
        if (
          failure instanceof ApiError &&
          [403, 404].includes(failure.status ?? 0)
        )
          setUnavailable(true)
      }
    } finally {
      request.current = null
      if (!controller.signal.aborted) setPending(false)
    }
  }

  if (unavailable) return <InlineNotice tone="danger">{error}</InlineNotice>
  if (detail.error)
    return (
      <FeedbackState
        kind="error"
        title={feedbackFailure(detail.error)}
        action={<Button onClick={detail.reload}>重试</Button>}
      />
    )
  if (!feedback) return <FeedbackState kind="loading" title="正在读取反馈…" />

  function openCitation(ref: Schemas['EvidenceIdentity']) {
    if (!feedback) return
    const library = encodeURIComponent(feedback.knowledge_base_id)
    const document = encodeURIComponent(ref.document_id)
    const chunk = encodeURIComponent(ref.chunk_id)
    void execute(async (signal) => {
      const location = await apiRequest<Schemas['CitationLocationData']>({
        path: `/admin/knowledge-bases/${library}/documents/${document}/chunks/${chunk}`,
        auth: true,
        signal,
      })
      if (signal.aborted) return
      if (
        location.knowledge_base_id !== feedback.knowledge_base_id ||
        location.document_id !== ref.document_id ||
        location.revision_id !== ref.revision_id ||
        location.chunk_id !== ref.chunk_id
      )
        throw new Error('引用不匹配')
      void navigate(referencePath(`/knowledge-bases/${library}`, location))
    })
  }

  function review(action: Schemas['FeedbackReview']['action']) {
    if (!feedback) return
    void execute(async (signal) => {
      await reviewFeedback(
        feedback.id,
        { action, expected_revision: feedback.review_revision },
        signal,
      )
      if (!signal.aborted) detail.reload()
    })
  }

  return (
    <>
      <SurfaceCard className={styles.section}>
        <h2>答卷与反馈</h2>
        <p>{feedback.question}</p>
        <div>
          <strong>原提问范围</strong>
          <EvaluationDocumentScope documentIds={feedback.document_ids} />
        </div>
        <p className={styles.answer}>
          {feedback.no_answer ? '原答卷未找到能回答的依据。' : feedback.answer}
        </p>
        {feedback.note && <p>{feedback.note}</p>}
        <div className={styles.actions}>
          {feedback.citations?.map((ref, index) => (
            <Button
              key={ref.chunk_id}
              disabled={pending}
              onClick={() => openCitation(ref)}
            >
              查看引用 {index + 1}
            </Button>
          ))}
        </div>
        {feedback.status === 'pending' ? (
          <div className={styles.actions}>
            <Button
              disabled={pending || detail.loading}
              onClick={() => review('dismiss')}
            >
              忽略
            </Button>
            <Button
              variant="primary"
              disabled={pending || detail.loading}
              onClick={() => review('create_draft')}
            >
              创建评测草稿
            </Button>
          </div>
        ) : (
          <p role="status">{statusLabels[feedback.status]}</p>
        )}
        {error && <InlineNotice tone="danger">{error}</InlineNotice>}
      </SurfaceCard>
      {draft.error && (
        <FeedbackState
          kind="error"
          title={feedbackFailure(draft.error)}
          action={<Button onClick={draft.reload}>重试</Button>}
        />
      )}
      {draftId && draft.loading && (
        <FeedbackState kind="loading" title="正在加载评测题草稿…" />
      )}
      {draft.data && (
        <DraftForm
          key={draft.data.id}
          initial={draft.data}
          libraryId={feedback.knowledge_base_id}
        />
      )}
    </>
  )
}

export function FeedbackReviewPage() {
  const [params] = useSearchParams()
  const id = params.get('feedback')
  const [offset, setOffset] = useState(0)
  const load = useCallback(
    (signal: AbortSignal) =>
      id
        ? Promise.resolve(null)
        : listFeedback({ offset, limit: pageSize, rating: 'issue' }, signal),
    [id, offset],
  )
  const page = useResource(`feedback-${id ?? offset}`, load, 0, false)
  const data = page.data
  return (
    <section className={styles.page} aria-labelledby="feedback-heading">
      <PageHeader id="feedback-heading" title="质量评测" compact />
      <EvaluationTabs />
      {id ? (
        <>
          <div>
            <ButtonLink to="/evaluation/feedback">返回反馈列表</ButtonLink>
          </div>
          <FeedbackDetail key={id} id={id} />
        </>
      ) : page.error ? (
        <FeedbackState
          kind="error"
          title={feedbackFailure(page.error)}
          action={<Button onClick={page.reload}>重试</Button>}
        />
      ) : page.loading || !data ? (
        <FeedbackState kind="loading" title="正在读取反馈…" />
      ) : data.items.length === 0 && offset === 0 ? (
        <FeedbackState kind="empty" title="暂无问题反馈" />
      ) : (
        <>
          <SurfaceCard className={styles.section} aria-label="问题反馈">
            {data.items.map((row) => (
              <div key={row.id} className={styles.row}>
                <p>{new Date(row.created_at).toLocaleString('zh-CN')}</p>
                <p>
                  {feedbackCategories
                    .filter(([category]) => row.categories.includes(category))
                    .map(([, label]) => label)
                    .join('、')}
                </p>
                <p>{statusLabels[row.status]}</p>
                <ButtonLink
                  to={`/evaluation/feedback?feedback=${encodeURIComponent(row.id)}`}
                >
                  查看反馈
                </ButtonLink>
              </div>
            ))}
          </SurfaceCard>
          <Pagination
            total={data.total}
            offset={offset}
            limit={pageSize}
            onChange={setOffset}
          />
        </>
      )}
    </section>
  )
}
