// Hold the real upload response beyond the polling timeout without changing
// time for unrelated runs-filter / MIB smoke scenarios.
import assert from 'node:assert/strict'
import { chromium } from '../lib/playwright.mjs'
import { installFixtures, json } from '../lib/stub.mjs'

const base = process.env.TRAM_BROWSER_BASE || 'http://127.0.0.1:8899/ui-next'
const browser = await chromium.launch({ headless: true, args: ['--no-sandbox', '--disable-dev-shm-usage'] })
try {
  const page = await browser.newPage()
  await page.clock.install()
  let release
  const gate = new Promise(resolve => { release = resolve })
  await installFixtures(page, { onRoute: async ({ pathname, route }) => {
    if (pathname !== '/api/schemas/upload' || route.request().method() !== 'POST') return false
    await gate
    await route.fulfill(json({ ok: true }))
    return true
  } })
  await page.goto(base + '/#/schemas')
  const uploading = page.waitForRequest(r => new URL(r.url()).pathname === '/api/schemas/upload')
  await page.getByTestId('schema-file-input').setInputFiles({
    name: 'slow-schema.json', mimeType: 'application/json', buffer: Buffer.from('{}'),
  })
  const request = await uploading
  assert.match(request.headers()['content-type'], /multipart\/form-data/)
  await page.clock.fastForward(20_000)
  release()
  await page.getByTestId('toast-stack').getByText('Uploaded 1 schema file', { exact: true }).waitFor()
} finally {
  await browser.close()
}
