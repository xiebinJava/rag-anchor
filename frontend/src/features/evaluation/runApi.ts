import { apiRequest } from '@/lib/api/client'
import type { components, paths } from '@/lib/api/generated'
import type { EvaluationPageData } from './api'

type Schemas = components['schemas']
export type RunInput = Schemas['EvaluationInput']
export type RunSubmission = Schemas['EvaluationSubmission']
export type RunPreflight = Schemas['EvaluationPreflight']
export type RunData = Schemas['EvaluationRunData']
export type RunCase =
  | Schemas['AvailableEvaluationCase']
  | Schemas['RestrictedEvaluationCase']

const base = '/admin/evaluation'
const runs = base + '/runs'
export function preflightRun(data: RunInput, signal: AbortSignal) {
  return apiRequest<RunPreflight>({
    method: 'POST',
    path: base + '/preflight',
    auth: true,
    signal,
    data,
  })
}
export function submitRun(data: RunSubmission) {
  return apiRequest<Schemas['EvaluationRunReceipt']>({
    method: 'POST',
    path: runs,
    auth: true,
    data,
  })
}
export function submitScoring(id: string, previousJobId?: string) {
  return apiRequest<Schemas['ScoringReceipt']>({
    method: 'POST',
    path: runs + '/' + encodeURIComponent(id) + '/scoring',
    auth: true,
    data: previousJobId ? { previous_job_id: previousJobId } : {},
  })
}

export function readRun(id: string, signal: AbortSignal) {
  return apiRequest<RunData>({
    path: runs + '/' + encodeURIComponent(id),
    auth: true,
    signal,
  })
}
export function readRunCases(
  id: string,
  offset: number,
  limit: number,
  signal: AbortSignal,
) {
  return apiRequest<Schemas['EvaluationCasesPage']>({
    path: runs + '/' + encodeURIComponent(id) + '/cases',
    auth: true,
    params: { offset, limit },
    signal,
  })
}
export function cancelRun(jobId: string) {
  return apiRequest({
    path: '/admin/jobs/' + encodeURIComponent(jobId) + '/cancel',
    method: 'POST',
    auth: true,
  })
}

export type RunListFilter = NonNullable<
  paths['/api/v1/admin/evaluation/runs']['get']['parameters']['query']
>

export function listRuns(params: RunListFilter, signal: AbortSignal) {
  return apiRequest<EvaluationPageData<RunData>>({
    path: runs,
    auth: true,
    params,
    signal,
  })
}

export function readRunEvidence(
  id: string,
  caseId: string,
  chunkId: string,
  signal: AbortSignal,
) {
  return apiRequest<Schemas['EvaluationEvidence']>({
    path: runs + '/' + encodeURIComponent(id) + '/evidence',
    auth: true,
    params: { case_id: caseId, chunk_id: chunkId },
    signal,
  })
}

export type Comparison = Schemas['EvaluationComparison']
export type ComparisonCase = Schemas['ComparedCase']
export type Rate = Schemas['RateMetric']

export function compareEvaluations(
  baseline: string,
  candidate: string,
  signal: AbortSignal,
) {
  return apiRequest<Comparison>({
    path: base + '/compare',
    auth: true,
    params: { baseline_run_id: baseline, candidate_run_id: candidate },
    signal,
  })
}
