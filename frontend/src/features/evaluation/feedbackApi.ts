import { ApiError, apiRequest } from '@/lib/api/client'
import type { components } from '@/lib/api/generated'

type Schemas = components['schemas']
export type Draft = Schemas['DraftData']
export type Feedback = Schemas['FeedbackData']
export type Submission = Schemas['FeedbackSubmission']
const endpoint = '/admin/query-feedback'
const path = (id: string) => `${endpoint}/${encodeURIComponent(id)}`
const draftPath = (id: string) =>
  `/admin/evaluation/case-drafts/${encodeURIComponent(id)}`

export const feedbackCategories = [
  ['incomplete', '回答不全'],
  ['incorrect', '回答有误'],
  ['bad_citation', '引用有误'],
  ['false_refusal', '有依据却未回答'],
  ['other', '其他'],
] as const

export function listFeedback(
  params: {
    trace_id?: string
    offset?: number
    limit?: number
    rating?: 'useful' | 'issue'
  },
  signal: AbortSignal,
) {
  return apiRequest<Schemas['FeedbackPage']>({
    path: endpoint,
    auth: true,
    params,
    signal,
  })
}

export function submitFeedback(
  trace: string,
  data: Submission,
  signal: AbortSignal,
) {
  return apiRequest<Feedback>({
    path: path(trace),
    method: 'PUT',
    auth: true,
    data,
    signal,
  })
}

export function getFeedback(id: string, signal: AbortSignal) {
  return apiRequest<Schemas['FeedbackDetail']>({
    path: path(id),
    auth: true,
    signal,
  })
}

export function reviewFeedback(
  id: string,
  data: Schemas['FeedbackReview'],
  signal: AbortSignal,
) {
  return apiRequest<Draft | null>({
    path: `${path(id)}/review`,
    method: 'POST',
    auth: true,
    data,
    signal,
  })
}

export function getFeedbackDraft(id: string, signal: AbortSignal) {
  return apiRequest<Draft>({ path: draftPath(id), auth: true, signal })
}

export function saveFeedbackDraft(
  id: string,
  data: Schemas['DraftPatch'],
  signal: AbortSignal,
) {
  return apiRequest<Draft>({
    path: draftPath(id),
    method: 'PATCH',
    auth: true,
    data,
    signal,
  })
}

export function publishFeedbackDraft(
  id: string,
  data: Schemas['PublishDraft'],
  signal: AbortSignal,
) {
  return apiRequest<Schemas['DraftPublication']>({
    path: `${draftPath(id)}/publish`,
    method: 'POST',
    auth: true,
    data,
    signal,
  })
}

export function feedbackFailure(error: unknown) {
  if (error instanceof ApiError) {
    if (error.validationIssues.length) return error.validationIssues[0].msg
    if (error.status === 403 || error.status === 404)
      return '来源或记录已不可访问。'
    if (error.status === 413) return '目标评测集已经达到容量上限。'
    if (error.status === 503) return '暂时无法验证来源权限，请稍后重试。'
    if (error.reason === 'evaluation_document_scope_unavailable')
      return '原提问范围内有文档已停用、删除或未发布。'
    if (error.reason === 'feedback_receipt_invalid')
      return '答卷凭据已过期，请重新提问。'
    if (error.reason === 'feedback_draft_duplicate_anchor')
      return '同一题中的原文依据重复，请调整后再发布。'
    if (error.reason === 'feedback_draft_incomplete')
      return '请补齐评测题标注后再发布。'
    if (error.status === 409) return '记录或基准版本已变化，请重新加载后核对。'
  }
  return '操作失败，请稍后重试。'
}
