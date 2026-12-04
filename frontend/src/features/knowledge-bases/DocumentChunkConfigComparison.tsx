import { useCallback, useEffect, useId, useRef, type MouseEvent } from 'react'
import {
  Button,
  DataTable,
  InlineNotice,
  StatusBadge,
  type TableColumn,
} from '@/components/ui'
import {
  getChunkConfig,
  type DocumentDetail,
  type ReparsedDocument,
  type Revision,
} from './api'
import { chunkConfigSizeFields } from './ChunkConfigFields'
import { DocumentReparseAction } from './DocumentReparseAction'
import { useKnowledgeBaseDetail } from './KnowledgeBaseDetailLayout'
import { useResource } from './useResource'
import styles from './KnowledgeBaseDetail.module.css'

const fields = [
  ...chunkConfigSizeFields,
  { key: 'strategy', label: '切分策略' },
  { key: 'token_counter', label: 'Token 计数规则' },
] as const

type Field = (typeof fields)[number]['key']
const unavailablePrecision = Symbol()
type Value = bigint | string | typeof unavailablePrecision | null

type ComparisonRow = {
  key: Field
  label: string
  saved: Value
  defaults: Value
  matchesDefault: boolean | null
}

function readValue(
  config: Record<string, unknown> | null | undefined,
  key: Field,
  exactSizes: Revision['exact_chunk_sizes'],
): Value {
  const value = config?.[key]
  if (key === 'strategy' || key === 'token_counter')
    return typeof value === 'string' && value.trim() ? value : null
  if (typeof value === 'number' && Number.isSafeInteger(value) && value > 0)
    return BigInt(value)
  if (typeof value === 'number' && value > Number.MAX_SAFE_INTEGER) {
    const exact = exactSizes?.[key]
    return typeof exact === 'string' && /^[1-9][0-9]*$/.test(exact)
      ? BigInt(exact)
      : unavailablePrecision
  }
  return null
}

function renderValue(key: Field, value: Value) {
  if (typeof value === 'bigint')
    return (
      <span className={`ui-number ${styles.breakWord}`}>
        {value.toLocaleString('zh-CN')} tokens
      </span>
    )
  if (key === 'strategy' && value === 'structure') return '按文档结构'
  if (value === unavailablePrecision) return '超出显示精度'
  return <span className={styles.breakWord}>{value ?? '—'}</span>
}

const columns: TableColumn<ComparisonRow>[] = [
  {
    key: 'parameter',
    label: '参数',
    render: (row) => (
      <div className={styles.actions}>
        <span>{row.label}</span>
        {row.matchesDefault === false && (
          <StatusBadge tone="info">有差异</StatusBadge>
        )}
      </div>
    ),
  },
  {
    key: 'snapshot',
    label: '所选版本',
    render: (row) => renderValue(row.key, row.saved),
  },
  {
    key: 'default',
    label: '知识库默认',
    render: (row) => renderValue(row.key, row.defaults),
  },
]

export function DocumentChunkConfigComparison({
  revision,
  reparse,
}: {
  revision: Revision
  reparse?: {
    documentId: string
    status: DocumentDetail['reparse_status']
    pendingConfigHash: string | undefined
    disabled: boolean
    onStaged: (candidate: ReparsedDocument) => void
  }
}) {
  const { kb, refreshVersion, refreshAll } = useKnowledgeBaseDetail()
  const load = useCallback(
    (signal: AbortSignal) => getChunkConfig(kb.id, signal),
    [kb.id],
  )
  const resource = useResource(`config:${kb.id}`, load, refreshVersion)
  const headingRef = useRef<HTMLHeadingElement>(null)
  const retryId = useId()
  const restoreRetryFocus = useRef(false)
  useEffect(() => {
    if (resource.loading || !restoreRetryFocus.current) return
    restoreRetryFocus.current = false
    if (resource.error && document.activeElement === headingRef.current)
      document.getElementById(retryId)?.focus()
  }, [resource.loading, resource.error, retryId])

  function retry(event: MouseEvent<HTMLButtonElement>) {
    if (document.activeElement === event.currentTarget) {
      restoreRetryFocus.current = true
      headingRef.current?.focus()
    }
    resource.reload()
  }

  const snapshot = revision.config_replayable
    ? revision.chunk_config_json
    : null
  const canCompare = !resource.loading && !resource.error
  const cachedDefaultsNotice = resource.data ? '表中显示上次读取的默认值。' : ''
  const rows = fields.map<ComparisonRow>(({ key, label }) => {
    const saved = readValue(snapshot, key, revision.exact_chunk_sizes)
    const defaults = readValue(
      resource.data?.chunk_config,
      key,
      resource.data?.exact_chunk_sizes,
    )
    const comparable =
      canCompare &&
      saved !== null &&
      defaults !== null &&
      saved !== unavailablePrecision &&
      defaults !== unavailablePrecision
    return {
      key,
      label,
      saved,
      defaults,
      matchesDefault: comparable ? saved === defaults : null,
    }
  })
  const identical = rows.every((row) => row.matchesDefault === true)

  return (
    <section className={styles.content}>
      <div className={styles.sectionHeading}>
        <h3 ref={headingRef} tabIndex={-1}>
          分片配置对照
        </h3>
        <div className={styles.actions}>
          {identical && <span className={styles.muted}>参数一致</span>}
          {reparse?.status === 'available' &&
            resource.data?.chunk_config_hash !== revision.chunk_config_hash && (
              <DocumentReparseAction
                documentId={reparse.documentId}
                revisionId={revision.id}
                configHash={resource.data?.chunk_config_hash}
                disabled={reparse.disabled || !canCompare}
                replacesPending={
                  reparse.pendingConfigHash !== undefined &&
                  reparse.pendingConfigHash !== resource.data?.chunk_config_hash
                }
                onStaged={reparse.onStaged}
                onRefresh={refreshAll}
              />
            )}
        </div>
      </div>
      {reparse?.status === 'source_unavailable' && (
        <p className={styles.muted}>
          活跃版本的原文无法核对，请重新上传原文件。
        </p>
      )}
      {reparse?.status === 'unsupported_format' && (
        <p className={styles.muted}>当前格式暂不支持重新解析。</p>
      )}
      {reparse?.status === 'source_too_large' && (
        <p className={styles.muted}>原文超过当前处理大小限制。</p>
      )}
      {!snapshot && (
        <p className={styles.muted}>
          {revision.chunk_config_json == null
            ? '历史配置不可回放，仅保留配置标识'
            : '该版本配置不可回放'}
        </p>
      )}
      {resource.error ? (
        <InlineNotice
          tone="danger"
          action={
            <Button id={retryId} onClick={retry}>
              重试
            </Button>
          }
        >
          知识库默认配置加载失败。
          {cachedDefaultsNotice}
        </InlineNotice>
      ) : resource.loading ? (
        <p className={styles.muted} role="status">
          正在读取知识库默认配置…
          {cachedDefaultsNotice}
        </p>
      ) : null}
      <DataTable
        caption="分片配置对照"
        columns={columns}
        items={rows}
        rowKey={(row) => row.key}
        loading={resource.loading}
      />
    </section>
  )
}
