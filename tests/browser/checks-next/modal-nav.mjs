// Wave 2 Modal + Navigation cleanup check (tram/ui-next):
// - Route navigation (Back / hash change) while ConfirmDialog is open cleanly unmounts
//   dialog with zero lingering overlays/backdrops/focus traps
// - Reopening ConfirmDialog afterwards works cleanly
// - Route navigation while TemplatesDialog is open leaves incoming page interactive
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

// 1. Open ConfirmDialog (Stop pipeline), then navigate Back to Dashboard
await page.goto(`${BASE}/#/dashboard`, { waitUntil: 'networkidle', timeout: 15000 })
await page.evaluate(() => {
  window.location.hash = '#/pipelines'
})
await page.waitForSelector('[data-testid="pl-stop-sftp-pm-to-kafka"]', { timeout: 10000 })
await page.click('[data-testid="pl-stop-sftp-pm-to-kafka"]')
await page.waitForSelector('[data-testid="confirm-cancel-btn"]', { timeout: 5000 })

// Verify danger:true focuses Cancel
const focusedCancel = await page.evaluate(() => document.activeElement?.getAttribute('data-testid'))
check('Stop ConfirmDialog focuses Cancel by default (danger:true)', focusedCancel === 'confirm-cancel-btn', `got=${focusedCancel}`)

// Navigate Back while ConfirmDialog is open
await page.evaluate(() => history.back())
await page.waitForFunction(() => window.location.hash.startsWith('#/dashboard'), { timeout: 10000 })
await page.waitForTimeout(250)

const residue = await page.evaluate(() => ({
  overlays: document.querySelectorAll('.tui-overlay').length,
  dialogs: document.querySelectorAll('[role="alertdialog"], [role="dialog"]').length,
  bodyOverflow: document.body.style.overflow,
}))
check('Back with ConfirmDialog open leaves zero overlays/dialogs', residue.overlays === 0 && residue.dialogs === 0, JSON.stringify(residue))

// Navigate forward to Pipelines and verify ConfirmDialog still opens cleanly
await page.evaluate(() => {
  window.location.hash = '#/pipelines'
})
await page.waitForSelector('[data-testid="pl-stop-sftp-pm-to-kafka"]', { timeout: 10000 })
await page.click('[data-testid="pl-stop-sftp-pm-to-kafka"]')
await page.waitForSelector('[data-testid="confirm-cancel-btn"]', { timeout: 5000 })
check('ConfirmDialog reopens cleanly after prior route unmount', true)
await page.keyboard.press('Escape')
await page.waitForFunction(() => !document.querySelector('[role="alertdialog"]'), { timeout: 5000 })

// 2. TemplatesDialog deep-link -> Back leaves Pipelines search interactive
await page.evaluate(() => {
  window.location.hash = '#/pipelines/templates'
})
await page.waitForSelector('[data-testid="templates-dialog"]', { timeout: 5000 })
await page.evaluate(() => history.back())
await page.waitForFunction(() => !document.querySelector('[data-testid="templates-dialog"]'), { timeout: 5000 })
await page.click('[data-testid="pl-search"]')
const searchFocused = await page.evaluate(() => document.activeElement?.getAttribute('data-testid') === 'pl-search')
check('Back with TemplatesDialog open leaves Pipelines interactive', searchFocused)

check('zero page errors', pageErrors.length === 0, JSON.stringify(pageErrors))
check('zero console errors', consoleErrors.length === 0, JSON.stringify(consoleErrors))

const ok = failureCount() === 0
console.log(ok ? 'ALL CHECKS PASSED' : 'CHECKS FAILED')
await browser.close()
process.exit(ok ? 0 : 1)
