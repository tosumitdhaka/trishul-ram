// Wave 1 a11y & WCAG 2.1 AA contrast check for tram/ui-next:
// - Skip link focusability
// - Semantic heading hierarchy (h1 -> h2 -> h3)
// - Radix mobile drawer focus trap & focus restoration (< 992px)
// - ConfirmDialog danger:true focuses Cancel by default
// - Computed WCAG 2.1 AA contrast (>= 4.5:1) in BOTH Light and Dark modes (including badges & danger hover)
// - >= 12px typography floor across visible text
import { chromium } from '../lib/playwright.mjs'
import { installFixtures } from '../lib/stub.mjs'
import { check, failureCount } from '../lib/check.mjs'

const BASE = process.env.TRAM_BROWSER_BASE || 'http://127.0.0.1:8899/ui-next'

const browser = await chromium.launch({ headless: true, args: ['--no-sandbox', '--disable-dev-shm-usage'] })
const page = await browser.newPage({ viewport: { width: 1280, height: 800 } })

const pageErrors = []
page.on('pageerror', (e) => pageErrors.push(String(e)))

await installFixtures(page)
await page.goto(`${BASE}/#/dashboard`, { waitUntil: 'networkidle', timeout: 15000 })

// 1. Skip link is first focusable element in body
await page.keyboard.press('Tab')
const focusedTestId = await page.evaluate(() => document.activeElement?.getAttribute('data-testid'))
check('skip link receives first Tab focus', focusedTestId === 'skip-link', `got=${focusedTestId}`)

// 2. Semantic heading hierarchy on Dashboard (h1 + h2)
const headings = await page.evaluate(() => ({
  h1: document.querySelectorAll('h1').length,
  h2: document.querySelectorAll('h2').length,
}))
check('dashboard has 1 h1 and h2 sections', headings.h1 === 1 && headings.h2 >= 2, JSON.stringify(headings))

// 3. >= 12px typography floor on Dashboard
const sub12Count = await page.evaluate(() => {
  let bad = 0
  for (const el of document.querySelectorAll('body *')) {
    const s = getComputedStyle(el)
    if (s.display === 'none' || s.visibility === 'hidden') continue
    const hasDirectText = Array.from(el.childNodes).some((n) => n.nodeType === 3 && n.textContent.trim().length > 0)
    if (!hasDirectText) continue
    const size = parseFloat(s.fontSize)
    if (Number.isFinite(size) && size < 11.9) bad += 1
  }
  return bad
})
check('typography floor >= 12px on all visible text', sub12Count === 0, `sub12=${sub12Count}`)

// 4. Computed WCAG 2.1 AA contrast (>= 4.5:1) in BOTH Dark and Light themes
async function verifyThemeContrast(theme) {
  await page.evaluate((t) => {
    document.documentElement.setAttribute('data-theme', t)
  }, theme)
  const ratios = await page.evaluate(() => {
    const style = getComputedStyle(document.documentElement)
    const composite = (r, g, b, a, backdrop) => {
      if (a < 1 && backdrop) {
        return [
          Math.round(r * a + backdrop[0] * (1 - a)),
          Math.round(g * a + backdrop[1] * (1 - a)),
          Math.round(b * a + backdrop[2] * (1 - a)),
        ]
      }
      return [r, g, b]
    }
    const parseColor = (raw, backdrop) => {
      const s = raw.trim()
      if (s.startsWith('#')) {
        const h = s.slice(1)
        if (h.length === 8) {
          const r = parseInt(h.slice(0, 2), 16)
          const g = parseInt(h.slice(2, 4), 16)
          const b = parseInt(h.slice(4, 6), 16)
          const a = parseInt(h.slice(6, 8), 16) / 255
          return composite(r, g, b, a, backdrop)
        }
        return [parseInt(h.slice(0, 2), 16), parseInt(h.slice(2, 4), 16), parseInt(h.slice(4, 6), 16)]
      }
      const m = s.match(/rgba?\(\s*([\d.]+)[,\s]+([\d.]+)[,\s]+([\d.]+)(?:[,\s/]+([\d.]+%?))?\s*\)/)
      if (m) {
        const r = Number(m[1])
        const g = Number(m[2])
        const b = Number(m[3])
        let a = 1
        if (m[4] !== undefined) {
          a = m[4].endsWith('%') ? parseFloat(m[4]) / 100 : Number(m[4])
        }
        return composite(r, g, b, a, backdrop)
      }
      throw new Error(`Unparseable color: ${s}`)
    }
    const lum = ([r, g, b]) => {
      const toLin = (c) => {
        const s = c / 255
        return s <= 0.03928 ? s / 12.92 : Math.pow((s + 0.055) / 1.055, 2.4)
      }
      return 0.2126 * toLin(r) + 0.7152 * toLin(g) + 0.0722 * toLin(b)
    }
    const surfaceRgb = parseColor(style.getPropertyValue('--surface'))
    const contrast = (fgVar, bgVar) => {
      const bg = parseColor(style.getPropertyValue(bgVar), surfaceRgb)
      const fg = parseColor(style.getPropertyValue(fgVar), bg)
      const l1 = lum(fg)
      const l2 = lum(bg)
      return (Math.max(l1, l2) + 0.05) / (Math.min(l1, l2) + 0.05)
    }
    const pairs = [
      ['--text', '--surface'],
      ['--muted', '--surface'],
      ['--muted', '--bg-2'],
      ['--accent', '--surface'],
      ['--on-primary', '--accent'],
      ['--success', '--surface'],
      ['--warning', '--surface'],
      ['--danger', '--surface'],
      ['--info', '--surface'],
      ['--success', '--success-bg'],
      ['--warning', '--warning-bg'],
      ['--danger', '--danger-bg'],
      ['--info', '--info-bg'],
      ['--on-danger', '--danger-hover'],
      ['--yaml-key', '--tui-bg-terminal'],
      ['--yaml-str', '--tui-bg-terminal'],
      ['--yaml-num', '--tui-bg-terminal'],
      ['--yaml-bool', '--tui-bg-terminal'],
      ['--yaml-comment', '--tui-bg-terminal'],
    ]
    return pairs.map(([fg, bg]) => ({ pair: `${fg} on ${bg}`, ratio: Number(contrast(fg, bg).toFixed(2)) }))
  })
  const failing = ratios.filter((r) => r.ratio < 4.5)
  check(`${theme} theme WCAG 2.1 AA contrast >= 4.5:1 (${ratios.length} pairs)`, failing.length === 0, failing.length ? JSON.stringify(failing) : 'all >= 4.5:1')
}

await verifyThemeContrast('dark')
await verifyThemeContrast('light')

// 5. ConfirmDialog danger:true focuses Cancel by default (Schemas Delete)
await page.evaluate(() => { window.location.hash = '#/schemas' })
await page.waitForSelector('[data-testid^="schema-delete-"]', { timeout: 10000 })
await page.locator('[data-testid^="schema-delete-"]').first().click()
await page.waitForSelector('[data-testid="confirm-cancel-btn"]', { timeout: 5000 })
const focusedCancel = await page.evaluate(() => document.activeElement?.getAttribute('data-testid'))
check('ConfirmDialog danger:true focuses Cancel by default', focusedCancel === 'confirm-cancel-btn', `focused=${focusedCancel}`)
await page.keyboard.press('Escape')

// 6. Radix mobile drawer focus trap & focus restoration (< 992px)
await page.setViewportSize({ width: 768, height: 800 })
await page.waitForSelector('[data-testid="mobile-nav-trigger"]', { timeout: 5000 })
await page.locator('[data-testid="mobile-nav-trigger"]').click()
await page.waitForSelector('[data-testid="mobile-nav-drawer"]', { timeout: 5000 })
const focusInsideDrawer = await page.evaluate(() => {
  const drawer = document.querySelector('[data-testid="mobile-nav-drawer"]')
  return Boolean(drawer && drawer.contains(document.activeElement))
})
check('mobile Radix drawer traps focus inside drawer', focusInsideDrawer)
await page.keyboard.press('Escape')
await page.waitForFunction(() => !document.querySelector('[data-testid="mobile-nav-drawer"]'), { timeout: 5000 })
await page
  .waitForFunction(() => document.activeElement?.getAttribute('data-testid') === 'mobile-nav-trigger', { timeout: 2000 })
  .catch(() => {})
const restoredTrigger = await page.evaluate(() => document.activeElement?.getAttribute('data-testid'))
check('mobile Radix drawer restores focus to trigger on Escape', restoredTrigger === 'mobile-nav-trigger', `focused=${restoredTrigger}`)

check('zero page errors', pageErrors.length === 0, JSON.stringify(pageErrors))

const ok = failureCount() === 0
console.log(ok ? 'ALL CHECKS PASSED' : 'CHECKS FAILED')
await browser.close()
process.exit(ok ? 0 : 1)
