import {
  useEffect,
  useId,
  useRef,
  useState,
  type Dispatch,
  type FormEvent,
  type SetStateAction,
} from 'react'
import { useNavigate } from 'react-router-dom'
import { ApiError } from '@/lib/api/client'
import {
  Button,
  ButtonLink,
  FeedbackState,
  InlineNotice,
  PageHeader,
  Select,
  SurfaceCard,
  Textarea,
} from '@/components/ui'
import {
  listKnowledgeBases,
  type KnowledgeBase,
} from '@/features/knowledge-bases/api'
import { referencePath } from '@/features/knowledge-bases/referencePath'
import { useResource } from '@/features/knowledge-bases/useResource'
import { validationFieldErrors } from '@/features/knowledge-bases/requestErrors'
import {
  askKnowledgeBase,
  getCitationLocation,
  type AnswerCitation,
  type AnswerResult,
} from './api'
import { AnswerFeedback } from './AnswerFeedback'
import { DocumentScopeDialog, type ScopedDocument } from './DocumentScopeDialog'
import styles from './AskPage.module.css'

const questionLimit = 2000

export type AskSession = {
  knowledgeBaseId: string
  draft: string
  selectedDocuments: ScopedDocument[]
  completed: { question: string; answer: AnswerResult } | null
}

const emptySession: AskSession = {
  knowledgeBaseId: '',
  draft: '',
  selectedDocuments: [],
  completed: null,
}

type PendingAction =
  | { kind: 'question' }
  | { kind: 'citation'; chunkId: string }

function unavailableReason(library: KnowledgeBase) {
  if (library.status !== 'active') return '已停用'
  if (!library.active_index_version_id) return '尚未发布索引'
  return ''
}

function questionFailure(error: unknown, scoped: boolean) {
  if (error instanceof ApiError) {
    if (error.status === 403) return '该知识库访问受限'
    if (error.status === 409 && error.message === 'document_scope_unavailable')
      return '部分所选文档已不可用，请重新选择文档。'
    if (error.status === 503) return '索引暂不可用，请稍后重试'
    if (error.status === 409) return '索引未就绪，请发布索引后再提问'
    if (error.status === 429) return '请求过于频繁，请稍后再提问'
    if (error.status === 502) return '模型服务暂不可用，请稍后重试'
    if (error.status === 404)
      return scoped ? '限定文档问答暂不可用。' : '该知识库已不可用'
  }
  return '问答请求失败，请稍后重试'
}

function citationFailure(error: unknown) {
  if (
    error instanceof ApiError &&
    (error.status === 403 || error.status === 404)
  )
    return '这条引用的原文已不可查看。'
  return '原文暂时无法打开，请重试。'
}

export function AskPage({
  session,
  setSession,
}: {
  session: AskSession | null
  setSession: Dispatch<SetStateAction<AskSession | null>>
}) {
  const { knowledgeBaseId, draft, selectedDocuments, completed } =
    session ?? emptySession
  const libraries = useResource('ask-knowledge-bases', listKnowledgeBases)
  const selected = libraries.data?.find((item) => item.id === knowledgeBaseId)
  const unavailable = selected ? unavailableReason(selected) : ''
  const canAsk =
    selected && !unavailable && !libraries.loading && !libraries.error
  const navigate = useNavigate()
  const documentPickerButtonId = useId()
  const controller = useRef<AbortController | null>(null)
  const [pickerOpen, setPickerOpen] = useState(false)
  const [pending, setPending] = useState<PendingAction | null>(null)
  const [fieldError, setFieldError] = useState('')
  const [askError, setAskError] = useState('')
  const [referenceError, setReferenceError] = useState('')

  useEffect(() => () => controller.current?.abort(), [])

  function chooseLibrary(id: string) {
    controller.current?.abort()
    controller.current = null
    setPending(null)
    setPickerOpen(false)
    setFieldError('')
    setAskError('')
    setReferenceError('')
    setSession((previous) => ({
      knowledgeBaseId: id,
      draft: previous?.draft ?? '',
      selectedDocuments: [],
      completed: null,
    }))
  }

  function chooseDocuments(documents: ScopedDocument[]) {
    setPickerOpen(false)
    setAskError('')
    setReferenceError('')
    setSession((previous) => ({
      ...(previous ?? emptySession),
      selectedDocuments: documents,
      completed: null,
    }))
  }

  function finish(request: AbortController) {
    if (controller.current === request) {
      controller.current = null
      setPending(null)
    }
  }

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (!canAsk || controller.current) return
    const question = draft.trim()
    const error = !question
      ? '请输入问题。'
      : Array.from(question).length > questionLimit
        ? '问题最多 2000 个字符。'
        : ''
    setFieldError(error)
    if (error) {
      const input = event.currentTarget.elements.namedItem('question')
      if (input instanceof HTMLElement) input.focus()
      return
    }
    const request = new AbortController()
    controller.current = request
    setPending({ kind: 'question' })
    setAskError('')
    setReferenceError('')
    setSession((previous) => ({
      ...(previous ?? emptySession),
      completed: null,
    }))
    try {
      const answer = await askKnowledgeBase(
        knowledgeBaseId,
        question,
        request.signal,
        selectedDocuments.map(({ id }) => id),
      )
      if (!request.signal.aborted)
        setSession((previous) => ({
          ...(previous ?? emptySession),
          completed: { question, answer },
        }))
    } catch (error) {
      if (!request.signal.aborted) {
        const problem = validationFieldErrors(error).question
        if (problem) setFieldError(problem)
        else setAskError(questionFailure(error, selectedDocuments.length > 0))
      }
    } finally {
      finish(request)
    }
  }

  async function openCitation(citation: AnswerCitation) {
    if (controller.current) return
    const request = new AbortController()
    controller.current = request
    setPending({ kind: 'citation', chunkId: citation.chunk_id })
    setReferenceError('')
    try {
      const location = await getCitationLocation(
        knowledgeBaseId,
        citation,
        request.signal,
      )
      if (!request.signal.aborted)
        navigate(
          referencePath(
            `/knowledge-bases/${encodeURIComponent(knowledgeBaseId)}`,
            location,
          ),
        )
    } catch (error) {
      if (!request.signal.aborted) setReferenceError(citationFailure(error))
    } finally {
      finish(request)
    }
  }

  const options = [
    { label: '请选择知识库', value: '' },
    ...(libraries.data ?? []).map((item) => {
      const reason = unavailableReason(item)
      return {
        value: item.id,
        label: reason ? `${item.name} · ${reason}` : item.name,
        disabled: Boolean(reason),
      }
    }),
  ]

  return (
    <section className={styles.page} aria-labelledby="ask-heading">
      <PageHeader
        id="ask-heading"
        title="知识问答"
        compact
        actions={<ButtonLink to="/ask/history">问答历史</ButtonLink>}
      />
      {libraries.error ? (
        <FeedbackState
          kind="error"
          title="知识库列表加载失败"
          action={<Button onClick={libraries.reload}>重试</Button>}
        />
      ) : libraries.loading ? (
        <FeedbackState kind="loading" title="正在加载知识库…" />
      ) : !libraries.data?.length ? (
        <FeedbackState kind="empty" title="暂无知识库" />
      ) : (
        <>
          <SurfaceCard>
            <form
              className={styles.form}
              onSubmit={(event) => void submit(event)}
            >
              <div className={styles.libraryField}>
                <Select
                  label="知识库"
                  options={options}
                  value={selected?.id ?? ''}
                  onChange={(event) => chooseLibrary(event.target.value)}
                />
              </div>
              {canAsk && (
                <div
                  className={styles.scopeControls}
                  role="group"
                  aria-label="查询范围"
                >
                  <span aria-live="polite">
                    {selectedDocuments.length
                      ? `已选 ${selectedDocuments.length} 份文档`
                      : '全部文档'}
                  </span>
                  <Button
                    disabled={Boolean(pending)}
                    id={documentPickerButtonId}
                    onClick={() => setPickerOpen(true)}
                  >
                    选择文档
                  </Button>
                  {selectedDocuments.length > 0 && (
                    <Button
                      variant="ghost"
                      disabled={Boolean(pending)}
                      onClick={() => {
                        chooseDocuments([])
                        document.getElementById(documentPickerButtonId)?.focus()
                      }}
                    >
                      清除已选
                    </Button>
                  )}
                </div>
              )}
              {unavailable && (
                <InlineNotice>此知识库{unavailable}。</InlineNotice>
              )}
              <Textarea
                name="question"
                label="你的问题"
                placeholder="输入你想从知识库了解的问题"
                rows={4}
                codePointLimit={questionLimit}
                showCount
                error={fieldError || undefined}
                value={draft}
                onChange={(event) => {
                  const question = event.target.value
                  setSession((previous) => ({
                    ...(previous ?? emptySession),
                    draft: question,
                  }))
                  if (fieldError) setFieldError('')
                }}
              />
              <div className={styles.actions}>
                <Button
                  type="submit"
                  variant="primary"
                  disabled={!canAsk || pending?.kind === 'citation'}
                  loading={pending?.kind === 'question'}
                >
                  提问
                </Button>
              </div>
            </form>
            {pickerOpen && (
              <DocumentScopeDialog
                key={knowledgeBaseId}
                knowledgeBaseId={knowledgeBaseId}
                documents={selectedDocuments}
                onClose={() => setPickerOpen(false)}
                onConfirm={chooseDocuments}
              />
            )}
          </SurfaceCard>
          {pending?.kind === 'question' && (
            <FeedbackState kind="loading" title="正在生成回答…" />
          )}
          {askError && <InlineNotice tone="danger">{askError}</InlineNotice>}
          {completed && selected && (
            <SurfaceCard
              className={styles.result}
              aria-labelledby="answer-heading"
            >
              <div className={styles.resultHeading}>
                <h2 id="answer-heading">回答</h2>
                <p className={styles.question}>{completed.question}</p>
              </div>
              {completed.answer.no_answer ? (
                <InlineNotice>
                  {selectedDocuments.length
                    ? '所选文档中没有找到能回答这个问题的内容。'
                    : '当前知识库没有找到能回答这个问题的内容。'}
                </InlineNotice>
              ) : (
                <>
                  <p className={styles.answer}>{completed.answer.answer}</p>
                  <section
                    className={styles.references}
                    aria-labelledby="references-heading"
                  >
                    <h3 id="references-heading">引用来源</h3>
                    {referenceError && (
                      <InlineNotice tone="danger">
                        {referenceError}
                      </InlineNotice>
                    )}
                    <ol className={styles.citations}>
                      {completed.answer.citations.map((citation, index) => (
                        <li key={citation.chunk_id} className={styles.citation}>
                          <Button
                            variant="ghost"
                            className={styles.citationButton}
                            aria-label={`查看原文 [${index + 1}] ${citation.title}`}
                            disabled={pending?.kind === 'citation'}
                            loading={
                              pending?.kind === 'citation' &&
                              pending.chunkId === citation.chunk_id
                            }
                            onClick={() => void openCitation(citation)}
                          >
                            <span className={styles.citationNumber}>
                              [{index + 1}]
                            </span>
                            <span>{citation.title}</span>
                          </Button>
                          <p className={styles.excerpt}>{citation.snippet}</p>
                        </li>
                      ))}
                    </ol>
                  </section>
                </>
              )}
              {completed.answer.feedback_receipt && (
                <AnswerFeedback
                  key={completed.answer.traceId}
                  question={completed.question}
                  answer={completed.answer}
                />
              )}
            </SurfaceCard>
          )}
        </>
      )}
    </section>
  )
}
