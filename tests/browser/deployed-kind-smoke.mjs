// Real deployment test for the isolated release-PR kind job. Unlike run.mjs,
// this never stubs or intercepts API traffic. All mutations are synthetic.
// Only the caller's loopback-only disposable cluster is supported.
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { join } from 'node:path'
import { chromium } from './lib/playwright.mjs'

const BASE = process.env.TRAM_KIND_SMOKE_BASE
assert.equal(BASE, 'http://127.0.0.1:30001', 'only the test cluster loopback URL is allowed')
assert.match(process.env.CANDIDATE_SHA || '', /^[a-f0-9]{40}$/)
const expectedVersion = JSON.parse(readFileSync(new URL('../../tram/ui/package.json', import.meta.url))).version
const pause = ms => new Promise(resolve => setTimeout(resolve, ms))
const apiRoot = BASE + '/api'
async function api(path, { method = 'GET', body, status, contentType = 'application/json' } = {}) {
  assert(path.startsWith('/'), 'relative API path required')
  const response = await fetch(apiRoot + path, {
    method,
    headers: body !== undefined && !(body instanceof FormData) ? { 'Content-Type': contentType } : undefined,
    body: body instanceof FormData || typeof body === 'string' ? body : body === undefined ? undefined : JSON.stringify(body),
    signal: AbortSignal.timeout(60000), redirect: 'error',
  })
  assert(status === undefined ? response.ok : response.status === status,
    `${method} ${path}: HTTP ${response.status}`)
  if (response.status === 204 || response.status === 404) return null
  return response.json()
}
async function eventually(label, predicate, timeout = 30000) {
  const end = Date.now() + timeout
  do {
    if (await predicate()) return
    await pause(250)
  } while (Date.now() < end)
  throw new Error(`Timed out: ${label}`)
}
const pipePath = name => '/pipelines/' + encodeURIComponent(name)
const pipeline = name => api(pipePath(name))
const active = async name => ['running', 'scheduled'].includes((await pipeline(name)).status)
const stopped = async name => (await pipeline(name)).status === 'stopped'
const deleted = async name => !(await api('/pipelines')).some(p => p.name === name)
const yaml = (name, description, scheduled = false) => `name: ${name}\ndescription: ${description}\nenabled: true\nschedule:\n  type: ${scheduled ? `cron\n  cron: '0 0 29 2 *'` : 'manual'}\nsource:\n  type: local\n  path: /tmp/ram-smoke-input\n  file_pattern: '*.json'\nserializer_in:\n  type: json\nsinks:\n  - type: local\n    path: /tmp/ram-smoke-output\n`
const create = (name, description, scheduled = false) => api('/pipelines', { method: 'POST', body: yaml(name, description, scheduled), contentType: 'text/plain', status: 201 })

// Fail closed before any mutation. A fresh test cluster contains one known
// disabled disk fixture and no existing API-written pipelines. The chart's
// test override enables the optional legacy mount explicitly.
await eventually('manager and three healthy workers', async () => {
  const ready = await api('/ready').catch(() => null)
  return ready?.status === 'ready' && ready.db_engine === 'sqlite' && ready.cluster === 'manager · 3/3 workers'
}, 120000)
const meta = await api('/meta')
assert.equal(meta.version, expectedVersion, 'backend candidate version')
assert.equal(meta.legacy_ui_enabled, true, 'legacy UI must be enabled for this smoke')
const ai = await api('/ai/status')
assert.equal(ai.enabled, false, 'no live AI provider is permitted')
assert.equal(ai.provider, null, 'unexpected AI provider')
assert.equal(ai.model, null, 'unexpected AI model')
const initial = await api('/pipelines')
assert.deepEqual(initial.map(p => p.name).sort(), ['ram-smoke-disk'])
assert.equal(initial[0].enabled, false)
console.log(`Candidate ${process.env.CANDIDATE_SHA}; version ${expectedVersion}; manager + 3 workers; fresh SQLite`)
const sentinel = 'my-pipeline' // exact default editor template name: name collision regression
await create(sentinel, 'must-not-change-sentinel')
const sentinelYaml = (await pipeline(sentinel)).yaml
const sentinelUnchanged = async () => assert.equal((await pipeline(sentinel)).yaml, sentinelYaml, 'Dashboard New/Save or other action overwrote unrelated pipeline')

const browser = await chromium.launch({ headless: true })
try {
  for (const next of [true, false]) {
    const variant = next ? 'next' : 'classic'
    const prefix = 'ram-smoke-' + variant
    const target = prefix + '-create'
    const scheduled = prefix + '-scheduled'
    const mib = 'RAM-SMOKE-' + variant.toUpperCase() + '-MIB'
    const schema = prefix + '.json'
    const ui = BASE + (next ? '/ui-next/' : '/ui-legacy/')
    const context = await browser.newContext({ viewport: { width: 1280, height: 900 } })
    const page = await context.newPage()
    page.setDefaultTimeout(20000)
    const pageErrors = []
    const apiWrites = []
    page.on('pageerror', err => pageErrors.push(err.message))
    page.on('request', request => {
      const url = new URL(request.url())
      if (url.origin === BASE && url.pathname.startsWith('/api/') && ['POST', 'PUT', 'DELETE', 'PATCH'].includes(request.method())) {
        apiWrites.push({ method: request.method(), path: url.pathname })
      }
    })
    const testId = (id, old) => next ? page.getByTestId(id) : page.locator(old)
    const open = async (route) => {
      const url = ui + '#' + (next ? '/' : '') + route
      if (page.url() === url) await page.reload({ waitUntil: 'domcontentloaded' })
      else await page.goto(url, { waitUntil: 'domcontentloaded' })
    }
    const detailRoute = name => next ? 'pipelines/' + name : 'detail/' + name
    const detail = (tab = '') => open(detailRoute(target) + (tab ? '?tab=' + tab : ''))
    const clickResponse = async (trigger, method, path, expected = [200, 201, 204]) => {
      const response = page.waitForResponse(r => new URL(r.url()).origin === BASE && new URL(r.url()).pathname === '/api' + path && r.request().method() === method, { timeout: 60000 })
      await trigger.click()
      const receipt = await response
      assert(expected.includes(receipt.status()), `${variant}: ${method} ${path}: ${receipt.status()}`)
      return receipt
    }
    const confirm = async ({ title, trigger, method, path, unchanged, changed }) => {
      const cancel = testId('confirm-cancel-btn', '#tram-confirm-cancel')
      const ok = testId('confirm-ok-btn', '#tram-confirm-ok')
      const count = () => apiWrites.filter(r => r.method === method && r.path === '/api' + path).length
      const before = count()
      await trigger.click()
      await cancel.waitFor({ state: 'visible' })
      await cancel.click()
      await cancel.waitFor({ state: 'hidden' })
      await unchanged()
      assert.equal(count(), before, `${title}: Cancel issued a mutation`)
      await trigger.click()
      await ok.waitFor({ state: 'visible' })
      const receipt = await clickResponse(ok, method, path)
      await ok.waitFor({ state: 'hidden' })
      await changed(receipt)
      assert.equal(count(), before + 1, `${title}: Confirm must send exactly one mutation`)
      console.log(`${variant}: ${title} Cancel + Confirm passed`)
    }
    const editor = next ? page.locator('.cm-content') : page.locator('#editor-textarea')
    const save = testId('editor-save-btn', '#editor-save-btn')
    const readEditor = async () => next ? editor.textContent() : editor.inputValue()
    const replace = async (value) => {
      await editor.focus()
      await page.keyboard.press('ControlOrMeta+a')
      await page.keyboard.insertText(value)
    }
    try {
      // Dashboard New really opens a new document, not the existing pipeline
      // with the same default template name; wizard Skip is real navigation.
      await open('dashboard')
      const version = testId('sidebar-version', '#brand-ver')
      await eventually(`${variant} deployed sidebar version`, async () => (await version.textContent())?.trim() === `v${expectedVersion}`)
      const dashboardNew = next ? page.getByRole('link', { name: 'New Pipeline', exact: true }) : page.locator('#dash-new-btn')
      await dashboardNew.click()
      await testId('wiz-open-blank-editor-btn', '#wiz-open-blank-editor-link').click()
      await editor.waitFor({ state: 'visible' })
      await eventually('new editor writable', () => editor.isEditable())
      assert(!(await readEditor()).includes('must-not-change-sentinel'))
      await replace(yaml(target, 'initial-version'))
      // Capture only this fresh test context and its synthetic new document.
      // Never persist a trace, browser storage, response body, or credentials.
      if (process.env.TRAM_SMOKE_SCREENSHOTS) {
        await page.screenshot({ path: join(process.env.TRAM_SMOKE_SCREENSHOTS, `${variant}-new-editor.png`) })
      }
      const created = await clickResponse(save, 'POST', '/pipelines', [201])
      assert.equal((await created.json()).name, target)
      await editor.waitFor({ state: 'hidden' })
      assert.equal((await pipeline(target)).description, 'initial-version')
      await sentinelUnchanged()
      console.log(`${variant}: Dashboard New / wizard Skip / Save identity passed`)

      // Actual saved-document edit then rollback, with a fresh API state read.
      await open('editor/' + target)
      await eventually('editor existing document loaded', async () => (await readEditor()).includes('initial-version') && await editor.isEditable())
      await replace(yaml(target, 'updated-version'))
      const saved = await clickResponse(save, 'PUT', pipePath(target))
      assert.equal((await saved.json()).name, target)
      await editor.waitFor({ state: 'hidden' })
      assert.equal((await pipeline(target)).description, 'updated-version')
      const versions = await api(pipePath(target) + '/versions')
      const prior = versions.find(v => !v.is_active)
      assert(prior, 'expected earlier saved version')
      await detail('versions')
      const rollback = testId(`version-rollback-btn-${prior.version}`, `[data-action="rollback-version"][data-version="${prior.version}"]`)
      await confirm({ title: 'rollback', trigger: rollback, method: 'POST', path: pipePath(target) + '/rollback',
        unchanged: async () => assert.equal((await pipeline(target)).description, 'updated-version'),
        changed: async () => assert.equal((await pipeline(target)).description, 'initial-version') })

      // A deep link must survive fresh reload and browser history, without
      // overlays preventing an actual operation on the next screen.
      await detail('versions')
      await testId('detail-versions-table', '#detail-versions-body').waitFor()
      const deepUrl = page.url()
      await page.reload({ waitUntil: 'domcontentloaded' })
      await testId('detail-versions-table', '#detail-versions-body').waitFor()
      assert.equal(page.url(), deepUrl)
      await page.evaluate((hash) => { location.hash = hash }, next ? '#/pipelines' : '#pipelines')
      await testId('pl-search', '#pl-search').waitFor()
      await page.goBack()
      await page.waitForURL(deepUrl)
      await testId('detail-versions-table', '#detail-versions-body').waitFor()
      await page.goForward()
      await testId('pl-search', '#pl-search').waitFor()
      console.log(`${variant}: deep link, reload, Back and Forward passed`)

      // Real scheduling lifecycle with only local inert file source/sink and
      // a leap-day cron schedule (no immediate execution). No external calls.
      await create(scheduled, 'scheduled-local-only', true)
      await eventually('scheduled pipeline active', () => active(scheduled))
      await open('pipelines')
      const stop = testId(`pl-stop-${scheduled}`, `[data-action="stop"][data-name="${scheduled}"]`)
      await confirm({ title: 'stop', trigger: stop, method: 'POST', path: pipePath(scheduled) + '/stop',
        unchanged: async () => assert(await active(scheduled)), changed: async () => await eventually('stopped', () => stopped(scheduled)) })
      await confirm({ title: 'reload', trigger: testId('pl-reload-btn', '#pl-reload-btn'), method: 'POST', path: '/pipelines/reload',
        unchanged: sentinelUnchanged, changed: async receipt => {
          const result = await receipt.json()
          assert(result.reloaded >= 1, 'disk fixture was not reloaded')
          assert.equal((await pipeline('ram-smoke-disk')).enabled, false)
          await sentinelUnchanged()
        } })

      // Delete synthetic alert, schema, MIB, and pipeline through each real UI.
      const alertPath = pipePath(target) + '/alerts'
      await api(alertPath, { method: 'POST', status: 201, body: { name: 'synthetic-never-fires', condition: 'records_failed > 999999999', action: 'webhook', webhook_url: 'http://127.0.0.1:1' } })
      await detail('alerts')
      await confirm({ title: 'delete alert', trigger: testId('alert-delete-btn-0', '[data-action="delete-alert"][data-index="0"]'), method: 'DELETE', path: alertPath + '/0',
        unchanged: async () => assert.equal((await api(alertPath)).length, 1), changed: async () => assert.equal((await api(alertPath)).length, 0) })
      const schemaForm = new FormData()
      schemaForm.append('file', new Blob(['{"type":"object"}'], { type: 'application/json' }), schema)
      await api('/schemas/upload', { method: 'POST', body: schemaForm })
      const hasSchema = async () => (await api('/schemas')).some(s => s.path === schema)
      await open('schemas')
      await confirm({ title: 'delete schema', trigger: testId(`schema-delete-${schema}`, `[data-action="delete"][data-filepath="${schema}"]`), method: 'DELETE', path: '/schemas/' + schema,
        unchanged: async () => assert(await hasSchema()), changed: async () => assert(!(await hasSchema())) })

      const mibForm = new FormData()
      const mibText = `${mib} DEFINITIONS ::= BEGIN\nsmokeRoot OBJECT IDENTIFIER ::= { 1 3 6 1 4 1 99999 }\nEND\n`
      mibForm.append('file', new Blob([mibText], { type: 'text/plain' }), mib + '.mib')
      await api('/mibs/upload?resolve_missing=false', { method: 'POST', body: mibForm })
      const hasMib = async () => (await api('/mibs')).some(m => m.name === mib && m.raw_available)
      await open('mibs')
      await confirm({ title: 'delete MIB', trigger: testId(`mib-delete-${mib}`, `[data-action="delete"][data-name="${mib}"]`), method: 'DELETE', path: '/mibs/' + mib,
        unchanged: async () => assert(await hasMib()), changed: async () => assert(!(await hasMib())) })

      await open('pipelines')
      await confirm({ title: 'delete pipeline', trigger: testId(`pl-delete-${target}`, `[data-action="delete"][data-name="${target}"]`), method: 'DELETE', path: pipePath(target),
        unchanged: async () => assert(!(await deleted(target))), changed: async () => assert(await deleted(target)) })
      if (next) {
        // Exercise real batch receipts in addition to fixture-only delayed and
        // lost-receipt tests. Only these known synthetic targets are selected.
        const second = prefix + '-bulk-second'
        await create(second, 'local-bulk-second', true)
        await api(pipePath(scheduled) + '/start', { method: 'POST' })
        await eventually('both bulk targets active', async () => await active(scheduled) && await active(second))
        await open('pipelines')
        await page.getByTestId(`pl-select-${scheduled}`).click()
        await page.getByTestId(`pl-select-${second}`).click()
        await confirm({ title: 'bulk Stop', trigger: page.getByTestId('bulk-stop-btn'), method: 'POST', path: '/pipelines/bulk/stop',
          unchanged: async () => assert(await active(scheduled) && await active(second)), changed: async receipt => {
            const result = await receipt.json()
            assert.equal(result.failed, 0)
            assert.equal(result.succeeded, 2)
            await eventually('both bulk targets stopped', async () => await stopped(scheduled) && await stopped(second))
          } })
      }
      await sentinelUnchanged()
      assert.deepEqual(pageErrors, [], `${variant}: uncaught page errors`)
      console.log(`${variant}: real deployed browser smoke PASS`)
    } finally {
      await context.close()
    }
  }
} finally {
  await browser.close()
}
console.log('AUTOMATED DEPLOYED SMOKE PASS; no human manual sign-off implied. Delay/malformed/AI fault injection remains in fixture CI.')
