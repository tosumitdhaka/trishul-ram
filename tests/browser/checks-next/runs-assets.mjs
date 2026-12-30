// Wave 1 Dashboard chart.points, Runs (from_dt + CSV), Run Detail (DB disposition.per_sink + streaming AI Triage),
// Schemas, MIBs (real upload/download schema) & Plugins checks:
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
    if (pathname === '/api/stats') {
      await route.fulfill(json({
        ...fixtures.stats,
        chart: {
          period: url.searchParams.get('period') || '1h',
          granularity: url.searchParams.get('granularity') || '5m',
          points: [
            { bucket: '2026-09-22T05:50:00Z', bytes_processed: 4096, records_out: 120, errors: 0 },
            { bucket: '2026-09-22T05:55:00Z', bytes_processed: 8192, records_out: 240, errors: 1 },
            { bucket: '2026-09-22T06:00:00Z', bytes_processed: 6144, records_out: 180, errors: 0 },
          ],
        },
      }))
      return true
    }
    if (pathname === '/api/runs' && url.searchParams.get('format') === 'csv') {
      csvRequestUrl = url.toString()
      await route.fulfill({
        status: 200,
        contentType: 'text/csv',
        body: 'run_id,pipeline,status\n5d1c9b34,sftp-pm-to-kafka,partial\n',
      })
      return true
    }
    if (pathname === '/api/runs') {
      await route.fulfill(json(fixtures.runs))
      return true
    }
    if (pathname === '/api/runs/5d1c9b34-2f8a-4e07-9c21-8b4f0a6d3e11') {
      const baseRun = fixtures.runs[0]
      await route.fulfill(json({
        ...baseRun,
        disposition: {
          dlq_count: 42,
          records_failed: 12,
          dlq_succeeded: 40,
          dlq_failed: 2,
          per_sink: {
            kafka: { delivered: 1146, failed: 12, dlq: 42 },
          },
          spool: null,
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
          'event: status\ndata: {"phase":"Analyzing run..."}\n\n',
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
      await route.fulfill(json({
        compiled: ['CUSTOM-TEST-MIB'],
        results: { 'CUSTOM-TEST-MIB': 'compiled' },
        resolve_missing: true,
        target_status: 'compiled',
        builtin_imports: ['SNMPv2-SMI'],
        local_imports: [],
        resolved_imports: [],
        unresolved_imports: [],
      }))
      return true
    }
    if (pathname === '/api/mibs/download' && method === 'POST') {
      mibDownloadPayload = JSON.parse(route.request().postData() || '{}')
      const names = mibDownloadPayload.names || []
      await route.fulfill(json({
        compiled: names,
        results: Object.fromEntries(names.map((n) => [n, 'compiled'])),
      }))
      return true
    }
    return false
  },
})

// 0. Dashboard throughput chart renders real stats.chart.points buckets
await page.goto(`${BASE}/#/dashboard`, { waitUntil: 'networkidle', timeout: 15000 })
await page.waitForSelector('[data-testid="throughput-chart"] svg circle', { timeout: 10000 })
const chartPointsCount = await page.locator('[data-testid="throughput-chart"] svg circle').count()
check('Dashboard throughput chart renders stats.chart.points buckets', chartPointsCount === 3, `points=${chartPointsCount}`)

// 1. Runs filters (status + from -> from_dt) + CSV export
await page.evaluate(() => { window.location.hash = '#/runs' })
await page.waitForSelector('[data-testid="runs-filter-status"]', { timeout: 10000 })
await page.selectOption('[data-testid="runs-filter-status"]', 'partial')
check('Runs status filter syncs to URL', page.url().includes('status=partial'), page.url())

// Wait for the filtered list request, not a fixed delay or a preceding
// status-only request that may still be settling on a slower browser.
const fromRequest = page.waitForRequest(request => {
  const url = new URL(request.url())
  return url.pathname === '/api/runs' && url.searchParams.has('from_dt') && !url.searchParams.has('format')
}, { timeout: 10000 })
await page.fill('[data-testid="runs-filter-from"]', '2026-09-22')
const lastRunsListUrl = (await fromRequest).url()
check(
  'Runs From filter sends normalized from_dt query param',
  lastRunsListUrl.includes('from_dt=2026-09-22T00%3A00%3A00Z'),
  lastRunsListUrl,
)

await page.click('[data-testid="runs-export-csv-btn"]')
await page.waitForTimeout(300)
check(
  'Runs CSV export requests format=csv, limit=1000, and from_dt',
  csvRequestUrl.includes('format=csv') &&
    csvRequestUrl.includes('limit=1000') &&
    csvRequestUrl.includes('from_dt=2026-09-22T00%3A00%3A00Z'),
  csvRequestUrl,
)

// 2. Run Detail DB-backed per_sink disposition chips + streaming AI Triage
await page.evaluate(() => { window.location.hash = '#/runs/5d1c9b34-2f8a-4e07-9c21-8b4f0a6d3e11' })
await page.waitForSelector('[data-testid="run-disposition-section"]', { timeout: 10000 })
const dispText = await page.locator('[data-testid="run-disposition-section"]').textContent()
check(
  'Run Detail unwraps DB disposition.per_sink into delivered/failed/dlq chips',
  Boolean(dispText?.includes('kafka') && dispText?.includes('delivered: 1,146') && dispText?.includes('failed: 12') && dispText?.includes('dlq: 42')),
  dispText,
)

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

// 4. MIBs resolve_missing upload (real backend schema) + mibs.pysnmp.com download
await page.evaluate(() => { window.location.hash = '#/mibs' })
await page.waitForSelector('[data-testid="mib-resolve-missing-toggle"]', { timeout: 10000 })
await page.check('[data-testid="mib-resolve-missing-toggle"]')
await page.setInputFiles('[data-testid="mib-file-input"]', {
  name: 'CUSTOM-TEST-MIB.mib',
  mimeType: 'text/plain',
  buffer: Buffer.from('CUSTOM-TEST-MIB DEFINITIONS ::= BEGIN END'),
})
await page.waitForSelector('[data-testid="mib-upload-results"]', { timeout: 5000 })
const uploadSummaryText = await page.locator('[data-testid="mib-upload-results"]').textContent()
check(
  'MIB upload forwards resolve_missing=true and parses real compiled/builtin_imports arrays',
  mibUploadUrl.includes('resolve_missing=true') &&
    Boolean(uploadSummaryText?.includes('1 compiled') && uploadSummaryText?.includes('1 builtin')),
  `${mibUploadUrl} | ${uploadSummaryText}`,
)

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
