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

let freshnessGate = null
let createCount = 0
let releaseSuggest
const firstSuggestGate = new Promise((resolve) => { releaseSuggest = resolve })
let releaseCancelled
const cancelledGate = new Promise((resolve) => { releaseCancelled = resolve })
let releaseProvider
const providerGate = new Promise(resolve => { releaseProvider = resolve })

await installFixtures(page, {
  onRoute: async ({ route, pathname, fixtures }) => {
    if (pathname === '/api/config/schema' && freshnessGate) {
      await freshnessGate
      await route.fulfill(json(fixtures.schema))
      return true
    }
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
    if (pathname === '/api/ai/test') {
      await providerGate
      await route.fulfill(json({ ok: true, provider: 'example', model: 'slow' }))
      return true
    }
    if (pathname === '/api/ai/suggest') {
      if (route.request().postDataJSON().prompt === 'Stop this request') await cancelledGate
      else await firstSuggestGate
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
// Observe both live regions for the entire operation, including notices
// that expire while provider retries are still pending.
const history = await stack.evaluateHandle(root => {
  const texts = new Set()
  const capture = () => root.querySelectorAll('[aria-live] .tui-toast').forEach(el => texts.add(el.textContent))
  const observer = new MutationObserver(capture)
  observer.observe(root, { subtree: true, childList: true, characterData: true })
  return { texts, observer }
})
await page.getByTestId('wiz-next-btn').click()
const validation = assertive.locator('.tui-toast').filter({ hasText: 'Pipeline name is required' })
await validation.waitFor({ state: 'visible' })
await validation.getByRole('button', { name: 'Dismiss notification' }).click()
await validation.waitFor({ state: 'detached' })
check('observer captures even a dismissed assertive toast', await history.evaluate(({ texts }) =>
  [...texts].some(text => text.includes('Pipeline name is required'))))
await history.evaluate(({ texts }) => texts.clear())

const suggestStarted = page.waitForRequest((r) => new URL(r.url()).pathname === '/api/ai/suggest')
await page.fill('[data-testid="wiz-ai-prompt"]', 'Poll Kafka and push to OpenSearch')
await page.click('[data-testid="wiz-ai-gen-btn"]')
await suggestStarted
await page.clock.fastForward(480_000)
releaseSuggest()
await page.waitForSelector('[data-testid="wiz-step-5"]', { timeout: 10000 })

const reviewYaml = await page.locator('[data-testid="wiz-yaml-preview"]').inputValue()
const generated = polite.locator('.tui-toast').filter({ hasText: 'YAML generated — review and save' })
await generated.waitFor({ state: 'visible' })
const toastTexts = await history.evaluate(({ texts, observer }) => {
  observer.disconnect()
  return [...texts]
})
await history.dispose()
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

// Reset to a clean document. Outdated freshness must not win in either
// completion order, advance on a now-blank name, or undo Back.
for (const newer of ['review-first', 'freshness-first', 'blank-name', 'back']) {
  await page.goto('about:blank')
  await page.goto(`${BASE}/#/create`, { waitUntil: 'networkidle' })
  await page.locator('[data-testid="wiz-ai-gen-btn"]:not([disabled])').waitFor()
  await page.getByTestId('wiz-name').fill('race-test')
  await page.getByTestId('wiz-ai-prompt').fill('Generate independently')
  if (newer === 'back') {
    await page.getByTestId('wiz-next-btn').click()
    await page.getByTestId('wiz-step-2').waitFor()
  }
  let release
  freshnessGate = new Promise(r => { release = r })
  const started = page.waitForRequest(r => new URL(r.url()).pathname === '/api/config/schema')
  await page.getByTestId('wiz-next-btn').click()
  const held = await started
  const done = page.waitForResponse(response => response.request() === held)
  if (newer === 'blank-name') await page.getByTestId('wiz-name').fill('')
  else if (newer === 'back') await page.getByTestId('wiz-back-btn').click()
  else {
    let releaseAI
    const aiGate = new Promise(r => { releaseAI = r })
    await page.route('**/api/ai/suggest', async route => {
      await aiGate
      await route.fulfill(json({ yaml: AI_YAML, valid: true, issues: [] }))
    }, { times: 1 })
    const aiStarted = page.waitForRequest(r => new URL(r.url()).pathname === '/api/ai/suggest')
    await page.getByTestId('wiz-ai-gen-btn').click()
    await aiStarted
    if (newer === 'freshness-first') {
      release()
      await done
      await page.waitForTimeout(100)
      check('older freshness cannot advance while new generation waits', await page.getByTestId('wiz-step-1').isVisible())
    }
    releaseAI()
    await page.getByTestId('wiz-step-5').waitFor()
  }
  release()
  await done
  freshnessGate = null
  await page.waitForTimeout(100)
  check('newer intent retains ownership: ' + newer, await page.getByTestId(
    newer === 'back' || newer === 'blank-name' ? 'wiz-step-1' : 'wiz-step-5').isVisible())
}
await page.getByTestId('wiz-ai-prompt').fill('Continue with the verified YAML')
await page.getByTestId('wiz-ai-gen-btn').click()
await page.getByTestId('wiz-step-5').waitFor()

await page.getByTestId('wiz-dry-run-btn').click()
const passed = page.getByTestId('wiz-dryrun-result').filter({ hasText: 'Dry run passed' })
await passed.waitFor()
await page.getByTestId('wiz-yaml-preview').fill('malformed: [')
await passed.waitFor({ state: 'hidden' })
check('changing review YAML invalidates its dry-run result', true)
await page.getByTestId('wiz-yaml-preview').fill(AI_YAML)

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

// Stopping a wait leaves the editable wizard open; late responses must not
// overwrite the current step or show a success/error notification. Start a
// fresh document so the preceding save's still-rendering route cannot keep
// the existing wizard instance (and its review step) alive.
await page.goto('about:blank')
await page.goto(`${BASE}/#/create`, { waitUntil: 'networkidle' })
await page.locator('[data-testid="wiz-ai-gen-btn"]:not([disabled])').waitFor()
await page.getByTestId('wiz-name').fill('manual-pipeline')
await page.getByTestId('wiz-ai-prompt').fill('Stop this request')
const heldRequest = page.waitForRequest(r => new URL(r.url()).pathname === '/api/ai/suggest')
await page.getByTestId('wiz-ai-gen-btn').click()
const held = await heldRequest
const cancelled = page.waitForEvent('requestfailed', { predicate: request => request === held, timeout: 10000 })
check('manual Next is disabled while the generation owns the review step',
  await page.getByTestId('wiz-next-btn').isDisabled() && await page.getByTestId('wiz-ai-stop-btn').isVisible())
await page.getByTestId('wiz-ai-stop-btn').click()
await page.locator('[data-testid="wiz-ai-gen-btn"]:not([disabled])').waitFor()
await page.getByTestId('wiz-next-btn').click()
await page.getByTestId('wiz-step-2').waitFor()
releaseCancelled()
await cancelled
check('Stop waiting restores manual navigation without applying the late result',
  await page.getByTestId('wiz-step-2').isVisible() && !await page.getByTestId('wiz-step-5').count())

// The settings provider check may span SDK retries as well.
await page.goto(`${BASE}/#/settings`, { waitUntil: 'networkidle' })
await page.getByTestId('settings-tab-ai').click()
const providerStarted = page.waitForRequest(r => new URL(r.url()).pathname === '/api/ai/test')
await page.getByTestId('ai-test-btn').click()
await providerStarted
await page.clock.fastForward(240_000)
await page.getByRole('button', { name: 'Stop waiting' }).waitFor()
releaseProvider()
await page.getByTestId('ai-cfg-status').filter({ hasText: 'Connected · example / slow' }).waitFor()
check('provider test waits through retries', await page.getByTestId('ai-test-btn').isEnabled())

check('zero page errors', pageErrors.length === 0, JSON.stringify(pageErrors))
check('zero console errors', consoleErrors.length === 0, JSON.stringify(consoleErrors))

const ok = failureCount() === 0
console.log(ok ? 'ALL CHECKS PASSED' : 'CHECKS FAILED')
await browser.close()
process.exit(ok ? 0 : 1)
