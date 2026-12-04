import { useCallback, useEffect, useRef, useState } from 'react'
import { useNavigate, useSearchParams } from 'react-router-dom'
import {
  Button,
  ButtonLink,
  Checkbox,
  FeedbackState,
  InlineNotice,
  Input,
  Modal,
  PageHeader,
  Select,
  SurfaceCard,
  Textarea,
} from '@/components/ui'
import { ApiError, apiRequest } from '@/lib/api/client'
import type { components } from '@/lib/api/generated'
import { listKnowledgeBases } from '@/features/knowledge-bases/api'
import { referencePath } from '@/features/knowledge-bases/referencePath'
import { usePolling, useResource } from '@/features/knowledge-bases/useResource'
import { getCitationLocation, type AnswerCitation } from './api'
import { AnswerFeedback } from './AnswerFeedback'
import { DocumentScopeDialog, type ScopedDocument } from './DocumentScopeDialog'
import styles from './AskPage.module.css'

type Schemas = components['schemas']
const conversations = '/admin/ask-conversations'
const conversationPath = (id: string) =>
  conversations + '/' + encodeURIComponent(id)

function describe(error: unknown) {
  if (error instanceof ApiError) {
    if (error.reason === 'document_scope_unavailable')
      return '所选文档已失效。请重新选择文档并开始新会话。'
    if (error.reason === 'conversations_disabled')
      return '历史会话暂停接收新问题。'
    if (error.status === 403 || error.status === 404)
      return '会话或原文已不可访问。'
    if (error.status === 409) return '会话状态已变化。请核对最新记录后重试。'
    if (error.status === 429) return '提问过于频繁，请稍后再试。'
  }
  return '操作暂时失败。可刷新会话核对请求是否已保存。'
}

function Conversation({
  id,
  enabled,
  onDeleted,
}: {
  id: string
  enabled: boolean
  onDeleted: () => void
}) {
  const path = conversationPath(id)
  const navigate = useNavigate()
  const [draft, setDraft] = useState('')
  const [independent, setIndependent] = useState(false)
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)
  const [rename, setRename] = useState<string | null>(null)
  const [remove, setRemove] = useState(false)
  const [accessLost, setAccessLost] = useState(false)
  const request = useRef<AbortController | null>(null)
  const load = useCallback(
    async (signal: AbortSignal) => {
      const [info, turns] = await Promise.all([
        apiRequest<Schemas['ConversationData']>({ path, auth: true, signal }),
        apiRequest<Schemas['TurnPage']>({
          path: path + '/turns',
          auth: true,
          params: { limit: 50 },
          signal,
        }),
      ])
      return { info, turns: turns.items }
    },
    [path],
  )
  const resource = useResource(path, load, 0, false)
  const history = resource.data
  const latest = history?.turns.at(-1)
  const running = latest?.status === 'running'
  const scopeUnavailable = latest?.failure === 'document_scope_unavailable'
  usePolling(resource, Boolean(running))
  useEffect(() => () => request.current?.abort(), [])

  async function execute(action: (signal: AbortSignal) => Promise<void>) {
    if (request.current) return
    const controller = new AbortController()
    request.current = controller
    setBusy(true)
    setError('')
    try {
      await action(controller.signal)
    } catch (failure) {
      if (!controller.signal.aborted) {
        setError(describe(failure))
        if (
          failure instanceof ApiError &&
          (failure.status === 403 || failure.status === 404)
        )
          setAccessLost(true)
        resource.reload()
      }
    } finally {
      request.current = null
      if (!controller.signal.aborted) setBusy(false)
    }
  }

  async function open(citation: AnswerCitation, signal: AbortSignal) {
    if (!history) return
    const library = history.info.knowledge_base_id
    const location = await getCitationLocation(library, citation, signal)
    if (!signal.aborted)
      void navigate(
        referencePath(
          `/knowledge-bases/${encodeURIComponent(library)}`,
          location,
        ),
      )
  }

  function submit() {
    const question = draft.trim()
    if (
      !question ||
      !history ||
      !enabled ||
      running ||
      scopeUnavailable ||
      resource.loading ||
      Array.from(question).length > 2000
    )
      return
    const clientId = crypto.randomUUID()
    void execute(async (signal) => {
      await apiRequest<Schemas['TurnData']>({
        path: path + '/turns',
        auth: true,
        method: 'POST',
        timeout: 115_000,
        signal,
        data: {
          client_turn_id: clientId,
          expected_previous_turn_id: latest?.id ?? null,
          question,
          use_context: !independent,
        } satisfies Schemas['NewTurn'],
      })
      if (!signal.aborted) {
        setDraft('')
        resource.reload()
      }
    })
  }

  if (accessLost || resource.error)
    return (
      <FeedbackState
        kind="error"
        title={error || describe(resource.error)}
        action={
          <Button
            onClick={() => {
              setAccessLost(false)
              setError('')
              resource.reload()
            }}
          >
            重新读取
          </Button>
        }
      />
    )
  if (!history) return <FeedbackState kind="loading" title="正在加载会话…" />

  return (
    <>
      <SurfaceCard className={styles.form}>
        <div className={styles.resultHeading}>
          <div>
            <h2>{history.info.title}</h2>
            {history.info.document_ids && (
              <span aria-label="会话检索范围">
                限定 {history.info.document_ids.length} 份文档
              </span>
            )}
          </div>
          <div className={styles.feedbackActions}>
            <Button
              disabled={busy}
              onClick={() => setRename(history.info.title)}
            >
              重命名
            </Button>
            <Button disabled={busy} onClick={() => setRemove(true)}>
              删除会话
            </Button>
          </div>
        </div>
        {rename !== null && (
          <form
            className={styles.form}
            onSubmit={(event) => {
              event.preventDefault()
              if (!rename.trim()) return
              void execute(async (signal) => {
                await apiRequest<Schemas['ConversationData']>({
                  path,
                  auth: true,
                  method: 'PATCH',
                  signal,
                  data: {
                    title: rename.trim(),
                    expected_version: history.info.version,
                  } satisfies Schemas['RenameConversation'],
                })
                if (!signal.aborted) {
                  setRename(null)
                  resource.reload()
                }
              })
            }}
          >
            <Input
              label="会话名称"
              value={rename}
              maxLength={128}
              onChange={(event) => setRename(event.target.value)}
            />
            <div className={styles.feedbackActions}>
              <Button disabled={busy} onClick={() => setRename(null)}>
                取消
              </Button>
              <Button type="submit" loading={busy} variant="primary">
                保存名称
              </Button>
            </div>
          </form>
        )}
        <Modal
          open={remove}
          title="删除会话"
          onClose={() => setRemove(false)}
          dismissible={!busy}
          footer={
            <>
              <Button disabled={busy} onClick={() => setRemove(false)}>
                取消
              </Button>
              <Button
                variant="danger"
                loading={busy}
                onClick={() =>
                  void execute(async (signal) => {
                    await apiRequest<null>({
                      path,
                      method: 'DELETE',
                      auth: true,
                      signal,
                    })
                    if (!signal.aborted) onDeleted()
                  })
                }
              >
                删除会话
              </Button>
            </>
          }
        >
          <p>会话及其中的问答将从历史中移除。</p>
          {error && <InlineNotice tone="danger">{error}</InlineNotice>}
        </Modal>
      </SurfaceCard>
      {history.turns.map((turn) => (
        <SurfaceCard
          className={styles.result}
          key={turn.id}
          aria-label={`第 ${turn.sequence} 轮`}
        >
          {turn.status === 'restricted' ? (
            <InlineNotice>
              {turn.failure === 'document_scope_unavailable'
                ? '所选文档已失效。请重新选择文档并开始新会话。'
                : '该回合的原文权限已变化。'}
            </InlineNotice>
          ) : (
            <>
              <h3 className={styles.question}>{turn.question}</h3>
              {turn.status === 'running' && <p role="status">正在生成回答…</p>}
              {turn.status === 'needs_clarification' && (
                <InlineNotice>请补充你指的是哪个对象或场景。</InlineNotice>
              )}
              {turn.status === 'failed' && (
                <InlineNotice tone="danger">
                  本轮暂未完成，可重新提交问题。
                </InlineNotice>
              )}
              {turn.answer?.no_answer ? (
                <InlineNotice>
                  {history.info.document_ids
                    ? '所选文档中没有找到能回答这个问题的内容。'
                    : '当前知识库没有找到能回答这个问题的内容。'}
                </InlineNotice>
              ) : (
                turn.answer && (
                  <p className={styles.answer}>{turn.answer.answer}</p>
                )
              )}
              {Boolean(turn.answer?.citations.length) && (
                <ol className={styles.citations}>
                  {turn.answer?.citations.map((citation, index) => (
                    <li key={citation.chunk_id} className={styles.citation}>
                      <Button
                        variant="ghost"
                        disabled={busy}
                        onClick={() =>
                          void execute((signal) => open(citation, signal))
                        }
                      >
                        查看原文 [{index + 1}] {citation.title}
                      </Button>
                      <p className={styles.excerpt}>{citation.snippet}</p>
                    </li>
                  ))}
                </ol>
              )}
              {turn.answer?.feedback_receipt && turn.question && (
                <AnswerFeedback
                  question={turn.question}
                  answer={{
                    ...turn.answer,
                    traceId: turn.trace_id ?? undefined,
                  }}
                />
              )}
            </>
          )}
        </SurfaceCard>
      ))}
      {enabled && (
        <SurfaceCard>
          <form
            className={styles.form}
            onSubmit={(event) => {
              event.preventDefault()
              submit()
            }}
          >
            <Textarea
              label="继续提问"
              rows={3}
              value={draft}
              codePointLimit={2000}
              showCount
              onChange={(event) => setDraft(event.target.value)}
            />
            <Checkbox
              label="按独立问题询问"
              checked={independent}
              onChange={(event) => setIndependent(event.target.checked)}
            />
            <div className={styles.actions}>
              <Button
                variant="primary"
                type="submit"
                loading={busy}
                disabled={
                  !draft.trim() ||
                  running ||
                  scopeUnavailable ||
                  resource.loading
                }
              >
                提问
              </Button>
            </div>
          </form>
        </SurfaceCard>
      )}
      {!remove && error && <InlineNotice tone="danger">{error}</InlineNotice>}
    </>
  )
}

export function AskHistoryPage() {
  const [params, setParams] = useSearchParams()
  const id = params.get('conversation')
  const [library, setLibrary] = useState('')
  const [selected, setSelected] = useState<ScopedDocument[]>([])
  const [selectionOpen, setSelectionOpen] = useState(false)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const pending = useRef<AbortController | null>(null)
  const load = useCallback(async (signal: AbortSignal) => {
    const items: Schemas['ConversationData'][] = []
    let cursor: string | null = null
    let enabled = false
    do {
      const page: Schemas['ConversationPage'] = await apiRequest({
        path: conversations,
        auth: true,
        params: { cursor, limit: 50 },
        signal,
      })
      items.push(...page.items)
      cursor = page.next_cursor
      enabled = page.enabled
    } while (cursor)
    return { items, enabled }
  }, [])
  const data = useResource('conversations', load, 0, false)
  const libraries = useResource('history-libraries', listKnowledgeBases)
  useEffect(() => () => pending.current?.abort(), [])

  async function create() {
    if (!library || pending.current) return
    const controller = new AbortController()
    pending.current = controller
    setBusy(true)
    setError('')
    try {
      const request: Schemas['NewConversation'] = {
        knowledge_base_id: library,
        client_conversation_id: crypto.randomUUID(),
      }
      const scope = selected.map((document) => document.id)
      const scoped: Schemas['NewScopedConversation'] = {
        ...request,
        document_ids: scope,
      }
      const row = await apiRequest<Schemas['ConversationData']>({
        path: scope.length ? conversations + '/scoped' : conversations,
        auth: true,
        method: 'POST',
        signal: controller.signal,
        data: scope.length ? scoped : request,
      })
      if (!controller.signal.aborted) {
        setParams({ conversation: row.id })
        data.reload()
      }
    } catch (failure) {
      if (!controller.signal.aborted) {
        setError(describe(failure))
        data.reload()
      }
    } finally {
      pending.current = null
      if (!controller.signal.aborted) setBusy(false)
    }
  }

  return (
    <section className={styles.page} aria-label="问答历史">
      <PageHeader
        title="问答历史"
        compact
        actions={<ButtonLink to="/ask">单次问答</ButtonLink>}
      />
      {data.error ? (
        <FeedbackState
          kind="error"
          title="暂时无法加载会话"
          action={<Button onClick={data.reload}>重试</Button>}
        />
      ) : !data.data ? (
        <FeedbackState kind="loading" title="正在加载会话…" />
      ) : (
        <>
          <SurfaceCard className={styles.form}>
            <Select
              label="历史会话"
              value={id ?? ''}
              options={[
                { value: '', label: '请选择会话' },
                ...data.data.items.map((row) => ({
                  value: row.id,
                  label: `${row.title} · ${libraries.data?.find((item) => item.id === row.knowledge_base_id)?.name ?? '知识库'}`,
                })),
              ]}
              onChange={(event) =>
                setParams(
                  event.target.value
                    ? { conversation: event.target.value }
                    : {},
                )
              }
            />
            {data.data.enabled && (
              <form
                className={styles.form}
                onSubmit={(event) => {
                  event.preventDefault()
                  void create()
                }}
              >
                <Select
                  label="新会话的知识库"
                  value={library}
                  onChange={(event) => {
                    setLibrary(event.target.value)
                    setSelected([])
                    setSelectionOpen(false)
                  }}
                  options={[
                    { value: '', label: '请选择知识库' },
                    ...(libraries.data ?? [])
                      .filter(
                        (item) =>
                          item.status === 'active' &&
                          item.active_index_version_id,
                      )
                      .map((item) => ({ value: item.id, label: item.name })),
                  ]}
                />
                <div className={styles.actions}>
                  <Button
                    disabled={!library || busy}
                    onClick={() => setSelectionOpen(true)}
                  >
                    {selected.length
                      ? `已选 ${selected.length} 份文档`
                      : '选择文档'}
                  </Button>
                  <Button
                    type="submit"
                    variant="primary"
                    disabled={!library}
                    loading={busy}
                  >
                    开始会话
                  </Button>
                </div>
              </form>
            )}
            {error && <InlineNotice tone="danger">{error}</InlineNotice>}
          </SurfaceCard>
          {selectionOpen && library && (
            <DocumentScopeDialog
              knowledgeBaseId={library}
              documents={selected}
              onClose={() => setSelectionOpen(false)}
              onConfirm={(documents) => {
                setSelected(documents)
                setSelectionOpen(false)
              }}
            />
          )}
          {id && (
            <Conversation
              key={id}
              id={id}
              enabled={data.data.enabled}
              onDeleted={() => {
                setParams({})
                data.reload()
              }}
            />
          )}
        </>
      )}
    </section>
  )
}
