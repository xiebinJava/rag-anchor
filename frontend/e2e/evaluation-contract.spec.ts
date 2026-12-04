import type { Route } from '@playwright/test'
import { fileURLToPath } from 'node:url'
import { test as mockTest, expect, KB, NOW, reply } from './helpers/mockApi'
import type { components } from '../src/lib/api/generated'

const sheet = fileURLToPath(
  new URL('./fixtures-data/evaluation-cases.xlsx', import.meta.url),
)

type Schemas = components['schemas']
const datasetsPath = '/api/v1/admin/evaluation/datasets'
const sampleVersion: Schemas['EvaluationVersionData'] = {
  id: 'version-1',
  dataset_id: 'dataset-a',
  version_number: 1,
  source_knowledge_base_id: KB.id,
  content_digest: 'synthetic-evaluation-v1',
  case_count: 1,
  created_at: NOW,
}
const sampleDataset: Schemas['EvaluationDatasetData'] = {
  id: sampleVersion.dataset_id,
  name: 'Synthetic import readback',
  created_at: NOW,
  latest_version: sampleVersion,
}
const previewCase: Schemas['DatasetCasePreview'] = {
  case_id: 'N01',
  source_row: 2,
  user_input: 'What is the weekend duty number?',
  reference: null,
  expected_document: null,
  evidence_anchor: null,
  expected_no_answer: true,
  additional_evidence: [],
  equivalent_anchors: [],
  status: 'available',
}

mockTest(
  'Evaluation UI verifies records after an accepted import loses its response',
  async ({ api, page }) => {
    const items: Schemas['EvaluationDatasetData'][] = []
    let failReadback = true
    api.on('GET', datasetsPath, (route) => {
      if (items.length && failReadback) {
        failReadback = false
        return reply(route, null, 503)
      }
      return reply(route, { items, total: items.length, offset: 0, limit: 20 })
    })
    api.on('POST', datasetsPath + '/validate', (route) =>
      reply(route, { case_count: 1, cases: [previewCase] }),
    )
    api.on('POST', datasetsPath, async (route) => {
      items.push(sampleDataset)
      await route.abort('failed')
    })
    await api.login('/console/evaluation')
    const importButton = page.getByRole('button', { name: '导入评测集' })
    const dialog = page.getByRole('dialog', { name: '导入评测集' })
    await importButton.click()
    await dialog.getByLabel('评测集名称').fill(sampleDataset.name)
    await dialog.getByLabel('标注知识库').selectOption(KB.id)
    await dialog.getByLabel('评测文件').setInputFiles(sheet)
    await dialog.getByRole('button', { name: '校验表格' }).click()
    await expect(dialog.getByText('校验通过，共 1 道题')).toBeVisible()
    await dialog.getByRole('button', { name: '确认导入' }).click()

    await expect(page.getByRole('alert')).toContainText('导入结果未确认')
    await expect(dialog).toBeHidden()
    await expect(importButton).toBeDisabled()
    const acknowledge = page.getByRole('button', {
      name: '已核对，允许重新导入',
    })
    await expect(acknowledge).toHaveCount(0)
    const refresh = page.getByRole('button', { name: '刷新评测集列表' })
    await refresh.click()
    await expect(
      page.getByRole('heading', { name: '评测集未能加载' }),
    ).toBeVisible()
    await expect(importButton).toBeDisabled()
    await expect(acknowledge).toHaveCount(0)
    await refresh.click()
    await expect(
      page.getByRole('link', { name: sampleDataset.name }),
    ).toBeVisible()
    await expect(importButton).toBeDisabled()
    await acknowledge.click()
    await importButton.click()
    await expect(dialog.getByLabel('评测文件')).toHaveValue('')
    await expect(
      dialog.getByRole('button', { name: '校验表格' }),
    ).toBeDisabled()
    expect(items).toHaveLength(1)
  },
)

mockTest(
  'Evaluation UI cancels an obsolete preview and keeps Back navigation after a save',
  async ({ api, page }) => {
    const second = { ...sampleVersion, id: 'version-2', version_number: 2 }
    const third = { ...sampleVersion, id: 'version-3', version_number: 3 }
    const versionsPath = datasetsPath + '/' + sampleDataset.id + '/versions'
    const versions = [second, sampleVersion]
    api.on('GET', datasetsPath, (route) =>
      reply(route, { items: [sampleDataset], total: 1, offset: 0, limit: 1 }),
    )
    api.on('GET', versionsPath, (route) =>
      reply(route, {
        items: versions,
        total: versions.length,
        offset: 0,
        limit: 100,
      }),
    )
    for (const version of [sampleVersion, second, third]) {
      api.on('GET', versionsPath + '/' + version.id + '/cases', (route) =>
        reply(route, { items: [previewCase], total: 1, offset: 0, limit: 20 }),
      )
    }

    await api.login('/console/evaluation?dataset=dataset-a&version=version-1')
    const selected = page.getByLabel('题集版本')
    const importButton = page.getByRole('button', { name: '导入新版本' })
    const dialog = page.getByRole('dialog', { name: '导入新版本' })
    const validate = dialog.getByRole('button', { name: '校验表格' })
    const previewPath = datasetsPath + '/validate'
    api.on('POST', previewPath, async () => {
      // Hold the preview at the HTTP boundary until the browser cancels it.
    })
    const previewStarted = page.waitForRequest(
      (request) => new URL(request.url()).pathname === previewPath,
    )
    const previewCancelled = page.waitForEvent(
      'requestfailed',
      (request) => new URL(request.url()).pathname === previewPath,
    )
    await selected.selectOption(second.id)
    await importButton.click()
    await dialog.getByLabel('评测文件').setInputFiles(sheet)
    await validate.click()
    await previewStarted
    await page.goBack()
    await expect(dialog).toBeHidden()
    expect((await previewCancelled).failure()?.errorText).toContain(
      'ERR_ABORTED',
    )
    await expect(selected).toHaveValue(sampleVersion.id)

    api.on('POST', previewPath, (route) =>
      reply(route, { case_count: 1, cases: [previewCase] }),
    )
    const submitted = new Promise<Route>((resolve) => {
      api.on('POST', versionsPath, async (route) => resolve(route))
    })
    await selected.selectOption(second.id)
    await importButton.click()
    await dialog.getByLabel('评测文件').setInputFiles(sheet)
    await validate.click()
    await expect(dialog.getByText('校验通过，共 1 道题')).toBeVisible()
    await dialog.getByRole('button', { name: '确认导入' }).click()
    const write = await submitted
    await page.goBack()
    await expect(dialog).toBeHidden()
    await expect(importButton).toBeDisabled()

    versions.unshift(third)
    await reply(write, third, 201)
    await expect(importButton).toBeEnabled()
    await expect(page).toHaveURL(/version=version-1$/)
    await expect(selected).toHaveValue(sampleVersion.id)
  },
)

mockTest(
  'Evaluation UI clamps a stale records offset and retains filters',
  async ({ api, page }) => {
    const runsPath = '/api/v1/admin/evaluation/runs'
    api.on('GET', runsPath, (route) => {
      const offset = Number(
        new URL(route.request().url()).searchParams.get('offset'),
      )
      const run = {
        run_id: 'run-at-last-page',
        dataset_name: sampleDataset.name,
        dataset_version_number: 1,
        knowledge_base_name: KB.name,
        completed_count: 1,
        case_count: 1,
        execution_error_count: 0,
        status: 'succeeded',
        created_at: NOW,
      }
      return reply(route, {
        items: offset === 20 ? [run] : [],
        total: 21,
        offset,
        limit: 20,
      })
    })

    await api.login(
      '/console/evaluation/runs?status=succeeded&dataset_id=dataset-a&knowledge_base_id=42&offset=999',
    )
    await expect(page).toHaveURL(
      (url) =>
        url.searchParams.get('offset') === '20' &&
        url.searchParams.get('status') === 'succeeded' &&
        url.searchParams.get('dataset_id') === sampleDataset.id &&
        url.searchParams.get('knowledge_base_id') === KB.id,
    )
    await expect(
      page.getByRole('link', { name: sampleDataset.name }),
    ).toBeVisible()
    await expect(
      page.getByRole('navigation', { name: '评测记录分页' }),
    ).toContainText('21–21')
    await expect(page.getByText('暂无符合条件的评测')).toHaveCount(0)
    expect(
      api.requests
        .filter(({ path }) => path === runsPath)
        .map(({ params }) => params.get('offset')),
    ).toEqual(['980', '20'])
  },
)

mockTest(
  'Evaluation UI restores comparison selectors with browser history',
  async ({ api, page }) => {
    const runs = [
      {
        run_id: 'run-a',
        dataset_name: 'Synthetic baseline',
        knowledge_base_name: 'Baseline library',
        created_at: NOW,
      },
      {
        run_id: 'run-b',
        dataset_name: 'Synthetic candidate',
        knowledge_base_name: 'Candidate library',
        created_at: NOW,
      },
    ]
    api.on('GET', '/api/v1/admin/evaluation/runs', (route) =>
      reply(route, { items: runs, total: 2, offset: 0, limit: 100 }),
    )
    const scores = {
      faithfulness: {
        baseline: { mean: 0.5, scored: 1, applicable: 1 },
        candidate: { mean: 0.75, scored: 1, applicable: 1 },
        delta: null,
        reason: 'scoring_configuration_changed',
      },
    }
    api.on('GET', '/api/v1/admin/evaluation/compare', (route) => {
      const params = new URL(route.request().url()).searchParams
      return reply(route, {
        kind: 'observation',
        reasons: [],
        baseline: runs.find(
          (run) => run.run_id === params.get('baseline_run_id'),
        ),
        candidate: runs.find(
          (run) => run.run_id === params.get('candidate_run_id'),
        ),
        documents: [],
        cases: [],
        metrics: {},
        scoring_metrics: scores,
      })
    })
    const comparison = '/console/evaluation/compare'
    await api.login(
      comparison + '?baseline_run_id=run-a&candidate_run_id=run-b',
    )
    const scoreRow = page
      .getByRole('table', { name: 'RAGAS 指标对比' })
      .getByRole('row', { name: /忠实度/ })
    await expect(scoreRow).toContainText('0.500')
    await expect(scoreRow).toContainText('0.750')
    await expect(scoreRow).toContainText('评分配置不同')
    const baseline = page.getByLabel('基线 A')
    const candidate = page.getByLabel('候选 B')
    await baseline.selectOption('run-b')
    await candidate.selectOption('run-a')
    await page.getByRole('button', { name: '查看对比' }).click()
    await expect(page).toHaveURL(
      /baseline_run_id=run-b&candidate_run_id=run-a$/,
    )
    await page.goBack()
    await expect(page).toHaveURL(
      /baseline_run_id=run-a&candidate_run_id=run-b$/,
    )
    await expect(baseline).toHaveValue('run-a')
    await expect(candidate).toHaveValue('run-b')
  },
)

mockTest(
  'RAGAS scoring keeps progress through a temporary error and clears revoked results',
  async ({ api, page }) => {
    const path = '/api/v1/admin/evaluation/runs/run-a'
    const zero = {
      numerator: 0,
      denominator: 0,
      applicable: 0,
      value: null,
      coverage: null,
    }
    const emptyLatency = { p50_ms: null, p95_ms: null, samples: 0 }
    let phase = 'idle'
    let count = 0
    api.on('POST', path + '/scoring', (route) => {
      expect(route.request().postDataJSON()).toEqual(
        count ? { previous_job_id: 'score-1' } : {},
      )
      count += 1
      phase = 'pending'
      return reply(route, { job_id: 'score-' + count }, 202)
    })
    api.on('GET', path + '/cases', (route) => {
      if (phase === 'temporary_failure') return reply(route, null, 503)
      if (phase === 'revoked')
        return reply(route, { reason: 'source_access_revoked' }, 403)
      const ready = phase === 'done'
      const partial = phase === 'partial'
      const available = ready || partial
      const empty = { mean: null, scored: 0, applicable: 1 }
      const faithfulness = available
        ? { mean: 0, scored: 1, applicable: 1 }
        : empty
      const correctness = ready
        ? { mean: 0.75, scored: 1, applicable: 1 }
        : empty
      return reply(route, {
        items: [
          {
            case_id: 'Q1',
            status: 'available',
            user_input: 'How long are records kept?',
            reference: '14 days',
            retrieval_status: 'succeeded',
            generation_status: 'succeeded',
            hits: [],
            answer: '14 days',
            citation_chunk_ids: [],
            scoring: available
              ? {
                  faithfulness: { value: 0 },
                  answer_correctness: ready
                    ? { value: 0.75 }
                    : { value: null, reason: 'scoring_error' },
                }
              : null,
          },
        ],
        total: 1,
        offset: 0,
        limit: 20,
        run: {
          run_id: 'run-a',
          dataset_name: sampleDataset.name,
          knowledge_base_name: KB.name,
          dataset_version_number: 1,
          status: 'succeeded',
          case_count: 1,
          completed_count: 1,
          execution_error_count: 0,
          created_at: NOW,
          scoring_enabled: true,
          scoring_action: phase === 'idle' ? 'start' : partial ? 'retry' : null,
          scoring:
            phase === 'idle'
              ? null
              : {
                  job_id: 'score-' + count,
                  status: phase === 'pending' ? 'pending' : 'succeeded',
                  configuration: {
                    judge_model: 'synthetic-judge',
                    judge_version: 'v1',
                    ragas_version: '0.4.3',
                  },
                  metrics: { faithfulness, answer_correctness: correctness },
                },
          metrics: {
            document_hit: zero,
            evidence_hit: zero,
            citation_valid: zero,
            no_answer_correct: zero,
            retrieval_latency: emptyLatency,
            answer_latency: emptyLatency,
          },
        },
      })
    })

    await api.login('/console/evaluation/runs/run-a')
    await page.getByRole('button', { name: '开始评分' }).click()
    await expect(page.getByText('正在等待评分 Worker')).toBeVisible()
    phase = 'temporary_failure'
    const scoring = page.getByRole('region', { name: 'RAGAS 评分' })
    await expect(
      page.getByText('暂时无法刷新，已保留上次确认的进度。', {
        exact: true,
      }),
    ).toBeVisible()
    await expect(scoring.getByText('正在等待评分 Worker')).toBeVisible()
    phase = 'partial'
    await expect(scoring.getByText('synthetic-judge')).toBeVisible()
    await expect(scoring.getByRole('row', { name: /忠实度/ })).toContainText(
      '0.000',
    )
    await expect(page.getByRole('row', { name: /Q1/ })).toContainText(
      '评分调用失败',
    )
    await page.getByRole('button', { name: '重试评分' }).click()
    await expect(page.getByText('正在等待评分 Worker')).toBeVisible()
    phase = 'done'
    await expect(
      scoring.getByRole('row', { name: /答案正确性/ }),
    ).toContainText('0.750')
    await expect(
      scoring.getByRole('row', { name: /答案正确性/ }),
    ).toContainText('1/1')
    expect(count).toBe(2)
    phase = 'revoked'
    await page.getByRole('button', { name: '刷新', exact: true }).click()
    await expect(
      page.getByText('当前无法访问评测来源', { exact: true }),
    ).toBeVisible()
    await expect(scoring).toHaveCount(0)
    await expect(page.getByRole('row', { name: /Q1/ })).toHaveCount(0)
  },
)

mockTest(
  'Evaluation details show partial multi-document evidence and its original chunk',
  async ({ api, page }) => {
    const path = '/api/v1/admin/evaluation/runs/run-multi'
    const missed = {
      numerator: 0,
      denominator: 1,
      applicable: 1,
      value: 0,
      coverage: 1,
    }
    const latency = { p50_ms: 10, p95_ms: 10, samples: 1 }
    api.on('GET', path + '/cases', (route) =>
      reply(route, {
        items: [
          {
            case_id: 'Q1',
            status: 'available',
            user_input: 'Who archives the report and when?',
            reference: 'Archive operator after seven days',
            retrieval_status: 'succeeded',
            generation_status: 'succeeded',
            expected_no_answer: false,
            evidence_rank: null,
            retrieval_query_count: 3,
            required_evidence: [
              {
                expected_document: 'Retention handbook',
                evidence_anchor: 'Keep reports seven days',
                equivalent_anchors: ['Reports expire after one week'],
                matched_anchor: 'Reports expire after one week',
                rank: 1,
                chunk_id: 'chunk-a',
                cited: true,
              },
              {
                expected_document: 'Archive guide',
                candidate_rank: 8,
                evidence_anchor: 'Archive operator signs the log',
                rank: null,
                chunk_id: null,
                cited: false,
              },
            ],
            hits: [
              {
                chunk_id: 'chunk-a',
                document_id: 'doc-a',
                revision_id: 'rev-a',
                rank: 1,
                score: 1,
              },
            ],
            answer: 'After seven days',
            citation_chunk_ids: ['chunk-a'],
          },
        ],
        total: 1,
        offset: 0,
        limit: 20,
        run: {
          run_id: 'run-multi',
          retrieval_strategy: 'subqueries-v1',
          dataset_name: sampleDataset.name,
          knowledge_base_name: KB.name,
          dataset_version_number: 1,
          status: 'succeeded',
          case_count: 1,
          completed_count: 1,
          execution_error_count: 0,
          created_at: NOW,
          metrics: {
            document_hit: missed,
            evidence_hit: missed,
            citation_valid: { ...missed, numerator: 1, value: 1 },
            citation_evidence_hit: missed,
            no_answer_correct: missed,
            retrieval_latency: latency,
            answer_latency: latency,
          },
        },
      }),
    )
    api.on('GET', path + '/evidence', (route) =>
      reply(route, {
        case_id: 'Q1',
        chunk_id: 'chunk-a',
        document_id: 'doc-a',
        revision_id: 'rev-a',
        title: 'Retention handbook',
        position: 0,
        rank: 1,
        cited: true,
        content: 'Original chunk. Reports expire after one week.',
      }),
    )
    await api.login('/console/evaluation/runs/run-multi')
    const row = page.getByRole('row', { name: /Q1/ })
    await expect(row).toContainText('命中 1 / 2 条必需证据')
    await expect(row).toContainText('Archive guide')
    await expect(row).toContainText('原问题 + 2 个子问题')
    await expect(row).toContainText('候选第 8 名，未进入最终结果 · 未引用')
    await expect(
      page.getByRole('row', { name: /必需证据引用覆盖率/ }),
    ).toContainText('0% · 0/1')
    await expect(row).toContainText(
      '命中等价原文 · Reports expire after one week',
    )
    await row.getByRole('link', { name: '查看引用原文', exact: true }).click()
    await expect(page.getByRole('dialog', { name: '分片原文' })).toContainText(
      'Original chunk. Reports expire after one week.',
    )
  },
)
