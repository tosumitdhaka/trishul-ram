// Wave 1 auth, RBAC, API Keys, Audit Log & Settings AI null-Clear checks for tram/ui-next:
// - GET /api/auth/session bootstrap
// - 401 -> #/login -> invalid API key rejected & cleared -> login -> #/dashboard -> logout -> #/login
// - viewer vs admin RBAC gating (Audit nav, Schemas delete, Settings API Keys tab)
// - Admin API Keys create (copy-once modal) + confirmed revoke
// - Audit Log filter query params
// - Settings AI field-level Clear sends explicit JSON null
import { chromium } from '../lib/playwright.mjs'
import { installFixtures, json } from '../lib/stub.mjs'
import { check, failureCount } from '../lib/check.mjs'

const BASE = process.env.TRAM_BROWSER_BASE || 'http://127.0.0.1:8899/ui-next'

const browser = await chromium.launch({ headless: true, args: ['--no-sandbox', '--disable-dev-shm-usage'] })
const page = await browser.newPage({ viewport: { width: 1280, height: 800 } })

let currentRole = 'admin'
let authenticated = false
let lastAiSavePayload = null
let lastAuditUrl = ''
let createdKeyPayload = null
let revokedKeyName = null

await installFixtures(page, {
  onRoute: async ({ route, pathname, url, fixtures }) => {
    const method = route.request().method()
    const apiKeyHeader = route.request().headers()['x-api-key'] || ''
    if (pathname === '/api/auth/session') {
      if (apiKeyHeader === 'tram_bad_key' || !authenticated) {
        await route.fulfill(json({ detail: 'Invalid credentials' }, 401))
        return true
      }
      await route.fulfill(json({
        authenticated: true,
        auth_mode: 'bearer',
        actor: `user:${currentRole}`,
        username: currentRole,
        role: currentRole,
        allowed_pipelines: null,
        browser_auth_enabled: true,
      }))
      return true
    }
    if (pathname === '/api/auth/login' && method === 'POST') {
      authenticated = true
      await route.fulfill(json({ token: 'tok_test_123', username: currentRole }))
      return true
    }
    if (pathname === '/api/ai/config' && method === 'POST') {
      lastAiSavePayload = JSON.parse(route.request().postData() || '{}')
      await route.fulfill(json({ ...fixtures.ai_config, ...lastAiSavePayload }))
      return true
    }
    if (pathname === '/api/keys' && method === 'POST') {
      createdKeyPayload = JSON.parse(route.request().postData() || '{}')
      await route.fulfill(json({
        name: createdKeyPayload.name,
        key_prefix: 'tram_NewKey1',
        role: createdKeyPayload.role,
        allowed_pipelines: createdKeyPayload.allowed_pipelines ?? null,
        created_by: 'user:admin',
        created_at: '2026-09-22T06:30:00+00:00',
        expires_at: null,
        last_used_at: null,
        revoked: false,
        revoked_at: null,
        key: 'tram_NewKey1_plaintext_secret_once',
      }, 201))
      return true
    }
    if (pathname.startsWith('/api/keys/') && method === 'DELETE') {
      revokedKeyName = decodeURIComponent(pathname.slice('/api/keys/'.length))
      await route.fulfill(json({ ok: true, name: revokedKeyName, revoked: true }))
      return true
    }
    if (pathname === '/api/audit') {
      lastAuditUrl = url.toString()
      await route.fulfill(json(fixtures.audit))
      return true
    }
    return false
  },
})

// 1. Unauthenticated 401 routes to #/login
await page.goto(`${BASE}/#/dashboard`, { waitUntil: 'networkidle', timeout: 15000 })
await page.waitForSelector('[data-testid="login-username"]', { timeout: 10000 })
check('401 on /api/auth/session routes to #/login', page.url().includes('#/login'), page.url())

// 1b. Invalid API key shows error, clears tram_api_key, and stays on #/login
await page.click('[data-testid="login-tab-apikey"]')
await page.fill('[data-testid="login-apikey"]', 'tram_bad_key')
await page.click('[data-testid="login-apikey-submit"]')
await page.waitForSelector('[data-testid="login-error"]', { timeout: 5000 })
const storedKeyAfter401 = await page.evaluate(() => localStorage.getItem('tram_api_key'))
check(
  'invalid API key stays on #/login, shows error, and clears tram_api_key',
  page.url().includes('#/login') && !storedKeyAfter401,
  `url=${page.url()}, storedKey=${storedKeyAfter401}`,
)

// 2. Login as admin (with a stale tram_api_key injected to verify password login clears it)
await page.evaluate(() => { localStorage.setItem('tram_api_key', 'tram_bad_key') })
await page.click('[data-testid="login-tab-password"]')
await page.fill('[data-testid="login-username"]', 'admin')
await page.fill('[data-testid="login-password"]', 'secret123')
await page.click('[data-testid="login-submit"]')
await page.waitForSelector('[data-testid="session-badge"]', { timeout: 10000 })
const storedKeyAfterPwLogin = await page.evaluate(() => localStorage.getItem('tram_api_key'))
check(
  'password login clears stale tram_api_key and routes to #/dashboard',
  page.url().includes('#/dashboard') && !storedKeyAfterPwLogin,
  `url=${page.url()}, storedKey=${storedKeyAfterPwLogin}`,
)

// 3. Settings AI field-level Clear sends explicit JSON null
await page.evaluate(() => { window.location.hash = '#/settings' })
await page.waitForSelector('[data-testid="settings-tab-ai"]', { timeout: 10000 })
await page.click('[data-testid="settings-tab-ai"]')
await page.waitForSelector('[data-testid="ai-api-key-clear"]', { timeout: 5000 })
await page.click('[data-testid="ai-api-key-clear"]')
await page.click('[data-testid="ai-model-clear"]')
await page.click('[data-testid="ai-save-btn"]')
await page.waitForFunction(() => Boolean(document.querySelector('[data-testid="ai-cfg-status"]')?.textContent?.includes('saved')), { timeout: 5000 })
check('AI Clear sends explicit JSON null for api_key and model', lastAiSavePayload?.api_key === null && lastAiSavePayload?.model === null, JSON.stringify(lastAiSavePayload))

// 4. Admin API Keys create (copy-once modal) + confirmed revoke
await page.click('[data-testid="settings-tab-keys"]')
await page.waitForSelector('[data-testid="create-key-name"]', { timeout: 5000 })
await page.fill('[data-testid="create-key-name"]', 'smoke-op-key')
await page.selectOption('[data-testid="create-key-role"]', 'operator')
await page.click('[data-testid="create-key-submit"]')
await page.waitForSelector('[data-testid="api-key-secret-value"]', { timeout: 5000 })
const secretText = (await page.locator('[data-testid="api-key-secret-value"]').textContent())?.trim()
check('API key create shows copy-once plaintext modal', secretText === 'tram_NewKey1_plaintext_secret_once', secretText)
await page.keyboard.press('Escape')

await page.waitForSelector('[data-testid="revoke-key-ci-operator"]', { timeout: 5000 })
await page.click('[data-testid="revoke-key-ci-operator"]')
await page.waitForSelector('[data-testid="confirm-ok-btn"]', { timeout: 5000 })
await page.click('[data-testid="confirm-ok-btn"]')
await page.waitForTimeout(300)
check('API key revoke executes after ConfirmDialog', revokedKeyName === 'ci-operator', String(revokedKeyName))

// 5. Audit Log filtering
await page.evaluate(() => { window.location.hash = '#/audit' })
await page.waitForSelector('[data-testid="audit-filter-actor"]', { timeout: 10000 })
await page.fill('[data-testid="audit-filter-actor"]', 'user:admin')
await page.selectOption('[data-testid="audit-filter-method"]', 'POST')
await page.waitForTimeout(400)
check('Audit Log forwards actor & method filters', lastAuditUrl.includes('actor=user%3Aadmin') && lastAuditUrl.includes('method=POST'), lastAuditUrl)

// 6. Logout -> Login as viewer -> verify RBAC hides admin controls
await page.click('[data-testid="logout-btn"]')
authenticated = false
currentRole = 'viewer'
await page.reload({ waitUntil: 'networkidle' })
await page.waitForSelector('[data-testid="login-username"]', { timeout: 10000 })
await page.fill('[data-testid="login-username"]', 'viewer')
await page.fill('[data-testid="login-password"]', 'secret123')
await page.click('[data-testid="login-submit"]')
await page.waitForSelector('[data-testid="session-badge"]', { timeout: 10000 })

const auditNavCount = await page.locator('nav a[href="#/audit"]').count()
check('viewer role hides Audit Log nav link', auditNavCount === 0, `count=${auditNavCount}`)

await page.evaluate(() => { window.location.hash = '#/settings' })
await page.waitForSelector('[data-testid="settings-tab-connection"]', { timeout: 5000 })
const keysTabCount = await page.locator('[data-testid="settings-tab-keys"]').count()
check('viewer role hides API Keys settings tab', keysTabCount === 0, `count=${keysTabCount}`)

await page.evaluate(() => { window.location.hash = '#/schemas' })
await page.waitForSelector('[data-testid="schemas-search-input"]', { timeout: 5000 })
const schemaDeleteCount = await page.locator('[data-testid^="schema-delete-"]').count()
check('viewer role hides Schemas delete buttons', schemaDeleteCount === 0, `count=${schemaDeleteCount}`)

const ok = failureCount() === 0
console.log(ok ? 'ALL CHECKS PASSED' : 'CHECKS FAILED')
await browser.close()
process.exit(ok ? 0 : 1)
