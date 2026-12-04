import type { DocumentIndexSubmission, Job } from './api'

export const documentPageSize = 20
export const activeJobStatuses = new Set(['pending', 'running'])
export const terminalJobStatuses = new Set(['succeeded', 'failed', 'cancelled'])

export function jobErrorMessage(job: Job) {
  if (job.error_message === 'IndexVersionChangedError')
    return activeJobStatuses.has(job.status)
      ? '索引已被其他任务更新，系统将使用最新索引重试。'
      : '同库索引持续更新，当前任务已用完重试次数。请重新提交。'
  if (job.error_message === 'DocumentIndexRequiresRebuild')
    return '已有向量缺失，或模型来源与当前配置无法匹配。请到索引记录执行「全部重新解析」。'
  if (
    job.kind === 'publish_document_index' &&
    job.error_message === 'StaleIndexSnapshotError'
  )
    return '文档或索引状态已变更，请返回文档列表刷新后再试。'
  if (job.error_message === 'EmbeddingProviderError')
    return '向量生成失败，请检查模型连接后重试。'
  return job.error_message
}

export const indexRejectionMessage: Record<
  NonNullable<DocumentIndexSubmission['error']>,
  string
> = {
  document_not_found: '文档已不可用，请刷新列表。',
  document_retired: '文档已停用或软删除。',
  no_publishable_revision: '文档没有可发布的分片。',
  revision_changed: '文档版本已更新，请刷新列表后重新选择。',
}

export function batchJobSearch(ids: string[]) {
  const params = new URLSearchParams()
  ids.forEach((id) => params.append('batch_job', id))
  return params
}
