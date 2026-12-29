import assert from 'node:assert/strict'
import { chromium } from './playwright.mjs'
import { installFixtures, json } from './stub.mjs'

export async function runRaces(next) {
  const browser = await chromium.launch({ headless: true, args: ['--no-sandbox', '--disable-dev-shm-usage'] })
  const page = await browser.newPage()
  let release, fail = false
  const gate = new Promise(r => { release = r })
  try {
    await installFixtures(page, { onRoute: async ({ route, pathname, fixtures, url }) => {
      const filtered = url.searchParams.get('status')
      if (pathname === '/api/runs/count') {
        await route.fulfill(json({ total: filtered ? 1 : 201 }))
      } else if (pathname === '/api/runs') {
        const row = id => ({ ...fixtures.runs[0], run_id: id + '-fixture' })
        if (url.searchParams.get('offset') === '200') {
          await gate
          await route.fulfill(json([row('obsolete')]))
        } else if (filtered) {
          await route.fulfill(fail ? json({ detail: 'temporary outage' }, 503) : json([row('filtered')]))
        } else {
          await route.fulfill(json(Array.from({ length: 200 }, (_, i) => row(String(i).padStart(8, '0')))))
        }
      } else return false
      return true
    } })
    await page.goto(process.env.TRAM_BROWSER_BASE + (next ? '/#/runs' : '/#runs'), { waitUntil: 'domcontentloaded' })
    const more = next ? page.getByTestId('runs-load-more-btn') : page.locator('#runs-more-btn')
    const status = next ? page.getByTestId('runs-filter-status') : page.locator('#runs-status')
    await more.waitFor({ state: 'visible' })
    const older = page.waitForRequest(r => new URL(r.url()).searchParams.get('offset') === '200')
    await more.click(); const held = await older
    await status.selectOption('failed')
    await page.getByRole('link', { name: 'filtered', exact: true }).waitFor()
    const done = page.waitForResponse(r => r.request() === held)
    release(); await done
    await page.waitForTimeout(150)
    assert.equal(await page.getByRole('link', { name: 'obsolete', exact: true }).count(), 0)
    assert.equal(await page.getByRole('link', { name: 'filtered', exact: true }).count(), 1)
    if (next) {
      fail = true
      await status.selectOption('success')
      await page.getByRole('alert').filter({ hasText: 'Could not load run history' }).waitFor()
      assert.equal(await page.getByText('No runs match the current filters.').count(), 0)
      fail = false
      await page.getByRole('button', { name: 'Retry', exact: true }).click()
      await page.getByRole('link', { name: 'filtered', exact: true }).waitFor()
    }
    console.log('PASS old page never appears under a newer run filter')
  } finally { await browser.close() }
}
