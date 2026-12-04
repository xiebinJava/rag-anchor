import { useEffect, useId, useRef, useState, type FormEvent } from 'react'
import { useNavigate } from 'react-router-dom'
import { Button, InlineNotice, Input, Modal, Select } from '@/components/ui'
import { useAuth } from '@/features/auth/AuthProvider'
import { isUncertainWrite } from '@/features/knowledge-bases/requestErrors'
import { useKnowledgeBases } from '@/features/knowledge-bases/useKnowledgeBases'
import { ApiError, type ApiValidationIssue } from '@/lib/api/client'
import {
  preflightRun,
  submitRun,
  type RunPreflight,
  type RunSubmission,
} from './runApi'
import { retrievalStrategyLabel } from './metricPresentation'
import styles from './EvaluationPage.module.css'

const failureLabels: Record<string, string> = {
  evaluation_index_unpublished: '请先发布目标知识库的索引。',
  evaluation_index_inconsistent: '索引成员和已发布文档不一致，请检查索引。',
  evaluation_document_scope_unavailable:
    '限定范围内有文档已停用、删除或未发布。',
  evaluation_document_scope_library_mismatch:
    '含限定文档的题集只能在标注知识库运行。',
  evaluation_expected_document_unresolved: '目标库缺少唯一匹配的标注文档。',
  evaluation_embedding_mismatch: '当前向量模型与索引不兼容，请重建索引。',
  evaluation_embedding_identity_conflict:
    '索引构建使用了不同的向量部署版本，请重建索引。',
  evaluation_snapshot_changed: '题集或发布快照已变化，请重新预检。',
  evaluation_submissions_disabled: '当前环境已暂停接收新评测。',
  evaluation_worker_unavailable: '等待兼容的评测 Worker，请稍后重试。',
  source_access_revoked: '当前无法访问标注来源或目标知识库。',
  source_changed: '标注来源已变化，请重新预检。',
}

const unconfirmed = '提交结果未确认。重试将使用原提交标识，避免重复创建。'

function pendingSubmission(key: string): RunSubmission | null {
  try {
    const stored = sessionStorage.getItem(key)
    if (stored) {
      const request = JSON.parse(stored) as RunSubmission
      if (
        typeof request.submission_key === 'string' &&
        typeof request.preflight_digest === 'string'
      )
        return request
    }
  } catch {
    return null
  }
  return null
}

export function RunDialog({
  datasetId,
  versionId,
  sourceId,
  onClose,
}: {
  datasetId: string
  versionId: string
  sourceId: string
  onClose: () => void
}) {
  const navigate = useNavigate()
  const { session } = useAuth()
  const libraries = useKnowledgeBases()
  const formId = useId()
  const storageKey =
    'rag-anchor-evaluation:' + (session?.username ?? '') + ':' + versionId
  const [submission, setSubmission] = useState<RunSubmission | null>(() =>
    pendingSubmission(storageKey),
  )
  const [library, setLibrary] = useState(
    submission?.knowledge_base_id ?? sourceId,
  )
  const [topK, setTopK] = useState(String(submission?.top_k ?? 5))
  const [candidateK, setCandidateK] = useState(
    String(submission?.candidate_k ?? 20),
  )
  const [strategy, setStrategy] = useState(
    submission?.retrieval_strategy ?? 'direct',
  )
  const [preview, setPreview] = useState<RunPreflight | null>(null)
  const [busy, setBusy] = useState(false)
  const [message, setMessage] = useState(submission ? unconfirmed : '')
  const [documentIssues, setDocumentIssues] = useState<ApiValidationIssue[]>([])
  const active = useRef(true)
  const preflightRequest = useRef<AbortController | null>(null)
  useEffect(() => {
    active.current = true
    return () => {
      active.current = false
      preflightRequest.current?.abort()
    }
  }, [])
  const options = libraries.items
    .filter((item) => item.status === 'active')
    .map((item) => ({ label: item.name, value: item.id }))
  const eligible = options.some((item) => item.value === library)
  const frozen = busy || submission !== null

  function edited() {
    setPreview(null)
    setMessage('')
    setDocumentIssues([])
  }

  async function run(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (busy || (!eligible && !submission)) return
    const input = {
      dataset_id: datasetId,
      dataset_version_id: versionId,
      knowledge_base_id: library,
      top_k: Number(topK),
      candidate_k: Number(candidateK),
      retrieval_strategy: strategy,
    }
    setBusy(true)
    setMessage('')
    setDocumentIssues([])
    let confirming = false
    try {
      if (submission || preview) {
        const request = submission ?? {
          ...input,
          preflight_digest: preview?.preflight_digest ?? '',
          submission_key: crypto.randomUUID(),
        }
        sessionStorage.setItem(storageKey, JSON.stringify(request))
        setSubmission(request)
        confirming = true
        const receipt = await submitRun(request)
        if (!active.current) return
        sessionStorage.removeItem(storageKey)
        void navigate('/evaluation/runs/' + encodeURIComponent(receipt.run_id))
      } else {
        const controller = new AbortController()
        preflightRequest.current = controller
        const checked = await preflightRun(input, controller.signal)
        if (active.current) setPreview(checked)
      }
    } catch (error) {
      if (!active.current) return
      const reason = error instanceof ApiError ? error.reason : undefined
      const unknown =
        confirming &&
        isUncertainWrite(error) &&
        reason !== 'evaluation_worker_unavailable'
      if (!unknown) {
        setSubmission(null)
        sessionStorage.removeItem(storageKey)
      }
      if (
        reason === 'evaluation_snapshot_changed' ||
        reason === 'evaluation_expected_document_unresolved' ||
        reason === 'evaluation_document_scope_unavailable' ||
        reason === 'evaluation_document_scope_library_mismatch' ||
        reason === 'source_changed'
      )
        setPreview(null)
      if (
        error instanceof ApiError &&
        reason === 'evaluation_expected_document_unresolved'
      )
        setDocumentIssues(
          error.validationIssues.filter(
            (issue) =>
              (issue.loc.length === 3 || issue.loc[3] === 'evidence') &&
              issue.loc[0] === 'body' &&
              issue.loc[1] === 'case_id',
          ),
        )
      setMessage(
        unknown
          ? unconfirmed
          : (failureLabels[reason ?? ''] ?? '评测请求未能完成，请重试。'),
      )
    } finally {
      if (active.current) setBusy(false)
    }
  }

  return (
    <Modal
      open
      title="发起评测"
      onClose={onClose}
      dismissible={!busy}
      footer={
        <>
          <Button disabled={busy} onClick={onClose}>
            关闭
          </Button>
          <Button
            variant="primary"
            form={formId}
            type="submit"
            loading={busy}
            disabled={!eligible && !submission}
          >
            {submission ? '重试确认' : preview ? '确认运行' : '预检'}
          </Button>
        </>
      }
    >
      <form
        id={formId}
        className={styles.form}
        onSubmit={(event) => void run(event)}
      >
        <Select
          label="目标知识库"
          value={eligible ? library : ''}
          required
          disabled={frozen || libraries.loading}
          options={[
            { value: '', label: '选择知识库', disabled: true },
            ...options,
          ]}
          onChange={(event) => {
            setLibrary(event.target.value)
            edited()
          }}
        />
        {libraries.error && (
          <InlineNotice
            tone="danger"
            action={
              <Button onClick={() => void libraries.refresh()}>重试</Button>
            }
          >
            加载知识库失败。
          </InlineNotice>
        )}
        <Select
          label="检索策略"
          value={strategy}
          disabled={frozen}
          options={[
            { value: 'direct', label: retrievalStrategyLabel('direct') },
            {
              value: 'subqueries-v1',
              label: retrievalStrategyLabel('subqueries-v1'),
            },
          ]}
          hint={
            strategy === 'subqueries-v1'
              ? '符合拆分条件的双问句会额外检索两个子问题。'
              : undefined
          }
          onChange={(event) => {
            setStrategy(
              event.target.value === 'subqueries-v1'
                ? 'subqueries-v1'
                : 'direct',
            )
            edited()
          }}
        />
        <div className={styles.parameters}>
          <Input
            label="返回分片数"
            type="number"
            min={1}
            max={5}
            required
            value={topK}
            disabled={frozen}
            onChange={(event) => {
              setTopK(event.target.value)
              edited()
            }}
          />
          <Input
            label="每路候选数"
            type="number"
            min={1}
            max={50}
            required
            value={candidateK}
            disabled={frozen}
            onChange={(event) => {
              setCandidateK(event.target.value)
              edited()
            }}
          />
        </div>
        {preview && (
          <section aria-label="评测预检" className={styles.form}>
            <InlineNotice>
              预检通过，共 {preview.case_count} 道题，覆盖{' '}
              {preview.document_count} 份已发布文档。
            </InlineNotice>
            <dl className={styles.runFacts}>
              <div>
                <dt>检索策略</dt>
                <dd>{retrievalStrategyLabel(preview.retrieval_strategy)}</dd>
              </div>
              <div>
                <dt>已发布索引</dt>
                <dd title={preview.index_id}>{preview.index_id.slice(0, 8)}</dd>
              </div>
              <div>
                <dt>分片配置</dt>
                <dd>{preview.chunk_configs.length} 种</dd>
              </div>
              <div>
                <dt>向量模型</dt>
                <dd>
                  {preview.embedding_model} · {preview.embedding_dimensions} 维
                </dd>
              </div>
              <div>
                <dt>回答模型</dt>
                <dd>{preview.answer_model}</dd>
              </div>
            </dl>
            {preview.uses_remote_models && (
              <InlineNotice>
                运行会将问题和检索证据发送到已配置的模型服务。
              </InlineNotice>
            )}
          </section>
        )}
        {message && <InlineNotice tone="danger">{message}</InlineNotice>}
        {documentIssues.length > 0 && (
          <ul className={styles.feedbackList} aria-label="预检未匹配的题目">
            {documentIssues.map((issue) => (
              <li key={JSON.stringify(issue.loc)}>
                <strong>{issue.loc[2]}</strong>
                {issue.loc[4] && ' · 证据 ' + issue.loc[4]} · {issue.msg}
              </li>
            ))}
          </ul>
        )}
      </form>
    </Modal>
  )
}
