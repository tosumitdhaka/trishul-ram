// Model storage separately from delivery of a mutation receipt. A network
// error can happen after the write. The second tab must actually read B.
import assert from 'node:assert/strict'
import { installFixtures, json } from './stub.mjs'

export async function editorSaveAuthority(browser, base, next) {
  const name = 'my-pipeline'
  const A = 'name: my-pipeline\ndescription: revision-A'
  const B = 'name: my-pipeline\ndescription: revision-B'
  const path = next ? '#/editor/my-pipeline' : '#editor/my-pipeline'
  const draftKey = next ? 'tram_v2_editor_draft' : 'tram_editor_draft'
  for (const outcome of ['lost', 'confirmed', 'rejected', 'leave-pending', 'unchanged']) {
    const ctx = await browser.newContext()
    const page = await ctx.newPage()
    const writes = []
    let stored = A, finish, started
    const gate = new Promise(resolve => { finish = resolve })
    const applied = new Promise(resolve => { started = resolve })
    try {
      await installFixtures(ctx, { onRoute: async ({ route, pathname, fixtures }) => {
        if (pathname === '/api/pipelines' && route.request().method() === 'GET') {
          await route.fulfill(json([{ ...fixtures.pipelines[0], name }]))
          return true
        }
        if (pathname !== '/api/pipelines/' + name) return false
        if (route.request().method() === 'GET') {
          await route.fulfill(json({ ...fixtures.pipelines[0], name, yaml: stored }))
        } else if (route.request().method() === 'PUT') {
          writes.push(route.request().postData())
          if (writes.length === 1) {
            if (outcome !== 'rejected') stored = writes[0]
            started()
            await gate
            if (outcome === 'lost' || outcome === 'leave-pending') {
              await route.abort('connectionreset')
              return true
            }
            if (outcome === 'rejected') {
              await route.fulfill(json({ detail: 'rejected B' }, 422))
              return true
            }
          } else stored = writes.at(-1)
          await route.fulfill(json({ name }))
        } else return false
        return true
      } })
      const openEditor = () => page.goto(base + '/' + path)
      const editor = page.locator(next ? '.cm-content' : '#editor-textarea:not([disabled])')
      const save = page.locator(next ? '[data-testid="editor-save-btn"]' : '#editor-save-btn')
      const unknown = page.getByRole('alert').filter({ hasText: 'The server may have saved the earlier version' })
      const draft = () => page.evaluate(key => JSON.parse(localStorage.getItem(key)), draftKey)
      const edit = async value => {
        await editor.focus()
        await page.keyboard.press('ControlOrMeta+a')
        await page.keyboard.insertText(value)
      }
      const left = () => page.waitForURL(url => /#\/?pipelines$/.test(url.hash))
      await openEditor()
      await editor.waitFor()
      if (outcome === 'unchanged') {
        await save.click()
        await left()
        assert.deepEqual(writes, [], 'known unchanged YAML must not create a version')
        continue
      }
      await edit(B)
      await save.click()
      await applied
      await edit(A)
      assert.deepEqual(writes, [B])
      if (outcome === 'leave-pending') {
        await page.locator(next ? '[data-testid="editor-cancel-btn"]' : '#editor-cancel-btn').click()
        if (next) await page.getByRole('button', { name: 'Leave editor', exact: true }).click()
        await left()
        // The hash changes before the lazy destination necessarily mounts.
        // Return through its real Edit control, not a second programmatic
        // hash change that can interrupt the still-pending navigation.
        const reopen = page.locator(next ? '[data-testid="pl-edit-my-pipeline"]' : '[data-action="edit"][data-name="my-pipeline"]')
        await reopen.waitFor()
        await editor.waitFor({ state: 'detached' })
        assert.equal((await draft())?.yaml, A, 'leaving mid-write must flush the reverted value')
        const lost = page.waitForEvent('requestfailed', req => req.method() === 'PUT' && new URL(req.url()).pathname === '/api/pipelines/' + name)
        finish()
        await lost
        assert.equal((await draft())?.yaml, A, 'late failure after unmount cannot alter the draft')
        const reread = page.waitForResponse(res => {
          const url = new URL(res.url())
          return res.request().method() === 'GET' && url.pathname === '/api/pipelines/' + name && url.searchParams.get('reveal_secrets') === 'true'
        })
        await reopen.click()
        assert.equal((await (await reread).json()).yaml, B, 'the remounted editor must load committed B')
        await page.locator(next ? '[data-testid="editor-draft-restore"]' : '#editor-draft-restore').click()
        assert.equal((await draft())?.yaml, A, 'restoring A did not write it to the server')
      } else {
        finish()
        if (outcome === 'lost') {
          await unknown.waitFor()
          assert.equal((await draft())?.yaml, A, 'unknown write must preserve the pre-submit value as a draft')
          assert.equal(await save.isDisabled(), true)
          await page.keyboard.press('ControlOrMeta+s')
          const [detail] = await Promise.all([
            ctx.waitForEvent('page'), unknown.getByRole('link').click(),
          ])
          await detail.getByRole('tab', { name: 'Config' }).click()
          await detail.getByText('description: revision-B', { exact: false }).first().waitFor()
          await detail.close()
          await unknown.getByRole('button', { name: /I checked the saved state/ }).click()
          assert.equal(await save.isEnabled(), true)
          assert.equal((await draft())?.yaml, A)
        } else if (outcome === 'confirmed') {
          await page.getByText('Earlier version saved. Your newer edits are still unsaved.').waitFor()
          assert.equal((await draft())?.yaml, A)
        } else {
          await page.getByText(/The earlier version was not saved: rejected B/).waitFor()
          assert.equal(await draft(), null, 'definite rejection restores the original known baseline')
        }
      }
      assert.deepEqual(writes, [B], 'acknowledgment, shortcut and navigation must not retry')
      await save.click()
      await left()
      assert.deepEqual(writes, outcome === 'rejected' ? [B] : [B, A], 'only the deliberate restore may write A')
      assert.equal(stored, A)
      assert.equal(await draft(), null)
    } catch (error) {
      const snapshot = await page.evaluate(key => ({
        route: location.hash,
        draft: JSON.parse(localStorage.getItem(key))?.yaml,
        editorMounted: Boolean(document.querySelector('#editor-textarea, .cm-content')),
      }), draftKey)
      // Only synthetic A/B data is reported; failures should identify the
      // actual persisted/draft/route state, not just a locator timeout.
      throw new Error(`${next ? 'Next' : 'Classic'} / ${outcome}: ${JSON.stringify({ stored, writes, ...snapshot })}`, { cause: error })
    } finally {
      finish()
      await ctx.close()
    }
  }
}
