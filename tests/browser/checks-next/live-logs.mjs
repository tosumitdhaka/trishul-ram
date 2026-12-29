// Wave 3 live-logs check for tram/ui-next:
// - POST /api/auth/ws-ticket exchange ({ pipeline })
// - WS /api/pipelines/{name}/logs/stream via page.routeWebSocket()
// - Initial tail=100 render, live log append, level filter reconnect (fresh ticket),
//   Pause/Resume buffering, 15s heartbeat indicator, and clean socket close on drawer close/nav
// - RunDetailPage Live Logs button pre-populates run_id
import { chromium } from '../lib/playwright.mjs'
import { installFixtures, json } from '../lib/stub.mjs'
import { check, failureCount } from '../lib/check.mjs'

const BASE = process.env.TRAM_BROWSER_BASE || 'http://127.0.0.1:8899/ui-next'

const browser = await chromium.launch({ headless: true, args: ['--no-sandbox', '--disable-dev-shm-usage'] })
const page = await browser.newPage({ viewport: { width: 1280, height: 800 } })

await page.clock.install()

const pageErrors = []
const consoleErrors = []
page.on('pageerror', (e) => pageErrors.push(String(e)))
page.on('console', (m) => {
  if (m.type() === 'error') consoleErrors.push(m.text())
})

const ticketRequests = []
const wsConnections = []
let closedSockets = 0
let activeWs = null
let filteredConnected
const filteredSocket = new Promise(resolve => { filteredConnected = resolve })

await installFixtures(page, {
  onRoute: async ({ route, pathname }) => {
    if (pathname === '/api/auth/ws-ticket' && route.request().method() === 'POST') {
      const body = route.request().postDataJSON()
      ticketRequests.push(body)
      const ticket = `mock-ticket-${ticketRequests.length}`
      await route.fulfill(json({ ticket, pipeline: body.pipeline, expires_in: 30 }))
      return true
    }
    return false
  },
})

await page.routeWebSocket(/\/api\/pipelines\/[^/]+\/logs\/stream/, (ws) => {
  const u = new URL(ws.url())
  wsConnections.push({
    pathname: u.pathname,
    ticket: u.searchParams.get('ticket'),
    tail: u.searchParams.get('tail'),
    level: u.searchParams.get('level'),
    run_id: u.searchParams.get('run_id'),
  })
  if (u.searchParams.get('level') === 'ERROR') filteredConnected()
  activeWs = ws
  ws.onClose(() => {
    closedSockets += 1
  })

  // Send initial tail entries immediately
  ws.send(
    JSON.stringify({
      timestamp: '2026-09-22T06:30:01Z',
      level: 'INFO',
      logger: 'tram.executor',
      message: 'Initial tail line 1',
    }),
  )
  ws.send(
    JSON.stringify({
      timestamp: '2026-09-22T06:30:02Z',
      level: 'ERROR',
      logger: 'tram.sink.kafka',
      message: 'Initial tail line 2 (error)',
    }),
  )
})

// ── 1. Open Live Logs from PipelineDetailPage ───────────────────────────────
await page.goto(`${BASE}/#/pipelines/sftp-pm-to-kafka`, { waitUntil: 'networkidle', timeout: 15000 })
await page.waitForSelector('[data-testid="detail-live-logs-btn"]', { timeout: 10000 })
await page.locator('[data-testid="detail-live-logs-btn"]').click()
await page.waitForSelector('[data-testid="live-log-drawer"]', { timeout: 5000 })
await page.waitForFunction(
  () => document.querySelectorAll('[data-testid="live-log-line"]').length >= 2,
  { timeout: 5000 },
)

check(
  'POST /api/auth/ws-ticket called with pipeline',
  ticketRequests.length === 1 && ticketRequests[0]?.pipeline === 'sftp-pm-to-kafka',
  JSON.stringify(ticketRequests),
)
check(
  'WS URL carries minted ticket and tail=100',
  wsConnections[0]?.ticket === 'mock-ticket-1' && wsConnections[0]?.tail === '100',
  JSON.stringify(wsConnections[0]),
)

// ── 2. Live log append + Heartbeat indicator ────────────────────────────────
activeWs.send(
  JSON.stringify({
    timestamp: '2026-09-22T06:30:05Z',
    level: 'WARNING',
    logger: 'tram.transform',
    message: 'Live appended warning line',
  }),
)
activeWs.send(JSON.stringify({ type: 'heartbeat' }))

await page.waitForFunction(
  () => document.querySelectorAll('[data-testid="live-log-line"]').length === 3,
  { timeout: 5000 },
)
const heartbeatText = (await page.locator('[data-testid="live-log-heartbeat"]').textContent()) || ''
check('live log appended to output', true)
check('heartbeat indicator updates on heartbeat message', heartbeatText.includes('Heartbeat #1'), heartbeatText)

// Hold the browser clock so pause definitely lands inside a pending batch.
// A heartbeat, sent after the log on the same socket, acknowledges receipt.
await page.clock.pauseAt(new Date((await page.evaluate(() => Date.now())) + 1000))
activeWs.send(JSON.stringify({ message: 'Queued immediately before pause' }))
activeWs.send(JSON.stringify({ type: 'heartbeat' }))
await page.getByTestId('live-log-heartbeat').filter({ hasText: 'Heartbeat #2' }).waitFor()
const rows = page.getByTestId('live-log-line')
check('received log waits for batch deadline', await rows.count() === 3)
await page.getByTestId('live-log-pause-btn').dispatchEvent('click')
activeWs.send(
  JSON.stringify({
    timestamp: '2026-09-22T06:30:06Z',
    level: 'INFO',
    logger: 'tram.executor',
    message: 'Buffered while paused',
  }),
)
await page.clock.runFor(300)
const linesWhilePaused = await page.locator('[data-testid="live-log-line"]').count()
check('Pause holds incoming live lines in buffer', linesWhilePaused === 4 && (await rows.last().textContent()).includes('Queued immediately before pause'), `lines=${linesWhilePaused}`)

await page.getByTestId('live-log-pause-btn').dispatchEvent('click')
await page.waitForFunction(
  () => document.querySelectorAll('[data-testid="live-log-line"]').length === 5,
  { timeout: 5000 },
)
check('Resume appends buffered lines in order', (await rows.last().textContent()).includes('Buffered while paused'))

// ── 4. Level filter reconnects with fresh ticket ────────────────────────────
activeWs.send(JSON.stringify({ message: 'Previous filter pending' }))
activeWs.send(JSON.stringify({ type: 'heartbeat' }))
await page.getByTestId('live-log-heartbeat').filter({ hasText: 'Heartbeat #3' }).waitFor()
await page.locator('[data-testid="live-log-level-select"]').selectOption('ERROR')
await filteredSocket
// Resume real-time advancement for the new socket's initial batch.
await page.clock.resume()
await page.waitForFunction(
  () => document.querySelectorAll('[data-testid="live-log-line"]').length === 2,
  { timeout: 5000 },
)
check('new stream contains no pending lines from the previous filter', !(await rows.allTextContents()).some(t => t.includes('Previous filter pending')))
check(
  'Level filter mints fresh ticket and passes level=ERROR',
  ticketRequests.length === 2 && wsConnections[1]?.ticket === 'mock-ticket-2' && wsConnections[1]?.level === 'ERROR',
  JSON.stringify({ ticketRequests, ws1: wsConnections[1] }),
)

// ── 5. Closing drawer cleanly closes WebSocket ──────────────────────────────
const closedBefore = closedSockets
await page.keyboard.press('Escape')
await page.waitForTimeout(200)
check('Closing drawer cleanly closes WebSocket', closedSockets > closedBefore, `before=${closedBefore}, after=${closedSockets}`)

// ── 6. RunDetailPage Live Logs button pre-populates run_id ──────────────────
const runId = '5d1c9b34-2f8a-4e07-9c21-8b4f0a6d3e11'
// Leave the route with the re-opened stream still receiving events.
await page.getByTestId('detail-live-logs-btn').click()
await rows.nth(1).waitFor()
const closedBeforeNav = closedSockets
activeWs.send(JSON.stringify({ message: 'Previous route pending' }))
await page.evaluate(hash => { window.location.hash = hash }, '#/runs/' + runId)
await page.waitForSelector('[data-testid="run-detail-live-logs-btn"]', { timeout: 10000 })
await page.locator('[data-testid="run-detail-live-logs-btn"]').click()
await page.waitForSelector('[data-testid="live-log-drawer"]', { timeout: 5000 })
await rows.nth(1).waitFor()
check('navigation closes the old stream and drops its pending lines',
  closedSockets > closedBeforeNav && !(await rows.allTextContents()).some(t => t.includes('Previous route pending')))
check(
  'RunDetailPage Live Logs passes run_id to WS stream',
  wsConnections.some((c) => c.run_id === runId),
  JSON.stringify(wsConnections),
)

// ── 7. WS close code 1008 (Forbidden) stops reconnecting permanently ────────
const ticketsBefore1008 = ticketRequests.length
const wsCountBefore1008 = wsConnections.length
activeWs.close({ code: 1008, reason: 'Forbidden' })
await page.waitForSelector('[data-testid="live-log-error"]', { timeout: 5000 })
const errorBanner1008 = (await page.locator('[data-testid="live-log-error"]').textContent()) || ''
await page.waitForTimeout(1400)
check(
  'WS close 1008 shows error and does not reconnect or mint new tickets',
  errorBanner1008.includes('Forbidden') &&
    ticketRequests.length === ticketsBefore1008 &&
    wsConnections.length === wsCountBefore1008,
  JSON.stringify({
    errorBanner1008,
    ticketsBefore1008,
    ticketsAfter1008: ticketRequests.length,
    wsCountBefore1008,
    wsCountAfter1008: wsConnections.length,
  }),
)

check('zero page errors', pageErrors.length === 0, JSON.stringify(pageErrors))
check('zero console errors', consoleErrors.length === 0, JSON.stringify(consoleErrors))

const ok = failureCount() === 0
console.log(ok ? 'ALL CHECKS PASSED' : 'CHECKS FAILED')
await browser.close()
process.exit(ok ? 0 : 1)
