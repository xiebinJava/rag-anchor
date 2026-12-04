import { test, expect, reply, KB, NOW } from './helpers/mockApi'
import type { components } from '../src/lib/api/generated'

type Schemas = components['schemas']
const feedback = '/api/v1/admin/query-feedback'
const drafts = '/api/v1/admin/evaluation/case-drafts'
const question = '有没有正式的周末值班电话？'
const receipt = 'browser-test-receipt'
const datasetId = 'test-dataset'
const baseId = 'test-base-version'

test('D04 records answer feedback, reloads an annotation draft and publishes a version', async ({
  page,
  api,
}) => {
  let record: Schemas['FeedbackData'] | undefined
  let draft: Schemas['DraftData'] | undefined
  api.on('GET', '/api/v1/admin/knowledge-bases', (route) =>
    reply(route, [{ ...KB, active_index_version_id: 'test-index' }]),
  )
  api.on('POST', '/api/v1/admin/query', (route) =>
    reply(route, {
      answer: null,
      no_answer: true,
      citations: [],
      feedback_receipt: receipt,
    }),
  )
  api.on('GET', feedback, (route) =>
    reply(route, {
      items: record ? [record] : [],
      total: record ? 1 : 0,
      offset: 0,
      limit: 20,
    }),
  )
  api.on('PUT', feedback + '/acceptance-trace', (route) => {
    const body = route.request().postDataJSON() as Schemas['FeedbackSubmission']
    expect(body).toMatchObject({
      receipt,
      question,
      answer: null,
      no_answer: true,
      rating: 'issue',
      categories: ['false_refusal'],
    })
    record = {
      id: 'feedback-id',
      trace_id: 'acceptance-trace',
      knowledge_base_id: KB.id,
      rating: 'issue',
      categories: ['false_refusal'],
      status: 'pending',
      review_revision: 1,
      created_at: NOW,
    }
    return reply(route, record)
  })
  api.on('GET', feedback + '/feedback-id', (route) =>
    reply(route, {
      ...record,
      question,
      answer: null,
      no_answer: true,
      note: '',
      index_id: 'test-index',
      draft_id: draft?.id,
      citations: [],
    }),
  )
  api.on('POST', feedback + '/feedback-id/review', (route) => {
    expect(route.request().postDataJSON()).toEqual({
      action: 'create_draft',
      expected_revision: 1,
    })
    if (!record) throw new Error('No feedback')
    record.status = 'draft'
    draft = {
      id: 'draft-id',
      question,
      feedback_id: record.id,
      revision: 1,
      expected_no_answer: null,
      reference: '',
      published_version_id: null,
      requires_reannotation: false,
    }
    return reply(route, draft)
  })
  api.on('GET', drafts + '/draft-id', (route) => reply(route, draft))
  api.on('PATCH', drafts + '/draft-id', (route) => {
    const body = route.request().postDataJSON() as Schemas['DraftPatch']
    expect(body).toMatchObject({
      expected_revision: 1,
      question,
      expected_no_answer: true,
    })
    if (!draft) throw new Error('No draft')
    draft = { ...draft, ...body, revision: 2 }
    return reply(route, draft)
  })
  api.on('GET', '/api/v1/admin/evaluation/datasets', (route) =>
    reply(route, {
      total: 1,
      items: [
        {
          id: datasetId,
          name: '本库回归',
          latest_version: {
            id: baseId,
            source_knowledge_base_id: KB.id,
            version_number: 1,
          },
        },
      ],
    }),
  )
  api.on('POST', drafts + '/draft-id/publish', (route) => {
    expect(route.request().postDataJSON()).toEqual({
      expected_draft_revision: 2,
      dataset_id: datasetId,
      base_version_id: baseId,
    })
    return reply(route, {
      version_id: 'version-two',
      case_id: 'fb_feedback-id',
    })
  })

  await api.login()
  await page.getByRole('link', { name: '知识问答', exact: true }).click()
  await page.getByLabel('知识库', { exact: true }).selectOption(KB.id)
  await page.getByLabel('你的问题', { exact: true }).fill(question)
  await page.getByRole('button', { name: '提问', exact: true }).click()
  await page.getByRole('button', { name: '报告问题' }).click()
  await page.getByRole('checkbox', { name: '有依据却未回答' }).check()
  await page.getByRole('button', { name: '提交反馈' }).click()
  await expect(page.getByText('已提交问题反馈')).toBeVisible()

  await page.goto('/console/evaluation/feedback')
  await page.getByRole('link', { name: '查看反馈' }).click()
  await page.getByRole('button', { name: '创建评测草稿' }).click()
  await expect(page.getByRole('heading', { name: '评测题草稿' })).toBeVisible()
  await page.getByLabel('预期结果').selectOption('true')
  await page.getByRole('button', { name: '保存草稿' }).click()
  await expect(
    page.getByRole('status').filter({ hasText: '草稿已保存' }),
  ).toBeVisible()
  await page.reload()
  await expect(page.getByLabel('预期结果')).toHaveValue('true')
  await page.getByLabel('目标评测集').selectOption(datasetId)
  await page.getByRole('button', { name: '发布新版本' }).click()
  await expect(page.getByText('已发布到新的评测集版本。')).toBeVisible()
})
