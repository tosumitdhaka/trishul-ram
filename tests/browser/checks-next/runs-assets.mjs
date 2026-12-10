// Wave 1 Runs, Run Detail (disposition + streaming AI Triage), Schemas, MIBs & Plugins checks:
import { chromium } from '../lib/playwright.mjs'
import { installFixtures, json } from '../lib/stub.mjs'
import { check, failureCount } from '../lib/check.mjs'

const BASE = process.env.TRAM_BROWSER_BASE || 'http://127.0.0.1:8899/ui-next'

const browser = await chromium.launch({ headless: true, args: ['--no-sandbox', '--disable-dev-shm-usage'] })
const page = await browser.newPage({ viewport: { width: 1280, height: 800 } })

let csvRequestUrl = ''
let deletedSchemaPath = ''
let mibUploadUrl = ''
let mibDownloadPayload = null
let triageStreamCalled = false

await installFixtures(page, {
  onRoute: async ({ route, pathname, url, fixtures }) => {
    const method = route.request().method()
    if (pathname === '/api/runs' && url.searchParams.get('format') === 'csv') {
      csvRequestUrl = url.toString()
      await route.fulfill({
        status: 200,
        contentType: 'text/csv',
        body: 'run_id,pipeline,status\n5d1c9b34,sftp-pm-to-kafka,partial\n',
      })
      return true
    }
    if (pathname === '/api/runs/5d1c9b34-2f8a-4e07-9c21-8b4f0a6d3e11') {
      const baseRun = fixtures.runs[0]
      await route.fulfill(json({
        ...baseRun,
        disposition: {
          kafka: { delivered: 1146, failed: 12, dlq: 42 },
        },
      }))
      return true
    }
    if (pathname === '/api/ai/status') {
      await route.fulfill(json({ enabled: true, schema_version: 'dfcc2f98ad48' }))
      return true
    }
    if (pathname === '/api/ai/suggest/stream' && method === 'POST') {
      triageStreamCalled = true
      await route.fulfill({
        status: 200,
        contentType: 'text/event-stream',
        body: [
          'event: status\ndata: {"message":"Analyzing run..."}\n\n',
          'event: chunk\ndata: {"text":"Kafka sink dropped 54 records "}\n\n',
          'event: result\ndata: {"explanation":"Kafka sink dropped 54 records due to circuit-open."}\n\n',
        ].join(''),
      })
      return true
    }
    if (pathname.startsWith('/api/schemas/') && method === 'DELETE') {
      deletedSchemaPath = decodeURIComponent(pathname.slice('/api/schemas/'.length))
      await route.fulfill(json({ ok: true }))
      return true
    }
    if (pathname === '/api/mibs/upload' && method === 'POST') {
      mibUploadUrl = url.toString()
      await route.fulfill(json({ target_status: 'compiled', compiled: 1, resolve_missing: true }))
      return true
    }
    if (pathname === '/api/mibs/download' && method === 'POST') {
      mibDownloadPayload = JSON.parse(route.request().postData() || '{}')
      await route.fulfill(json({ compiled: mibDownloadPayload.names || [] }))
      return true
    }
    return false
  },
})

// 1. Runs filters + CSV export
await page.goto(`${BASE}/#/runs`, { waitUntil: 'networkidle', timeout: 15000 })
await page.waitForSelector('[data-testid="runs-filter-status"]', { timeout: 10000 })
await page.selectOption('[data-testid="runs-filter-status"]', 'partial')
check('Runs status filter syncs to URL', page.url().includes('status=partial'), page.url())

await page.click('[data-testid="runs-export-csv-btn"]')
await page.waitForTimeout(300)
check('Runs CSV export requests format=csv&limit=1000', csvRequestUrl.includes('format=csv') && csvRequestUrl.includes('limit=1000'), csvRequestUrl)

// 2. Run Detail per-sink disposition chips + streaming AI Triage
await page.evaluate(() => { window.location.hash = '#/runs/5d1c9b34-2f8a-4e07-9c21-8b4f0a6d3e11' })
await page.waitForSelector('[data-testid="run-disposition-section"]', { timeout: 10000 })
const dispText = await page.locator('[data-testid="run-disposition-section"]').textContent()
check('Run Detail renders per-sink delivered/failed/dlq chips', Boolean(dispText?.includes('delivered: 1,146') && dispText?.includes('dlq: 42')), dispText)

await page.waitForSelector('[data-testid="ai-triage-btn"]:not([disabled])', { timeout: 5000 })
await page.click('[data-testid="ai-triage-btn"]')
await page.waitForSelector('[data-testid="ai-triage-output"]', { timeout: 5000 })
const triageOut = await page.locator('[data-testid="ai-triage-output"]').textContent()
check('Run Detail streaming AI Triage renders explanation', triageStreamCalled && Boolean(triageOut?.includes('circuit-open')), triageOut)

// 3. Schemas confirmed delete
await page.evaluate(() => { window.location.hash = '#/schemas' })
await page.waitForSelector('[data-testid^="schema-delete-"]', { timeout: 10000 })
await page.locator('[data-testid^="schema-delete-"]').first().click()
await page.waitForSelector('[data-testid="confirm-ok-btn"]', { timeout: 5000 })
await page.click('[data-testid="confirm-ok-btn"]')
await page.waitForTimeout(300)
check('Schemas confirmed delete calls DELETE endpoint', deletedSchemaPath.endsWith('.asn'), deletedSchemaPath)

// 4. MIBs resolve_missing upload + mibs.pysnmp.com download
await page.evaluate(() => { window.location.hash = '#/mibs' })
await page.waitForSelector('[data-testid="mib-resolve-missing-toggle"]', { timeout: 10000 })
await page.check('[data-testid="mib-resolve-missing-toggle"]')
await page.setInputFiles('[data-testid="mib-file-input"]', {
  name: 'CUSTOM-TEST-MIB.mib',
  mimeType: 'text/plain',
  buffer: Buffer.from('CUSTOM-TEST-MIB DEFINITIONS ::= BEGIN END'),
})
await page.waitForSelector('[data-testid="mib-upload-results"]', { timeout: 5000 })
check('MIB upload forwards resolve_missing=true', mibUploadUrl.includes('resolve_missing=true'), mibUploadUrl)

await page.fill('[data-testid="mib-remote-textarea"]', 'IF-MIB\nHOST-RESOURCES-MIB')
await page.click('[data-testid="mib-remote-download-btn"]')
await page.waitForSelector('[data-testid="mib-remote-summary"]', { timeout: 5000 })
check('MIB remote download sends parsed module list', Array.isArray(mibDownloadPayload?.names) && mibDownloadPayload.names.length === 2, JSON.stringify(mibDownloadPayload))

// 5. Plugins search + expand + sample YAML
await page.evaluate(() => { window.location.hash = '#/plugins' })
await page.waitForSelector('[data-testid="plugins-search-input"]', { timeout: 10000 })
await page.fill('[data-testid="plugins-search-input"]', 'kafka')
await page.waitForSelector('[data-testid="plugin-expand-sources-kafka"]', { timeout: 5000 })
await page.click('[data-testid="plugin-expand-sources-kafka"]')
await page.waitForSelector('[data-testid="plugin-copy-sources-kafka"]', { timeout: 5000 })
check('Plugins search + expand renders Sample YAML copy button', (await page.locator('[data-testid="plugin-copy-sources-kafka"]').count()) === 1)

const ok = failureCount() === 0
console.log(ok ? 'ALL CHECKS PASSED' : 'CHECKS FAILED')
await browser.close()
process.exit(ok ? 0 : 1)
