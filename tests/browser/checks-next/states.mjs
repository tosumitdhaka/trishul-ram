// Wave 3 states & operations check for tram/ui-next:
// - partial/aborted badges & Run Detail banners
// - Cluster HA Leader/Standby + fencing_epoch + Admission column + confirmed Drain/Resume
// - Node Detail route (#/cluster/nodes/:workerId)
// - Pipeline Detail 5 tabs (Runs, Operations SQL filters, Config, Versions Compare/Rollback, Alerts CRUD + Evaluation History)
// - 202 operation_id receipt banner & stopping transition state
// - DLQ filter + DlqDrawer inspector + confirmed bulk Replay/Delete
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
  if (m.type() === 'error') consoleErrors.push(m.text())
})

let drainCalls = []
let resumeCalls = []
let opsQueries = []
let rollbackCalls = []
let alertRules = [
  {
    index: 0,
    name: 'existing-rule',
    condition: 'records_failed > 5',
    action: 'webhook',
    webhook_url: 'https://hooks.example.com/tram',
    cooldown_seconds: 300,
  },
]
let dlqReplayed = []
let dlqDeleted = []
let stoppingMode = false

const V1_YAML = `name: sftp-pm-to-kafka\nschedule:\n  type: interval\n  seconds: 300\nsource:\n  type: sftp\nsinks:\n  - type: kafka\n`
const V2_YAML = `name: sftp-pm-to-kafka\nschedule:\n  type: interval\n  seconds: 60\nsource:\n  type: sftp\nsinks:\n  - type: kafka\n`

await installFixtures(page, {
  onRoute: async ({ route, pathname, url, fixtures }) => {
    const method = route.request().method()

    if (pathname === '/api/cluster/nodes') {
      await route.fulfill(
        json({
          ...fixtures.cluster_nodes,
          role: 'leader',
          leader_id: 'tram-manager-0',
          fencing_epoch: 7,
        }),
      )
      return true
    }

    if (pathname === '/api/cluster/nodes/drain' && method === 'POST') {
      drainCalls.push(route.request().postDataJSON())
      await route.fulfill(json({ ok: true, worker_url: drainCalls.at(-1)?.worker_url }))
      return true
    }

    if (pathname === '/api/cluster/nodes/resume' && method === 'POST') {
      resumeCalls.push(route.request().postDataJSON())
      await route.fulfill(json({ ok: true, worker_url: resumeCalls.at(-1)?.worker_url }))
      return true
    }

    if (pathname === '/api/pipelines/sftp-pm-to-kafka' && method === 'GET') {
      const base = fixtures.pipelines.find((p) => p.name === 'sftp-pm-to-kafka') || fixtures.pipelines[0]
      await route.fulfill(
        json({
          ...base,
          status: stoppingMode ? 'stopping' : 'stopped',
          yaml: V2_YAML,
          serializer_in: 'json',
          transforms: [{ type: 'filter' }, { type: 'map_fields' }],
          on_error: 'dlq',
          dlq: { type: 'file' },
        }),
      )
      return true
    }

    if (pathname === '/api/runs/run-triggered-202' && method === 'GET') {
      await route.fulfill(
        json({
          run_id: 'run-triggered-202',
          pipeline: 'sftp-pm-to-kafka',
          status: 'success',
          outcome: 'success',
          started_at: '2026-09-22T06:50:00Z',
          finished_at: '2026-09-22T06:50:05Z',
          records_in: 10,
          records_out: 10,
          records_skipped: 0,
          bytes_in: 1024,
          bytes_out: 1024,
          dlq_count: 0,
        }),
      )
      return true
    }

    if (pathname === '/api/pipelines/sftp-pm-to-kafka/run' && method === 'POST') {
      await route.fulfill(
        json(
          {
            name: 'sftp-pm-to-kafka',
            status: 'triggered',
            run_id: 'run-triggered-202',
            operation_id: 'op-a1b2c3d4e5f6',
          },
          202,
        ),
      )
      return true
    }

    if (pathname === '/api/pipelines/sftp-pm-to-kafka/operations' && method === 'GET') {
      const st = url.searchParams.get('state') || ''
      const kind = url.searchParams.get('op_kind') || ''
      opsQueries.push({ state: st, op_kind: kind })
      let ops = fixtures.operations
      if (st) ops = ops.filter((o) => o.state === st)
      if (kind) ops = ops.filter((o) => o.op_kind === kind)
      await route.fulfill(json(ops))
      return true
    }

    if (pathname === '/api/pipelines/sftp-pm-to-kafka/versions' && method === 'GET') {
      await route.fulfill(
        json([
          { version: 2, created_at: '2026-09-22T06:40:00Z', is_active: true },
          { version: 1, created_at: '2026-09-21T06:40:00Z', is_active: false },
        ]),
      )
      return true
    }

    if (pathname === '/api/pipelines/sftp-pm-to-kafka/versions/1' && method === 'GET') {
      await route.fulfill({ status: 200, contentType: 'text/plain', body: V1_YAML })
      return true
    }

    if (pathname === '/api/pipelines/sftp-pm-to-kafka/versions/2' && method === 'GET') {
      await route.fulfill({ status: 200, contentType: 'text/plain', body: V2_YAML })
      return true
    }

    if (pathname === '/api/pipelines/sftp-pm-to-kafka/rollback' && method === 'POST') {
      const ver = Number(url.searchParams.get('version'))
      rollbackCalls.push(ver)
      await route.fulfill(json({ name: 'sftp-pm-to-kafka', status: 'stopped', rolled_back_to_version: ver }))
      return true
    }

    if (pathname === '/api/pipelines/sftp-pm-to-kafka/alerts' && method === 'GET') {
      await route.fulfill(json(alertRules))
      return true
    }

    if (pathname === '/api/pipelines/sftp-pm-to-kafka/alerts' && method === 'POST') {
      const body = route.request().postDataJSON()
      const created = { index: alertRules.length, ...body }
      alertRules = [...alertRules, created]
      await route.fulfill(json(created, 201))
      return true
    }

    if (pathname.startsWith('/api/pipelines/sftp-pm-to-kafka/alerts/') && method === 'DELETE') {
      const idx = Number(pathname.split('/').pop())
      alertRules = alertRules.filter((_, i) => i !== idx).map((r, i) => ({ ...r, index: i }))
      await route.fulfill({ status: 204, body: '' })
      return true
    }

    if (pathname === '/api/dlq/dlq_20260922_063007_001.json' && method === 'GET') {
      await route.fulfill(
        json({
          id: 'dlq_20260922_063007_001.json',
          size_bytes: 1482,
          envelope: {
            _pipeline: 'sftp-pm-to-kafka',
            _run_id: 'run-002',
            _stage: 'sink:kafka',
            _error: 'BrokerTransportFailure: connection refused',
            payload: { cell_id: 'CELL-42', token: '***redacted***' },
          },
        }),
      )
      return true
    }

    if (pathname.startsWith('/api/dlq/') && pathname.endsWith('/replay') && method === 'POST') {
      const id = decodeURIComponent(pathname.slice('/api/dlq/'.length, -'/replay'.length))
      dlqReplayed.push(id)
      await route.fulfill(json({ replayed: true, id, pipeline: 'sftp-pm-to-kafka' }))
      return true
    }

    if (pathname.startsWith('/api/dlq/') && method === 'DELETE') {
      const id = decodeURIComponent(pathname.slice('/api/dlq/'.length))
      dlqDeleted.push(id)
      await route.fulfill(json({ deleted: true, id }))
      return true
    }

    return false
  },
})

// ── 1. Run Detail partial/aborted banners ───────────────────────────────────
const partialRun = '5d1c9b34-2f8a-4e07-9c21-8b4f0a6d3e11'
await page.goto(`${BASE}/#/runs/${partialRun}`, { waitUntil: 'networkidle', timeout: 15000 })
await page.waitForSelector('[data-testid="run-outcome-banner-partial"]', { timeout: 5000 })
const hasPartialBanner = await page.locator('[data-testid="run-outcome-banner-partial"]').isVisible()
check('partial run renders outcome banner', hasPartialBanner)

const abortedRun = '0ea47f61-93c2-4b55-8d0e-6f2b7c9a1d84'
await page.goto(`${BASE}/#/runs/${abortedRun}`, { waitUntil: 'networkidle', timeout: 15000 })
await page.waitForSelector('[data-testid="run-outcome-banner-aborted"]', { timeout: 5000 })
const hasAbortedBanner = await page.locator('[data-testid="run-outcome-banner-aborted"]').isVisible()
check('aborted run renders outcome banner', hasAbortedBanner)

// ── 2. Cluster HA + Admission + Confirmed Drain/Resume + DLQ ────────────────
await page.goto(`${BASE}/#/cluster`, { waitUntil: 'networkidle', timeout: 15000 })
await page.waitForSelector('[data-testid="cluster-ha-badge"]', { timeout: 10000 })

const haBadge = (await page.locator('[data-testid="cluster-ha-badge"]').textContent())?.trim()
const haMeta = (await page.locator('[data-testid="cluster-ha-meta"]').textContent())?.trim()
check('Cluster shows HA Leader badge', haBadge === 'HA Leader', `got=${haBadge}`)
check('Cluster shows leader_id and fencing_epoch', haMeta.includes('tram-manager-0') && haMeta.includes('Epoch 7'), haMeta)
check('Cluster renders conditional Admission column', await page.locator('[data-testid="cluster-admission-col"]').isVisible())

// Confirmed Drain on worker-0 (danger: true focuses Cancel by default)
await page.locator('[data-testid="worker-drain-btn-trishul-ram-worker-0"]').click()
await page.waitForSelector('[data-testid="confirm-cancel-btn"]', { timeout: 5000 })
const focusedOnDrain = await page.evaluate(() => document.activeElement?.getAttribute('data-testid'))
check('Drain ConfirmDialog (danger:true) focuses Cancel by default', focusedOnDrain === 'confirm-cancel-btn', `got=${focusedOnDrain}`)
await page.locator('[data-testid="confirm-ok-btn"]').click()
await page.waitForFunction(() => true)
await page.waitForTimeout(200)
check('Confirmed Drain invokes POST /api/cluster/nodes/drain', drainCalls.length === 1, JSON.stringify(drainCalls))

// Confirmed Resume on draining worker-1
await page.locator('[data-testid="worker-resume-btn-trishul-ram-worker-1"]').click()
await page.waitForSelector('[data-testid="confirm-ok-btn"]', { timeout: 5000 })
await page.locator('[data-testid="confirm-ok-btn"]').click()
await page.waitForTimeout(200)
check('Confirmed Resume invokes POST /api/cluster/nodes/resume', resumeCalls.length === 1, JSON.stringify(resumeCalls))

// DLQ Filter + DlqDrawer inspector + Bulk Replay & Delete
await page.locator('[data-testid="dlq-pipeline-filter"]').selectOption('sftp-pm-to-kafka')
const filteredCount = await page.locator('[data-testid="cluster-dlq-table"] tbody tr').count()
check('DLQ pipeline filter narrows rows', filteredCount === 1, `count=${filteredCount}`)
await page.locator('[data-testid="dlq-pipeline-filter"]').selectOption('')

await page.locator('[data-testid="dlq-inspect-btn-dlq_20260922_063007_001.json"]').click()
await page.waitForSelector('[data-testid="dlq-drawer-json"]', { timeout: 5000 })
const dlqJson = (await page.locator('[data-testid="dlq-drawer-json"]').textContent()) || ''
check('DlqDrawer renders masked envelope JSON', dlqJson.includes('CELL-42') && dlqJson.includes('***redacted***'))
await page.keyboard.press('Escape')
await page.waitForTimeout(150)

await page.locator('[data-testid="dlq-select-all"]').check()
await page.waitForSelector('[data-testid="dlq-bulk-bar"]', { timeout: 5000 })
await page.locator('[data-testid="dlq-bulk-replay-btn"]').click()
await page.locator('[data-testid="confirm-ok-btn"]').click()
await page.waitForTimeout(300)
check('Bulk DLQ Replay invokes replay endpoints', dlqReplayed.length === 2, JSON.stringify(dlqReplayed))

await page.locator('[data-testid="dlq-select-all"]').check()
await page.locator('[data-testid="dlq-bulk-delete-btn"]').click()
await page.waitForSelector('[data-testid="confirm-cancel-btn"]', { timeout: 5000 })
const focusedOnDlqDel = await page.evaluate(() => document.activeElement?.getAttribute('data-testid'))
check('Bulk DLQ Delete (danger:true) focuses Cancel by default', focusedOnDlqDel === 'confirm-cancel-btn', `got=${focusedOnDlqDel}`)
await page.locator('[data-testid="confirm-ok-btn"]').click()
await page.waitForTimeout(300)
check('Bulk DLQ Delete invokes delete endpoints', dlqDeleted.length === 2, JSON.stringify(dlqDeleted))

// ── 3. Node Detail Route ────────────────────────────────────────────────────
await page.locator('[data-testid="worker-link-trishul-ram-worker-0"]').click()
await page.waitForSelector('[data-testid="node-detail-page"]', { timeout: 10000 })
const nodeTitle = (await page.locator('[data-testid="node-detail-title"]').textContent())?.trim()
check('NodeDetailPage resolves worker by worker_id', nodeTitle === 'trishul-ram-worker-0', `got=${nodeTitle}`)
check('NodeDetailPage shows LogBufferHub scope notice', await page.locator('[data-testid="node-log-scope-note"]').isVisible())

// ── 4. Pipeline Detail: 202 Receipt + 5 Tabs + Stopping Transition ──────────
await page.goto(`${BASE}/#/pipelines/sftp-pm-to-kafka?tab=runs`, { waitUntil: 'networkidle', timeout: 15000 })
await page.waitForSelector('[data-testid="detail-runs-table"]', { timeout: 10000 })

// Trigger 202 Run Now -> receipt banner
await page.locator('[data-testid="detail-run-now-btn"]').click()
await page.waitForSelector('[data-testid="detail-receipt-banner"]', { timeout: 5000 })
const opReceipt = (await page.locator('[data-testid="detail-receipt-op-id"]').textContent())?.trim()
check('202 Run Now shows operation_id receipt banner', opReceipt === 'op-a1b2c', `got=${opReceipt}`)

// Click View operations link -> Operations tab + SQL filters
await page.locator('[data-testid="detail-receipt-ops-link"]').click()
await page.waitForSelector('[data-testid="detail-operations-table"]', { timeout: 5000 })
await page.locator('[data-testid="ops-state-filter"]').selectOption('failed')
await page.waitForTimeout(250)
check(
  'Operations state filter sends ?state=failed query',
  opsQueries.some((q) => q.state === 'failed'),
  JSON.stringify(opsQueries),
)

// Config tab (read-only CM6)
await page.locator('[data-testid="detail-tab-config"]').click()
await page.waitForSelector('[data-testid="detail-config-editor"] .cm-content', { timeout: 5000 })
const cfgText = (await page.locator('[data-testid="detail-config-editor"] .cm-content').textContent()) || ''
check('Config tab renders masked YAML in CM6', cfgText.includes('sftp-pm-to-kafka'))

// Versions tab: Compare Myers diff + confirmed Rollback
await page.locator('[data-testid="detail-tab-versions"]').click()
await page.waitForSelector('[data-testid="version-compare-btn-1"]', { timeout: 5000 })
await page.locator('[data-testid="version-compare-btn-1"]').click()
await page.waitForSelector('[data-testid="version-yaml-diff"]', { timeout: 5000 })
const diffStats = (await page.locator('[data-testid="version-yaml-diff-stats"]').textContent()) || ''
check('Versions Compare modal shows Myers diff stats', diffStats.includes('+1') && diffStats.includes('-1'), diffStats)
await page.keyboard.press('Escape')
await page.waitForTimeout(150)

await page.locator('[data-testid="version-rollback-btn-1"]').click()
await page.waitForSelector('[data-testid="confirm-cancel-btn"]', { timeout: 5000 })
const focusedOnRollback = await page.evaluate(() => document.activeElement?.getAttribute('data-testid'))
check('Rollback ConfirmDialog (danger:true) focuses Cancel', focusedOnRollback === 'confirm-cancel-btn', `got=${focusedOnRollback}`)
await page.locator('[data-testid="confirm-ok-btn"]').click()
await page.waitForTimeout(250)
check('Confirmed Rollback posts ?version=1', rollbackCalls.includes(1), JSON.stringify(rollbackCalls))

// Alerts tab: CRUD + Alert Evaluation History
await page.locator('[data-testid="detail-tab-alerts"]').click()
await page.waitForSelector('[data-testid="detail-alerts-table"]', { timeout: 5000 })
const historyRows = await page.locator('[data-testid="alert-history-row"]').count()
check('Alerts tab renders Alert Evaluation History rows', historyRows === 2, `rows=${historyRows}`)

await page.locator('[data-testid="add-alert-btn"]').click()
await page.locator('[data-testid="alert-name-input"]').fill('latency-spike')
await page.locator('[data-testid="alert-condition-input"]').fill('records_skipped > 50')
await page.locator('[data-testid="alert-webhook-input"]').fill('https://hooks.example.com/spike')
await page.locator('[data-testid="alert-save-btn"]').click()
await page.waitForTimeout(250)
const alertRowCountAfterAdd = await page.locator('[data-testid="detail-alerts-table"] tbody tr').count()
check('Add Alert modal creates new alert rule', alertRowCountAfterAdd === 2, `rows=${alertRowCountAfterAdd}`)

await page.locator('[data-testid="alert-delete-btn-1"]').click()
await page.waitForSelector('[data-testid="confirm-ok-btn"]', { timeout: 5000 })
await page.locator('[data-testid="confirm-ok-btn"]').click()
await page.waitForTimeout(250)
const alertRowCountAfterDel = await page.locator('[data-testid="detail-alerts-table"] tbody tr').count()
check('Confirmed Delete removes alert rule', alertRowCountAfterDel === 1, `rows=${alertRowCountAfterDel}`)

// Stopping transition state banner
stoppingMode = true
await page.locator('[data-testid="detail-refresh-btn"]').click()
await page.waitForSelector('[data-testid="detail-transition-banner"]', { timeout: 5000 })
const transitionText = (await page.locator('[data-testid="detail-transition-banner"]').textContent()) || ''
check('Stopping state shows transition banner', transitionText.includes('Stopping'), transitionText)

check('zero page errors', pageErrors.length === 0, JSON.stringify(pageErrors))
check('zero console errors', consoleErrors.length === 0, JSON.stringify(consoleErrors))

const ok = failureCount() === 0
console.log(ok ? 'ALL CHECKS PASSED' : 'CHECKS FAILED')
await browser.close()
process.exit(ok ? 0 : 1)
