// ── CodeMirror 6 YAML editor wrapper (Wave 3 PR 3.2) ─────────────────────────
// Provides YAML syntax highlighting, line numbers, folding, history, Tab
// indent, and Mod-s save while keeping #editor-textarea bidirectionally synced.

import { defaultKeymap, history, historyKeymap, indentWithTab } from '@codemirror/commands'
import { yaml } from '@codemirror/lang-yaml'
import {
  HighlightStyle,
  bracketMatching,
  foldGutter,
  syntaxHighlighting,
} from '@codemirror/language'
import { EditorState } from '@codemirror/state'
import {
  EditorView,
  drawSelection,
  highlightActiveLine,
  highlightActiveLineGutter,
  keymap,
  lineNumbers,
} from '@codemirror/view'
import { tags } from '@lezer/highlight'

const tramYamlHighlight = HighlightStyle.define([
  { tag: tags.propertyName, color: 'var(--yaml-key, #38bdf8)', fontWeight: '500' },
  { tag: tags.string, color: 'var(--yaml-str, #a3e635)' },
  { tag: tags.number, color: 'var(--yaml-num, #fbbf24)' },
  { tag: tags.bool, color: 'var(--yaml-bool, #f472b6)' },
  { tag: tags.null, color: 'var(--yaml-bool, #f472b6)' },
  { tag: tags.comment, color: 'var(--yaml-comment, #64748b)', fontStyle: 'italic' },
  { tag: tags.punctuation, color: 'var(--text-secondary, #94a3b8)' },
])

const tramEditorTheme = EditorView.theme({
  '&': {
    height: '100%',
    minHeight: '460px',
    fontSize: '13px',
    fontFamily: 'var(--font-mono, ui-monospace, SFMono-Regular, Menlo, monospace)',
    backgroundColor: 'var(--surface-code, transparent)',
    color: 'var(--text-primary, #e2e8f0)',
  },
  '.cm-scroller': {
    overflow: 'auto',
    lineHeight: '1.55',
  },
  '.cm-gutters': {
    backgroundColor: 'var(--surface-subtle, rgba(15, 23, 42, 0.35))',
    color: 'var(--text-muted, #64748b)',
    borderRight: '1px solid var(--border-subtle, rgba(148, 163, 184, 0.16))',
  },
  '.cm-activeLineGutter': {
    backgroundColor: 'rgba(56, 189, 248, 0.1)',
  },
  '.cm-activeLine': {
    backgroundColor: 'rgba(56, 189, 248, 0.06)',
  },
})

export function mountCodeMirrorYamlEditor({ host, initialDoc = '', onChange, onSave } = {}) {
  if (!host) return null
  host.innerHTML = ''

  let suppressChange = false

  const saveBinding = {
    key: 'Mod-s',
    preventDefault: true,
    run: () => {
      if (typeof onSave === 'function') onSave()
      return true
    },
  }

  const state = EditorState.create({
    doc: String(initialDoc ?? ''),
    extensions: [
      lineNumbers(),
      highlightActiveLineGutter(),
      highlightActiveLine(),
      history(),
      foldGutter(),
      drawSelection(),
      bracketMatching(),
      yaml(),
      syntaxHighlighting(tramYamlHighlight),
      tramEditorTheme,
      keymap.of([saveBinding, indentWithTab, ...defaultKeymap, ...historyKeymap]),
      EditorView.updateListener.of((update) => {
        if (!update.docChanged || suppressChange) return
        if (typeof onChange === 'function') {
          onChange(update.state.doc.toString())
        }
      }),
    ],
  })

  const view = new EditorView({ state, parent: host })

  return {
    view,
    getValue: () => view.state.doc.toString(),
    setValue: (nextDoc) => {
      const value = String(nextDoc ?? '')
      if (value === view.state.doc.toString()) return
      suppressChange = true
      try {
        view.dispatch({
          changes: { from: 0, to: view.state.doc.length, insert: value },
        })
      } finally {
        suppressChange = false
      }
    },
    focus: () => view.focus(),
    destroy: () => view.destroy(),
  }
}
