// Drive the actual editor via the toolbar and keyboard, while controlling only
// HTTP responses. Use the template's exact name to catch accidental overwrites.
import assert from 'node:assert/strict'
import { editorSaveAuthority } from './editor-save-authority.mjs'
import { chromium } from './playwright.mjs'
import { installFixtures, json } from './stub.mjs'

export async function documentRaces(next) {
  const base = process.env.TRAM_BROWSER_BASE
  const browser = await chromium.launch({ headless: true, args: ['--no-sandbox', '--disable-dev-shm-usage'] })
  const page = await browser.newPage()
  const route = next ? '#/editor/my-pipeline' : '#editor/my-pipeline'
  const save = next ? page.getByRole('button', { name: 'Save', exact: true }) : page.locator('#editor-save-btn')
  const editor = next ? page.locator('.cm-content') : page.locator('#editor-textarea')
  const draftKey = next ? 'tram_v2_editor_draft' : 'tram_editor_draft'
  const text = () => next ? editor.textContent() : editor.inputValue()
  const replace = async value => {
    await editor.focus()
    await page.keyboard.press('ControlOrMeta+a')
    await page.keyboard.insertText(value)
  }
  let readCount = 0, releaseRead, releaseWrite, releaseDry
  const readGate = new Promise(r => { releaseRead = r })
  const writeGate = new Promise(r => { releaseWrite = r })
  const dryGate = new Promise(r => { releaseDry = r })
  let releaseRejected
  const rejectionGate = new Promise(r => { releaseRejected = r })
  const puts = []
  const yaml = 'name: my-pipeline\ndescription: server-only-document\n'
  try {
    await installFixtures(page, { onRoute: async ({ route: req, pathname }) => {
      if (pathname === '/api/pipelines/dry-run') {
        await dryGate
        await req.fulfill(json({ valid: true, issues: [] }))
        return true
      }
      if (pathname !== '/api/pipelines/my-pipeline') return false
      if (req.request().method() === 'GET') {
        if (++readCount === 1) {
          await readGate
          await req.fulfill(json({ detail: 'maintenance' }, 503))
        } else {
          // For Next, exercise a *real* delay beyond the former deadline.
          if (next && readCount === 2) await new Promise(r => setTimeout(r, 15_500))
          await req.fulfill(json({ name: 'my-pipeline', yaml }))
        }
      } else if (req.request().method() === 'PUT') {
        puts.push(req.request().postData())
        if (puts.length === 2) {
          await rejectionGate
          await req.fulfill(json({ detail: 'line 2: invalid submitted description' }, 422))
        } else if (puts.length === 3) {
          await req.abort('connectionreset')
        } else if (puts.length === 4) {
          await req.fulfill({ status: 200, contentType: 'text/html', body: '<html>No receipt</html>' })
        } else if (puts.length === 5) {
          await req.fulfill(json({ name: 'different-pipeline' }))
        } else {
          await writeGate
          await req.fulfill(json({ name: 'my-pipeline' }))
        }
      } else return false
      return true
    } })
    const initial = page.waitForRequest(r => r.url().includes('/api/pipelines/my-pipeline'))
    await page.goto(base + '/' + route, { waitUntil: 'domcontentloaded' })
    await initial
    assert.equal(await save.isDisabled(), true)
    await page.keyboard.press('ControlOrMeta+s')
    assert.equal(puts.length, 0)
    releaseRead()
    const retry = page.getByRole('button', { name: 'Retry', exact: true })
    await retry.waitFor()
    assert.equal(await save.isDisabled(), true)
    assert.equal(puts.length, 0)
    await retry.click()
    await page.waitForFunction(next => next
      ? document.querySelector('.cm-content')?.textContent.includes('server-only-document')
      : document.querySelector('#editor-textarea')?.value.includes('server-only-document'), next,
      { timeout: 35_000 })
    assert.match(await text(), /server-only-document/)
    if (!next) {
      await editor.focus()
      await page.keyboard.press('Escape')
      await page.keyboard.press('Tab')
      assert.equal(await editor.evaluate(el => document.activeElement === el), false)
    }
    const before = yaml + '# first edit'
    const after = yaml + '# newer unsaved edit'
    const dry = next ? page.getByTestId('editor-dry-run-btn') : page.locator('#editor-dry-run-btn')
    const dryStarted = page.waitForRequest(r => r.url().endsWith('/api/pipelines/dry-run'))
    await dry.click(); await dryStarted
    await replace(before)
    const dryEnded = page.waitForResponse(r => r.url().endsWith('/api/pipelines/dry-run'))
    releaseDry(); await dryEnded
    const put = page.waitForRequest(r => r.method() === 'PUT')
    await save.click(); await put
    await replace(after)
    const received = page.waitForResponse(r => r.request().method() === 'PUT')
    releaseWrite(); await received
    await page.waitForFunction(([key, value]) => JSON.parse(localStorage.getItem(key) || '{}').yaml === value,
      [draftKey, after])
    await page.getByText('Earlier version saved. Your newer edits are still unsaved.').waitFor()
    assert.equal(new URL(page.url()).hash, route)
    assert.deepEqual(puts, [before])
    assert.equal(await page.getByText('Dry run passed', { exact: false }).count(), 0)
    if (next) {
      const skip = page.getByTestId('skip-link')
      await skip.focus(); await page.keyboard.press('Enter')
      assert.equal(new URL(page.url()).hash, route)
      assert.equal(await page.evaluate(() => document.activeElement?.id), 'main-content')
      assert.match(await text(), /newer unsaved edit/)

    }
    const rejected = page.waitForRequest(r => r.method() === 'PUT')
    await save.click(); await rejected
    const newest = yaml + '# current unsaved revision'
    await replace(newest)
    releaseRejected()
    await page.getByText(/The earlier version was not saved: line 2: invalid submitted description/).waitFor()
    assert.match(await text(), /current unsaved revision/)
    assert.equal(await page.locator(next ? '.cm-lintRange-error' : '.editor-gutter-error').count(), 0)
    assert.equal(await page.evaluate(key => JSON.parse(localStorage.getItem(key)).yaml, draftKey), newest)
    assert.equal(await save.isEnabled(), true)
    assert.deepEqual(puts, [before, after])

    // A dropped receipt is different: keep draft and prohibit silent replay,
    // including the editor shortcut. Review acknowledgement never mutates.
    await save.click()
    const unknown = page.getByRole('alert').filter({ hasText: 'The server may have saved the earlier version' })
    await unknown.waitFor()
    assert.equal(await save.isDisabled(), true)
    await editor.focus(); await page.keyboard.press('ControlOrMeta+s')
    assert.deepEqual(puts, [before, after, newest])
    assert.match(await text(), /current unsaved revision/)
    assert.equal(await unknown.getByRole('link').getAttribute('target'), '_blank')
    await unknown.getByRole('button', { name: /I checked the saved state/ }).click()
    assert.equal(await save.isEnabled(), true)
    assert.deepEqual(puts, [before, after, newest])
    await save.click()
    await unknown.waitFor()
    assert.equal(new URL(page.url()).hash, route)
    assert.equal(await save.isDisabled(), true)
    assert.match(await text(), /current unsaved revision/)

    await unknown.getByRole('button', { name: /I checked the saved state/ }).click()
    await save.click()
    await unknown.waitFor()
    assert.equal(await save.isDisabled(), true)
    assert.deepEqual(puts, [before, after, newest, newest, newest])
    assert.equal(await page.evaluate(key => JSON.parse(localStorage.getItem(key)).yaml, draftKey), newest)

    const createPage = await browser.newPage()
    let creates = 0
    await installFixtures(createPage, { onRoute: async ({ route: req, pathname }) => {
      if (pathname !== '/api/pipelines' || req.request().method() !== 'POST') return false
      creates++
      await req.fulfill({ status: 200, contentType: 'text/html', body: '<html>No receipt</html>' })
      return true
    } })
    const createRoute = next ? '#/editor' : '#editor'
    await createPage.goto(base + '/' + createRoute, { waitUntil: 'domcontentloaded' })
    const newEditor = createPage.locator(next ? '.cm-content' : '#editor-textarea:not([disabled])')
    await newEditor.focus()
    await createPage.keyboard.press('ControlOrMeta+a')
    await createPage.keyboard.insertText('name: unsaved-new-draft')
    const createSave = next ? createPage.getByTestId('editor-save-btn') : createPage.locator('#editor-save-btn')
    await createSave.click()
    await createPage.getByText('The server may have saved the earlier version.', { exact: false }).waitFor()
    assert.equal(creates, 1)
    assert.equal(await createSave.isDisabled(), true)
    assert.equal(new URL(createPage.url()).hash, createRoute)
    assert.match(next ? await newEditor.textContent() : await newEditor.inputValue(), /unsaved-new-draft/)
    await createPage.close()
    await editorSaveAuthority(browser, base, next)
    console.log('PASS document load fails closed, retry recovers server YAML, stale checks and saves preserve newer edits')
  } finally { await browser.close() }
}
