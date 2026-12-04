import { useMemo, useState } from 'react'
import {
  Blocks,
  BookOpen,
  Database,
  FileText,
  Plus,
  RefreshCw,
} from 'lucide-react'
import {
  Button,
  FeedbackState,
  InlineNotice,
  MetricCard,
  PageHeader,
  SearchInput,
  Select,
} from '@/components/ui'
import type { KnowledgeBase } from './api'
import { useKnowledgeBases } from './useKnowledgeBases'
import { KnowledgeBaseCard } from './KnowledgeBaseCard'
import {
  CreateKnowledgeBaseDialog,
  DeactivateKnowledgeBaseDialog,
} from './KnowledgeBaseDialogs'
import styles from './KnowledgeBaseWorkspace.module.css'

function sumOptional(
  items: KnowledgeBase[],
  field: 'chunk_count' | 'token_count',
) {
  return items.some((item) => typeof item[field] !== 'number')
    ? null
    : items.reduce((sum, item) => sum + (item[field] ?? 0), 0)
}
function number(value: number | null, loaded: boolean) {
  return loaded && value !== null ? value.toLocaleString('zh-CN') : '—'
}

export function KnowledgeBaseWorkspace() {
  const catalog = useKnowledgeBases()
  const [query, setQuery] = useState('')
  const [status, setStatus] = useState('all')
  const [creating, setCreating] = useState(false)
  const [deactivating, setDeactivating] = useState<KnowledgeBase | null>(null)
  const [notice, setNotice] = useState('')
  const visible = useMemo(
    () =>
      catalog.items.filter(
        (item) =>
          (status === 'all' || item.status === status) &&
          item.name
            .toLocaleLowerCase()
            .includes(query.trim().toLocaleLowerCase()),
      ),
    [catalog.items, query, status],
  )
  const documents = catalog.items.reduce(
    (sum, item) => sum + item.document_count,
    0,
  )
  const chunks = sumOptional(catalog.items, 'chunk_count')
  const tokens = sumOptional(catalog.items, 'token_count')
  function created(item: KnowledgeBase) {
    catalog.upsert(item)
    setStatus('active')
    setQuery('')
    setNotice(`已创建知识库“${item.name}”。`)
    void catalog.refresh()
  }
  function deactivated(item: KnowledgeBase) {
    catalog.upsert(item)
    setNotice(`已停用知识库“${item.name}”。`)
    void catalog.refresh()
  }
  return (
    <section className={styles.page} aria-labelledby="knowledge-base-heading">
      <PageHeader
        compact
        id="knowledge-base-heading"
        title="知识库管理"
        description="创建和管理知识库，让知识成为可靠答案的来源。"
        actions={
          <Button variant="primary" onClick={() => setCreating(true)}>
            <Plus size={17} aria-hidden="true" />
            创建知识库
          </Button>
        }
      />
      <div className={styles.metrics}>
        <MetricCard
          label="知识库总数"
          value={number(catalog.items.length, catalog.loaded)}
          icon={<BookOpen size={18} />}
        />
        <MetricCard
          label="文档总量"
          value={number(documents, catalog.loaded)}
          icon={<FileText size={18} />}
        />
        <MetricCard
          label="分片总量"
          value={number(chunks, catalog.loaded)}
          icon={<Blocks size={18} />}
        />
        <MetricCard
          label="Token 总量"
          value={number(tokens, catalog.loaded)}
          icon={<Database size={18} />}
        />
      </div>
      <div className={styles.toolbar} aria-label="知识库筛选">
        <SearchInput
          label="搜索知识库"
          placeholder="搜索知识库名称"
          value={query}
          onChange={(event) => setQuery(event.target.value)}
          onClear={() => setQuery('')}
        />
        <Select
          label="知识库状态"
          hideLabel
          value={status}
          onChange={(event) => setStatus(event.target.value)}
          options={[
            { value: 'all', label: '全部状态' },
            { value: 'active', label: '活跃' },
            { value: 'inactive', label: '停用' },
          ]}
        />
        <Button
          variant="ghost"
          className="ui-button--icon"
          aria-label="刷新知识库"
          loading={catalog.loading}
          onClick={() => void catalog.refresh()}
        >
          {!catalog.loading && <RefreshCw size={16} aria-hidden="true" />}
        </Button>
      </div>

      {notice && (
        <InlineNotice
          action={
            <Button
              variant="ghost"
              onClick={() => setNotice('')}
              aria-label="关闭提示"
            >
              关闭
            </Button>
          }
        >
          {notice}
        </InlineNotice>
      )}
      {catalog.error && catalog.loaded && (
        <InlineNotice
          tone="danger"
          action={<Button onClick={() => void catalog.refresh()}>重试</Button>}
        >
          刷新失败，当前仍显示上次加载的数据。
        </InlineNotice>
      )}
      {!catalog.loaded ? (
        catalog.error ? (
          <FeedbackState
            kind="error"
            title="知识库加载失败"
            description="请检查服务连接后重试。"
            action={
              <Button onClick={() => void catalog.refresh()}>重新加载</Button>
            }
          />
        ) : (
          <FeedbackState kind="loading" title="正在加载知识库…" />
        )
      ) : catalog.items.length === 0 ? (
        <FeedbackState
          kind="empty"
          title="还没有知识库"
          description="创建你的第一个知识库，开始积累可检索的知识。"
          action={
            <Button onClick={() => setCreating(true)}>创建第一个知识库</Button>
          }
        />
      ) : visible.length === 0 ? (
        <FeedbackState
          kind="empty"
          title="没有匹配的知识库"
          description="试试其他关键词或切换知识库状态。"
          action={
            <Button
              onClick={() => {
                setQuery('')
                setStatus('all')
              }}
            >
              清除筛选
            </Button>
          }
        />
      ) : (
        <>
          <div className={styles.grid} aria-label="知识库列表">
            {visible.map((item) => (
              <KnowledgeBaseCard
                key={item.id}
                item={item}
                onDeactivate={setDeactivating}
              />
            ))}
          </div>
          <p className={styles.listSummary} role="status">
            {query || status !== 'all'
              ? `显示 ${visible.length} 个 / 共 ${catalog.items.length} 个知识库`
              : `已加载全部 ${catalog.items.length} 个知识库`}
          </p>
        </>
      )}
      <CreateKnowledgeBaseDialog
        open={creating}
        onClose={() => setCreating(false)}
        onCreated={created}
      />
      {deactivating && (
        <DeactivateKnowledgeBaseDialog
          item={deactivating}
          onClose={() => setDeactivating(null)}
          onDeactivated={deactivated}
        />
      )}
    </section>
  )
}
