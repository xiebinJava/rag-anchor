import { StatusBadge } from '@/components/ui'
const revisionLabels: Record<
  string,
  { label: string; tone: 'success' | 'warning' | 'danger' | 'neutral' | 'info' }
> = {
  pending: { label: '待处理', tone: 'warning' },
  ready: { label: '待建立索引', tone: 'info' },
  active: { label: '已生效', tone: 'success' },
  failed: { label: '失败', tone: 'danger' },
  inactive: { label: '已停用', tone: 'neutral' },
  purged: { label: '已软删除', tone: 'neutral' },
  soft_deleted: { label: '已软删除', tone: 'neutral' },
  building: { label: '构建中', tone: 'warning' },
  superseded: { label: '历史版本', tone: 'neutral' },
  running: { label: '执行中', tone: 'info' },
  succeeded: { label: '成功', tone: 'success' },
  cancelled: { label: '已取消', tone: 'neutral' },
}
export function DomainStatus({ status }: { status: string | null }) {
  const value = status
    ? revisionLabels[status]
    : { label: '无活跃版本', tone: 'neutral' as const }
  return (
    <StatusBadge tone={value?.tone ?? 'neutral'}>
      {value?.label ?? status ?? '未知'}
    </StatusBadge>
  )
}
export function formatDate(value: string | null | undefined) {
  if (!value) return '—'
  const date = new Date(value)
  return Number.isNaN(date.valueOf())
    ? '—'
    : date.toLocaleString('zh-CN', { hour12: false })
}
export function formatCount(value: number | null | undefined) {
  return typeof value === 'number' ? value.toLocaleString('zh-CN') : '—'
}
export function jobLabel(kind: string) {
  return (
    (
      {
        reindex_knowledge_base: '重建知识库索引',
        reindex_document: '重建知识库索引',
        publish_document_index: '单篇文档解析',
        sync_knowledge_base: '知识源同步',
        sync_cloud_documents: '飞书知识源同步',
        parse_document_import: '解析导入文档',
        recheck_cloud_documents: '复查云文档权限',
        evaluate_dataset: '质量评测',
        score_evaluation: 'RAGAS 评分',
      } as Record<string, string>
    )[kind] ?? '后台任务'
  )
}
export function sourceLabel(type: string) {
  return (
    (
      {
        upload: '上传文件',
        local: '本地导入',
        wiki: 'Wiki',
        cloud_docs: '云文档',
      } as Record<string, string>
    )[type] ?? '外部知识源'
  )
}
export function safeHttpUrl(value: string) {
  try {
    const url = new URL(value)
    return ['https:', 'http:'].includes(url.protocol) ? url.href : null
  } catch {
    return null
  }
}
export function formatSourceLocation(value: unknown): string | null {
  if (typeof value !== 'object' || value === null || !('kind' in value))
    return null
  if (
    value.kind === 'cloud_docs' &&
    'block_ids' in value &&
    Array.isArray(value.block_ids) &&
    value.block_ids.length > 0
  ) {
    return `云文档正文 · ${value.block_ids.length} 个内容块`
  }
  if (
    value.kind === 'pdf' &&
    'page_start' in value &&
    'page_end' in value &&
    typeof value.page_start === 'number' &&
    typeof value.page_end === 'number'
  ) {
    return value.page_start === value.page_end
      ? `第 ${value.page_start} 页`
      : `第 ${value.page_start}–${value.page_end} 页`
  }
  if (
    value.kind === 'xlsx' &&
    'sheet' in value &&
    'range' in value &&
    typeof value.sheet === 'string' &&
    typeof value.range === 'string'
  ) {
    const header =
      'header_range' in value && typeof value.header_range === 'string'
        ? `（表头 ${value.header_range}）`
        : ''
    return `${value.sheet} · ${value.range}${header}`
  }
  if (
    value.kind === 'docx' &&
    'ordinal' in value &&
    typeof value.ordinal === 'number'
  ) {
    if ('section_kind' in value && value.section_kind === 'table') {
      const row =
        'row_start' in value && typeof value.row_start === 'number'
          ? ` · 第 ${value.row_start} 行`
          : ''
      return `正文第 ${value.ordinal} 项 · 表格${row}`
    }
    return `第 ${value.ordinal} 段`
  }
  return null
}
