// Wave 2 Editor check (tram/ui-next):
// - CM6-only YAML editor with syntax highlighting (zero dual-textarea)
// - Light ("Warm Paper") & Dark ("Deep Slate") WCAG 2.1 AA contrast >= 4.5:1
//   on YAML syntax tokens + active-line, selection, gutter, and lint tooltip surfaces
// - GET /api/pipelines/{name}?reveal_secrets=true on edit load
// - Hard-block saving literal ***redacted*** placeholder (zero PUT sent)
// - @codemirror/lint inline dry-run error squiggles, jump-to-line, clearing on edit
// - localStorage draft recovery (tram_v2_editor_draft + legacy tram_editor_draft migration)
// - Diff vs saved (Myers diff)
// - SSE AI streaming + Cancel + Staged Proposal diff (non-empty +/- lines) + Accept + Undo synced to CM6
// - Live Plugins reference drawer
import { chromium } from '../lib/playwright.mjs'
import { installFixtures, json } from '../lib/stub.mjs'
import { check, failureCount } from '../lib/check.mjs'

const BASE = process.env.TRAM_BROWSER_BASE || 'http://127.0.0.1:8899/ui-next'

const browser = await chromium.launch({ headless: true, args: ['--no-sandbox', '--disable-dev-shm-usage'] })
const page = await browser.newPage({ viewport: { width: 1280, height: 900 } })

const pageErrors = []
const consoleErrors = []
page.on('pageerror', (e) => pageErrors.push(String(e)))
page.on('console', (m) => {
  if (m.type() === 'error') consoleErrors.push(m.text())
})

let revealSecretsSeen = false
let putRequests = []
let releaseExplain
const explainGate = new Promise(resolve => { releaseExplain = resolve })
let dryRunCount = 0
let sseMode = 'normal' // 'normal' | 'hang'

const REDACTED_YAML = [
  'name: alpha-pipe',
  'source:',
  '  type: kafka',
  '  brokers: kafka:9092',
  '  api_key: "***redacted***"',
  'sinks:',
  '  - type: local',
  '    path: /tmp/out',
  '',
].join('\n')

const CLEAN_YAML = [
  'name: alpha-pipe',
  'source:',
  '  type: kafka',
  '  brokers: kafka:9092',
  '  api_key: real-secret-token',
  'sinks:',
  '  - type: local',
  '    path: /tmp/out',
  '',
].join('\n')

const AI_PROPOSED_YAML = [
  'name: alpha-pipe',
  'source:',
  '  type: kafka',
  '  brokers: kafka-prod:9092',
  '  api_key: real-secret-token',
  'transforms:',
  '  - type: filter',
  '    expr: "level == \'error\'"',
  'sinks:',
  '  - type: local',
  '    path: /tmp/out-prod',
  '',
].join('\n')

await installFixtures(page, {
  onRoute: async ({ route, pathname, url, fixtures }) => {
    const method = route.request().method()

    if (pathname === '/api/ai/status') {
      await route.fulfill(json({ enabled: true, configured: true, provider: 'anthropic', model: 'claude-sonnet', base_url: null }))
      return true
    }

    if (pathname === '/api/pipelines/alpha-pipe' && method === 'GET') {
      if (url.searchParams.get('reveal_secrets') === 'true') {
        revealSecretsSeen = true
      }
      await route.fulfill(
        json({
          ...(fixtures.pipelines[0] || { name: 'alpha-pipe', status: 'running' }),
          name: 'alpha-pipe',
          yaml: REDACTED_YAML,
        }),
      )
      return true
    }

    if (pathname === '/api/pipelines/alpha-pipe' && method === 'PUT') {
      putRequests.push(route.request().postData() || '')
      await route.fulfill(json({ name: 'alpha-pipe', status: 'running', ok: true }))
      return true
    }

    if (pathname === '/api/pipelines/dry-run' && method === 'POST') {
      dryRunCount += 1
      if (dryRunCount > 1) {
        await route.fulfill(json({ valid: true, issues: [], warnings: [] }))
        return true
      }
      await route.fulfill(
        json({
          valid: false,
          issues: ['source.brokers: brokers must include port'],
          warnings: [],
        }),
      )
      return true
    }

    if (pathname === '/api/ai/suggest' && method === 'POST') {
      await explainGate
      await route.fulfill(json({ explanation: 'Late diagnostic result' }))
      return true
    }
    if (pathname === '/api/ai/suggest/stream' && method === 'POST') {
      if (sseMode === 'hang') {
        // Keep connection open briefly so Cancel button can abort it cleanly
        await new Promise((r) => setTimeout(r, 4000))
        try {
          await route.fulfill({
            status: 200,
            contentType: 'text/event-stream',
            body: `event: status\ndata: ${JSON.stringify({ message: 'Thinking...' })}\n\n`,
          })
        } catch {
          // Aborted by client — expected
        }
        return true
      }
      const sseBody = [
        `event: status\ndata: ${JSON.stringify({ phase: 'calling_ai', mode: 'modify' })}\n\n`,
        `event: chunk\ndata: ${JSON.stringify({ text: 'name: alpha-pipe\n' })}\n\n`,
        `event: result\ndata: ${JSON.stringify({
          yaml: AI_PROPOSED_YAML,
          valid: true,
          issues: [],
          retried: false,
          attempts: 1,
          redacted_fields: ['source.api_key'],
        })}\n\n`,
      ].join('')
      await route.fulfill({
        status: 200,
        contentType: 'text/event-stream',
        body: sseBody,
      })
      return true
    }

    return false
  },
})

// Seed a legacy draft key before opening edit route to verify one-way migration & banner
await page.addInitScript(() => {
  localStorage.setItem(
    'tram_editor_draft',
    JSON.stringify({
      name: 'alpha-pipe',
      yaml: 'name: alpha-pipe\nsource:\n  type: local\n  path: /legacy/draft\nsinks:\n  - type: local\n    path: /tmp/out\n',
      savedAt: Date.now() - 10000,
    }),
  )
})

await page.goto(`${BASE}/#/editor/alpha-pipe`, { waitUntil: 'networkidle', timeout: 15000 })
await page.waitForSelector('[data-testid="editor-cm"] .cm-editor', { timeout: 10000 })

// 1. Single h1, CM6-only (no legacy textarea sync), reveal_secrets=true requested
const h1Count = await page.evaluate(() => document.querySelectorAll('h1').length)
const textareaCount = await page.evaluate(() => document.querySelectorAll('[data-testid="editor-cm"] textarea').length)
check('editor has single h1', h1Count === 1, `h1=${h1Count}`)
check('CM6-only editor has zero hidden textarea', textareaCount === 0, `textarea=${textareaCount}`)
check('edit load sends reveal_secrets=true', revealSecretsSeen)

// 2. Legacy draft banner shown, migrated to tram_v2_editor_draft, and discard works
const draftBarVisible = await page.locator('[data-testid="editor-draft-bar"]').isVisible()
const migratedV2 = await page.evaluate(() => Boolean(localStorage.getItem('tram_v2_editor_draft')))
check('legacy tram_editor_draft triggers recovery bar', draftBarVisible)
check('legacy draft migrated one-way to tram_v2_editor_draft', migratedV2)

await page.click('[data-testid="editor-draft-discard"]')
await page.waitForSelector('[data-testid="editor-draft-bar"]', { state: 'detached', timeout: 3000 })
const afterDiscardDraft = await page.evaluate(
  () => localStorage.getItem('tram_v2_editor_draft') === null && localStorage.getItem('tram_editor_draft') === null,
)
check('discard clears both v2 and legacy draft keys', afterDiscardDraft)

// 3. Hard-block saving literal ***redacted*** placeholder
await page.click('[data-testid="editor-save-btn"]')
await page.waitForTimeout(300)
const toastTextRedacted = await page.evaluate(() => document.body.innerText)
check('saving ***redacted*** is blocked with zero PUT sent', putRequests.length === 0, `puts=${putRequests.length}`)
check('redacted save block explains why in toast', /redacted/i.test(toastTextRedacted))

// 4. Dry Run renders @codemirror/lint error squiggle + jump-to-line (real string issues shape)
await page.click('[data-testid="editor-dry-run-btn"]')
await page.waitForSelector('[data-testid="editor-dryrun-result"]', { timeout: 5000 })
await page.waitForSelector('[data-testid="editor-diag-jump-0"]', { timeout: 5000 })
const dryRunText = await page.locator('[data-testid="editor-dryrun-result"]').innerText()
const jumpLabel = (await page.locator('[data-testid="editor-diag-jump-0"]').innerText()).trim()
const lintSquiggles = await page.locator('[data-testid="editor-cm"] .cm-lintRange-error').count()
check('dry-run surfaces @codemirror/lint error squiggle', lintSquiggles > 0, `squiggles=${lintSquiggles}`)
check(
  'dry-run string issue renders cleanly without [object Object] and resolves to Line 4',
  !dryRunText.includes('[object Object]') && jumpLabel === 'Line 4',
  `jump=${jumpLabel}`,
)
await page.click('[data-testid="editor-diag-jump-0"]')

// 5. Light & Dark WCAG 2.1 AA contrast >= 4.5:1 on CM6 YAML tokens & auxiliary surfaces
async function verifyCmContrast(theme) {
  await page.evaluate((t) => {
    document.documentElement.setAttribute('data-theme', t)
  }, theme)
  await page.waitForTimeout(100)
  const ratios = await page.evaluate(() => {
    const style = getComputedStyle(document.documentElement)
    const parseColor = (raw) => {
      const s = raw.trim()
      if (s.startsWith('#')) {
        const h = s.slice(1)
        return [parseInt(h.slice(0, 2), 16), parseInt(h.slice(2, 4), 16), parseInt(h.slice(4, 6), 16)]
      }
      const m = s.match(/rgba?\(\s*([\d.]+)[,\s]+([\d.]+)[,\s]+([\d.]+)/)
      if (m) return [Number(m[1]), Number(m[2]), Number(m[3])]
      throw new Error(`Unparseable color: ${s}`)
    }
    const lum = ([r, g, b]) => {
      const toLin = (c) => {
        const v = c / 255
        return v <= 0.03928 ? v / 12.92 : Math.pow((v + 0.055) / 1.055, 2.4)
      }
      return 0.2126 * toLin(r) + 0.7152 * toLin(g) + 0.0722 * toLin(b)
    }
    const contrast = (fgVar, bgVar) => {
      const l1 = lum(parseColor(style.getPropertyValue(fgVar)))
      const l2 = lum(parseColor(style.getPropertyValue(bgVar)))
      return (Math.max(l1, l2) + 0.05) / (Math.min(l1, l2) + 0.05)
    }
    const yamlFgs = ['--text', '--yaml-key', '--yaml-str', '--yaml-num', '--yaml-bool', '--yaml-comment']
    const pairs = [
      ...yamlFgs.map((fg) => [fg, '--tui-bg-terminal']),
      ...yamlFgs.map((fg) => [fg, '--cm-active-line']),
      ...yamlFgs.map((fg) => [fg, '--cm-selection']),
      ['--cm-gutter-fg', '--tui-bg-terminal'],
      ['--cm-gutter-fg', '--bg-2'],
      ['--cm-lint-fg', '--cm-lint-bg'],
    ]
    return pairs.map(([fg, bg]) => ({ pair: `${fg} on ${bg}`, ratio: Number(contrast(fg, bg).toFixed(2)) }))
  })
  const failing = ratios.filter((r) => r.ratio < 4.5)
  check(
    `CM6 syntax & surface contrast >= 4.5:1 in ${theme} theme`,
    failing.length === 0,
    failing.length ? JSON.stringify(failing) : `${ratios.length} pairs OK`,
  )
}

await verifyCmContrast('dark')
await verifyCmContrast('light')
await page.evaluate(() => document.documentElement.setAttribute('data-theme', 'dark'))

// Start an explanation, then replace its invalid result with a valid dry run.
const explainStarted = page.waitForRequest(r => new URL(r.url()).pathname === '/api/ai/suggest')
await page.getByTestId('editor-ai-explain-btn').click()
await explainStarted

// 6. Replace editor text with CLEAN_YAML (clears redacted & lint errors) via CM6 keyboard/content
await page.click('[data-testid="editor-cm"] .cm-content')
await page.keyboard.press('ControlOrMeta+a')
await page.keyboard.insertText(CLEAN_YAML)
await page.waitForTimeout(200)
const lintAfterEdit = await page.locator('[data-testid="editor-cm"] .cm-lintRange-error').count()
check('editing YAML clears stale lint error squiggles', lintAfterEdit === 0, `remaining=${lintAfterEdit}`)

await page.getByTestId('editor-dry-run-btn').click()
await page.getByTestId('editor-dryrun-result').filter({ hasText: 'Dry run passed' }).waitFor()
await page.getByTestId('editor-ai-explain-btn').waitFor({ state: 'detached' })
await page.getByTestId('editor-diagnostic-stop-btn').click()
await page.getByTestId('editor-diagnostic-stop-btn').waitFor({ state: 'detached' })
releaseExplain()
check('an editor diagnostic remains cancellable after the validation actions disappear', true)

// 7. Diff vs saved shows Myers diff
await page.click('[data-testid="editor-diff-btn"]')
await page.waitForSelector('[data-testid="editor-saved-diff"]', { timeout: 5000 })
const savedDiffHtml = await page.locator('[data-testid="editor-saved-diff"]').innerText()
check('Diff vs saved shows added/removed lines', savedDiffHtml.includes('real-secret-token') && savedDiffHtml.includes('***redacted***'))
await page.click('[data-testid="editor-diff-btn"]')

// 8. SSE AI Modify -> Staged Proposal diff (actual +/- lines, never "No changes") -> Accept -> Undo synced to CM6
await page.fill('[data-testid="editor-ai-instruction"]', 'Switch brokers to kafka-prod and add error filter')
await page.click('[data-testid="editor-ai-mod-btn"]')
await page.waitForSelector('[data-testid="editor-ai-staged-panel"]', { timeout: 10000 })

const stagedStats = await page.locator('[data-testid="editor-staged-diff-stats"]').innerText()
const stagedDiffText = await page.locator('[data-testid="editor-staged-diff"]').innerText()
check(
  'Staged AI proposal diff shows non-empty +/- lines (fixed baseline bug)',
  /\+\d+/.test(stagedStats) && /-\d+/.test(stagedStats) && !/No changes/i.test(stagedDiffText),
  `stats=${stagedStats}`,
)
const aiValVisible = await page.locator('[data-testid="editor-ai-validation"]').isVisible()
const aiValText = aiValVisible ? await page.locator('[data-testid="editor-ai-validation"]').innerText() : ''
check('AI validation card renders from top-level valid/issues result', aiValVisible && /passed validation/i.test(aiValText), aiValText)
const bodyWithRedactedWarn = await page.evaluate(() => document.body.innerText)
check(
  'redacted_fields triggers warning toast naming affected secret field',
  bodyWithRedactedWarn.includes('source.api_key') && /\*\*\*redacted\*\*\*/i.test(bodyWithRedactedWarn),
)

// Accept proposal -> CM6 updates to AI_PROPOSED_YAML
await page.click('[data-testid="editor-ai-accept-btn"]')
await page.waitForSelector('[data-testid="editor-ai-staged-panel"]', { state: 'detached', timeout: 5000 })
const cmAfterAccept = await page.locator('[data-testid="editor-cm"] .cm-content').innerText()
check('Accept applies AI proposal directly to CM6', cmAfterAccept.includes('kafka-prod:9092'))

// Undo -> reverts CM6 directly to pre-accept CLEAN_YAML
const undoBtn = page.locator('[data-testid="editor-ai-undo-btn"]')
check('AI Undo button is visible after Accept', await undoBtn.isVisible())
await undoBtn.click()
await page.waitForTimeout(200)
const cmAfterUndo = await page.locator('[data-testid="editor-cm"] .cm-content').innerText()
check(
  'AI Undo reverts CM6 directly to pre-accept YAML',
  cmAfterUndo.includes('kafka:9092') && !cmAfterUndo.includes('kafka-prod:9092'),
)

// 9. SSE AI Cancel aborts in-flight stream cleanly
sseMode = 'hang'
await page.fill('[data-testid="editor-ai-instruction"]', 'Stream that will be cancelled')
await page.click('[data-testid="editor-ai-mod-btn"]')
await page.waitForSelector('[data-testid="editor-ai-cancel-btn"]', { timeout: 5000 })
await page.click('[data-testid="editor-ai-cancel-btn"]')
await page.waitForSelector('[data-testid="editor-ai-cancel-btn"]', { state: 'detached', timeout: 5000 })
check('SSE AI Cancel aborts in-flight stream cleanly', true)
sseMode = 'normal'

// 10. Live Plugins reference drawer
await page.click('[data-testid="editor-plugins-btn"]')
await page.waitForSelector('[data-testid="editor-plugins-drawer"]', { timeout: 5000 })
const drawerText = await page.locator('[data-testid="editor-plugins-drawer"]').innerText()
check('Plugins reference drawer opens with plugin catalog', drawerText.length > 20)

check('zero page errors on editor check', pageErrors.length === 0, pageErrors.join('; '))
check('zero console errors on editor check', consoleErrors.length === 0, consoleErrors.join('; '))

await browser.close()
process.exit(failureCount() > 0 ? 1 : 0)
