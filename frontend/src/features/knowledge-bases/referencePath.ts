import type { components } from '@/lib/api/generated'
import { REVISION_CHUNK_PAGE_SIZE } from './api'
import { parsePageOffset } from './pagination'

type DocumentReference = Pick<
  components['schemas']['CitationLocationData'],
  'document_id' | 'revision_id' | 'chunk_id' | 'position'
>

export function referencePath(base: string, reference: DocumentReference) {
  const offset = parsePageOffset(
    String(reference.position),
    REVISION_CHUNK_PAGE_SIZE,
  )
  const params = new URLSearchParams({
    revision: reference.revision_id,
    chunk: reference.chunk_id,
  })
  if (offset) params.set('offset', String(offset))
  return `${base}/documents/${encodeURIComponent(reference.document_id)}?${params}`
}
