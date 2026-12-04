import { test as base, expect } from '@playwright/test'

export const test = base.extend({})
test.afterEach(async ({ page }, info) => {
  if (info.status === info.expectedStatus || page.isClosed()) return
  // Screenshots contain synthetic data only; mask both password and username fields.
  await page.screenshot({
    path: info.outputPath('failure.png'),
    fullPage: true,
    mask: [page.locator('input[name="password"], input[name="username"]')],
  })
})
export { expect }
