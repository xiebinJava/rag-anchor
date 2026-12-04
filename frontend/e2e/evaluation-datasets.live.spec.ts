import { fileURLToPath } from 'node:url'
import { randomUUID } from 'node:crypto'
import { test, expect } from './helpers/fixtures'
import { login } from './helpers/liveApi'

const sheet = fileURLToPath(
  new URL('./fixtures-data/evaluation-cases.xlsx', import.meta.url),
)

test('imports an Excel evaluation dataset and hides retired annotations', async ({
  page,
}) => {
  const api = await login(page)
  const library = await api.create()
  const source = await api.prepareDocument(library.id)
  await api.rebuildIndex(library.id)
  await page.getByRole('link', { name: '质量评测', exact: true }).click()

  const template = page.waitForEvent('download')
  await page.getByRole('button', { name: '下载模板' }).click()
  expect((await template).suggestedFilename()).toBe('evaluation-dataset.csv')

  const name = 'Acceptance evaluation ' + randomUUID()
  await page.getByRole('button', { name: '导入评测集' }).click()
  const dialog = page.getByRole('dialog', { name: '导入评测集' })
  await dialog.getByLabel('评测集名称').fill(name)
  await dialog.getByLabel('标注知识库').selectOption(library.id)
  await dialog.getByLabel('评测文件').setInputFiles(sheet)
  await dialog.getByRole('button', { name: '校验表格' }).click()
  await expect(dialog.getByText('校验通过，共 2 道题')).toBeVisible()
  await dialog.getByRole('button', { name: '确认导入' }).click()

  await expect(page.getByRole('heading', { name, exact: true })).toBeVisible()
  await expect(
    page.getByText('ORBITAL_ACCEPTANCE', { exact: true }),
  ).toBeVisible()
  await page.reload()
  await expect(
    page.getByText('ORBITAL_ACCEPTANCE', { exact: true }),
  ).toBeVisible()

  await api.request(
    'POST',
    '/api/v1/admin/documents/' + source.document_id + '/deactivate',
  )
  await page.getByRole('button', { name: '刷新', exact: true }).click()
  await expect(page.getByText('标注来源不可用', { exact: true })).toBeVisible()
  await expect(
    page.getByText('ORBITAL_ACCEPTANCE', { exact: true }),
  ).toHaveCount(0)
  await expect(page.getByText('What is the weekend duty number?')).toBeVisible()

  await api.request(
    'POST',
    '/api/v1/admin/knowledge-bases/' + library.id + '/deactivate',
  )
  await page.getByRole('button', { name: '刷新', exact: true }).click()
  await expect(page.getByText('当前无法访问标注知识库')).toBeVisible()
  await expect(page.getByText('What is the weekend duty number?')).toHaveCount(
    0,
  )
})
