import { apiRequest } from '@/lib/api/client'
import type { components } from '@/lib/api/generated'

type Schemas = components['schemas']
export type EvaluationDataset = Schemas['EvaluationDatasetData']
export type EvaluationVersion = Schemas['EvaluationVersionData']
export type EvaluationPreview = Schemas['DatasetPreviewData']
export type EvaluationCase =
  | Schemas['DatasetCasePreview']
  | Schemas['RestrictedCaseData']
export type EvaluationPageData<T> = {
  items: T[]
  total: number
  limit: number
  offset: number
}

const datasets = '/admin/evaluation/datasets'
const versions = (id: string) =>
  datasets + '/' + encodeURIComponent(id) + '/versions'

export function listEvaluationDatasets(
  offset: number,
  limit: number,
  signal: AbortSignal,
  datasetId?: string,
) {
  return apiRequest<EvaluationPageData<EvaluationDataset>>({
    path: datasets,
    auth: true,
    params: { offset, limit, dataset_id: datasetId },
    signal,
  })
}

export async function listEvaluationVersions(id: string, signal: AbortSignal) {
  const items: EvaluationVersion[] = []
  while (true) {
    const page = await apiRequest<EvaluationPageData<EvaluationVersion>>({
      path: versions(id),
      auth: true,
      params: { offset: items.length, limit: 100 },
      signal,
    })
    items.push(...page.items)
    if (items.length >= page.total || page.items.length === 0) return items
  }
}

export function listEvaluationCases(
  datasetId: string,
  versionId: string,
  offset: number,
  limit: number,
  signal: AbortSignal,
) {
  return apiRequest<EvaluationPageData<EvaluationCase>>({
    path: versions(datasetId) + '/' + encodeURIComponent(versionId) + '/cases',
    auth: true,
    params: { offset, limit },
    signal,
  })
}

export function getEvaluationTemplate() {
  return apiRequest<Schemas['DatasetTemplateData']>({
    path: datasets + '/template',
    auth: true,
  })
}

function uploadData(file: File, source: string) {
  const data = new FormData()
  data.append('file', file)
  data.append('source_knowledge_base_id', source)
  return data
}

export function validateEvaluationUpload(
  file: File,
  source: string,
  signal: AbortSignal,
) {
  return apiRequest<EvaluationPreview>({
    path: datasets + '/validate',
    method: 'POST',
    auth: true,
    data: uploadData(file, source),
    signal,
  })
}

export function createEvaluationDataset(
  file: File,
  source: string,
  name: string,
) {
  const data = uploadData(file, source)
  data.append('name', name)
  return apiRequest<EvaluationDataset>({
    path: datasets,
    method: 'POST',
    auth: true,
    data,
  })
}

export function importEvaluationVersion(
  file: File,
  source: string,
  datasetId: string,
) {
  return apiRequest<EvaluationVersion>({
    path: versions(datasetId),
    method: 'POST',
    auth: true,
    data: uploadData(file, source),
  })
}
