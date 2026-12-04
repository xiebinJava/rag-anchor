import {
  useCallback,
  useState,
  type Dispatch,
  type SetStateAction,
} from 'react'
import {
  Outlet,
  useLocation,
  useOutletContext,
  useParams,
} from 'react-router-dom'
import {
  ArrowLeft,
  Blocks,
  Database,
  FileText,
  History,
  ListChecks,
  RefreshCw,
  Search,
  Settings2,
  Upload,
} from 'lucide-react'
import {
  Button,
  ButtonLink,
  FeedbackState,
  InlineNotice,
  MetricCard,
  PageHeader,
  RouteTabs,
  StatusBadge,
} from '@/components/ui'
import { ApiError } from '@/lib/api/client'
import {
  getKnowledgeBase,
  type KnowledgeBase,
  type RetrievalInspection,
} from './api'
import { formatCount } from './presentation'
import { useResource } from './useResource'
import styles from './KnowledgeBaseDetail.module.css'

type RetrievalSession = {
  draft: { question: string; top_k: string; candidate_k: string }
  completed: {
    question: string
    result: RetrievalInspection
    indexVersionId: string | null
  } | null
}
type DetailMetadata = {
  kb: KnowledgeBase
  base: string
  refreshVersion: number
  refreshAll: () => void
  canWrite: boolean
}
type DetailContext = DetailMetadata & {
  retrieval: RetrievalSession
  setRetrieval: Dispatch<SetStateAction<RetrievalSession>>
  invalidateDocumentResults: () => void
}

function DetailOutlet({
  metadata,
  onRetirementStarted,
}: {
  metadata: DetailMetadata
  onRetirementStarted: (knowledgeBaseId: string) => void
}) {
  // The detail workspace survives navigation to a cited document in this library.
  const [retrieval, setRetrieval] = useState<RetrievalSession>({
    draft: { question: '', top_k: '3', candidate_k: '20' },
    completed: null,
  })
  function invalidateDocumentResults() {
    setRetrieval((previous) => ({ ...previous, completed: null }))
    onRetirementStarted(metadata.kb.id)
  }
  return (
    <Outlet
      context={
        {
          ...metadata,
          retrieval,
          setRetrieval,
          invalidateDocumentResults,
        } satisfies DetailContext
      }
    />
  )
}

export function useKnowledgeBaseDetail() {
  return useOutletContext<DetailContext>()
}
export function KnowledgeBaseDetailLayout({
  onRetirementStarted,
}: {
  onRetirementStarted: (knowledgeBaseId: string) => void
}) {
  const { knowledgeBaseId = '' } = useParams()
  const location = useLocation()
  const base = `/knowledge-bases/${encodeURIComponent(knowledgeBaseId)}`
  const load = useCallback(
    (signal: AbortSignal) => getKnowledgeBase(knowledgeBaseId, signal),
    [knowledgeBaseId],
  )
  const resource = useResource(knowledgeBaseId, load)
  const [refreshVersion, setRefreshVersion] = useState(0)
  const refreshAll = useCallback(() => {
    resource.reload()
    setRefreshVersion((value) => value + 1)
  }, [resource.reload])
  const kb =
    resource.error instanceof ApiError && resource.error.status === 404
      ? null
      : resource.data
  if (!kb)
    return (
      <section className={styles.page}>
        <ButtonLink to="/knowledge-bases">
          <ArrowLeft size={16} aria-hidden="true" />
          返回知识库
        </ButtonLink>
        <FeedbackState
          kind={resource.error ? 'error' : 'loading'}
          title={
            resource.error instanceof ApiError && resource.error.status === 404
              ? '知识库不存在'
              : resource.error
                ? '知识库加载失败'
                : '正在打开知识库…'
          }
          action={
            resource.error ? (
              <Button onClick={resource.reload}>重新加载</Button>
            ) : undefined
          }
        />
      </section>
    )
  const active = kb.status === 'active'
  const canWrite = active && !resource.loading && !resource.error
  const uploading =
    location.pathname.endsWith('/upload') ||
    location.pathname.endsWith('/update')
  return (
    <section
      className={styles.page}
      aria-labelledby="knowledge-base-detail-heading"
    >
      <div className={styles.breadcrumb}>
        <ButtonLink to="/knowledge-bases" variant="ghost">
          <ArrowLeft size={16} aria-hidden="true" />
          返回知识库
        </ButtonLink>
        <StatusBadge tone={active ? 'success' : 'neutral'}>
          {active ? '活跃' : '已停用'}
        </StatusBadge>
      </div>
      <PageHeader
        compact
        id="knowledge-base-detail-heading"
        title={kb.name}
        description={kb.description || '管理文档、分片配置与索引任务。'}
        actions={
          <>
            {!uploading &&
              (canWrite ? (
                <ButtonLink to={`${base}/upload`} variant="primary">
                  <Upload size={16} aria-hidden="true" />
                  上传文档
                </ButtonLink>
              ) : (
                <Button variant="primary" disabled>
                  <Upload size={16} aria-hidden="true" />
                  上传文档
                </Button>
              ))}
            <Button onClick={refreshAll} loading={resource.loading}>
              <RefreshCw size={16} aria-hidden="true" />
              刷新
            </Button>
          </>
        }
      />
      {resource.error && (
        <InlineNotice tone="danger">
          刷新知识库失败，当前显示上次成功加载的数据，写操作暂不可用。
        </InlineNotice>
      )}
      {!active && (
        <InlineNotice>
          此知识库已停用，可以查看已有内容；上传、修改配置和索引重建不可用。
        </InlineNotice>
      )}
      <div className={styles.metrics}>
        <MetricCard
          label="文档"
          value={formatCount(kb.document_count)}
          icon={<FileText size={18} />}
        />
        <MetricCard
          label="分片"
          value={formatCount(kb.chunk_count)}
          icon={<Blocks size={18} />}
        />
        <MetricCard
          label="Token 数"
          value={formatCount(kb.token_count)}
          icon={<ListChecks size={18} />}
        />
        <MetricCard
          label="索引状态"
          value={
            !active
              ? '已停用'
              : kb.active_index_version_id
                ? '已建立'
                : '待建立'
          }
          icon={<Database size={18} />}
        />
      </div>
      <RouteTabs
        label="知识库功能"
        items={[
          {
            to: `${base}/documents`,
            label: '文档',
            icon: <FileText size={16} />,
            active: location.pathname === `${base}/upload`,
          },
          {
            to: `${base}/chunking`,
            label: '分片配置',
            icon: <Settings2 size={16} />,
          },
          {
            to: `${base}/indexes`,
            label: '索引记录',
            icon: <Database size={16} />,
          },
          {
            to: `${base}/retrieval`,
            label: '召回测试',
            icon: <Search size={16} />,
          },
          { to: `${base}/cloud-sync`, label: '飞书同步' },
          { to: `${base}/jobs`, label: '任务', icon: <History size={16} /> },
        ]}
      />
      <DetailOutlet
        key={knowledgeBaseId}
        metadata={{ kb, base, refreshVersion, refreshAll, canWrite }}
        onRetirementStarted={onRetirementStarted}
      />
    </section>
  )
}
