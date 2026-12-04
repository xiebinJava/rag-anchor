import { useCallback, useRef, useState } from 'react'
import {
  ArrowLeft,
  Download,
  Play,
  Plus,
  RefreshCw,
  Upload,
} from 'lucide-react'
import {
  Link,
  useLocation,
  useSearchParams,
  type Location,
} from 'react-router-dom'
import {
  Button,
  ButtonLink,
  DataTable,
  FeedbackState,
  InlineNotice,
  PageHeader,
  Pagination,
  Select,
  StatusBadge,
  SurfaceCard,
  type TableColumn,
} from '@/components/ui'
import {
  formatCount,
  formatDate,
} from '@/features/knowledge-bases/presentation'
import { isUncertainWrite } from '@/features/knowledge-bases/requestErrors'
import { useKnowledgeBases } from '@/features/knowledge-bases/useKnowledgeBases'
import { useResource } from '@/features/knowledge-bases/useResource'
import { ApiError } from '@/lib/api/client'
import {
  createEvaluationDataset,
  getEvaluationTemplate,
  importEvaluationVersion,
  listEvaluationCases,
  listEvaluationDatasets,
  listEvaluationVersions,
  type EvaluationCase,
  type EvaluationDataset,
} from './api'
import { DatasetImportDialog } from './DatasetImportDialog'
import { EvaluationTabs } from './EvaluationTabs'
import { RunDialog } from './RunDialog'
import { EvaluationDocumentScope } from './EvaluationDocumentScope'
import styles from './EvaluationPage.module.css'

const pageSize = 20

const datasetColumns: TableColumn<EvaluationDataset>[] = [
  {
    key: 'name',
    label: '评测集',
    className: styles.longCell,
    render: (item) => (
      <Link
        className="ui-text-link"
        to={{
          search: '?' + new URLSearchParams({ dataset: item.id }).toString(),
        }}
      >
        {item.name}
      </Link>
    ),
  },
  {
    key: 'version',
    label: '可查看的最新版本',
    render: (item) => '第 ' + item.latest_version.version_number + ' 版',
  },
  {
    key: 'count',
    label: '题数',
    render: (item) => formatCount(item.latest_version.case_count),
  },
  {
    key: 'date',
    label: '版本导入时间',
    className: 'ui-table__nowrap',
    render: (item) => formatDate(item.latest_version.created_at),
  },
]

const caseColumns: TableColumn<EvaluationCase>[] = [
  {
    key: 'id',
    label: '题号',
    className: styles.caseId,
    render: (item) => item.case_id,
  },
  {
    key: 'question',
    label: '问题',
    className: styles.longCell,
    render: (item) => (item.status === 'available' ? item.user_input : '—'),
  },
  {
    key: 'scope',
    label: '检索范围',
    render: (item) =>
      item.status === 'available' ? (
        <EvaluationDocumentScope documentIds={item.document_ids} />
      ) : (
        '—'
      ),
  },
  {
    key: 'reference',
    label: '参考答案',
    className: styles.longCell,
    render: (item) =>
      item.status === 'available' ? (item.reference ?? '—') : '—',
  },
  {
    key: 'evidence',
    label: '原文依据',
    className: styles.longCell,
    render: (item) =>
      item.status === 'available' && item.evidence_anchor ? (
        <div className={styles.evidence}>
          <strong>{item.expected_document}</strong>
          <span>{item.evidence_anchor}</span>
          {item.equivalent_anchors?.map((anchor) => (
            <span key={anchor}>等价原文 · {anchor}</span>
          ))}
          {item.additional_evidence?.map((evidence) => (
            <div
              className={styles.evidence}
              key={JSON.stringify([
                evidence.expected_document,
                evidence.evidence_anchor,
              ])}
            >
              <strong>{evidence.expected_document}</strong>
              <span>{evidence.evidence_anchor}</span>
              {evidence.equivalent_anchors?.map((anchor) => (
                <span key={anchor}>等价原文 · {anchor}</span>
              ))}
            </div>
          ))}
        </div>
      ) : (
        '—'
      ),
  },
  {
    key: 'status',
    label: '标注状态',
    className: 'ui-table__nowrap',
    render: (item) =>
      item.status === 'restricted' ? (
        <StatusBadge tone="warning">标注来源不可用</StatusBadge>
      ) : item.expected_no_answer ? (
        <StatusBadge>应无答案</StatusBadge>
      ) : (
        <StatusBadge tone="success">已绑定原文</StatusBadge>
      ),
  },
]

function ReadError({ error, reload }: { error: Error; reload: () => void }) {
  const status = error instanceof ApiError ? error.status : undefined
  return (
    <FeedbackState
      kind="error"
      title={
        status === 403
          ? '当前无法访问标注知识库'
          : status === 404
            ? '该评测集或版本不存在'
            : '评测集未能加载'
      }
      action={<Button onClick={reload}>重试</Button>}
    />
  )
}

type ImportAttempt = { status: 'saving' | 'uncertain'; name: string }
type ImportFlow = {
  attempt: ImportAttempt | undefined
  open: (dataset?: EvaluationDataset, refresh?: () => void) => void
  acknowledge: () => void
}

function ImportFeedback({
  flow,
  records,
  listLabel,
  readback,
}: {
  flow: ImportFlow
  records: {
    current: boolean
    loading: boolean
    data: unknown
    error: Error | null
  }
  listLabel: string
  readback: () => void
}) {
  const [checking, setChecking] = useState(false)
  const { attempt } = flow
  if (!attempt) return null
  if (attempt.status === 'saving')
    return <InlineNotice>正在导入「{attempt.name}」。</InlineNotice>
  const refreshing = checking && (!records.current || records.loading)
  const checked =
    checking && !refreshing && !records.error && records.data !== null
  return (
    <InlineNotice
      tone="danger"
      action={
        checked ? (
          <Button onClick={flow.acknowledge}>已核对，允许重新导入</Button>
        ) : (
          <Button
            loading={refreshing}
            onClick={() => {
              setChecking(true)
              readback()
            }}
          >
            刷新{listLabel}
          </Button>
        )
      }
    >
      「{attempt.name}」的导入结果未确认。请核对{listLabel}
      中的记录。重新导入同一文件可能新增记录。
    </InlineNotice>
  )
}

function DatasetList({ importFlow }: { importFlow: ImportFlow }) {
  const [offset, setOffset] = useState(0)
  const [downloading, setDownloading] = useState(false)
  const [downloadError, setDownloadError] = useState(false)
  const load = useCallback(
    (signal: AbortSignal) => listEvaluationDatasets(offset, pageSize, signal),
    [offset],
  )
  const result = useResource(String(offset), load, 0, false)
  async function downloadTemplate() {
    setDownloading(true)
    setDownloadError(false)
    try {
      const template = await getEvaluationTemplate()
      const url = URL.createObjectURL(
        new Blob([template.content], { type: 'text/csv;charset=utf-8' }),
      )
      const link = document.createElement('a')
      link.href = url
      link.download = template.filename
      link.click()
      window.setTimeout(() => URL.revokeObjectURL(url), 1000)
    } catch {
      setDownloadError(true)
    } finally {
      setDownloading(false)
    }
  }

  return (
    <section className={styles.workspace} aria-label="质量评测">
      <EvaluationTabs />
      <PageHeader
        title="质量评测"
        description="管理评测题目、参考答案及原文依据。"
        actions={
          <>
            <Button
              loading={downloading}
              onClick={() => void downloadTemplate()}
            >
              {!downloading && <Download size={16} aria-hidden="true" />}
              下载模板
            </Button>
            <Button
              variant="primary"
              disabled={Boolean(importFlow.attempt)}
              onClick={() => importFlow.open()}
            >
              <Plus size={16} aria-hidden="true" /> 导入评测集
            </Button>
          </>
        }
      />
      {downloadError && (
        <InlineNotice tone="danger">模板下载失败，请重试。</InlineNotice>
      )}
      {importFlow.attempt && (
        <ImportFeedback
          flow={importFlow}
          records={result}
          listLabel="评测集列表"
          readback={() => {
            setOffset(0)
            result.reload()
          }}
        />
      )}
      {!result.current || result.loading ? (
        <FeedbackState kind="loading" title="正在加载评测集" />
      ) : result.error ? (
        <ReadError error={result.error} reload={result.reload} />
      ) : (
        result.data && (
          <>
            {result.data.items.length ? (
              <DataTable
                caption="评测集"
                columns={datasetColumns}
                items={result.data.items}
                rowKey={(item) => item.id}
              />
            ) : (
              <SurfaceCard>
                <FeedbackState
                  kind="empty"
                  title={offset ? '本页暂无评测集' : '暂无评测集'}
                />
              </SurfaceCard>
            )}
            {(result.data.total > pageSize || offset > 0) && (
              <Pagination
                label="评测集分页"
                total={result.data.total}
                offset={offset}
                limit={pageSize}
                onChange={setOffset}
              />
            )}
          </>
        )
      )}
    </section>
  )
}

function CasesTable({
  datasetId,
  versionId,
}: {
  datasetId: string
  versionId: string
}) {
  const [offset, setOffset] = useState(0)
  const load = useCallback(
    (signal: AbortSignal) =>
      listEvaluationCases(datasetId, versionId, offset, pageSize, signal),
    [datasetId, versionId, offset],
  )
  const result = useResource(String(offset), load, 0, false)

  if (!result.current || result.loading)
    return <FeedbackState kind="loading" title="正在加载题目" />
  if (result.error)
    return <ReadError error={result.error} reload={result.reload} />
  if (!result.data) return null

  return (
    <>
      <DataTable
        caption="评测题目"
        columns={caseColumns}
        items={result.data.items}
        rowKey={(item) => item.case_id}
      />
      {result.data.total > pageSize && (
        <Pagination
          label="评测题目分页"
          total={result.data.total}
          offset={offset}
          limit={pageSize}
          onChange={setOffset}
        />
      )}
    </>
  )
}

function DatasetDetail({
  id,
  versionId,
  onVersion,
  importFlow,
}: {
  id: string
  versionId: string | null
  onVersion: (id: string, versionId: string) => void
  importFlow: ImportFlow
}) {
  const [starting, setStarting] = useState(false)
  const libraries = useKnowledgeBases()
  const load = useCallback(
    async (signal: AbortSignal) => {
      const [datasets, versions] = await Promise.all([
        listEvaluationDatasets(0, 1, signal, id),
        listEvaluationVersions(id, signal),
      ])
      return { dataset: datasets.items[0], versions }
    },
    [id],
  )
  const result = useResource(id, load, 0, false)
  const dataset =
    result.current && !result.loading ? result.data?.dataset : undefined
  const versions = result.data?.versions ?? []
  const activeVersion = versions.find(
    (item) => item.id === (versionId ?? dataset?.latest_version.id),
  )
  const sourceName = libraries.items.find(
    (item) => item.id === activeVersion?.source_knowledge_base_id,
  )?.name

  return (
    <section className={styles.workspace} aria-label="评测集详情">
      <EvaluationTabs />
      <div>
        <ButtonLink to="/evaluation" variant="ghost">
          <ArrowLeft size={16} aria-hidden="true" /> 返回评测集
        </ButtonLink>
      </div>
      <PageHeader
        title={dataset?.name ?? '评测集'}
        actions={
          dataset && (
            <>
              <ButtonLink
                to={{
                  pathname: '/evaluation/runs',
                  search:
                    '?' + new URLSearchParams({ dataset_id: id }).toString(),
                }}
              >
                评测记录
              </ButtonLink>
              <Button onClick={result.reload}>
                <RefreshCw size={16} aria-hidden="true" /> 刷新
              </Button>
              <Button
                disabled={Boolean(importFlow.attempt)}
                onClick={() => importFlow.open(dataset, result.reload)}
              >
                <Upload size={16} aria-hidden="true" /> 导入新版本
              </Button>
              <Button
                variant="primary"
                disabled={!activeVersion}
                onClick={() => setStarting(true)}
              >
                <Play size={16} aria-hidden="true" /> 发起评测
              </Button>
            </>
          )
        }
      />
      {importFlow.attempt && (
        <ImportFeedback
          flow={importFlow}
          records={result}
          listLabel="版本列表"
          readback={result.reload}
        />
      )}
      {!result.current || result.loading ? (
        <FeedbackState kind="loading" title="正在加载评测集" />
      ) : result.error ? (
        <ReadError error={result.error} reload={result.reload} />
      ) : (
        dataset && (
          <>
            <div className={styles.toolbar}>
              <Select
                label="题集版本"
                value={activeVersion?.id ?? ''}
                options={[
                  ...(!activeVersion
                    ? [
                        {
                          value: '',
                          label: '请选择可查看的版本',
                          disabled: true,
                        },
                      ]
                    : []),
                  ...versions.map((item) => ({
                    value: item.id,
                    label:
                      '第 ' +
                      item.version_number +
                      ' 版 · ' +
                      formatCount(item.case_count) +
                      ' 道题',
                  })),
                ]}
                onChange={(event) => onVersion(id, event.target.value)}
              />
              {sourceName && (
                <p className={styles.source}>标注知识库 · {sourceName}</p>
              )}
            </div>
            {activeVersion ? (
              <CasesTable
                key={activeVersion.id}
                datasetId={id}
                versionId={activeVersion.id}
              />
            ) : (
              <FeedbackState kind="empty" title="当前版本不可访问" />
            )}
            {starting && activeVersion && (
              <RunDialog
                key={activeVersion.id}
                datasetId={id}
                versionId={activeVersion.id}
                sourceId={activeVersion.source_knowledge_base_id}
                onClose={() => setStarting(false)}
              />
            )}
          </>
        )
      )}
    </section>
  )
}

export function EvaluationPage() {
  const [params, setParams] = useSearchParams()
  const location = useLocation()
  const id = params.get('dataset')
  const [opening, setOpening] = useState<{
    location: Location
    url: string
    dataset?: EvaluationDataset
    refresh?: () => void
  } | null>(null)
  const dialog = opening?.location === location ? opening : null
  const [attempts, setAttempts] = useState(
    () => new Map<string | null, ImportAttempt>(),
  )
  const currentAttempts = useRef(attempts)

  function setAttempt(target: string | null, attempt: ImportAttempt | null) {
    const next = new Map(currentAttempts.current)
    if (attempt) next.set(target, attempt)
    else next.delete(target)
    currentAttempts.current = next
    setAttempts(next)
  }

  async function saveImport(file: File, source: string, name: string) {
    if (currentAttempts.current.has(id)) return null
    setAttempt(id, { status: 'saving', name })
    let uncertain: ImportAttempt | null = null
    try {
      if (id) {
        const version = await importEvaluationVersion(file, source, id)
        return { datasetId: id, versionId: version.id }
      }
      const dataset = await createEvaluationDataset(file, source, name)
      return { datasetId: dataset.id, versionId: dataset.latest_version.id }
    } catch (failure) {
      if (!isUncertainWrite(failure)) throw failure
      uncertain = { status: 'uncertain', name }
      return null
    } finally {
      setAttempt(id, uncertain)
    }
  }

  const importFlow: ImportFlow = {
    attempt: attempts.get(id),
    open: (dataset, refresh) => {
      if (!currentAttempts.current.has(id))
        setOpening({ location, url: window.location.href, dataset, refresh })
    },
    acknowledge: () => {
      if (currentAttempts.current.get(id)?.status === 'uncertain')
        setAttempt(id, null)
    },
  }

  function closeImport() {
    setOpening((current) => (current === dialog ? null : current))
  }

  function selectVersion(datasetId: string, versionId: string) {
    setParams({ dataset: datasetId, version: versionId })
  }

  return (
    <>
      {id ? (
        <DatasetDetail
          key={id}
          id={id}
          versionId={params.get('version')}
          onVersion={selectVersion}
          importFlow={importFlow}
        />
      ) : (
        <DatasetList importFlow={importFlow} />
      )}
      {dialog && (
        <DatasetImportDialog
          key={location.key}
          dataset={dialog.dataset}
          onClose={closeImport}
          onSave={saveImport}
          onSaved={(datasetId, versionId) => {
            closeImport()
            if (window.location.href !== dialog.url) return
            dialog.refresh?.()
            selectVersion(datasetId, versionId)
          }}
        />
      )}
    </>
  )
}
