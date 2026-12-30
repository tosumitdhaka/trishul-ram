import assert from 'node:assert/strict'
import { after, before, test } from 'node:test'
import { createServer } from 'vite'

let server, api, storage
before(async () => {
  server = await createServer({ configFile: false, optimizeDeps: { noDiscovery: true, include: [] }, server: { middlewareMode: true, hmr: false, watch: null } })
  ;({ api } = await server.ssrLoadModule('/src/api/client.ts'))
  storage = await server.ssrLoadModule('/src/lib/storage.ts')
})
after(async () => { await server?.close() })

function browser(t) {
  const data = new Map()
  t.mock.timers.enable({ apis: ['setTimeout'] })
  globalThis.window = {
    location: { origin: 'https://workbench.test' },
    setTimeout, clearTimeout,
    localStorage: {
      getItem: key => data.get(key) ?? null,
      setItem: (key, value) => data.set(key, value),
    },
  }
  t.after(() => { delete globalThis.window })
  return data
}

// Pause either before headers or while consuming the response, just like fetch.
function hold(t, phase, responseBody = { ok: true }) {
  let release, started
  const reading = new Promise(resolve => { started = resolve })
  const wait = (value, signal) => new Promise((resolve, reject) => {
    const fail = () => reject(signal.reason)
    if (signal.aborted) return fail()
    signal.addEventListener('abort', fail, { once: true })
    release = () => { signal.removeEventListener('abort', fail); resolve(value) }
    started()
  })
  t.mock.method(globalThis, 'fetch', async (_url, { signal }) => {
    const text = JSON.stringify(responseBody)
    const body = value => phase === 'body' ? wait(value, signal) : Promise.resolve(value)
    const response = { ok: true, status: 200, text: () => body(text), blob: () => body(new Blob([text])) }
    return phase === 'headers' ? wait(response, signal) : response
  })
  return { reading, finish: () => release() }
}

for (const [name, start, delay, responseBody] of [
  ['AI generation (including retry)', () => api.ai.suggest({ mode: 'generate' }), 480_000],
  ['provider check', () => api.ai.test(), 240_000],
  ['MIB dependency fetch', () => api.mibs.download(['TEST-MIB']), 60_000],
  ['MIB upload and compile', () => api.mibs.upload(new File(['test'], 'TEST-MIB'), true), 60_000],
  ['MIB source download', () => api.mibs.getSource('TEST-MIB'), 60_000],
  ['schema upload', () => api.schemas.upload(new File(['{}'], 'schema.json')), 60_000],
  ['bulk lifecycle', () => api.pipelines.bulk('restart', ['one', 'two']), 480_000,
    { action: 'restart', succeeded: 1, failed: 1, results: [{ name: 'one', ok: true }, { name: 'two', ok: false }] }],
  ['pipeline update', () => api.pipelines.update('one', 'name: one'), 480_000],
  ['existing pipeline YAML', () => api.pipelines.get('one', { revealSecrets: true }), 60_000],
  ['pipeline YAML download', () => api.pipelines.download('pipeline'), 60_000],
  ['CSV export', () => api.runs.exportCsv(), 60_000],
]) {
  test(name + ' permits delayed responses', async t => {
    browser(t)
    const gate = hold(t, 'headers', responseBody)
    const result = start()
    await gate.reading
    t.mock.timers.tick(delay)
    gate.finish()
    assert.ok(await result)
  })
}

for (const phase of ['headers', 'body']) {
  test('ordinary request times out during ' + phase, async t => {
    browser(t)
    const gate = hold(t, phase)
    const pending = api.health()
    await gate.reading
    t.mock.timers.tick(15_000)
    await assert.rejects(pending, { name: 'TimeoutError' })
  })
}

for (const [name, start] of [
  ['schema upload', signal => api.schemas.upload(new File(['{}'], 'schema.json'), 'subdir', signal)],
  ['provider check', signal => api.ai.test(signal)],
  ['JSON', signal => api.ai.suggest({}, signal)],
  ['text', signal => api.mibs.getCompiled('TEST-MIB', signal)],
  ['blob', signal => api.runs.exportCsv({}, signal)],
]) {
  test(name + ' caller cancellation survives headers', async t => {
    browser(t)
    const caller = new AbortController()
    const gate = hold(t, 'body')
    const pending = start(caller.signal)
    await gate.reading
    t.mock.timers.tick(20_000)
    caller.abort(new DOMException('Left view', 'AbortError'))
    await assert.rejects(pending, { name: 'AbortError', message: 'Left view' })
  })
}

test('legacy and newly saved polling preferences use the same bounds', t => {
  const data = browser(t)
  const key = storage.STORAGE_KEYS.POLL_INTERVAL
  for (const [input, seconds] of [[0, 0], [1, 2], [2, 2], [12, 12], [300, 300],
    [301, 300], [1e12, 300], [-1, 10], [Infinity, 10], [NaN, 10]]) {
    data.set(key, String(input))
    assert.equal(storage.getPollIntervalSeconds(), seconds)
    assert.equal(storage.getPollIntervalMs(), seconds === 0 ? false : seconds * 1000)
    storage.savePollIntervalSeconds(input)
    assert.equal(data.get(key), String(seconds))
  }
})

for (const [name, start] of [
  ['JSON', () => api.health()],
  ['text', () => api.schemas.get('schema.json')],
  ['blob', () => api.runs.exportCsv()],
]) {
  test(name + ' reports unauthorized once at headers even if reading the body times out', async t => {
    browser(t)
    const events = []
    window.dispatchEvent = event => { events.push(event.type); return true }
    let reading
    const began = new Promise(resolve => { reading = resolve })
    t.mock.method(globalThis, 'fetch', async (_url, { signal }) => ({
      ok: false, status: 401, headers: new Headers(), text: () => new Promise((_resolve, reject) => {
        signal.addEventListener('abort', () => reject(signal.reason), { once: true })
        reading()
      }),
    }))
    const pending = start()
    await began
    assert.deepEqual(events, ['tram:unauthorized'])
    t.mock.timers.tick(300_000)
    await assert.rejects(pending, { name: 'TimeoutError' })
    assert.deepEqual(events, ['tram:unauthorized'])
  })
}

test('bulk accepts only a complete receipt for the submitted names and action', async t => {
  browser(t)
  const rows = [{ name: 'a', ok: true }, { name: 'b', ok: false }]
  const valid = { action: 'start', succeeded: 1, failed: 1, results: rows }
  let body
  t.mock.method(globalThis, 'fetch', async () => new Response(body, { status: 200 }))
  for (const bad of ['<html>not a receipt</html>', '{}', 'null',
    JSON.stringify({ ...valid, action: 'restart' }),
    JSON.stringify({ ...valid, results: rows.slice(1) }),
    JSON.stringify({ ...valid, results: [rows[0], rows[0]] }),
    JSON.stringify({ ...valid, failed: 0 }),
    JSON.stringify({ ...valid, results: [{ name: 'a', ok: true }, { name: 'other', ok: false }] }),
  ]) {
    body = bad
    await assert.rejects(api.pipelines.bulk('start', ['a', 'b']), /receipt/)
  }
  body = JSON.stringify(valid)
  assert.deepEqual(await api.pipelines.bulk('start', ['a', 'b']), valid)
})
