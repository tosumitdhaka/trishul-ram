// Wave 1 boot smoke for tram/ui-next:
// - Zero console/page/request errors and zero CSP violations under real TRAM CSP header
// - /api/meta version parity with tram/ui-next/package.json (and cached once)
// - Legacy hash redirect shim preserves query strings
// - Every Wave 1 route renders with exactly one visible <h1>
import { readFileSync } from 'node:fs'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { chromium } from '../lib/playwright.mjs'
import { installFixtures } from '../lib/stub.mjs'
import { check, failureCount } from '../lib/check.mjs'

const BASE = process.env.TRAM_BROWSER_BASE || 'http://127.0.0.1:8899/ui-next'
const here = dirname(fileURLToPath(import.meta.url))
const UI_NEXT_PKG = JSON.parse(readFileSync(join(here, '..', '..', '..', 'tram', 'ui-next', 'package.json'), 'utf8'))
const EXPECTED_VERSION = UI_NEXT_PKG.version
const META_FIXTURE = JSON.parse(readFileSync(join(here, '..', 'fixtures', 'meta.json'), 'utf8'))

const browser = await chromium.launch({ headless: true, args: ['--no-sandbox', '--disable-dev-shm-usage'] })
const page = await browser.newPage({ viewport: { width: 1280, height: 800 } })

const pageErrors = []
const consoleErrors = []
const failedRequests = []
const cspViolations = []
let metaHits = 0

page.on('pageerror', (e) => pageErrors.push(String(e)))
page.on('console', (m) => {
  if (m.type() === 'error') consoleErrors.push(m.text())
  if (/Content Security Policy/i.test(m.text())) cspViolations.push(m.text())
})
page.on('requestfailed', (req) => {
  failedRequests.push({ url: req.url(), failure: req.failure()?.errorText ?? 'unknown' })
})

await page.addInitScript(() => {
  window.__TRAM_CSP_VIOLATIONS__ = []
  document.addEventListener('securitypolicyviolation', (e) => {
    window.__TRAM_CSP_VIOLATIONS__.push({
      directive: e.violatedDirective,
      blockedURI: e.blockedURI,
    })
  })
})

await installFixtures(page, {
  onRoute: async ({ pathname }) => {
    if (pathname === '/api/meta') metaHits += 1
    return false
  },
})

// ── Boot & version parity ────────────────────────────────────────────────────
await page.goto(`${BASE}/#/dashboard`, { waitUntil: 'networkidle', timeout: 15000 })
await page.waitForSelector('[data-testid="sidebar-version"]', { timeout: 10000 })

const sidebarVer = (await page.locator('[data-testid="sidebar-version"]').textContent())?.trim()
check('meta.json matches tram/ui-next/package.json', META_FIXTURE.version === EXPECTED_VERSION, `fixture=${META_FIXTURE.version}, pkg=${EXPECTED_VERSION}`)
check('sidebar shows expected version', sidebarVer === `v${EXPECTED_VERSION}`, `got=${sidebarVer}`)
check('/api/meta fetched once (cached)', metaHits === 1, `hits=${metaHits}`)

// ── Legacy hash redirect shim ────────────────────────────────────────────────
await page.goto(`${BASE}/#detail/sftp-pm-to-kafka?tab=runs`, { waitUntil: 'networkidle', timeout: 15000 })
await page.waitForFunction(() => window.location.hash.includes('#/pipelines/sftp-pm-to-kafka?tab=runs'), { timeout: 5000 })
check('legacy #detail/:name redirects preserving query', page.url().includes('#/pipelines/sftp-pm-to-kafka?tab=runs'), page.url())

await page.goto(`${BASE}/#wizard?return=dashboard`, { waitUntil: 'networkidle', timeout: 15000 })
await page.waitForFunction(() => window.location.hash.includes('#/create?return=dashboard'), { timeout: 5000 })
check('legacy #wizard redirects to #/create preserving query', page.url().includes('#/create?return=dashboard'), page.url())

await page.goto(`${BASE}/#templates`, { waitUntil: 'networkidle', timeout: 15000 })
await page.waitForFunction(() => window.location.hash.includes('#/pipelines/templates'), { timeout: 5000 })
check('legacy #templates redirects to #/pipelines/templates', page.url().includes('#/pipelines/templates'), page.url())

// ── Wave 1 routes: each renders cleanly with exactly one visible <h1> ────────
const ROUTES = [
  ['#/dashboard', 'Dashboard'],
  ['#/runs', 'Run History'],
  ['#/runs/5d1c9b34-2f8a-4e07-9c21-8b4f0a6d3e11', 'Run 5d1c9b34-2f8'],
  ['#/schemas', 'Schemas'],
  ['#/mibs', 'MIB Modules'],
  ['#/plugins', 'Plugins'],
  ['#/settings', 'Settings'],
  ['#/audit', 'Audit Log'],
]

for (const [hash, expectedPrefix] of ROUTES) {
  await page.evaluate((h) => { window.location.hash = h }, hash)
  await page.waitForFunction(
    (prefix) => {
      const h1s = Array.from(document.querySelectorAll('h1')).filter((el) => {
        const s = getComputedStyle(el)
        return s.display !== 'none' && s.visibility !== 'hidden'
      })
      return h1s.length === 1 && (h1s[0].textContent || '').trim().startsWith(prefix)
    },
    expectedPrefix,
    { timeout: 10000 },
  )
  const h1Count = await page.evaluate(() =>
    Array.from(document.querySelectorAll('h1')).filter((el) => {
      const s = getComputedStyle(el)
      return s.display !== 'none' && s.visibility !== 'hidden'
    }).length,
  )
  check(`${hash} renders with exactly 1 visible <h1>`, h1Count === 1, `count=${h1Count}`)
}

const domCspViolations = await page.evaluate(() => window.__TRAM_CSP_VIOLATIONS__ || [])
const realFailures = failedRequests.filter((f) => !/net::ERR_ABORTED/.test(f.failure))

check('zero CSP violations under TRAM CSP header', cspViolations.length === 0 && domCspViolations.length === 0, JSON.stringify({ cspViolations, domCspViolations }))
check('zero page errors', pageErrors.length === 0, JSON.stringify(pageErrors))
check('zero console errors', consoleErrors.length === 0, JSON.stringify(consoleErrors))
check('zero failed requests', realFailures.length === 0, JSON.stringify(realFailures))

const ok = failureCount() === 0
console.log(ok ? 'ALL CHECKS PASSED' : 'CHECKS FAILED')
await browser.close()
process.exit(ok ? 0 : 1)
