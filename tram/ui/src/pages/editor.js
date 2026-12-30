import { api } from '../api.js'
import { router } from '../router.js'
import { bindDataActions, esc, setStatusMessage, toast } from '../utils.js'
import { mountCodeMirrorYamlEditor } from '../codemirror_editor.js'
import { highlightYaml } from '../yaml_highlight.js'
import {
  renderCodeOnlyDiffLine,
  renderDiffStats,
  renderSideBySideYamlDiff,
} from '../yaml_diff.js'

const TEMPLATE = `name: my-pipeline
source:
  type: local
  path: /data/input
  file_pattern: "*.json"
serializer_in:
  type: json
transforms:
  - type: rename
    fields:
      old_name: new_name
sinks:
  - type: local
    path: /data/output
`


let _documentReady = false
let _savePending = false
let _saveUnconfirmed = false
let _originalYaml = null  // YAML as loaded from server (for diff in edit mode)
let _editorPlugins = null
let _editName = null
let _textarea = null
let _aiEnabled = false
let _lastDryRunErrors = []
let _aiUndoSnapshot = null  // pre-AI text for one-level undo of the last AI write
let _baselineYaml = null   // value considered "saved" — unsaved changes are relative to this
let _draftSaveTimer = null
let _returnTo = 'pipelines'
let _cmEditor = null
let _cmActive = false
let _aiAbortController = null
let _aiStagedProposal = null

const DRAFT_STORAGE_KEY = 'tram_editor_draft'
const DRAFT_SAVE_DEBOUNCE_MS = 500

// Warn before the tab is closed or reloaded with unsaved edits. Hash
// navigation is covered by the draft recovery flow instead (the router
// replaces the page unconditionally).
window.addEventListener('beforeunload', (event) => {
  if (!document.getElementById('editor-textarea')) return
  if (!_hasUnsavedChanges()) return
  _saveDraftNow()
  event.preventDefault()
  event.returnValue = ''
})

function _hasUnsavedChanges() {
  return _documentReady && Boolean(_textarea) && _textarea.value !== _baselineYaml
}

function _scheduleDraftSave() {
  clearTimeout(_draftSaveTimer)
  _draftSaveTimer = setTimeout(_saveDraftNow, DRAFT_SAVE_DEBOUNCE_MS)
}

function _saveDraftNow() {
  if (!_documentReady) return
  if (!_hasUnsavedChanges()) {
    _clearDraft()
    return
  }
  try {
    localStorage.setItem(DRAFT_STORAGE_KEY, JSON.stringify({
      name: _editName ?? null,
      yaml: _textarea.value,
      savedAt: Date.now(),
    }))
  } catch (_) { /* storage full/blocked — the beforeunload guard still applies */ }
}

function _clearDraft() {
  try { localStorage.removeItem(DRAFT_STORAGE_KEY) } catch (_) { /* ignore */ }
}

function _readDraft() {
  try {
    const draft = JSON.parse(localStorage.getItem(DRAFT_STORAGE_KEY) || 'null')
    return (draft && typeof draft.yaml === 'string') ? draft : null
  } catch (_) {
    return null
  }
}

function _maybeOfferDraftRestore() {
  const bar = document.getElementById('editor-draft-bar')
  if (!bar || !_textarea) return
  const draft = _readDraft()
  // Only offer a draft that belongs to this editor context and differs from
  // what is on screen (a draft identical to the loaded YAML is stale).
  if (!draft || draft.name !== (_editName ?? null) || draft.yaml === _textarea.value) return
  const time = new Date(draft.savedAt || Date.now()).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })
  const text = document.getElementById('editor-draft-text')
  if (text) text.textContent = `Unsaved draft from ${time} found`
  bar.classList.remove('d-none')
}

function _hideDraftBar() {
  document.getElementById('editor-draft-bar')?.classList.add('d-none')
}

function _restoreDraft() {
  const draft = _readDraft()
  if (!draft) { _hideDraftBar(); return }
  _clearChecks()
  _textarea.value = draft.yaml
  _renderCode()
  // The restored draft replaces the AI output — retire the AI undo snapshot
  // so "Undo AI change" cannot yank the draft out from under the operator.
  _discardAiUndo()
  _hideDraftBar()
  _saveDraftNow()
  toast('Draft restored')
}

function _discardDraft() {
  _clearDraft()
  _hideDraftBar()
}

// Leaving via a sidebar link or browser Back doesn't go through Cancel —
// the router's page-leave event is the last chance to flush the draft.
window.addEventListener('tram:page-leave', (event) => {
  if (event.detail?.from !== 'editor') return
  clearTimeout(_draftSaveTimer)
  _aiAbortController?.abort()
  _aiAbortController = null
  _cmEditor?.destroy()
  _cmEditor = null
  _cmActive = false
  _saveDraftNow()
  _documentReady = false
  _textarea = null
})

function _leaveEditor(pipelineName = null) {
  _aiUndoSnapshot = null
  clearTimeout(_draftSaveTimer)
  // Keep the draft on cancel/navigation (it is the recovery copy); on a
  // successful save _editorSave clears it explicitly first.
  _saveDraftNow()
  if (_returnTo === 'detail' && pipelineName) {
    router.navigate(`detail/${encodeURIComponent(pipelineName)}`)
    return
  }
  router.navigate(_returnTo === 'dashboard' ? 'dashboard' : 'pipelines')
}

export async function init() {
  const ta       = document.getElementById('editor-textarea')
  const titleEl  = document.getElementById('editor-title')
  // Route state: #editor/:name?return=detail (edit) or #editor?template=x (new).
  const { params, query } = router.route()
  const editName = params[0] || null
  const isEdit   = Boolean(editName)
  _returnTo = ['detail', 'dashboard', 'pipelines'].includes(query.return) ? query.return : 'pipelines'
  _documentReady = false
  _savePending = false
  _saveUnconfirmed = false
  _textarea = ta
  _editName = editName
  _originalYaml = null
  _aiEnabled = false
  _lastDryRunErrors = []
  _aiUndoSnapshot = null
  _baselineYaml = null
  clearTimeout(_draftSaveTimer)

  // ── Mode-specific UI setup ─────────────────────────────────────────────────
  if (isEdit) {
    if (titleEl) titleEl.textContent = editName
    const saveLabel = document.getElementById('editor-save-label')
    if (saveLabel) saveLabel.textContent = 'Save'
    const diffBtn = document.getElementById('editor-diff-btn')
    if (diffBtn) diffBtn.removeAttribute('hidden')

    try {
      const p = await api.pipelines.get(editName, { revealSecrets: true })
      if (ta !== _textarea || !ta?.isConnected) return
      const yaml = p?.yaml || p?.raw
      if (typeof yaml !== 'string' || !yaml.trim() || (p.name && p.name !== editName))
        throw new Error('The server did not return the requested pipeline document.')
      if (ta) ta.value = yaml
      _originalYaml = yaml
      _renderCode()
    } catch (e) {
      if (ta !== _textarea || !ta?.isConnected) return
      document.getElementById('editor-load-message').textContent = `Could not load pipeline: ${e.message}`
      const retry = document.getElementById('editor-retry')
      retry.hidden = false
      retry.onclick = () => { retry.hidden = true; void init() }
      document.getElementById('editor-cancel-btn').onclick = () => router.navigate('pipelines')
      return
    }
  } else {
    document.getElementById('editor-diff-btn')?.setAttribute('hidden', '')
    if (titleEl) titleEl.textContent = 'New Pipeline'
    if (ta) ta.value = TEMPLATE
    // Wizard hand-off: #editor?from=wizard — the unsaved YAML travels via
    // sessionStorage (never a window global), tied to this explicit route
    // flag. The key is dropped on first edit; after that the editor's own
    // draft guard owns persistence, so a refresh recovers the user's work.
    if (query.from === 'wizard') {
      let prefill = null
      try { prefill = sessionStorage.getItem('tram_wizard_prefill') } catch { /**/ }
      if (prefill) {
        if (ta) ta.value = prefill
        _renderCode()
        toast('Wizard YAML loaded — dry-run, then save')
      }
    }
    // New-from-template: #editor?template=<name> — the template is fetched
    // by name so a refresh recovers it without in-memory handoffs.
    if (query.template) {
      try {
        const templates = await api.templates.list()
        const template = (templates || []).find(t => t.name === query.template)
        if (template?.yaml) {
          if (ta) ta.value = template.yaml
          _renderCode()
          toast(`Template "${template.name}" loaded — edit name and connection details, then save`)
        } else {
          toast(`Template "${query.template}" not found — started from the default template`, 'warning')
        }
      } catch (e) {
        toast(`Could not load template: ${e.message}`, 'error')
      }
    }
  }

  // ── AI assist ──────────────────────────────────────────────────────────────
  if (ta !== _textarea || !ta?.isConnected) return
  void _checkAI(isEdit, ta)
  _documentReady = true
  ta.disabled = false
  document.getElementById('editor-load-status').hidden = true
  document.getElementById('editor-cancel-btn').onclick = null
  document.getElementById('editor-save-btn').disabled = false
  _bindEditorActions()

  // ── Reference pills from the live plugin registry ─────────────────────────
  void _renderPluginReference()

  // Baseline for unsaved-change detection: the loaded YAML in edit mode, the
  // template/preloaded YAML in new mode.
  _baselineYaml = _textarea?.value ?? ''

  // Offer recovery of an unsaved draft from a previous session.
  _maybeOfferDraftRestore()

  // Keep indentation, but don't trap keyboard users: Escape then Tab moves
  // forward; Shift+Tab always follows native reverse focus order.
  let releaseTab = false
  ta.addEventListener('keydown', event => {
    if (event.key === 'Escape') { releaseTab = true; return }
    if (event.key === 'Tab' && !releaseTab && !event.shiftKey && !event.ctrlKey && !event.altKey && !event.metaKey) {
      event.preventDefault()
      ta.setRangeText('  ', ta.selectionStart, ta.selectionEnd, 'end')
      ta.dispatchEvent(new Event('input', { bubbles: true }))
    }
    releaseTab = false
  })

  // ── Typing retires the AI undo affordance and schedules a draft save ───────
  ta?.addEventListener('input', _onEditorInput)

  // ── Line-number gutter + YAML highlight layer ─────────────────────────────
  _initCodeSurfaces(ta)
  _initCodeMirrorSurface(ta)
}

function _initCodeMirrorSurface(ta) {
  _cmEditor?.destroy()
  _cmEditor = null
  _cmActive = false
  const host = document.getElementById('editor-cm-host')
  const toggleBtn = document.getElementById('editor-cm-toggle-btn')
  if (!host || !ta) return
  try {
    _cmEditor = mountCodeMirrorYamlEditor({
      host,
      initialDoc: ta.value,
      onChange: (nextValue) => {
        if (ta.value !== nextValue) {
          ta.value = nextValue
          _renderCode()
          _onEditorInput()
        }
      },
      onSave: () => {
        document.getElementById('editor-save-btn')?.click()
      },
    })
  } catch (_) {
    _cmEditor = null
  }
  toggleBtn?.addEventListener('click', () => {
    if (!_cmEditor) return
    _cmActive = !_cmActive
    const wrap = document.getElementById('editor-code-wrap')
    if (_cmActive) {
      _cmEditor.setValue(ta.value)
      host.classList.remove('d-none')
      wrap?.classList.add('d-none')
      toggleBtn.classList.add('active')
      _cmEditor.focus()
    } else {
      host.classList.add('d-none')
      wrap?.classList.remove('d-none')
      toggleBtn.classList.remove('active')
      _renderCode()
    }
  })
}

function _clearChecks() {
  document.getElementById('dry-run-result')?.remove()
  document.getElementById('connector-test-result')?.remove()
  _lastDryRunErrors = []
  _clearAiValidation()
}
function _onEditorInput() {
  _clearChecks()
  if (_cmEditor && _textarea && !_cmActive) {
    _cmEditor.setValue(_textarea.value)
  }
  _discardAiUndo()
  _hideDraftBar()
  // First edit consumes the wizard hand-off — from here the draft guard owns
  // persistence, so the one-shot prefill can't overwrite user changes on a
  // refresh.
  try { sessionStorage.removeItem('tram_wizard_prefill') } catch { /**/ }
  _scheduleDraftSave()
}

// ── Line-number gutter, highlight layer, error anchoring ─────────────────────
//
// The textarea is the single source of truth for input; a read-only <pre>
// behind it renders tokenized YAML and a sibling gutter renders line
// numbers. Metrics (font, 20px line-height, padding) are shared exactly so
// the layers stay aligned; scroll is mirrored from the textarea.

const LINE_HEIGHT_PX = 20
let _codeErrorLines = new Set()

function _initCodeSurfaces(ta) {
  const gutter = document.getElementById('editor-gutter')
  const pre = document.getElementById('editor-highlight')
  if (!ta || !gutter || !pre) return

  ta.addEventListener('input', () => {
    _codeErrorLines = new Set()
    _renderCode()
  })
  ta.addEventListener('scroll', () => {
    pre.scrollTop = ta.scrollTop
    pre.scrollLeft = ta.scrollLeft
    gutter.scrollTop = ta.scrollTop
  })
  // IME composition: the textarea's own text is transparent, so its
  // composition preview would be invisible — show it during composition by
  // hiding the highlight layer (text becomes visible via .composing rules).
  ta.addEventListener('compositionstart', () => {
    pre.classList.add('composing')
    ta.classList.add('composing')
  })
  ta.addEventListener('compositionend', () => {
    pre.classList.remove('composing')
    ta.classList.remove('composing')
    _renderCode()
  })
  // Gutter click: move the caret to that line without losing focus.
  gutter.addEventListener('mousedown', (event) => {
    const lineEl = event.target.closest('.editor-gutter-line')
    if (!lineEl) return
    event.preventDefault()
    const line = parseInt(lineEl.dataset.line || '0', 10)
    if (line > 0) _gotoLine(line)
  })

  _renderCode()
}

function _renderCode() {
  const ta = _textarea
  const gutter = document.getElementById('editor-gutter')
  const code = document.querySelector('#editor-highlight code')
  if (!ta || !gutter || !code) return
  const lineCount = ta.value.split('\n').length
  code.innerHTML = highlightYaml(ta.value)
  let gutterHtml = ''
  for (let i = 1; i <= lineCount; i++) {
    gutterHtml += `<div class="editor-gutter-line${_codeErrorLines.has(i) ? ' editor-gutter-error' : ''}" data-line="${i}">${i}</div>`
  }
  gutter.innerHTML = gutterHtml

  const pre = document.getElementById('editor-highlight')
  if (pre) {
    pre.scrollTop = ta.scrollTop
    pre.scrollLeft = ta.scrollLeft
  }
  gutter.scrollTop = ta.scrollTop
  // Mirror error marks onto the highlight layer's line spans.
  document.querySelectorAll('#editor-highlight .yl').forEach((el) => {
    el.classList.toggle('yl-error', _codeErrorLines.has(parseInt(el.dataset.line || '0', 10)))
  })
}

function _gotoLine(line) {
  const ta = _textarea
  if (!ta || line < 1) return
  const lines = ta.value.split('\n')
  const clamped = Math.min(line, lines.length)
  let offset = 0
  for (let i = 0; i < clamped - 1; i++) offset += lines[i].length + 1
  ta.focus()
  ta.setSelectionRange(offset, offset)
  // Bring the line into comfortable view.
  ta.scrollTop = Math.max(0, (clamped - 1) * LINE_HEIGHT_PX - ta.clientHeight / 2 + LINE_HEIGHT_PX)
}

// Best-effort mapping of a dry-run/save issue string to a YAML line:
//  1. explicit "line N" hints (PyYAML parse errors carry them), then
//  2. the first line defining a key named in the issue — field paths from
//     Pydantic errors (e.g. "sinks.0.topic") resolve via their segments,
//     preferring the longest matching key.
function _issueLine(issue, lines) {
  const text = String(issue || '')
  const lineHint = text.match(/line (\d+)/i)
  if (lineHint) {
    const n = parseInt(lineHint[1], 10)
    if (n >= 1 && n <= lines.length) return n - 1
  }
  const keys = Array.from(text.matchAll(/[A-Za-z_][A-Za-z0-9_.-]*/g), (m) => m[0])
  const unique = [...new Set(keys)].sort((a, b) => b.length - a.length)
  for (const key of unique) {
    const candidates = [key, key.split('.')[0], key.split('.').pop()].filter(Boolean)
    for (const candidate of candidates) {
      const pattern = new RegExp(`^(\\s*)(-\\s+)?${candidate.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')}\\s*:`)
      const idx = lines.findIndex((l) => pattern.test(l))
      if (idx >= 0) return idx
    }
  }
  return null
}

// Mark the offending lines in the gutter + highlight layer and scroll the
// first one into view. Typing or the next successful dry-run clears the marks.
function _showYamlErrors(issues) {
  const ta = _textarea
  if (!ta) return
  const lines = ta.value.split('\n')
  const found = new Set()
  for (const issue of issues || []) {
    const idx = _issueLine(issue, lines)
    if (idx !== null) found.add(idx + 1)
  }
  _codeErrorLines = found
  _renderCode()
  if (found.size) _gotoLine(Math.min(...found))
}

function _clearYamlErrors() {
  if (!_codeErrorLines.size) return
  _codeErrorLines = new Set()
  _renderCode()
}

function _bindEditorActions() {
  const wrap = document.querySelector('.editor-wrap')
  bindDataActions(wrap, {
    'close-diff': () => {
      document.getElementById('editor-inline-diff')?.remove()
    },
    'ai-explain': () => { void _editorAiExplain() },
    'ai-fix': () => { void _editorAiFix() },
  })
  document.getElementById('editor-copy-btn')?.addEventListener('click', () => { void _editorCopy() })
  document.getElementById('editor-diff-btn')?.addEventListener('click', _editorDiffSaved)
  document.getElementById('editor-cancel-btn')?.addEventListener('click', () => _leaveEditor(_editName))
  document.getElementById('editor-test-btn')?.addEventListener('click', () => { void _editorTestConnectors() })
  document.getElementById('editor-dry-run-btn')?.addEventListener('click', () => { void _editorDryRun() })
  document.getElementById('editor-enable-save')?.addEventListener('click', () => {
    if (!_documentReady || _savePending) return
    _saveUnconfirmed = false
    document.getElementById('editor-save-unconfirmed').hidden = true
    document.getElementById('editor-save-btn').disabled = false
  })
  document.getElementById('editor-save-btn')?.addEventListener('click', () => { void _editorSave() })
  document.getElementById('editor-ai-gen-btn')?.addEventListener('click', () => { void _editorAiGenerate() })
  document.getElementById('editor-ai-mod-btn')?.addEventListener('click', () => { void _editorAiModify() })
  document.getElementById('editor-ai-undo-btn')?.addEventListener('click', _undoAiChange)
  document.getElementById('editor-ai-cancel-btn')?.addEventListener('click', () => _aiAbortController?.abort())
  document.getElementById('editor-ai-accept-btn')?.addEventListener('click', _acceptAiProposal)
  document.getElementById('editor-ai-reject-btn')?.addEventListener('click', _rejectAiProposal)
  document.getElementById('editor-open-settings-link')?.addEventListener('click', (event) => {
    event.preventDefault()
    router.navigate('settings')
  })
  document.getElementById('editor-draft-restore')?.addEventListener('click', _restoreDraft)
  document.getElementById('editor-draft-discard')?.addEventListener('click', _discardDraft)
}

async function _checkAI(isEdit, owner) {
  try {
    const status = await api.ai.status()
    if (owner !== _textarea || !owner?.isConnected) return
    const modelEl   = document.getElementById('editor-ai-model')
    const uncfgEl   = document.getElementById('editor-ai-unconfigured')
    const genBtn    = document.getElementById('editor-ai-gen-btn')
    const modBtn    = document.getElementById('editor-ai-mod-btn')

    if (status.enabled) {
      if (modelEl)  modelEl.textContent = `${status.provider} / ${status.model}`
      if (uncfgEl)  uncfgEl.classList.add('d-none')
      if (genBtn)   genBtn.disabled = false
      if (modBtn)   modBtn.disabled = false
      // Show generate panel for new pipelines, modify panel for existing
      if (isEdit) {
        document.getElementById('editor-ai-generate-panel')?.classList.add('d-none')
        document.getElementById('editor-ai-modify-panel')?.classList.remove('d-none')
      } else {
        document.getElementById('editor-ai-generate-panel')?.classList.remove('d-none')
        document.getElementById('editor-ai-modify-panel')?.classList.add('d-none')
      }
    } else {
      if (modelEl)  modelEl.textContent = ''
      if (uncfgEl)  uncfgEl.classList.remove('d-none')
      if (genBtn)   genBtn.disabled = true
      if (modBtn)   modBtn.disabled = true
    }
    _aiEnabled = Boolean(status.enabled)
  } catch (_) {
    const modelEl = document.getElementById('editor-ai-model')
    const uncfgEl = document.getElementById('editor-ai-unconfigured')
    const genBtn  = document.getElementById('editor-ai-gen-btn')
    const modBtn  = document.getElementById('editor-ai-mod-btn')
    if (modelEl) modelEl.textContent = ''
    if (uncfgEl) uncfgEl.classList.remove('d-none')
    if (genBtn)  genBtn.disabled = true
    if (modBtn)  modBtn.disabled = true
    _aiEnabled = false
  }
}

async function _getPlugins() {
  if (_editorPlugins) return _editorPlugins
  try { _editorPlugins = await api.plugins() } catch (_) { _editorPlugins = {} }
  return _editorPlugins
}

// Fill the sidebar reference pills from the live registry so they never drift
// from what the daemon actually has registered (the Plugins page shows the
// same source of truth in full detail).
async function _renderPluginReference() {
  try {
    const plugins = await _getPlugins()
    const groups = {
      'ref-sources':      plugins.sources,
      'ref-sinks':        plugins.sinks,
      'ref-serializers':  plugins.serializers,
      'ref-transforms':   plugins.transforms,
    }
    Object.entries(groups).forEach(([id, names]) => {
      const el = document.getElementById(id)
      if (!el || !Array.isArray(names) || !names.length) return
      el.innerHTML = names.map(name => `<span class="ref-pill">${esc(name)}</span>`).join('')
    })
  } catch (_) { /* reference stays empty; full details live on the Plugins page */ }
}

function _setAiStreamingUI(active, label = '') {
  const cancelBtn = document.getElementById('editor-ai-cancel-btn')
  const preview = document.getElementById('editor-ai-stream-preview')
  if (cancelBtn) cancelBtn.classList.toggle('d-none', !active)
  if (active) {
    setStatusMessage('editor-ai-status', label || 'Streaming…', 'info')
    if (preview) {
      preview.textContent = ''
      preview.classList.remove('d-none')
    }
  } else {
    setStatusMessage('editor-ai-status', '', 'muted')
  }
}

function _stageAiProposal(result) {
  _aiStagedProposal = result
  const panel = document.getElementById('editor-ai-staged-panel')
  const preview = document.getElementById('editor-ai-stream-preview')
  if (panel) panel.classList.remove('d-none')
  if (preview) {
    preview.textContent = result.yaml || ''
    preview.classList.remove('d-none')
  }
  _renderAiValidation(result)
  // Show side-by-side staged diff against current editor YAML before applying
  document.getElementById('editor-inline-diff')?.remove()
  _editorDiffSaved({
    baseline: _textarea?.value ?? '',
    candidate: result.yaml,
    title: 'Staged AI proposal (Accept or Reject)',
    leftLabel: 'Current',
  })
}

function _acceptAiProposal() {
  if (!_aiStagedProposal) return
  const proposal = _aiStagedProposal
  _aiStagedProposal = null
  document.getElementById('editor-ai-staged-panel')?.classList.add('d-none')
  _applyAiYaml(proposal)
  if (_cmEditor && _textarea) _cmEditor.setValue(_textarea.value)
  toast('AI proposal accepted — review and save')
}

function _rejectAiProposal() {
  _aiStagedProposal = null
  document.getElementById('editor-ai-staged-panel')?.classList.add('d-none')
  document.getElementById('editor-inline-diff')?.remove()
  _clearAiValidation()
  toast('AI proposal rejected')
}

// ── AI: Generate (new pipeline, SSE streaming + staged diff) ─────────────────
async function _editorAiGenerate() {
  const prompt = document.getElementById('editor-ai-prompt')?.value.trim()
  if (!prompt) { toast('Enter a description first', 'error'); return }
  const btn = document.getElementById('editor-ai-gen-btn')
  if (btn) btn.disabled = true
  _aiAbortController?.abort()
  _aiAbortController = new AbortController()
  _setAiStreamingUI(true, 'Generating (streaming)…')
  try {
    const plugins = await _getPlugins()
    const preview = document.getElementById('editor-ai-stream-preview')
    const r = await api.ai.suggestStream(
      { mode: 'generate', prompt, plugins },
      {
        signal: _aiAbortController.signal,
        onChunk: (chunk) => {
          if (preview) preview.textContent += chunk
        },
      },
    )
    if (!r?.yaml) throw new Error('No YAML returned')
    _stageAiProposal(r)
    toast('YAML generated — review staged diff and Accept or Reject')
  } catch (e) {
    if (e.name === 'AbortError') toast('AI generation cancelled')
    else toast(`AI error: ${e.message}`, 'error')
  } finally {
    _aiAbortController = null
    _setAiStreamingUI(false)
    if (btn) btn.disabled = false
  }
}

// ── AI: Modify (existing pipeline, SSE streaming + staged diff) ──────────────
async function _editorAiModify() {
  const instruction = document.getElementById('editor-ai-instruction')?.value.trim()
  if (!instruction) { toast('Enter an instruction first', 'error'); return }
  const btn = document.getElementById('editor-ai-mod-btn')
  const yaml = _textarea?.value?.trim()
  if (!yaml) { toast('Editor is empty', 'error'); return }
  if (btn) btn.disabled = true
  _aiAbortController?.abort()
  _aiAbortController = new AbortController()
  _setAiStreamingUI(true, 'Modifying (streaming)…')
  try {
    const plugins = await _getPlugins()
    const preview = document.getElementById('editor-ai-stream-preview')
    const r = await api.ai.suggestStream(
      { mode: 'modify', yaml, instruction, plugins },
      {
        signal: _aiAbortController.signal,
        onChunk: (chunk) => {
          if (preview) preview.textContent += chunk
        },
      },
    )
    if (!r?.yaml) throw new Error('No YAML returned')
    _stageAiProposal(r)
    toast('Pipeline proposal ready — Accept or Reject staged diff')
  } catch (e) {
    if (e.name === 'AbortError') toast('AI modification cancelled')
    else toast(`AI error: ${e.message}`, 'error')
  } finally {
    _aiAbortController = null
    _setAiStreamingUI(false)
    if (btn) btn.disabled = false
  }
}

// ── AI output application: snapshot, write, diff, validate, undo ──────────────
function _applyAiYaml(result) {
  _clearChecks()
  if (_textarea) {
    _aiUndoSnapshot = _textarea.value
    _textarea.value = result.yaml
    _renderCode()
  } else {
    _aiUndoSnapshot = null
  }
  _showAiUndo()
  _showInlineDiff()
  _renderAiValidation(result)
  if (Array.isArray(result.redacted_fields) && result.redacted_fields.length > 0) {
    toast(
      `Some secret fields still contain "***redacted***" (${result.redacted_fields.join(', ')}) — restore or replace before saving`,
      'error',
    )
  }
  // The AI output is unsaved work — persist it as the recovery draft too.
  _saveDraftNow()
}

function _undoAiChange() {
  _clearChecks()
  if (_aiUndoSnapshot === null) return
  if (_textarea) _textarea.value = _aiUndoSnapshot
  _renderCode()
  _aiUndoSnapshot = null
  _hideAiUndo()
  _clearAiValidation()
  // Refresh the diff only when the operator had it open, so it matches the
  // restored text instead of showing the AI output.
  if (document.getElementById('editor-inline-diff')) _showInlineDiff()
  _saveDraftNow()
  toast('AI change undone')
}

function _discardAiUndo() {
  _aiUndoSnapshot = null
  _hideAiUndo()
}

function _showAiUndo() {
  document.getElementById('editor-ai-undo')?.classList.remove('d-none')
}

function _hideAiUndo() {
  document.getElementById('editor-ai-undo')?.classList.add('d-none')
}

// Force-open (or refresh) the inline diff. When an AI undo snapshot is
// active, diff against the pre-AI snapshot so the operator sees only what AI
// changed; otherwise fall back to saved-vs-current.
function _showInlineDiff() {
  document.getElementById('editor-inline-diff')?.remove()
  if (_aiUndoSnapshot !== null) {
    _editorDiffSaved({
      baseline: _aiUndoSnapshot,
      title: 'AI changes',
      leftLabel: 'Before AI',
    })
  } else {
    _editorDiffSaved()
  }
}

// ── AI validation result (A3 response shape: {yaml, valid, issues}) ─────────
function _renderAiValidation(result = {}) {
  const el = document.getElementById('editor-ai-validation')
  if (!el) return
  // Older backends return {yaml} only — nothing to render.
  if (result.valid === undefined) { _clearAiValidation(); return }
  const issues = Array.isArray(result.issues) ? result.issues : []
  if (result.valid) {
    el.classList.remove('d-none')
    el.innerHTML = '<div class="editor-ai-validation-ok"><i class="bi bi-check-circle me-1"></i>AI YAML passed validation</div>'
    return
  }
  el.classList.remove('d-none')
  el.innerHTML = `
    <div class="p-2 rounded editor-ai-warning">
      <div><i class="bi bi-exclamation-triangle me-1"></i>AI YAML failed validation — fix before saving:</div>
      ${issues.length ? `<ul class="editor-ai-validation-list mb-0 mt-1">${issues.map(i => `<li>${esc(i)}</li>`).join('')}</ul>` : ''}
    </div>`
}

function _clearAiValidation() {
  const el = document.getElementById('editor-ai-validation')
  if (el) { el.classList.add('d-none'); el.innerHTML = '' }
}

function _renderEditorDiff(oldYaml, newYaml) {
  const leftPane  = document.getElementById('inline-diff-left')
  const rightPane = document.getElementById('inline-diff-right')
  const stats = document.getElementById('inline-diff-stats')
  renderSideBySideYamlDiff(oldYaml, newYaml, {
    leftPane,
    rightPane,
    statsEl: stats,
    renderLine: (_lineNo, line, type) => renderCodeOnlyDiffLine(line, type, 'editor-inline-diff'),
    renderStats: (adds, dels) => renderDiffStats(adds, dels, {
      muted: 'editor-inline-diff-stat-muted',
      insert: 'editor-inline-diff-stat-insert',
      delete: 'editor-inline-diff-stat-delete',
    }),
    emptyLine: '<div class="editor-inline-diff-empty">— empty —</div>',
  })
}

// ── Connector test result ─────────────────────────────────────────────────────
function showConnectorTestResult(result) {
  const existing = document.getElementById('connector-test-result')
  if (existing) existing.remove()
  const div = document.createElement('div')
  div.id = 'connector-test-result'

  const renderOne = (label, r) => {
    const ok = r?.ok
    const icon  = ok ? '✓' : '✗'
    const msg   = ok ? (r.detail || 'OK') : (r.error || 'failed')
    const lat   = r?.latency_ms != null ? ` (${r.latency_ms}ms)` : ''
    return `<div class="editor-status-line ${ok ? 'success' : 'error'}">${icon} ${esc(label)} — ${esc(msg)}${lat}</div>`
  }

  let html = ''
  if (result.source) html += renderOne(`source (${result.source.type})`, result.source)
  for (const s of (result.sinks || [])) html += renderOne(`sink (${s.type})`, s)
  if (result.error) html += `<div class="editor-status-line error">${esc(result.error)}</div>`
  div.className = 'editor-status-panel'
  div.innerHTML = `
    <div class="editor-status-panel-header">Connector Test</div>
    <div class="editor-status-panel-body">
      ${html || '<div class="editor-status-line muted">No connectors found in YAML</div>'}
    </div>`
  document.querySelector('.editor-wrap')?.appendChild(div)
}

// ── Dry run result ────────────────────────────────────────────────────────────
function showDryRunResult(result) {
  const existing = document.getElementById('dry-run-result')
  if (existing) existing.remove()

  const div = document.createElement('div')
  div.id = 'dry-run-result'
  const ok = result.status === 'ok' || result.valid
  const issues = result.errors || result.issues || []
  _lastDryRunErrors = issues
  if (ok) _clearYamlErrors()
  else if (issues.length) _showYamlErrors(issues)
  div.className = 'editor-status-panel'
  div.innerHTML = `
    <div class="editor-status-panel-header">Dry Run</div>
    <div class="editor-status-panel-body editor-status-panel-body-scroll">
      <div class="editor-status-line ${ok ? 'success' : 'error'}">${ok ? '✓ Dry run passed' : '✗ Dry run failed'}</div>
    </div>`
  const body = div.querySelector('.editor-status-panel-body')
  if (result.records_out !== undefined) {
    body.innerHTML += `<div class="editor-status-line">Records out: ${result.records_out}</div>`
  }
  if (issues.length) {
    body.innerHTML += issues.map(e => `<div class="editor-status-line error">${esc(e)}</div>`).join('')
    if (_aiEnabled) {
      body.innerHTML += `<div class="d-flex gap-2 mt-2">
        <button class="btn btn-sm btn-outline-secondary" type="button" data-action="ai-explain">
          <i class="bi bi-stars me-1"></i>Explain
        </button>
        <button class="btn btn-sm btn-outline-secondary" type="button" data-action="ai-fix">
          <i class="bi bi-wrench me-1"></i>AI Fix
        </button>
      </div>
      <div id="editor-ai-explain-result" class="mt-2 editor-inline-status"></div>`
    }
  }
  if (result.warnings?.length) {
    body.innerHTML += result.warnings.map(w => `<div class="editor-status-line warning">${esc(w)}</div>`).join('')
  }
  document.querySelector('.editor-wrap')?.appendChild(div)
}

async function _editorSave() {
  if (!_documentReady || _saveUnconfirmed || _savePending || !_textarea?.isConnected || (_editName && !_originalYaml)) return
  const owner = _textarea
  const submitted = owner.value
  const yaml = submitted.trim()
  if (!yaml) { toast('Nothing to save', 'error'); return }
  if (yaml.includes('***redacted***')) {
    toast('Cannot save: replace "***redacted***" placeholders with real credentials or ${ENV_VAR} references first', 'error')
    return
  }
  if (_editName && _baselineYaml !== null && yaml === _baselineYaml.trim()) {
    toast('No changes — pipeline is already up to date')
    _baselineYaml = _textarea.value
    _clearDraft()
    _leaveEditor(_editName)
    return
  }
  const name = _editName
  const button = document.getElementById('editor-save-btn')
  // While a mutation is in flight the server may already have committed it.
  // Only a definite rejection can reinstate the previous baseline; acknowledging
  // a missing receipt merely unlocks a deliberate Save.
  const priorBaseline = _baselineYaml
  _baselineYaml = null
  _savePending = true
  _saveDraftNow()
  document.getElementById('editor-inline-diff')?.remove()
  const diffButton = document.getElementById('editor-diff-btn')
  if (diffButton) diffButton.disabled = true
  button.disabled = true
  try {
    const saved = name ? await api.pipelines.update(name, yaml) : await api.pipelines.create(yaml)
    if (_textarea !== owner || !owner.isConnected) return
    if (typeof saved?.name !== 'string' || !saved.name.trim() || (name && saved.name !== name)) {
      throw new Error('Missing or mismatched pipeline receipt')
    }
    _originalYaml = submitted
    _baselineYaml = submitted
    if (owner.value !== submitted) {
      toast('Earlier version saved. Your newer edits are still unsaved.')
      if (!name && saved?.name) _editName = saved.name
      _saveDraftNow()
      if (!name && saved?.name) router.navigate(`editor/${encodeURIComponent(saved.name)}?return=${_returnTo}`)
      return
    }
    toast(name ? `Saved ${name}` : 'Pipeline created')
    _clearDraft()
    _leaveEditor(name || saved?.name)
  } catch (e) {
    if (_textarea !== owner || !owner.isConnected) return
    const rejected = e.status >= 400 && e.status < 500 && e.status !== 408
    if (rejected) _baselineYaml = priorBaseline
    if (!rejected) {
      _saveUnconfirmed = true
      _saveDraftNow()
      document.getElementById('editor-check-saved').href = name ? `#detail/${encodeURIComponent(name)}` : '#pipelines'
      document.getElementById('editor-save-unconfirmed').hidden = false
      toast('Save not confirmed. Your draft is still here; check the saved state before retrying.', 'warning')
    } else if (owner.value !== submitted) {
      _saveDraftNow()
      const status = _hasUnsavedChanges() ? 'Your newer edits are still unsaved.' : 'Your current YAML matches the saved version.'
      toast(`The earlier version was not saved: ${e.message}. ${status}`, 'error')
    } else {
      toast(e.message, 'error')
      _showYamlErrors([e.message])
    }
  } finally {
    if (_textarea === owner && owner.isConnected) {
      if (diffButton) diffButton.disabled = _baselineYaml === null
      button.disabled = _saveUnconfirmed
      _savePending = false
    }
  }
}

async function _editorCopy() {
  const yaml = _textarea?.value
  if (!yaml) return
  const btn = document.getElementById('editor-copy-btn')
  try {
    await navigator.clipboard.writeText(yaml)
    if (btn) {
      const orig = btn.innerHTML
      btn.innerHTML = '<i class="bi bi-clipboard-check"></i>'
      setTimeout(() => { btn.innerHTML = orig }, 1500)
    }
  } catch (_) {
    toast('Copy failed — use Ctrl+A / Ctrl+C', 'error')
  }
}

function _editorDiffSaved(options = {}) {
  const opts = options && !(options instanceof Event) ? options : {}
  const existing = document.getElementById('editor-inline-diff')
  if (existing) { existing.remove(); return }

  const title = opts.title || 'Changes vs saved'
  const leftLabel = opts.leftLabel || 'Saved'
  const baseline = opts.baseline !== undefined ? opts.baseline : (_originalYaml || '')

  const wrap = document.createElement('div')
  wrap.id = 'editor-inline-diff'
  wrap.className = 'editor-inline-diff'
  wrap.innerHTML = `
    <div class="editor-inline-diff-bar">
      <i class="bi bi-file-diff"></i>
      <span class="editor-inline-diff-title">${esc(title)}</span>
      <span id="inline-diff-stats" class="ms-2 editor-inline-diff-stats"></span>
      <button class="editor-inline-diff-close" type="button" data-action="close-diff">✕</button>
    </div>
    <div class="editor-inline-diff-panels">
      <div class="editor-inline-diff-pane">
        <div class="editor-inline-diff-pane-header">${esc(leftLabel)}</div>
        <div id="inline-diff-left" class="editor-inline-diff-pane-body"></div>
      </div>
      <div class="editor-inline-diff-pane">
        <div class="editor-inline-diff-pane-header">Current</div>
        <div id="inline-diff-right" class="editor-inline-diff-pane-body"></div>
      </div>
    </div>`
  document.querySelector('.editor-wrap')?.appendChild(wrap)
  _renderEditorDiff(baseline, _textarea?.value || '')
}

async function _editorDryRun() {
  const yaml = _textarea?.value?.trim()
  if (!yaml) { toast('Nothing to dry-run', 'error'); return }
  const btn = document.getElementById('editor-dry-run-btn')
  const orig = btn?.innerHTML
  if (btn) {
    btn.disabled = true
    btn.innerHTML = '<i class="bi bi-hourglass"></i><span>Running…</span>'
  }
  try {
    const result = await api.pipelines.dryRun(yaml)
    if (!btn?.isConnected || _textarea?.value.trim() !== yaml) return
    showDryRunResult(result)
  } catch (e) {
    if (!btn?.isConnected || _textarea?.value.trim() !== yaml) return
    showDryRunResult({
      valid: false,
      issues: [e.message || 'Dry run request failed'],
    })
    toast(`Dry run: ${e.message}`, 'error')
  } finally {
    if (btn) {
      btn.disabled = false
      if (orig) btn.innerHTML = orig
    }
  }
}

async function _editorTestConnectors() {
  const yaml = _textarea?.value?.trim()
  if (!yaml) { toast('Nothing to test', 'error'); return }
  const btn = document.getElementById('editor-test-btn')
  const orig = btn?.innerHTML
  if (btn) {
    btn.disabled = true
    btn.innerHTML = '<i class="bi bi-hourglass"></i><span>Testing…</span>'
  }
  try {
    const result = await api.connectors.testPipeline(yaml)
    if (!btn?.isConnected || _textarea?.value.trim() !== yaml) return
    showConnectorTestResult(result)
  } catch (e) {
    toast(`Test error: ${e.message}`, 'error')
  } finally {
    if (btn) {
      btn.disabled = false
      if (orig) btn.innerHTML = orig
    }
  }
}

async function _editorAiExplain() {
  const el = document.getElementById('editor-ai-explain-result')
  if (!_lastDryRunErrors.length || !el) return
  setStatusMessage(el, 'Explaining…', 'info')
  try {
    const r = await api.ai.suggest({ mode: 'explain', error: _lastDryRunErrors[0], yaml: _textarea?.value })
    el.innerHTML = `<em>${esc(r.explanation || '')}</em>`
  } catch (e) {
    setStatusMessage(el, `Could not explain: ${e.message}`, 'error')
  }
}

async function _editorAiFix() {
  const el = document.getElementById('editor-ai-explain-result')
  if (!_lastDryRunErrors.length || !el) return
  const original = _textarea?.value
  setStatusMessage(el, 'Fixing…', 'info')
  try {
    const plugins = await _getPlugins()
    const r = await api.ai.suggest({ mode: 'fix', error: _lastDryRunErrors[0], yaml: original, plugins })
    if (!el.isConnected || _textarea?.value !== original) return
    if (!r.yaml) throw new Error('No YAML returned')
    _applyAiYaml(r)
    setStatusMessage(el, '', 'muted')
    toast('YAML fixed — review the changes')
  } catch (e) {
    setStatusMessage(el, `Could not fix: ${e.message}`, 'error')
  }
}
