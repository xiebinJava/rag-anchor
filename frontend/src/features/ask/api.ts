import { apiRequest } from '@/lib/api/client'
import type { components } from '@/lib/api/generated'

type Schemas = components['schemas']
export type AnswerResult = Schemas['ConsoleQueryData'] & { traceId?: string }
export type AnswerCitation = Schemas['Citation']

export async function askKnowledgeBase(
  knowledgeBaseId: string,
  question: string,
  signal: AbortSignal,
  documentIds: string[] = [],
) {
  let traceId: string | undefined
  const query = {
    knowledge_base_id: knowledgeBaseId,
    question,
    top_k: 5,
  } satisfies Schemas['QueryRequest']
  const scoped = documentIds.length > 0
  const answer = await apiRequest<AnswerResult>({
    path: scoped ? '/admin/query/scoped' : '/admin/query',
    auth: true,
    method: 'POST',
    onTraceId: (value) => {
      traceId = value
    },
    data: scoped
      ? ({
          ...query,
          document_ids: documentIds,
        } satisfies Schemas['ScopedConsoleQueryRequest'])
      : query,
    // Default retrieval and answer provider budgets can run consecutively.
    timeout: 75_000,
    signal,
  })
  return { ...answer, traceId }
}

export async function getCitationLocation(
  knowledgeBaseId: string,
  citation: AnswerCitation,
  signal: AbortSignal,
) {
  const library = encodeURIComponent(knowledgeBaseId)
  const document = encodeURIComponent(citation.document_id)
  const chunk = encodeURIComponent(citation.chunk_id)
  const location = await apiRequest<Schemas['CitationLocationData']>({
    path: `/admin/knowledge-bases/${library}/documents/${document}/chunks/${chunk}`,
    auth: true,
    signal,
  })
  if (
    location.knowledge_base_id !== knowledgeBaseId ||
    location.document_id !== citation.document_id ||
    location.chunk_id !== citation.chunk_id ||
    location.position !== citation.position ||
    !location.revision_id
  )
    throw new Error('引用位置与回答不一致')
  return location
}
