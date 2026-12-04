import { useCallback, useEffect, useState, type FormEvent } from 'react'
import { Link, useSearchParams } from 'react-router-dom'
import { FileText } from 'lucide-react'
import {
  Button,
  ButtonLink,
  Checkbox,
  DataTable,
  FeedbackState,
  InlineNotice,
  Pagination,
  SearchInput,
  Select,
  type TableColumn,
} from '@/components/ui'
import { listDocuments, type DocumentItem } from './api'
import { BatchIndexAction, type SelectedDocument } from './BatchIndexAction'
import { documentPageSize } from './jobStatus'
import { useDocumentIndexLocks } from './useDocumentIndexLocks'
import { DocumentActions } from './DocumentActions'
import { DocumentTagList } from './DocumentTags'
import { tagFilterError } from './tagValidation'
import { useKnowledgeBaseDetail } from './KnowledgeBaseDetailLayout'
import { DomainStatus, formatDate, sourceLabel } from './presentation'
import { useResource } from './useResource'
import { parsePageOffset, usePageBounds } from './pagination'
import styles from './KnowledgeBaseDetail.module.css'

const statuses = [
  { value: 'all', label: '全部版本状态' },
  { value: 'active', label: '已生效' },
  { value: 'none', label: '无活跃版本' },
  { value: 'pending', label: '待处理' },
  { value: 'ready', label: '待建立索引' },
  { value: 'failed', label: '失败' },
  { value: 'inactive', label: '已停用' },
  { value: 'purged', label: '已软删除' },
]
function indexTarget(item: DocumentItem): SelectedDocument[] {
  const revisionId = item.ready_revision_id ?? item.active_revision_id
  return revisionId && !item.retirement_status
    ? [{ document_id: item.id, revision_id: revisionId, title: item.title }]
    : []
}

export function DocumentsPage() {
  const { kb, base, refreshVersion, canWrite } = useKnowledgeBaseDetail()
  const [notice, setNotice] = useState('')
  const indexLocks = useDocumentIndexLocks(kb.id)
  const [params, setParams] = useSearchParams()
  const query = params.get('q') || ''
  const tag = params.get('tag') || ''
  const status = statuses.some((item) => item.value === params.get('status'))
    ? params.get('status')!
    : 'all'
  const deleted = params.get('deleted') === 'true'
  const offset = parsePageOffset(params.get('offset'), documentPageSize)
  const [draft, setDraft] = useState(query)
  useEffect(() => setDraft(query), [query])
  const [tagDraft, setTagDraft] = useState(tag)
  useEffect(() => setTagDraft(tag), [tag])
  function update(values: Record<string, string>) {
    setParams((previous) => {
      const next = new URLSearchParams(previous)
      next.delete('offset')
      for (const [key, value] of Object.entries(values))
        if (value) next.set(key, value)
        else next.delete(key)
      return next
    })
  }
  const tagError = tagFilterError(tagDraft)
  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (tagError) {
      const tagInput = event.currentTarget.elements.namedItem('tag')
      if (tagInput instanceof HTMLInputElement) tagInput.focus()
      return
    }
    update({ q: draft.trim(), tag: tagDraft.trim() })
  }
  const load = useCallback(
    (signal: AbortSignal) =>
      listDocuments(
        kb.id,
        {
          query: query || undefined,
          tag: tag || undefined,
          status:
            status === 'all' ? undefined : status === 'none' ? '' : status,
          include_soft_deleted: deleted,
          offset,
          limit: documentPageSize,
        },
        signal,
      ),
    [kb.id, query, tag, status, deleted, offset],
  )
  const resource = useResource(
    JSON.stringify(['documents', kb.id, query, tag, status, deleted, offset]),
    load,
    refreshVersion,
  )
  const scope = JSON.stringify([kb.id, query, tag, status, deleted, offset])
  const [selection, setSelection] = useState({
    scope,
    revisions: new Map<string, string>(),
  })
  const pageWritable =
    canWrite && resource.current && !resource.loading && !resource.error
  const eligible = resource.data?.items.flatMap(indexTarget) ?? []
  const selected =
    selection.scope === scope
      ? eligible.filter(
          ({ document_id, revision_id }) =>
            selection.revisions.get(document_id) === revision_id,
        )
      : []

  useEffect(() => {
    setSelection((previous) => {
      if (previous.scope !== scope) return { scope, revisions: new Map() }
      if (!resource.data || !resource.current || !previous.revisions.size)
        return previous
      const next = new Map(
        resource.data.items
          .flatMap(indexTarget)
          .filter(
            ({ document_id, revision_id }) =>
              previous.revisions.get(document_id) === revision_id,
          )
          .map(({ document_id, revision_id }) => [document_id, revision_id]),
      )
      return next.size === previous.revisions.size
        ? previous
        : { scope, revisions: next }
    })
  }, [scope, resource.data, resource.current])

  function clearSelection() {
    setSelection({ scope, revisions: new Map() })
  }

  const correctPage = useCallback(
    (next: number) => {
      setParams(
        (previous) => {
          const value = new URLSearchParams(previous)
          if (next) value.set('offset', String(next))
          else value.delete('offset')
          return value
        },
        { replace: true },
      )
    },
    [setParams],
  )
  usePageBounds(
    offset,
    documentPageSize,
    !resource.loading && !resource.error ? resource.data?.total : undefined,
    correctPage,
  )
  function applyRetirement(updated: DocumentItem, message: string) {
    const softDeleted = updated.retirement_status === 'soft_deleted'
    const documentStatus = softDeleted ? 'purged' : updated.retirement_status
    const matchesStatus =
      status === 'all' ||
      (status === 'none'
        ? updated.active_revision_status === null
        : status === documentStatus)
    const keep = (deleted || !softDeleted) && matchesStatus
    setNotice(message)
    resource.updateData((page) => {
      if (!page.items.some((item) => item.id === updated.id)) return page
      return keep
        ? {
            ...page,
            items: page.items.map((item) =>
              item.id === updated.id ? updated : item,
            ),
          }
        : {
            ...page,
            items: page.items.filter((item) => item.id !== updated.id),
            total: page.total - 1,
          }
    })
    if (!keep && offset > 0 && resource.data?.total === offset + 1)
      correctPage(offset - documentPageSize)
  }

  const columns: TableColumn<DocumentItem>[] = [
    {
      key: 'select',
      label: '选择',
      render: (item) => {
        const [target] = indexTarget(item)
        return (
          <Checkbox
            hideLabel
            label={'选择 ' + item.title}
            checked={Boolean(
              target &&
                selected.some(({ document_id }) => document_id === item.id),
            )}
            disabled={!pageWritable || !target}
            onChange={(event) => {
              if (!target) return
              const checked = event.target.checked
              setSelection((previous) => {
                const next = new Map(
                  previous.scope === scope ? previous.revisions : [],
                )
                if (checked) next.set(target.document_id, target.revision_id)
                else next.delete(target.document_id)
                return { scope, revisions: next }
              })
            }}
          />
        )
      },
    },
    {
      key: 'title',
      label: '文档名称',
      render: (item) => (
        <div className={styles.taggedDocument}>
          <Link
            className="ui-text-link"
            to={`${base}/documents/${encodeURIComponent(item.id)}`}
          >
            <span className={styles.documentTitle}>
              <FileText size={16} aria-hidden="true" />
              {item.title}
            </span>
          </Link>
          <DocumentTagList tags={item.tags} />
        </div>
      ),
    },
    {
      key: 'status',
      label: '状态',
      className: 'ui-table__nowrap',
      render: (item) => {
        const revisionStatus =
          item.ready_revision_id &&
          (status === 'ready' || !item.active_revision_id)
            ? 'ready'
            : item.active_revision_status
        return (
          <DomainStatus status={item.retirement_status ?? revisionStatus} />
        )
      },
    },
    {
      key: 'source',
      label: '来源',
      className: 'ui-table__nowrap',
      render: (item) => sourceLabel(item.source_type),
    },
    {
      key: 'updated',
      label: '更新时间',
      className: 'ui-table__nowrap',
      render: (item) => (
        <span className="ui-number">{formatDate(item.updated_at)}</span>
      ),
    },
    {
      key: 'actions',
      label: '操作',
      className: 'ui-table__nowrap',
      render: (item) => {
        const revisionId = item.ready_revision_id ?? item.active_revision_id
        const target = { document_id: item.id, revision_id: revisionId }
        return (
          <DocumentActions
            document={item}
            disabled={!canWrite || resource.loading || Boolean(resource.error)}
            indexAction={{
              revisionId,
              uncertain: indexLocks.isLocked(target),
              onUncertainChange: (uncertain) =>
                indexLocks.mark([target], uncertain),
            }}
            onResult={applyRetirement}
          />
        )
      },
    },
  ]
  return (
    <section className={styles.content} aria-label="文档管理">
      <div className={styles.sectionHeading}>
        <div>
          <h2>文档</h2>
          <p>查看和管理文档、版本与分片。</p>
        </div>
      </div>
      <form className={styles.documentFilters} onSubmit={submit}>
        <div className={styles.searchGroup}>
          <SearchInput
            label="搜索文档"
            placeholder="搜索文档名称"
            value={draft}
            onChange={(event) => setDraft(event.target.value)}
            onClear={() => {
              setDraft('')
              update({ q: '' })
            }}
          />
          <SearchInput
            label="按标签筛选"
            clearLabel="清除标签筛选"
            placeholder="按标签筛选"
            value={tagDraft}
            name="tag"
            error={tagError}
            onChange={(event) => setTagDraft(event.target.value)}
            onClear={() => {
              setTagDraft('')
              update({ tag: '' })
            }}
          />
          <Button type="submit">查询</Button>
        </div>
        <Select
          label="文档版本状态"
          hideLabel
          options={statuses}
          value={status}
          onChange={(event) => update({ status: event.target.value })}
        />
        <Checkbox
          label="包含已软删除"
          checked={deleted}
          onChange={(event) =>
            update({ deleted: event.target.checked ? 'true' : '' })
          }
        />
      </form>
      {resource.data && resource.data.items.length > 0 && (
        <div
          className={styles.batchToolbar}
          role="group"
          aria-label="批量文档操作"
        >
          <span className={styles.muted} role="status">
            已选 {selected.length} 篇
          </span>
          <Button
            variant="ghost"
            disabled={!pageWritable || !eligible.length}
            onClick={() => {
              if (selected.length === eligible.length) clearSelection()
              else
                setSelection({
                  scope,
                  revisions: new Map(
                    eligible.map(({ document_id, revision_id }) => [
                      document_id,
                      revision_id,
                    ]),
                  ),
                })
            }}
          >
            {eligible.length > 0 && selected.length === eligible.length
              ? '清空选择'
              : '选中本页'}
          </Button>
          <BatchIndexAction
            targets={selected}
            disabled={!pageWritable}
            uncertain={selected.some(indexLocks.isLocked)}
            onUncertainChange={indexLocks.mark}
            onClear={clearSelection}
          />
        </div>
      )}
      {notice && <InlineNotice>{notice}</InlineNotice>}
      {resource.error && resource.data && (
        <InlineNotice tone="danger">
          刷新失败，当前显示上次成功加载的文档。
        </InlineNotice>
      )}
      {!resource.data ? (
        <FeedbackState
          kind={resource.error ? 'error' : 'loading'}
          title={resource.error ? '文档加载失败' : '正在加载文档…'}
          action={
            resource.error ? (
              <Button onClick={resource.reload}>重试</Button>
            ) : undefined
          }
        />
      ) : offset > 0 && offset >= resource.data.total ? (
        <FeedbackState kind="loading" title="正在返回有效页码…" />
      ) : !resource.data.items.length ? (
        <FeedbackState
          kind="empty"
          title={
            query || tag || status !== 'all' || deleted
              ? '没有匹配的文档'
              : '还没有文档'
          }
          description="可以调整筛选条件或上传文档。"
          action={
            query || tag || status !== 'all' || deleted ? (
              <Button
                onClick={() => {
                  setDraft('')
                  setTagDraft('')
                  setParams({})
                }}
              >
                清除筛选
              </Button>
            ) : kb.status === 'active' ? (
              <ButtonLink to={`${base}/upload`} variant="primary">
                上传第一份文档
              </ButtonLink>
            ) : undefined
          }
        />
      ) : (
        <div className={styles.documentTable}>
          <DataTable
            caption="知识库文档"
            columns={columns}
            items={resource.data.items}
            rowKey={(item) => item.id}
            loading={resource.loading}
          />
        </div>
      )}
      {resource.data && resource.data.total > 0 && (
        <Pagination
          total={resource.data.total}
          offset={offset}
          limit={documentPageSize}
          loading={resource.loading}
          onChange={(next) => update({ offset: String(next) })}
        />
      )}
    </section>
  )
}
