import { ApiError, type ApiValidationIssue } from '@/lib/api/client'

export function validationMessage(issue: ApiValidationIssue) {
  const message = issue.msg.replace(/^value error,\s*/i, '')
  if (/not valid utf-8/i.test(message))
    return '文件不是有效的 UTF-8 文本，请转换编码后重新上传。'
  if (/binary NUL bytes/i.test(message))
    return '文件包含二进制内容，请上传纯文本或 Markdown 文件。'
  if (/looks like a PDF/i.test(message))
    return '文件内容是 PDF，请先转换为 Markdown 或纯文本。'
  const size = /upload exceeds max size of (\d+) bytes/i.exec(message)
  if (size) {
    const bytes = Number(size[1])
    const unit = bytes >= 1024 * 1024 ? 'MB' : 'KB'
    const value = bytes / (unit === 'MB' ? 1024 * 1024 : 1024)
    return `文件超过服务端限制（${value.toLocaleString('zh-CN', { maximumFractionDigits: 1 })} ${unit}），请缩小文件后重试。`
  }
  if (/unsupported document type/i.test(message))
    return '文件类型不受支持，请上传 Markdown 或 TXT 文件。'
  if (issue.type === 'missing') return '请填写此项。'
  if (['int_parsing', 'int_type'].includes(issue.type)) return '请输入整数。'
  if (issue.type === 'greater_than') return '请输入大于 0 的数值。'
  if (issue.type === 'string_too_long') return '内容长度超过服务端允许范围。'
  return message
}

export function validationFieldErrors(error: unknown) {
  const fields: Record<string, string> = {}
  if (error instanceof ApiError)
    for (const issue of error.validationIssues) {
      const field = issue.loc.at(-1)
      if (field && field !== 'body') fields[field] = validationMessage(issue)
    }
  return fields
}

export function errorMessage(error: unknown) {
  if (!(error instanceof ApiError)) return '请求失败，请稍后重试。'
  if (error.validationIssues.length)
    return [...new Set(error.validationIssues.map(validationMessage))].join(' ')
  if (error.message.startsWith('knowledge base is not active'))
    return '知识库已停用，当前写操作不可用。'
  if (error.message === 'reparse candidate is no longer available')
    return '该候选版本已不可用，请返回文档确认最新版本。'
  if (error.message === 'document has no publishable revision')
    return '该文档暂无可用于解析的分片，请查看文档版本。'
  if (error.message === 'document revision changed')
    return '文档版本已变更，请刷新列表后重新选择。'
  if (error.message === 'document is retired')
    return '该文档已停用或软删除，无法启动解析。'
  return error.message
}

export function isUncertainWrite(error: unknown) {
  return (
    !(error instanceof ApiError) ||
    error.status === undefined ||
    error.status === 408 ||
    error.status >= 500
  )
}

export function previewFailure(error: unknown) {
  if (!(error instanceof ApiError)) return null
  if (error.message.startsWith('knowledge base is not active'))
    return 'library_inactive'
  if (error.message.startsWith('knowledge base not found'))
    return 'library_missing'
  if (error.message === 'preview expired') return 'expired'
  if (error.message === 'preview already consumed') return 'consumed'
  if (error.message.includes('hash mismatch')) return 'changed'
  if (error.status === 404 || error.status === 409) return 'unavailable'
  return null
}

export function previewFailureMessage(
  failure: ReturnType<typeof previewFailure>,
) {
  switch (failure) {
    case 'library_inactive':
      return '知识库已停用，无法提交此预览。'
    case 'library_missing':
      return '知识库已不存在，无法提交此预览。'
    case 'expired':
      return '预览已过期，请重新生成预览。'
    case 'consumed':
      return '该预览已经入库，请先到文档列表查看结果。'
    case 'changed':
      return '预览内容或配置已变更，请重新生成预览后再提交。'
    case 'unavailable':
      return '此预览暂不可用，请重新生成预览。'
    default:
      return ''
  }
}
