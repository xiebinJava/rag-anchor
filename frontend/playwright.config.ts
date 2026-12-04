import { defineConfig, devices } from '@playwright/test'
import { resolve } from 'node:path'
import { readFileSync } from 'node:fs'
import { fileURLToPath } from 'node:url'

const origin = process.env.E2E_BASE_URL
const runId = process.env.E2E_RUN_ID
const privateDir = process.env.E2E_PRIVATE_DIR
if (
  !origin ||
  !runId ||
  !privateDir ||
  !/^rag-anchor-acceptance-[a-f0-9]{12,32}$/.test(runId)
)
  throw new Error('Use the owned management acceptance runner')
const parsed = new URL(origin)
if (
  parsed.protocol !== 'http:' ||
  parsed.hostname !== '127.0.0.1' ||
  !parsed.port
)
  throw new Error('Acceptance requires an owned loopback URL')

const suite = process.env.E2E_SUITE
if (!suite || !['contract', 'live', 'deployment'].includes(suite))
  throw new Error('Invalid runner suite')
const expected = resolve(
  fileURLToPath(new URL('..', import.meta.url)),
  '.artifacts',
  'management-acceptance',
  runId,
  'private',
)
if (resolve(privateDir) !== expected)
  throw new Error('Private artifact path is not owned')
const manifest = JSON.parse(
  readFileSync(resolve(privateDir, '../manifest.json'), 'utf8'),
) as {
  run_id?: string
  cleaned?: boolean
  suite?: string
  browser_phase?: string
  with_evaluation?: boolean
  with_pdf_ocr?: boolean
  endpoints?: { console?: { port?: number } }
}
if (
  manifest.run_id !== runId ||
  manifest.cleaned !== false ||
  !['all', suite].includes(manifest.suite || '') ||
  manifest.endpoints?.console?.port !== Number(parsed.port)
)
  throw new Error('Browser target does not match the active owned manifest')
if (
  suite === 'deployment' &&
  (manifest.suite !== suite ||
    ![
      'initial',
      'restart',
      'restore',
      ...(manifest.with_evaluation === true ? ['evaluation'] : []),
      ...(manifest.with_pdf_ocr === true ? ['pdf-ocr', 'pdf-ocr-reload'] : []),
    ].includes(process.env.E2E_DEPLOYMENT_PHASE || '') ||
    manifest.browser_phase !== process.env.E2E_DEPLOYMENT_PHASE)
)
  throw new Error('Deployment browser phase does not match the owned manifest')

export default defineConfig({
  testDir: './e2e',
  fullyParallel: false,
  workers: 1,
  retries: 0,
  forbidOnly: true,
  timeout: 90_000,
  expect: { timeout: 10_000 },
  reporter: [['line'], ['json']],
  outputDir: resolve(privateDir, 'browser-results', suite),
  use: {
    ...devices['Desktop Chrome'],
    baseURL: origin,
    viewport: { width: 1440, height: 900 },
    trace: 'off',
    video: 'off',
    screenshot: 'off',
    serviceWorkers: 'block',
  },
  projects: [
    {
      name: 'contract',
      testMatch: /.*\.spec\.ts$/,
      testIgnore: /.*\.(?:live|deployment)\.spec\.ts$/,
    },
    { name: 'live', testMatch: /.*\.live\.spec\.ts$/ },
    { name: 'deployment', testMatch: /.*\.deployment\.spec\.ts$/ },
  ],
})
