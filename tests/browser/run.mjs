#!/usr/bin/env node
// TRAM browser smoke runner — the release gate's "UI browser smoke" check.
//
// What it does:
//   1. Verifies node >= 20 (Playwright 1.63 rejects node 18 — fail loudly
//      with a remediation message rather than a confusing stack trace).
//   2. Starts a dependency-free static file server over tram/ui/dist and/or
//      tram/ui-next/dist with TRAM's exact Content-Security-Policy header.
//   3. Runs each check as its own process with TRAM_BROWSER_BASE pointing at
//      the server; every check stubs the API at the network level from
//      tests/browser/fixtures (page.route), so no backend is involved.
//   4. Prints per-check PASS/FAIL plus a summary and exits non-zero if any
//      check failed or exited non-zero (checks fail loudly on console/page
//      errors, failed requests, or any assertion).
//
// Run:   node tests/browser/run.mjs                      (default: --target=legacy)
//        node tests/browser/run.mjs --target=next
//        node tests/browser/run.mjs --target=all
//        (cd tram/ui && npm run test:browser)
//
// Node gate: run with node >= 20. If your default node is older, point
// TRAM_BROWSER_NODE at a node 20+ binary (the release gate honors it too).
import { spawn } from 'node:child_process'
import { existsSync, readdirSync } from 'node:fs'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { startStaticServer } from './lib/server.mjs'

const here = dirname(fileURLToPath(import.meta.url))
const REPO_ROOT = join(here, '..', '..')
const LEGACY_CHECK_NAMES = ['boot', 'wizard', 'wizard-ai', 'editor', 'a11y', 'yaml-quote', 'modal-nav', 'states', 'document-races', 'run-races']

function parseTarget(argv) {
  let target = 'legacy'
  for (let i = 0; i < argv.length; i += 1) {
    const arg = argv[i]
    if (arg.startsWith('--target=')) {
      target = arg.slice('--target='.length)
    } else if (arg === '--target' && i + 1 < argv.length) {
      target = argv[i + 1]
      i += 1
    }
  }
  if (!['legacy', 'next', 'all'].includes(target)) {
    console.error(`[browser-smoke] invalid --target=${JSON.stringify(target)} (expected legacy|next|all)`)
    process.exit(2)
  }
  return target
}

function discoverChecks(dir) {
  if (!existsSync(dir)) return []
  return readdirSync(dir)
    .filter((f) => f.endsWith('.mjs'))
    .sort()
    .map((f) => f.slice(0, -4))
}

// ── Node gate ────────────────────────────────────────────────────────────────
const nodeMajor = Number(process.versions.node.split('.')[0])
if (nodeMajor < 20) {
  console.error(
    `[browser-smoke] node ${process.version} is too old — this suite needs node >= 20 (Playwright 1.63's floor).\n` +
      `  Install Node 20+ or set TRAM_BROWSER_NODE=/path/to/node20 and re-run with that binary.`
  )
  process.exit(2)
}

const targetArg = parseTarget(process.argv.slice(2))
const selectedTargets = targetArg === 'all' ? ['legacy', 'next'] : [targetArg]

const TARGET_CONFIGS = {
  legacy: {
    label: 'legacy',
    dist: join(REPO_ROOT, 'tram', 'ui', 'dist'),
    buildHint: '(cd tram/ui && npm ci && npm run build)',
    checksDir: join(here, 'checks'),
    checkNames: LEGACY_CHECK_NAMES,
    basePath: '',
    spaFallback: false,
  },
  next: {
    label: 'next',
    dist: join(REPO_ROOT, 'tram', 'ui-next', 'dist'),
    buildHint: '(cd tram/ui-next && npm ci && npm run build)',
    checksDir: join(here, 'checks-next'),
    checkNames: discoverChecks(join(here, 'checks-next')),
    basePath: '/ui-next',
    spaFallback: true,
  },
}

const results = []
let failures = 0

for (const targetName of selectedTargets) {
  const cfg = TARGET_CONFIGS[targetName]

  if (!existsSync(join(cfg.dist, 'index.html'))) {
    console.error(
      `[browser-smoke] no UI build found for target '${cfg.label}' at ${cfg.dist}.\n` +
        `  Run the UI build first: ${cfg.buildHint}`
    )
    process.exit(2)
  }

  if (cfg.checkNames.length === 0) {
    console.error(`[browser-smoke] no checks found for target '${cfg.label}' in ${cfg.checksDir}.`)
    process.exit(2)
  }

  const server = await startStaticServer({
    root: cfg.dist,
    port: 0,
    basePath: cfg.basePath,
    spaFallback: cfg.spaFallback,
    csp: true,
  })
  console.log(`[browser-smoke:${cfg.label}] static server: ${server.base} (serving ${cfg.dist})`)

  for (const name of cfg.checkNames) {
    const label = selectedTargets.length > 1 ? `${cfg.label}:${name}` : name
    const t0 = Date.now()
    const child = spawn(process.execPath, [join(cfg.checksDir, `${name}.mjs`)], {
      env: { ...process.env, TRAM_BROWSER_BASE: server.base },
      stdio: ['ignore', 'pipe', 'pipe'],
    })
    child.stdout.on('data', (d) => process.stdout.write(d))
    child.stderr.on('data', (d) => process.stderr.write(d))
    const code = await new Promise((resolve) => child.on('close', resolve))
    const ok = code === 0
    const ms = Date.now() - t0
    results.push({ name: label, ok, ms })
    if (!ok) failures += 1
    console.log(`\n[${label}] ${ok ? 'PASS' : 'FAIL'} (${ms}ms, exit ${code})\n`)
  }

  await server.close()
}

// ── Summary ──────────────────────────────────────────────────────────────────
console.log('================ browser smoke summary ================')
for (const r of results) console.log(`  [${r.ok ? 'PASS' : 'FAIL'}] ${r.name} (${r.ms}ms)`)
console.log('--------------------------------------------------------')
if (failures > 0) {
  console.log(`BROWSER SMOKE RED — ${failures} check(s) failed. See the per-check output above.`)
  process.exit(1)
}
console.log('BROWSER SMOKE GREEN — all checks passed.')
process.exit(0)