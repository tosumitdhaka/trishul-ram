// Wave 3 dependency graph check for tram/ui-next:
// - Renders pipelines_graph.json nodes and A-feeds-B edges
// - Search/highlight dims non-matching nodes
// - Click and keyboard (Enter) navigation open #/pipelines/:name
import { chromium } from '../lib/playwright.mjs'
import { installFixtures } from '../lib/stub.mjs'
import { check, failureCount } from '../lib/check.mjs'

const BASE = process.env.TRAM_BROWSER_BASE || 'http://127.0.0.1:8899/ui-next'

const browser = await chromium.launch({ headless: true, args: ['--no-sandbox', '--disable-dev-shm-usage'] })
const page = await browser.newPage({ viewport: { width: 1280, height: 800 } })

const pageErrors = []
const consoleErrors = []
page.on('pageerror', (e) => pageErrors.push(String(e)))
page.on('console', (m) => {
  if (m.type() === 'error') consoleErrors.push(m.text())
})

await installFixtures(page)

// Verify PipelinesPage links to #/graph
await page.goto(`${BASE}/#/pipelines`, { waitUntil: 'networkidle', timeout: 15000 })
await page.waitForSelector('[data-testid="pl-graph-btn"]', { timeout: 10000 })
await page.locator('[data-testid="pl-graph-btn"]').click()
await page.waitForSelector('[data-testid="graph-svg"]', { timeout: 10000 })

// Verify nodes & edges from pipelines_graph.json
const nodeA = page.locator('[data-testid="graph-node-sftp-pm-to-kafka"]')
const nodeB = page.locator('[data-testid="graph-node-snmp-to-kafka"]')
const nodeC = page.locator('[data-testid="graph-node-kafka-to-postgres"]')
check('Graph renders all 3 pipeline nodes', (await nodeA.isVisible()) && (await nodeB.isVisible()) && (await nodeC.isVisible()))

const edgeCount = await page.locator('[data-testid="graph-edge"]').count()
const svgText = (await page.locator('[data-testid="graph-svg"]').textContent()) || ''
check('Graph renders 2 A-feeds-B edges', edgeCount === 2, `edges=${edgeCount}`)
check('Edge labels include via_type and sanitized target', svgText.includes('kafka: pm.metrics') && svgText.includes('kafka: snmp.traps'), svgText)

// Search highlight
await page.locator('[data-testid="graph-search-input"]').fill('pm.metrics')
const opacityA = await nodeA.getAttribute('opacity')
const opacityB = await nodeB.getAttribute('opacity')
check('Search highlights matching chain and dims unrelated nodes', opacityA === '1' && opacityB === '0.3', `A=${opacityA}, B=${opacityB}`)
await page.locator('[data-testid="graph-search-input"]').fill('')

// Click navigation -> #/pipelines/sftp-pm-to-kafka
await nodeA.click()
await page.waitForFunction(() => window.location.hash.includes('#/pipelines/sftp-pm-to-kafka'), { timeout: 5000 })
check('Click on graph node navigates to Pipeline Detail', page.url().includes('#/pipelines/sftp-pm-to-kafka'), page.url())

// Keyboard navigation (Enter) -> #/pipelines/snmp-to-kafka
await page.goto(`${BASE}/#/graph`, { waitUntil: 'networkidle', timeout: 15000 })
await page.waitForSelector('[data-testid="graph-node-snmp-to-kafka"]', { timeout: 10000 })
await page.locator('[data-testid="graph-node-snmp-to-kafka"]').focus()
await page.keyboard.press('Enter')
await page.waitForFunction(() => window.location.hash.includes('#/pipelines/snmp-to-kafka'), { timeout: 5000 })
check('Keyboard Enter on focused graph node navigates to Pipeline Detail', page.url().includes('#/pipelines/snmp-to-kafka'), page.url())

check('zero page errors', pageErrors.length === 0, JSON.stringify(pageErrors))
check('zero console errors', consoleErrors.length === 0, JSON.stringify(consoleErrors))

const ok = failureCount() === 0
console.log(ok ? 'ALL CHECKS PASSED' : 'CHECKS FAILED')
await browser.close()
process.exit(ok ? 0 : 1)
