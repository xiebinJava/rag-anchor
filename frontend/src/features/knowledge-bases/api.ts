import type { components } from '@/lib/api/generated'
import { apiRequest, fetchPdfAttachment } from '@/lib/api/client'
export type KnowledgeBase = components['schemas']['KnowledgeBaseData']
export type CreateKnowledgeBase =
  components['schemas']['CreateKnowledgeBaseRequest']

export function listKnowledgeBases(signal?: AbortSignal) {
  return apiRequest<KnowledgeBase[]>({
    path: '/admin/knowledge-bases',
    auth: true,
    signal,
  })
}
export function getKnowledgeBase(id: string, signal?: AbortSignal) {
  return apiRequest<KnowledgeBase>({
    path: `/admin/knowledge-bases/${encodeURIComponent(id)}`,
    auth: true,
    signal,
  })
}
export function createKnowledgeBase(
  data: CreateKnowledgeBase,
  signal?: AbortSignal,
) {
  return apiRequest<KnowledgeBase>({
    path: '/admin/knowledge-bases',
    auth: true,
    method: 'POST',
    data,
    signal,
  })
}
export function deactivateKnowledgeBase(id: string, signal?: AbortSignal) {
  return apiRequest<KnowledgeBase>({
    path: `/admin/knowledge-bases/${encodeURIComponent(id)}/deactivate`,
    auth: true,
    method: 'POST',
    signal,
  })
}

export type DocumentItem = components['schemas']['DocumentData']
export type DocumentDetail = components['schemas']['DocumentDetailData']
export type Revision = components['schemas']['RevisionData']
export type ReparseDocumentInput =
  components['schemas']['ReparseDocumentRequest']
export type ReparsedDocument = components['schemas']['ReparsedDocumentData']
export type Chunk = components['schemas']['ChunkData']
export type RetrievalInspection = components['schemas']['RetrievalInspectData']
type RetrievalInspectionInput = Omit<
  components['schemas']['RetrievalInspectRequest'],
  'knowledge_base_id'
> & { knowledge_base_id: string }

export function inspectRetrieval(
  data: RetrievalInspectionInput,
  signal: AbortSignal,
) {
  return apiRequest<RetrievalInspection>({
    path: '/admin/retrieval/inspect',
    method: 'POST',
    data,
    signal,
    auth: true,
  })
}

export type Preview = components['schemas']['PreviewData']
export type UploadedDocument = components['schemas']['UploadedDocumentData']
export type Job = components['schemas']['JobData']
export type ChunkConfig = components['schemas']['ChunkConfigData']
export type ChunkConfigInput = components['schemas']['UpdateChunkConfigRequest']

export async function listDocuments(
  id: string,
  params: {
    query?: string
    status?: string
    include_soft_deleted: boolean
    tag?: string
    published_only?: boolean
    offset: number
    limit: number
  },
  signal?: AbortSignal,
) {
  const page = await apiRequest<components['schemas']['DocumentListData']>({
    path: `/admin/knowledge-bases/${encodeURIComponent(id)}/documents`,
    params,
    signal,
    auth: true,
  })
  const appliedTag = page.applied_tag
  if (
    params.tag &&
    (page.requested_tag !== params.tag ||
      !appliedTag ||
      page.items.some((item) => !item.tags?.includes(appliedTag)) ||
      new Set(page.items.map(({ id }) => id)).size !== page.items.length)
  ) {
    // Reject an unfiltered response or results from a different tag request.
    throw new Error('document_tag_filter_unavailable')
  }
  return page
}
export function getDocument(id: string, signal?: AbortSignal) {
  return apiRequest<DocumentDetail>({
    path: `/admin/documents/${encodeURIComponent(id)}`,
    signal,
    auth: true,
  })
}
export function updateDocumentTags(
  id: string,
  data: components['schemas']['UpdateDocumentTagsRequest'],
) {
  return apiRequest<DocumentItem>({
    path: `/admin/documents/${encodeURIComponent(id)}/tags`,
    method: 'PUT',
    auth: true,
    data,
  })
}
export function downloadRevisionPdf(
  id: string,
  revisionId: string,
  signal: AbortSignal,
) {
  const params = new URLSearchParams({ revision_id: revisionId })
  return fetchPdfAttachment(
    `/admin/documents/${encodeURIComponent(id)}/searchable-pdf?${params}`,
    signal,
  )
}
export function reparseDocument(
  id: string,
  data: ReparseDocumentInput,
  signal: AbortSignal,
) {
  return apiRequest<ReparsedDocument>({
    path: `/admin/documents/${encodeURIComponent(id)}/reparse`,
    method: 'POST',
    data,
    signal,
    auth: true,
  })
}
export function withdrawDocumentReparse(
  documentId: string,
  reparseId: string,
  signal: AbortSignal,
) {
  return apiRequest<components['schemas']['WithdrawnReparseData']>({
    path: `/admin/documents/${encodeURIComponent(documentId)}/reparse/${encodeURIComponent(reparseId)}/withdraw`,
    method: 'POST',
    signal,
    auth: true,
  })
}
export function deactivateDocument(id: string, signal: AbortSignal) {
  return apiRequest<DocumentItem>({
    path: `/admin/documents/${encodeURIComponent(id)}/deactivate`,
    method: 'POST',
    signal,
    auth: true,
  })
}
export function publishDocumentIndex(
  id: string,
  revisionId: string | null,
  signal: AbortSignal,
) {
  return apiRequest<Job>({
    path: `/admin/documents/${encodeURIComponent(id)}/publish-index`,
    method: 'POST',
    data: revisionId ? { revision_id: revisionId } : undefined,
    signal,
    auth: true,
  })
}
export type DocumentIndexTarget = components['schemas']['DocumentIndexTarget']
export type DocumentIndexSubmission =
  components['schemas']['DocumentIndexSubmissionData']
export type DocumentIndexJob = components['schemas']['DocumentIndexJobData']

export async function publishDocumentIndexes(
  id: string,
  targets: DocumentIndexTarget[],
  signal: AbortSignal,
) {
  const data = await apiRequest<
    components['schemas']['DocumentIndexSubmissionsData']
  >({
    path: `/admin/knowledge-bases/${encodeURIComponent(id)}/documents/publish-index`,
    method: 'POST',
    data: { targets },
    signal,
    auth: true,
  })
  if (
    data.items.length !== targets.length ||
    data.items.some(
      (item, i) =>
        item.document_id !== targets[i].document_id ||
        item.revision_id !== targets[i].revision_id ||
        Boolean(item.job_id) === Boolean(item.error),
    )
  )
    throw new Error('Invalid batch publication receipt')
  return data.items
}

export async function listDocumentIndexJobs(
  id: string,
  jobIds: string[],
  signal: AbortSignal,
) {
  const params = new URLSearchParams()
  jobIds.forEach((jobId) => params.append('job_id', jobId))
  const data = await apiRequest<components['schemas']['DocumentIndexJobsData']>(
    {
      path: `/admin/knowledge-bases/${encodeURIComponent(id)}/document-index-jobs`,
      params,
      signal,
      auth: true,
    },
  )
  const byId = new Map(data.items.map((item) => [item.job.id, item]))
  if (
    byId.size !== data.items.length ||
    data.items.some(
      ({ job }) =>
        job.knowledge_base_id !== id ||
        job.kind !== 'publish_document_index' ||
        !jobIds.includes(job.id),
    )
  )
    throw new Error('Invalid batch job scope')
  return jobIds.flatMap((jobId) => {
    const item = byId.get(jobId)
    return item ? [item] : []
  })
}

export function cancelJob(id: string, signal?: AbortSignal) {
  return apiRequest<Job>({
    path: `/admin/jobs/${encodeURIComponent(id)}/cancel`,
    method: 'POST',
    signal,
    auth: true,
  })
}

export function softDeleteDocument(id: string, signal: AbortSignal) {
  return apiRequest<DocumentItem>({
    path: `/admin/documents/${encodeURIComponent(id)}`,
    method: 'DELETE',
    signal,
    auth: true,
  })
}
export const REVISION_CHUNK_PAGE_SIZE = 10
export function getChunks(id: string, offset: number, signal?: AbortSignal) {
  return apiRequest<components['schemas']['RevisionChunksData']>({
    path: `/admin/revisions/${encodeURIComponent(id)}/chunks`,
    params: { offset, limit: REVISION_CHUNK_PAGE_SIZE },
    signal,
    auth: true,
  })
}
export function getChunkConfig(id: string, signal?: AbortSignal) {
  return apiRequest<ChunkConfig>({
    path: `/admin/knowledge-bases/${encodeURIComponent(id)}/chunk-config`,
    signal,
    auth: true,
  })
}
export function saveChunkConfig(
  id: string,
  data: ChunkConfigInput,
  signal?: AbortSignal,
) {
  return apiRequest<ChunkConfig>({
    path: `/admin/knowledge-bases/${encodeURIComponent(id)}/chunk-config`,
    method: 'PUT',
    data,
    signal,
    auth: true,
  })
}
export function listIndexes(id: string, offset: number, signal?: AbortSignal) {
  return apiRequest<components['schemas']['IndexVersionListData']>({
    path: `/admin/knowledge-bases/${encodeURIComponent(id)}/index-versions`,
    params: { offset, limit: 20 },
    signal,
    auth: true,
  })
}
export function reindexKnowledgeBase(
  id: string,
  signal: AbortSignal,
  reparseId: string | null,
) {
  return apiRequest<Job>({
    path: `/admin/knowledge-bases/${encodeURIComponent(id)}/reindex`,
    method: 'POST',
    data: reparseId === null ? undefined : { reparse_id: reparseId },
    signal,
    auth: true,
  })
}
export function listJobs(
  id: string,
  status: string,
  offset: number,
  signal?: AbortSignal,
) {
  return apiRequest<components['schemas']['JobListData']>({
    path: '/admin/jobs',
    params: {
      knowledge_base_id: id,
      status: status || undefined,
      offset,
      limit: 20,
    },
    signal,
    auth: true,
  })
}
export function getJob(id: string, signal?: AbortSignal) {
  return apiRequest<Job>({
    path: `/admin/jobs/${encodeURIComponent(id)}`,
    signal,
    auth: true,
  })
}
export function createPreview(id: string, file: File, signal?: AbortSignal) {
  const data = new FormData()
  data.set('knowledge_base_id', id)
  data.set('file', file)
  return apiRequest<Preview>({
    path: '/admin/document-previews',
    method: 'POST',
    data,
    signal,
    auth: true,
  })
}
export function updatePreviewConfig(
  id: string,
  data: components['schemas']['UpdatePreviewConfigRequest'],
  signal?: AbortSignal,
) {
  return apiRequest<Preview>({
    path: `/admin/document-previews/${encodeURIComponent(id)}`,
    method: 'PATCH',
    data,
    signal,
    auth: true,
  })
}
export function commitPreview(
  preview: Preview,
  title: string,
  signal?: AbortSignal,
) {
  return apiRequest<UploadedDocument>({
    path: `/admin/document-previews/${encodeURIComponent(preview.preview_id)}/commit`,
    method: 'POST',
    data: {
      content_hash: preview.content_hash,
      chunk_config_hash: preview.chunk_config_hash,
      title,
    },
    signal,
    auth: true,
  })
}
export function deletePreview(id: string) {
  return apiRequest<components['schemas']['PreviewDeletedData']>({
    path: `/admin/document-previews/${encodeURIComponent(id)}`,
    method: 'DELETE',
    auth: true,
  })
}

const imports = '/admin/document-imports'
export type DocumentImportStatus = components['schemas']['ImportStatusData']

export function getImportCapabilities(
  knowledgeBaseId: string,
  signal?: AbortSignal,
) {
  return apiRequest<components['schemas']['ImportCapabilitiesData']>({
    path: imports + '/capabilities',
    params: { knowledge_base_id: knowledgeBaseId },
    auth: true,
    signal,
  })
}

export function createFileImport(
  knowledgeBaseId: string,
  requestKey: string,
  file: File,
  signal?: AbortSignal,
) {
  const data = new FormData()
  data.set('knowledge_base_id', knowledgeBaseId)
  data.set('request_key', requestKey)
  data.set('file', file)
  return apiRequest<components['schemas']['ImportAcceptedData']>({
    path: imports + '/file',
    method: 'POST',
    data,
    auth: true,
    signal,
  })
}

function replacementImportsPath(knowledgeBaseId: string, documentId: string) {
  const kb = encodeURIComponent(knowledgeBaseId)
  const id = encodeURIComponent(documentId)
  return (
    '/admin/knowledge-bases/' + kb + '/documents/' + id + '/replacement-imports'
  )
}

export function findReplacementImport(
  document: DocumentItem,
  requestKey: string,
  signal: AbortSignal,
) {
  return apiRequest<components['schemas']['ImportAcceptedData']>({
    path: replacementImportsPath(document.knowledge_base_id, document.id),
    params: { request_key: requestKey },
    auth: true,
    signal,
  })
}

export function createReplacementImport(
  document: DocumentItem,
  requestKey: string,
  file: File,
  signal: AbortSignal,
) {
  if (!document.active_revision_id)
    throw new Error('A replacement requires a published revision')
  const data = new FormData()
  data.set('request_key', requestKey)
  data.set('file', file)
  data.set('expected_active_revision_id', document.active_revision_id)
  if (document.ready_revision_id)
    data.set('expected_ready_revision_id', document.ready_revision_id)
  return apiRequest<components['schemas']['ImportAcceptedData']>({
    path: replacementImportsPath(document.knowledge_base_id, document.id),
    method: 'POST',
    data,
    auth: true,
    signal,
  })
}

export function createLinkImport(
  input: components['schemas']['CreateLinkImportRequest'],
  signal?: AbortSignal,
) {
  return apiRequest<components['schemas']['ImportAcceptedData']>({
    path: imports + '/link',
    method: 'POST',
    data: input,
    auth: true,
    signal,
  })
}

export function getImportStatus(importId: string, signal?: AbortSignal) {
  return apiRequest<DocumentImportStatus>({
    path: imports + '/' + encodeURIComponent(importId),
    auth: true,
    signal,
  })
}

export function downloadImportPdf(importId: string, signal: AbortSignal) {
  return fetchPdfAttachment(
    imports + '/' + encodeURIComponent(importId) + '/searchable-pdf',
    signal,
  )
}

export function getImportChunks(
  importId: string,
  offset: number,
  signal?: AbortSignal,
) {
  return apiRequest<components['schemas']['ImportChunksData']>({
    path: imports + '/' + encodeURIComponent(importId) + '/chunks',
    params: { offset, limit: 10 },
    auth: true,
    signal,
  })
}

export function commitDocumentImport(
  importId: string,
  fingerprint: string,
  signal?: AbortSignal,
) {
  return apiRequest<components['schemas']['ImportReceipt']>({
    path: imports + '/' + encodeURIComponent(importId) + '/commit',
    method: 'POST',
    data: { preview_fingerprint: fingerprint },
    auth: true,
    signal,
  })
}

export function cancelDocumentImport(importId: string, signal?: AbortSignal) {
  return apiRequest<components['schemas']['CancelImportData']>({
    path: imports + '/' + encodeURIComponent(importId) + '/cancel',
    method: 'POST',
    auth: true,
    signal,
  })
}
