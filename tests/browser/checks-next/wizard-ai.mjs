// Wave 2 Wizard AI-assist check (tram/ui-next):
// - AI Generate jumps directly to Step 5 with zero Step 1-4 validation toasts
// - Info toast "YAML generated — review and save" fires
// - Continue in Editor hands AI YAML over intact to CM6
// - Save Pipeline navigates to #/pipelines/<createdName>
import { chromium } from '../lib/playwright.mjs'
import { installFixtures, json } from '../lib/stub.mjs'
import { check, failureCount } from '../lib/check.mjs'

const BASE = process.env.TRAM_BROWSER_BASE || 'http://127.0.0.1:8899/ui-next'

const AI_YAML = [
  'name: ai-generated-pipe',
  'description: "produced by AI assist"',
  'schedule:',
  '  type: interval',
  '  interval_seconds: 300',
  'source:',
  '  type: kafka',
  '  brokers:',
  '    - localhost:9092',
  '  topic: ai-topic',
  'sinks:',
  '  - type: opensearch',
  '    hosts:',
  '      - localhost:9200',
].join('\n')

const browser = await chromium.launch({ headless: true, args: ['--no-sandbox', '--disable-dev-shm-usage'] })
const page = await browser.newPage({ viewport: { width: 1280, height: 800 } })
await page.clock.install()
const pageErrors = []
const consoleErrors = []
page.on('pageerror', (e) => pageErrors.push(String(e)))
page.on('console', (m) => {
  if (m.type() === 'error') consoleErrors.push(m.text())
})

let createCount = 0
let releaseSuggest
const firstSuggestGate = new Promise((resolve) => { releaseSuggest = resolve })

await installFixtures(page, {
  onRoute: async ({ route, pathname, fixtures }) => {
    if (pathname === '/api/ai/status') {
      await route.fulfill(
        json({
          enabled: true,
          provider: 'anthropic',
          model: 'claude-haiku-4-5-20251001',
          schema_version: fixtures.schema.schema_version,
        }),
      )
      return true
    }
    if (pathname === '/api/ai/suggest') {
      await firstSuggestGate
      await route.fulfill(json({ yaml: AI_YAML, valid: true, issues: [] }))
      return true
    }
    if (pathname === '/api/pipelines' && route.request().method() === 'POST') {
      createCount += 1
      await route.fulfill(
        json({
          name: 'server-ai-generated-pipe',
          status: 'stopped',
          schedule_type: 'interval',
          interval_seconds: 300,
          source: { type: 'kafka' },
          sinks: [{ type: 'opensearch' }],
        }),
      )
      return true
    }
    return false
  },
})

// 1. AI generate on Step 1 jumps straight to Step 5 with zero validation toasts
await page.goto(`${BASE}/#/create`, { waitUntil: 'networkidle', timeout: 15000 })
await page.waitForSelector('[data-testid="wiz-ai-gen-btn"]:not([disabled])', { timeout: 10000 })
// Positive control: a real validation toast reaches the assertive region.
const stack = page.getByTestId('toast-stack')
const polite = stack.locator('[aria-live="polite"]')
const assertive = stack.locator('[aria-live="assertive"]')
await page.getByTestId('wiz-next-btn').click()
const validation = assertive.locator('.tui-toast').filter({ hasText: 'Pipeline name is required' })
await validation.waitFor({ state: 'visible' })
await validation.getByRole('button', { name: 'Dismiss notification' }).click()
await validation.waitFor({ state: 'detached' })

const suggestStarted = page.waitForRequest((r) => new URL(r.url()).pathname === '/api/ai/suggest')
await page.fill('[data-testid="wiz-ai-prompt"]', 'Poll Kafka and push to OpenSearch')
await page.click('[data-testid="wiz-ai-gen-btn"]')
await suggestStarted
await page.clock.fastForward(16_000)
releaseSuggest()
await page.waitForSelector('[data-testid="wiz-step-5"]', { timeout: 10000 })

const reviewYaml = await page.locator('[data-testid="wiz-yaml-preview"]').inputValue()
const generated = polite.locator('.tui-toast').filter({ hasText: 'YAML generated — review and save' })
await generated.waitFor({ state: 'visible' })
const toastTexts = await stack.locator('[aria-live] .tui-toast:visible').allTextContents()
check('AI generate jumps directly to Step 5 with AI YAML', reviewYaml.trim() === AI_YAML)
check(
  'zero Step 1-4 validation toasts fired',
  toastTexts.length > 0 && !toastTexts.some(
    (t) =>
      t.includes('Select a source type') ||
      t.includes('Add at least one sink') ||
      t.includes('Pipeline name is required') ||
      t.includes('Required field') ||
      t.includes('Name must be alphanumeric') ||
      t.includes('Enter a cron expression'),
  ),
  JSON.stringify(toastTexts),
)
check(
  'info toast "YAML generated — review and save" shown',
  toastTexts.some((t) => t.includes('YAML generated — review and save')),
  JSON.stringify(toastTexts),
)

// 2. Continue in Editor hands AI YAML intact to CM6
await page.click('[data-testid="wiz-open-editor-btn"]')
await page.waitForSelector('[data-testid="editor-cm"] .cm-content', { timeout: 10000 })
const cmText = await page.evaluate(() =>
  Array.from(document.querySelectorAll('[data-testid="editor-cm"] .cm-line'))
    .map((l) => l.textContent || '')
    .join('\n'),
)
check('Continue in Editor preserves AI YAML in CM6', cmText.includes('ai-generated-pipe') && cmText.includes('ai-topic'), cmText.slice(0, 120))

// 3. Save Pipeline after AI assist navigates to #/pipelines/server-ai-generated-pipe
await page.goto(`${BASE}/#/create`, { waitUntil: 'networkidle', timeout: 15000 })
await page.waitForSelector('[data-testid="wiz-ai-gen-btn"]:not([disabled])', { timeout: 10000 })
await page.fill('[data-testid="wiz-ai-prompt"]', 'Ingest telemetry to OpenSearch')
await page.click('[data-testid="wiz-ai-gen-btn"]')
await page.waitForSelector('[data-testid="wiz-step-5"]', { timeout: 10000 })
await page.click('[data-testid="wiz-save-btn"]')
await page.waitForFunction(() => window.location.hash.includes('#/pipelines/server-ai-generated-pipe'), { timeout: 10000 })
check('Save Pipeline POSTs and navigates to created pipeline detail route', createCount === 1, `createCount=${createCount}`)

check('zero page errors', pageErrors.length === 0, JSON.stringify(pageErrors))
check('zero console errors', consoleErrors.length === 0, JSON.stringify(consoleErrors))

const ok = failureCount() === 0
console.log(ok ? 'ALL CHECKS PASSED' : 'CHECKS FAILED')
await browser.close()
process.exit(ok ? 0 : 1)
