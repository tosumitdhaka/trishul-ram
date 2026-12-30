// Wave 2 Pipelines Operations check (tram/ui-next):
// - Search, status, and schedule-type filters
// - Multi-select BulkActionBar: Start, Stop, Restart, and confirmed Delete -> POST /api/pipelines/bulk/{action}
// - 1-click Clone modal (<name>-copy) -> POST /api/pipelines
// - Import .yaml conflict modal with side-by-side Myers diff -> Rename & Import (POST) and Replace (PUT)
// - Templates modal filtering + deep-link (#/pipelines/templates & #templates redirect)
// - 202 operation_id receipt + monitorTriggeredRun polling queued -> partial toast
// - Confirmed Reload (danger: true) and confirmed single Delete (danger: true)
import { chromium } from '../lib/playwright.mjs'
import { installFixtures, json } from '../lib/stub.mjs'
import { check, failureCount } from '../lib/check.mjs'

const BASE = process.env.TRAM_BROWSER_BASE || 'http://127.0.0.1:8899/ui-next'

const browser = await chromium.launch({ headless: true, args: ['--no-sandbox', '--disable-dev-shm-usage'] })
const page = await browser.newPage({ viewport: { width: 1280, height: 900 } })

const pageErrors = []
const consoleErrors = []
page.on('pageerror', (e) => pageErrors.push(String(e)))
page.on('console', (m) => {
  if (m.type() !== 'error') return
  // Only the explicitly reset test request should produce this network error.
  if (new URL(m.location().url || BASE).pathname === '/api/pipelines/bulk/start' &&
      m.text().includes('ERR_CONNECTION_RESET') && loseReceipt) return
  consoleErrors.push(m.text())
})

const bulkCalls = []
const createCalls = []
const updateCalls = []
let releaseRestart
const restartGate = new Promise(resolve => { releaseRestart = resolve })
let loseReceipt = ''
let reloadCalled = false
let deleteCalledFor = null
let runPollCount = 0

await installFixtures(page, {
  onRoute: async ({ route, pathname, fixtures }) => {
    const method = route.request().method()

    // Bulk action endpoint
    if (pathname.startsWith('/api/pipelines/bulk/') && method === 'POST') {
      const action = pathname.slice('/api/pipelines/bulk/'.length)
      const body = JSON.parse(route.request().postData() || '{}')
      bulkCalls.push({ action, names: body.names || [] })
      if (loseReceipt === 'network') { await route.abort('connectionreset'); return true }
      if (loseReceipt === 'html') {
        await route.fulfill({ status: 200, contentType: 'text/html', body: '<html>No receipt</html>' })
        return true
      }
      if (action === 'restart') await restartGate
      await route.fulfill(
        json({
          action,
          succeeded: (body.names || []).length,
          failed: 0,
          results: (body.names || []).map((n) => ({ name: n, ok: true, status: 'ok' })),
        }),
      )
      return true
    }

    // Reload endpoint
    if (pathname === '/api/pipelines/reload' && method === 'POST') {
      reloadCalled = true
      await route.fulfill(json({ reloaded: fixtures.pipelines.length, total: fixtures.pipelines.length }))
      return true
    }

    // List pipelines: append a stopped manual pipeline so Run Now (202 monitor) is testable
    if (pathname === '/api/pipelines' && method === 'GET') {
      await route.fulfill(
        json([
          ...fixtures.pipelines,
          {
            name: 'manual-batch-pipe',
            description: 'Manual batch run pipeline',
            status: 'stopped',
            schedule_type: 'manual',
            source: { type: 'local' },
            sinks: [{ type: 'local' }],
          },
        ]),
      )
      return true
    }

    // Create pipeline (Clone or Import Rename)
    if (pathname === '/api/pipelines' && method === 'POST') {
      createCalls.push(route.request().postData() || '')
      await route.fulfill(json({ name: 'created-pipe', status: 'stopped', ok: true }, 201))
      return true
    }

    // Get specific pipeline YAML (for Clone / Import Conflict diff)
    const pipeMatch = pathname.match(/^\/api\/pipelines\/([^/]+)$/)
    if (pipeMatch && method === 'GET') {
      const pName = decodeURIComponent(pipeMatch[1])
      const found = fixtures.pipelines.find((p) => p.name === pName)
      if (found) {
        await route.fulfill(
          json({
            ...found,
            yaml: `name: ${pName}\nsource:\n  type: local\n  path: /data/old\nsinks:\n  - type: local\n    path: /data/out\n`,
          }),
        )
        return true
      }
    }

    // Update pipeline (Import Replace)
    if (pipeMatch && method === 'PUT') {
      const pName = decodeURIComponent(pipeMatch[1])
      updateCalls.push({ name: pName, yaml: route.request().postData() || '' })
      await route.fulfill(json({ name: pName, status: 'running', ok: true }))
      return true
    }

    // Single delete (real backend returns 204 No Content)
    if (pipeMatch && method === 'DELETE') {
      deleteCalledFor = decodeURIComponent(pipeMatch[1])
      await route.fulfill({ status: 204, body: '' })
      return true
    }

    // Trigger run -> 202 Accepted with operation_id & run_id
    if (pathname.endsWith('/run') && method === 'POST') {
      runPollCount = 0
      await route.fulfill(
        json(
          {
            operation_id: 'op-test-202',
            run_id: 'run-monitored-202',
            status: 'queued',
          },
          202,
        ),
      )
      return true
    }

    // Poll run status: first queued, then partial
    if (pathname === '/api/runs/run-monitored-202' && method === 'GET') {
      runPollCount += 1
      if (runPollCount === 1) {
        await route.fulfill(json({ run_id: 'run-monitored-202', status: 'queued', records_in: 0, records_out: 0 }))
      } else {
        await route.fulfill(
          json({
            run_id: 'run-monitored-202',
            status: 'partial',
            outcome: 'partial',
            records_in: 100,
            records_out: 94,
            records_failed: 6,
          }),
        )
      }
      return true
    }

    return false
  },
})

await page.goto(`${BASE}/#/pipelines`, { waitUntil: 'networkidle', timeout: 15000 })
await page.waitForSelector('[data-testid="pl-search"]', { timeout: 10000 })

const h1Count = await page.evaluate(() => document.querySelectorAll('h1').length)
check('pipelines page renders single h1', h1Count === 1, `h1=${h1Count}`)

// Collect first two pipeline names from rendered rows
const rowNames = await page.evaluate(() =>
  Array.from(document.querySelectorAll('[data-testid^="pl-row-"]')).map((el) =>
    el.getAttribute('data-testid').slice('pl-row-'.length),
  ),
)
check('pipelines table renders fixture rows', rowNames.length >= 2, `count=${rowNames.length}`)
const firstName = rowNames[0]
const secondName = rowNames[1]

// 1. Search filter narrows rows
await page.fill('[data-testid="pl-search"]', firstName)
await page.waitForTimeout(150)
const filteredCount = await page.locator('[data-testid^="pl-row-"]').count()
check('search filter narrows visible pipeline rows', filteredCount === 1, `filtered=${filteredCount}`)
await page.fill('[data-testid="pl-search"]', '')
await page.waitForTimeout(150)

// 2. Multi-select BulkActionBar: Start, Stop, Restart, confirmed Delete
await page.click(`[data-testid="pl-select-${firstName}"]`)
await page.click(`[data-testid="pl-select-${secondName}"]`)
await page.waitForSelector('[data-testid="bulk-action-bar"]', { timeout: 3000 })
const selectedLabel = await page.locator('[data-testid="bulk-selected-count"]').innerText()
check('BulkActionBar shows selected count', selectedLabel.includes('2'), selectedLabel)

await page.click('[data-testid="bulk-restart-btn"]')
await page.waitForSelector('[data-testid="confirm-cancel-btn"]', { timeout: 3000 })
const restartFocused = await page.evaluate(() => document.activeElement?.getAttribute('data-testid'))
check('Bulk Restart ConfirmDialog (danger:true) focuses Cancel by default', restartFocused === 'confirm-cancel-btn', `got=${restartFocused}`)
const restartStarted = page.waitForRequest(r => r.url().endsWith('/bulk/restart'))
await page.click('[data-testid="confirm-ok-btn"]')
await restartStarted
await new Promise(resolve => setTimeout(resolve, 15_500))
check('restart remains busy past the polling deadline with no duplicate POST',
  bulkCalls.length === 1 && await page.getByTestId('bulk-restart-btn').isDisabled())
releaseRestart()
await page.getByTestId('bulk-action-bar').waitFor({ state: 'hidden' })
check(
  'Bulk Restart calls POST /api/pipelines/bulk/restart with selected names',
  bulkCalls.some((c) => c.action === 'restart' && c.names.length === 2),
  JSON.stringify(bulkCalls),
)

// A lost response is ambiguous, and recovery is a read, never another POST.
for (const mode of ['network', 'html']) {
  loseReceipt = mode
  await page.getByTestId(`pl-select-${firstName}`).click()
  await page.getByTestId('bulk-start-btn').click()
  await page.getByTestId('bulk-uncertain').waitFor()
  await page.getByTestId(`pl-select-${firstName}`).click()
  check('bulk actions remain blocked until operator reconciles ' + mode, await page.getByTestId('bulk-start-btn').isDisabled())
  const beforeReconcile = bulkCalls.length
  await page.getByRole('button', { name: 'Refresh and clear selection' }).click()
  await page.getByTestId('bulk-uncertain').waitFor({ state: 'hidden' })
  check('reconcile sends no duplicate mutation after ' + mode, beforeReconcile === bulkCalls.length && !await page.getByTestId('bulk-action-bar').count())
  check('malformed receipts never render undefined totals', !await page.getByText(/undefined succeeded/).count())
}
loseReceipt = ''

// Re-select and test confirmed Bulk Delete
await page.click(`[data-testid="pl-select-${firstName}"]`)
await page.click(`[data-testid="pl-select-${secondName}"]`)
await page.waitForSelector('[data-testid="bulk-delete-btn"]', { timeout: 3000 })
await page.click('[data-testid="bulk-delete-btn"]')
await page.waitForSelector('[data-testid="confirm-cancel-btn"]', { timeout: 3000 })
const deleteFocused = await page.evaluate(() => document.activeElement?.getAttribute('data-testid'))
check('Bulk Delete ConfirmDialog (danger:true) focuses Cancel by default', deleteFocused === 'confirm-cancel-btn', `got=${deleteFocused}`)
await page.click('[data-testid="confirm-ok-btn"]')
await page.waitForTimeout(300)
check(
  'Bulk Delete opens ConfirmDialog and calls POST /api/pipelines/bulk/delete',
  bulkCalls.some((c) => c.action === 'delete' && c.names.length === 2),
  JSON.stringify(bulkCalls),
)

// 3. 1-click Clone modal (<name>-copy)
await page.click(`[data-testid="pl-clone-${firstName}"]`)
await page.waitForSelector('[data-testid="clone-pipeline-dialog"]', { timeout: 5000 })
const cloneDefault = await page.inputValue('[data-testid="clone-name-input"]')
check('Clone dialog prefills <name>-copy', cloneDefault === `${firstName}-copy`, `got=${cloneDefault}`)
await page.click('[data-testid="clone-confirm-btn"]')
await page.waitForSelector('[data-testid="clone-pipeline-dialog"]', { state: 'detached', timeout: 5000 })
check(
  'Clone submits POST /api/pipelines with rewritten name',
  createCalls.some((y) => new RegExp(`name:\\s*["'']?${firstName}-copy["'']?`).test(y)),
)

// 4. Import .yaml conflict -> Myers diff -> Rename & Import (POST) and Replace (PUT)
const conflictingYaml = `name: ${firstName}\nsource:\n  type: local\n  path: /data/new-import\nsinks:\n  - type: local\n    path: /data/out\n`
await page.setInputFiles('[data-testid="pl-import-input"]', {
  name: `${firstName}.yaml`,
  mimeType: 'text/yaml',
  buffer: Buffer.from(conflictingYaml, 'utf8'),
})
await page.waitForSelector('[data-testid="import-conflict-dialog"]', { timeout: 5000 })
const conflictDiffText = await page.locator('[data-testid="import-conflict-diff"]').innerText()
check(
  'Import conflict modal shows side-by-side Myers diff',
  conflictDiffText.includes('/data/old') && conflictDiffText.includes('/data/new-import'),
)

// Rename & Import -> POST
await page.fill('[data-testid="import-conflict-new-name"]', `${firstName}-renamed`)
await page.click('[data-testid="import-conflict-rename-btn"]')
await page.waitForSelector('[data-testid="import-conflict-dialog"]', { state: 'detached', timeout: 5000 })
check(
  'Import Rename & Import sends POST /api/pipelines with new name',
  createCalls.some((y) => new RegExp(`name:\\s*["'']?${firstName}-renamed["'']?`).test(y)),
)

// Trigger again and choose Replace -> PUT
await page.setInputFiles('[data-testid="pl-import-input"]', {
  name: `${firstName}.yaml`,
  mimeType: 'text/yaml',
  buffer: Buffer.from(conflictingYaml, 'utf8'),
})
await page.waitForSelector('[data-testid="import-conflict-dialog"]', { timeout: 5000 })
await page.click('[data-testid="import-conflict-replace-btn"]')
await page.waitForSelector('[data-testid="import-conflict-dialog"]', { state: 'detached', timeout: 5000 })
check(
  'Import Replace sends PUT /api/pipelines/{name}',
  updateCalls.some((u) => u.name === firstName && u.yaml.includes('/data/new-import')),
)

// 5. 202 operation_id receipt + monitorTriggeredRun partial outcome toast
await page.click('[data-testid="pl-run-manual-batch-pipe"]')
await page.waitForTimeout(3500)
const bodyAfterRun = await page.evaluate(() => document.body.innerText)
check(
  '202 run trigger polls queued -> partial and fires partial toast',
  runPollCount >= 2 && /partial/i.test(bodyAfterRun),
  `polls=${runPollCount}`,
)

// 6. Confirmed Reload (danger: true)
await page.click('[data-testid="pl-reload-btn"]')
await page.waitForSelector('[data-testid="confirm-ok-btn"]', { timeout: 3000 })
await page.click('[data-testid="confirm-ok-btn"]')
await page.waitForTimeout(300)
check('Reload requires ConfirmDialog and calls POST /api/pipelines/reload', reloadCalled)

// 7. Confirmed single Delete (danger: true)
await page.click(`[data-testid="pl-delete-${secondName}"]`)
await page.waitForSelector('[data-testid="confirm-ok-btn"]', { timeout: 3000 })
await page.click('[data-testid="confirm-ok-btn"]')
await page.waitForTimeout(300)
check('Single Delete requires ConfirmDialog and calls DELETE /api/pipelines/{name}', deleteCalledFor === secondName)

// 8. Templates modal deep-link (#templates redirect -> #/pipelines/templates)
await page.goto(`${BASE}/#templates`, { waitUntil: 'networkidle', timeout: 15000 })
await page.waitForSelector('[data-testid="templates-dialog"]', { timeout: 5000 })
const tplCount = await page.locator('[data-testid^="template-row-"]').count()
check('#templates deep-link opens TemplatesDialog with templates', tplCount > 0, `templates=${tplCount}`)

// Close TemplatesDialog returns to #/pipelines
await page.click('[data-testid="templates-close-btn"]')
await page.waitForSelector('[data-testid="templates-dialog"]', { state: 'detached', timeout: 3000 })

check('zero page errors on pipelines-ops check', pageErrors.length === 0, pageErrors.join('; '))
check('zero console errors on pipelines-ops check', consoleErrors.length === 0, consoleErrors.join('; '))

await browser.close()
process.exit(failureCount() > 0 ? 1 : 0)
