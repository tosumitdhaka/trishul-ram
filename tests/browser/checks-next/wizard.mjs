// Wave 2 Wizard check (tram/ui-next):
// - 5-step progression, required vs advanced schema fields, secret password input
// - Inline required validation blocks advance and marks .is-invalid
// - Multi-sink support
// - forceQuote quoting (numeric/boolean strings quoted, integer unquoted)
// - Stale-schema banner disables Next/Save until Reload schema
// - #wizard alias redirect preserving ?return=
// - Schema poll timer cleanup on navigation (including mid-init leave)
// - Template pre-seed and sessionStorage['tram_wizard_prefill'] handoff to Editor
import { chromium } from '../lib/playwright.mjs'
import { installFixtures, json } from '../lib/stub.mjs'
import { check, failureCount } from '../lib/check.mjs'

const BASE = process.env.TRAM_BROWSER_BASE || 'http://127.0.0.1:8899/ui-next'

let rotate = false
let schemaFetches = 0
let holdSchema = false
let releaseSchema = null
let schemaGate = null
const makeGate = () => {
  schemaGate = new Promise((res) => {
    releaseSchema = res
  })
}

const browser = await chromium.launch({ headless: true, args: ['--no-sandbox', '--disable-dev-shm-usage'] })
const page = await browser.newPage({ viewport: { width: 1280, height: 800 } })
const pageErrors = []
const consoleErrors = []
page.on('pageerror', (e) => pageErrors.push(String(e)))
page.on('console', (m) => {
  if (m.type() === 'error') consoleErrors.push(m.text())
})

await page.addInitScript(() => {
  window.__TRAM_TEST_SCHEMA_POLL_MS__ = 2500
})

await installFixtures(page, {
  onRoute: async ({ route, pathname, fixtures }) => {
    if (pathname === '/api/__test/rotate') {
      rotate = true
      await route.fulfill(json({ ok: true }))
      return true
    }
    if (pathname === '/api/__test/unrotate') {
      rotate = false
      await route.fulfill(json({ ok: true }))
      return true
    }
    if (pathname === '/api/__test/hold-on') {
      holdSchema = true
      await route.fulfill(json({ ok: true }))
      return true
    }
    if (pathname === '/api/__test/release') {
      holdSchema = false
      if (releaseSchema) {
        const r = releaseSchema
        releaseSchema = null
        r()
      }
      await route.fulfill(json({ ok: true }))
      return true
    }
    if (pathname === '/api/config/schema') {
      schemaFetches += 1
      if (holdSchema) {
        if (!schemaGate) makeGate()
        await schemaGate
      }
      const version = rotate ? 'fff999eee888' : fixtures.schema.schema_version
      await route.fulfill(json({ ...fixtures.schema, schema_version: version }))
      return true
    }
    return false
  },
})

await page.goto(`${BASE}/#/create`, { waitUntil: 'networkidle', timeout: 15000 })
await page.waitForSelector('[data-testid="wiz-step-1"]', { timeout: 10000 })

const h1Count = await page.evaluate(() => document.querySelectorAll('h1').length)
const stepCount = await page.evaluate(() => document.querySelectorAll('[data-testid^="wiz-step-indicator-"]').length)
const aiNote = await page.locator('[data-testid="wiz-ai-unconfigured"]').isVisible()
check('wizard renders single h1 and 5 step indicators', h1Count === 1 && stepCount === 5, `h1=${h1Count} steps=${stepCount}`)
check('AI unconfigured notice shown when disabled', aiNote)

// Step 1: numeric pipeline name & description to verify forceQuote later
await page.fill('[data-testid="wiz-name"]', '123')
await page.fill('[data-testid="wiz-desc"]', '12345')
await page.click('[data-testid="wiz-next-btn"]')
await page.waitForSelector('[data-testid="wiz-step-2"]', { timeout: 5000 })

// Step 2: select kafka source
await page.selectOption('[data-testid="wiz-src-type"]', 'kafka')
await page.waitForSelector('[data-testid="wiz-src-fields"] [data-field-name="brokers"]', { timeout: 5000 })

const visibleFields = await page.evaluate(() =>
  Array.from(document.querySelectorAll('[data-testid="wiz-src-fields"] [data-field-name]'))
    .filter((el) => el.offsetParent !== null)
    .map((el) => el.getAttribute('data-field-name')),
)
const secretType = await page.evaluate(
  () => document.querySelector('[data-testid="wiz-src-fields"] [data-field-name="api_key"]')?.type,
)
check('required fields only visible by default', JSON.stringify(visibleFields) === JSON.stringify(['brokers', 'topic']), JSON.stringify(visibleFields))
check('secret field renders as password input', secretType === 'password', `got ${secretType}`)

// Expand optional fields via [data-advanced-toggle]
await page.click('[data-testid="wiz-src-fields"] [data-advanced-toggle]')
const advancedOpen = await page.evaluate(() =>
  document.querySelector('[data-testid="wiz-src-fields"] [data-advanced-fields]')?.classList.contains('open'),
)
check('optional fields toggle open via [data-advanced-toggle]', Boolean(advancedOpen))

// Missing required validation blocks Next
await page.fill('[data-testid="wiz-src-fields"] [data-field-name="topic"]', '')
await page.click('[data-testid="wiz-next-btn"]')
await page.waitForTimeout(250)
const stillStep2 = await page.locator('[data-testid="wiz-step-2"]').isVisible()
const hasInvalid = await page.evaluate(() => Boolean(document.querySelector('[data-testid="wiz-src-fields"] .is-invalid')))
check('missing required field blocks advance and marks .is-invalid', stillStep2 && hasInvalid)

// Fill source fields including boolean-looking topic, numeric-looking password, and integer port
await page.fill('[data-testid="wiz-src-fields"] [data-field-name="brokers"]', 'host:9092')
await page.fill('[data-testid="wiz-src-fields"] [data-field-name="topic"]', 'true')
await page.fill('[data-testid="wiz-src-fields"] [data-field-name="password"]', '12345')
await page.fill('[data-testid="wiz-src-fields"] [data-field-name="port"]', '42')
await page.click('[data-testid="wiz-next-btn"]')
await page.waitForSelector('[data-testid="wiz-step-3"]', { timeout: 5000 })

// Step 3: add 2 sinks (multi-sink)
await page.click('[data-testid="wiz-add-sink-btn"]')
await page.selectOption('[data-testid="wiz-sink-type-0"]', 'opensearch')
await page.fill('[data-testid="wiz-sink-card-0"] [data-field-name="hosts"]', 'localhost:9200')
await page.click('[data-testid="wiz-add-sink-btn"]')
await page.selectOption('[data-testid="wiz-sink-type-1"]', 'kafka')
await page.fill('[data-testid="wiz-sink-card-1"] [data-field-name="brokers"]', 'localhost:9092')
await page.fill('[data-testid="wiz-sink-card-1"] [data-field-name="topic"]', 'out-topic')
await page.click('[data-testid="wiz-next-btn"]')
await page.waitForSelector('[data-testid="wiz-step-4"]', { timeout: 5000 })

// Step 4 -> Step 5
await page.click('[data-testid="wiz-next-btn"]')
await page.waitForSelector('[data-testid="wiz-step-5"]', { timeout: 5000 })

const reviewYaml = await page.locator('[data-testid="wiz-yaml-preview"]').inputValue()
const lines = reviewYaml.split('\n')
check('forceQuote: numeric pipeline name quoted', lines[0] === 'name: "123"', `got ${lines[0]}`)
check('forceQuote: numeric description quoted', lines.includes('description: "12345"'))
check('forceQuote: secret password quoted', lines.includes('  password: "12345"'))
check('forceQuote: boolean-looking topic quoted', lines.includes('  topic: "true"'))
check('forceQuote: integer port stays unquoted', lines.includes('  port: 42'))
check('forceQuote: list item quoted', lines.includes('    - "host:9092"'))
check('multi-sink YAML includes both sinks', reviewYaml.includes('type: opensearch') && reviewYaml.includes('type: kafka'))

// Stale-schema banner check
await page.evaluate(() => fetch('/api/__test/rotate').then((r) => r.json()))
await page.click('[data-testid="wiz-back-btn"]')
await page.waitForSelector('[data-testid="wiz-step-4"]', { timeout: 5000 })
await page.click('[data-testid="wiz-next-btn"]')
await page.waitForSelector('[data-testid="wiz-stale-banner"]', { timeout: 5000 })
const nextDisabled = await page.locator('[data-testid="wiz-next-btn"]').isDisabled()
check('stale-schema banner shown and disables Next', nextDisabled)

await page.click('[data-testid="wiz-reload-schema-btn"]')
await page.waitForFunction(() => !document.querySelector('[data-testid="wiz-stale-banner"]'), { timeout: 5000 })
const nextReenabled = await page.locator('[data-testid="wiz-next-btn"]').isEnabled()
check('Reload schema clears stale banner and re-enables Next', nextReenabled)

// Legacy #wizard alias redirect preserving ?return=detail
await page.evaluate(() => fetch('/api/__test/unrotate').then((r) => r.json()))
await page.evaluate(() => {
  window.location.hash = '#wizard?return=detail'
})
await page.waitForFunction(() => window.location.hash.startsWith('#/create') && window.location.hash.includes('return=detail'), { timeout: 5000 })
check('#wizard alias redirects to #/create preserving ?return=detail', true)

// Template pre-seed
await page.goto(`${BASE}/#/create?template=kafka-to-os`, { waitUntil: 'networkidle', timeout: 15000 })
await page.waitForFunction(() => document.querySelector('[data-testid="wiz-name"]')?.value === 'kafka-to-os', { timeout: 5000 })
check('template query pre-seeds wizard name', true)

// Editor handoff via sessionStorage['tram_wizard_prefill']
await page.evaluate(() => sessionStorage.setItem('tram_wizard_prefill', 'name: handoff-check\n'))
await page.evaluate(() => {
  window.location.hash = '#/editor?from=wizard&return=pipelines'
})
await page.waitForSelector('[data-testid="editor-cm"] .cm-content', { timeout: 10000 })
const editorFirstLine = await page.evaluate(() =>
  document.querySelector('[data-testid="editor-cm"] .cm-content')?.textContent?.trim() || '',
)
check('editor handoff prefills CM6 from sessionStorage', editorFirstLine.includes('name: handoff-check'), `got ${editorFirstLine}`)

// Schema poll timer cleanup on navigation mid-init
await page.evaluate(() => fetch('/api/__test/hold-on').then((r) => r.json()))
await page.evaluate(() => {
  window.location.hash = '#/create'
})
await page.waitForTimeout(300)
await page.evaluate(() => {
  window.location.hash = '#/pipelines'
})
await page.waitForTimeout(300)
await page.evaluate(() => fetch('/api/__test/release').then((r) => r.json()))
await page.waitForTimeout(800)
const fetchesAfterLeave = schemaFetches
await page.waitForTimeout(3000)
check('no stray schema poll after navigating away mid-init', schemaFetches === fetchesAfterLeave, `afterLeave=${fetchesAfterLeave} after3s=${schemaFetches}`)

check('zero page errors', pageErrors.length === 0, JSON.stringify(pageErrors))
check('zero console errors', consoleErrors.length === 0, JSON.stringify(consoleErrors))

const ok = failureCount() === 0
console.log(ok ? 'ALL CHECKS PASSED' : 'CHECKS FAILED')
await browser.close()
process.exit(ok ? 0 : 1)
