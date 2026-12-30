// Exercise the built hashed chunk, not a mocked React boundary.
import assert from 'node:assert/strict'
import { chromium } from '../lib/playwright.mjs'
import { installFixtures } from '../lib/stub.mjs'

const base = process.env.TRAM_BROWSER_BASE || 'http://127.0.0.1:8899/ui-next'
const browser = await chromium.launch({ headless: true, args: ['--no-sandbox', '--disable-dev-shm-usage'] })
try {
  const page = await browser.newPage()
  await installFixtures(page)
  let requests = 0
  await page.route(/\/assets\/SettingsPage-[^/]+\.js(?:\?.*)?$/, async route => {
    requests++
    if (requests === 1) return route.abort('failed')
    return route.continue()
  })
  await page.goto(base + '/#/settings')
  const fallback = page.getByTestId('error-boundary')
  await fallback.getByRole('button', { name: 'Reload page' }).waitFor()
  assert.equal(requests, 1)
  await fallback.getByRole('button', { name: 'Reload page' }).click()
  await page.getByRole('heading', { name: 'Settings', exact: true }).waitFor()
  assert.ok(requests >= 2, 'reload requests the failed route chunk again')
  assert.equal(new URL(page.url()).hash, '#/settings')
  assert.equal(await fallback.count(), 0)
} finally {
  await browser.close()
}
