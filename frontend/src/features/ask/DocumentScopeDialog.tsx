import { useCallback, useEffect, useId, useRef, useState } from 'react'
import {
  Button,
  Checkbox,
  FeedbackState,
  InlineNotice,
  Modal,
  Pagination,
  SearchInput,
} from '@/components/ui'
import {
  listDocuments,
  type DocumentItem,
} from '@/features/knowledge-bases/api'
import { DocumentTagList } from '@/features/knowledge-bases/DocumentTags'
import { tagFilterError } from '@/features/knowledge-bases/tagValidation'
import { usePageBounds } from '@/features/knowledge-bases/pagination'
import {
  formatDate,
  sourceLabel,
} from '@/features/knowledge-bases/presentation'
import { useResource } from '@/features/knowledge-bases/useResource'
import styles from './AskPage.module.css'

export type ScopedDocument = Pick<
  DocumentItem,
  'id' | 'title' | 'source_type' | 'updated_at' | 'tags'
>

function DocumentChoice({
  document,
  label,
  duplicateTitle,
  checked,
  disabled,
  onChange,
}: {
  document: ScopedDocument
  label: string
  duplicateTitle: boolean
  checked: boolean
  disabled?: boolean
  onChange: (checked: boolean) => void
}) {
  const detailId = useId()
  return (
    <li>
      <Checkbox
        label={label}
        aria-describedby={detailId}
        checked={checked}
        disabled={disabled}
        onChange={(event) => onChange(event.target.checked)}
      />
      <div id={detailId} className={styles.documentChoiceMeta}>
        {sourceLabel(document.source_type)} · {formatDate(document.updated_at)}
        {duplicateTitle && ` · ${document.id}`}
        <DocumentTagList tags={document.tags} />
      </div>
    </li>
  )
}

function toScopedDocument(document: ScopedDocument): ScopedDocument {
  const { id, title, source_type, updated_at, tags } = document
  return { id, title, source_type, updated_at, tags }
}

const pageSize = 20
const selectionLimit = 50

export function DocumentScopeDialog({
  knowledgeBaseId,
  documents,
  onClose,
  onConfirm,
}: {
  knowledgeBaseId: string
  documents: ScopedDocument[]
  onClose: () => void
  onConfirm: (documents: ScopedDocument[]) => void
}) {
  const results = useRef<HTMLDivElement>(null)
  const [draft, setDraft] = useState(documents)
  const [search, setSearch] = useState('')
  const [tagSearch, setTagSearch] = useState('')
  const bulkRequest = useRef<AbortController | null>(null)
  const [choosingMatches, setChoosingMatches] = useState(false)
  const [matchError, setMatchError] = useState('')
  useEffect(() => () => bulkRequest.current?.abort(), [])
  const [offset, setOffset] = useState(0)
  const query = search.trim()
  const tag = tagSearch.trim()
  const tagError = tagFilterError(tag)
  const listEligible = useCallback(
    (pageOffset: number, limit: number, signal: AbortSignal) =>
      tagError
        ? Promise.resolve({ items: [], total: 0, offset: pageOffset, limit })
        : listDocuments(
            knowledgeBaseId,
            {
              query: query || undefined,
              tag: tag || undefined,
              status: 'active',
              include_soft_deleted: false,
              published_only: true,
              offset: pageOffset,
              limit,
            },
            signal,
          ),
    [knowledgeBaseId, query, tag, tagError],
  )
  const load = useCallback(
    (signal: AbortSignal) => listEligible(offset, pageSize, signal),
    [listEligible, offset],
  )
  const page = useResource(
    JSON.stringify([knowledgeBaseId, offset, query, tag]),
    load,
    0,
    false,
  )
  const correctingOffset = usePageBounds(
    offset,
    pageSize,
    !page.loading && !page.error ? page.data?.total : undefined,
    setOffset,
  )
  const visibleDocuments = page.data?.items ?? []
  const knownDocuments = [...draft, ...visibleDocuments]
  const isDuplicateTitle = (document: ScopedDocument) =>
    knownDocuments.some(
      (item) => item.id !== document.id && item.title === document.title,
    )
  const picked = new Set(draft.map((document) => document.id))
  const atLimit = draft.length === selectionLimit

  const matchingTotal = page.loading || page.error ? 0 : (page.data?.total ?? 0)

  function changeFilter(update: () => void) {
    bulkRequest.current?.abort()
    bulkRequest.current = null
    setChoosingMatches(false)
    setMatchError('')
    update()
    setOffset(0)
  }

  async function selectMatches() {
    if (
      !tag ||
      !matchingTotal ||
      matchingTotal > selectionLimit ||
      bulkRequest.current
    )
      return
    const controller = new AbortController()
    bulkRequest.current = controller
    setChoosingMatches(true)
    setMatchError('')
    try {
      const page = await listEligible(0, selectionLimit, controller.signal)
      if (bulkRequest.current !== controller || controller.signal.aborted)
        return
      if (
        page.total === 0 ||
        page.total > selectionLimit ||
        page.items.length !== page.total
      ) {
        setMatchError('符合条件的文档已变化，请重新筛选。')
        return
      }
      setDraft(page.items.map(toScopedDocument))
    } catch {
      if (!controller.signal.aborted)
        setMatchError('无法选中匹配文档，请重试。')
    } finally {
      if (bulkRequest.current === controller && !controller.signal.aborted) {
        bulkRequest.current = null
        setChoosingMatches(false)
      }
    }
  }

  function select(document: ScopedDocument, checked: boolean) {
    setDraft((previous) =>
      checked
        ? [...previous, toScopedDocument(document)]
        : previous.filter((item) => item.id !== document.id),
    )
  }

  return (
    <Modal
      open
      title="选择文档"
      onClose={onClose}
      footer={
        <>
          <Button onClick={onClose}>取消</Button>
          <Button
            variant="primary"
            disabled={
              choosingMatches ||
              Boolean(tagError) ||
              (Boolean(tag) && !draft.length)
            }
            onClick={() => onConfirm(draft)}
          >
            {draft.length || tag ? '确认选择' : '使用全部文档'}
          </Button>
        </>
      }
    >
      <div className={styles.documentPicker}>
        <SearchInput
          label="搜索文档名称"
          placeholder="搜索文档名称"
          value={search}
          onClear={() => changeFilter(() => setSearch(''))}
          onChange={(event) =>
            changeFilter(() => setSearch(event.target.value))
          }
        />
        <SearchInput
          label="按标签筛选"
          clearLabel="清除标签筛选"
          placeholder="输入完整标签"
          value={tagSearch}
          error={tagError}
          onClear={() => changeFilter(() => setTagSearch(''))}
          onChange={(event) =>
            changeFilter(() => setTagSearch(event.target.value))
          }
        />
        <div className={styles.scopeControls}>
          <span aria-live="polite">已勾选 {draft.length} 份</span>
          {atLimit && <span>每次最多选择 {selectionLimit} 份文档</span>}
          {tag && matchingTotal > 0 && matchingTotal <= selectionLimit && (
            <Button
              disabled={choosingMatches}
              onClick={() => void selectMatches()}
            >
              {choosingMatches
                ? '正在选择…'
                : `仅选中匹配的 ${matchingTotal} 份文档`}
            </Button>
          )}
          {tag && matchingTotal > selectionLimit && (
            <span>
              有 {matchingTotal} 份匹配文档，可手动选择最多 {selectionLimit}{' '}
              份。
            </span>
          )}
        </div>
        {matchError && <InlineNotice tone="danger">{matchError}</InlineNotice>}
        {draft.length > 0 && (
          <details className={styles.pickedDocuments}>
            <summary>查看已勾选文档</summary>
            <ul className={styles.documentChoices}>
              {draft.map((document) => (
                <DocumentChoice
                  key={document.id}
                  document={document}
                  label={`保留 ${document.title}`}
                  duplicateTitle={isDuplicateTitle(document)}
                  checked
                  disabled={choosingMatches}
                  onChange={() => {
                    if (draft.length === 1) results.current?.focus()
                    select(document, false)
                  }}
                />
              ))}
            </ul>
          </details>
        )}
        <div ref={results} role="group" aria-label="可选文档" tabIndex={-1}>
          {tagError ? null : page.loading || correctingOffset ? (
            <FeedbackState kind="loading" title="正在加载文档…" />
          ) : page.error ? (
            <FeedbackState
              kind="error"
              title="文档加载失败"
              action={<Button onClick={page.reload}>重试</Button>}
            />
          ) : visibleDocuments.length === 0 ? (
            <FeedbackState
              kind="empty"
              title={query || tag ? '未找到匹配文档' : '暂无可选文档'}
            />
          ) : (
            <ul className={styles.documentChoices}>
              {visibleDocuments.map((document) => (
                <DocumentChoice
                  key={document.id}
                  document={document}
                  label={document.title}
                  duplicateTitle={isDuplicateTitle(document)}
                  checked={picked.has(document.id)}
                  disabled={
                    choosingMatches || (atLimit && !picked.has(document.id))
                  }
                  onChange={(checked) => select(document, checked)}
                />
              ))}
            </ul>
          )}
        </div>
        {page.data && (offset > 0 || page.data.total > pageSize) && (
          <Pagination
            label="文档分页"
            offset={offset}
            limit={pageSize}
            total={page.data.total}
            loading={page.loading}
            onChange={(nextOffset) => {
              results.current?.focus()
              setOffset(nextOffset)
            }}
          />
        )}
      </div>
    </Modal>
  )
}
