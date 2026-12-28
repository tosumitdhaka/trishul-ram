import { defaultKeymap, history, historyKeymap } from '@codemirror/commands'
import { yaml } from '@codemirror/lang-yaml'
import {
  HighlightStyle,
  bracketMatching,
  foldGutter,
  syntaxHighlighting,
} from '@codemirror/language'
import { type Diagnostic, lintGutter, setDiagnostics } from '@codemirror/lint'
import { Compartment, EditorState } from '@codemirror/state'
import {
  EditorView,
  drawSelection,
  highlightActiveLine,
  highlightActiveLineGutter,
  keymap,
  lineNumbers,
} from '@codemirror/view'
import { tags } from '@lezer/highlight'
import { forwardRef, useEffect, useId, useImperativeHandle, useRef } from 'react'

export interface YamlDiagnosticInput {
  line: number
  message: string
  severity?: 'error' | 'warning' | 'info'
}

export interface YamlEditorHandle {
  getValue: () => string
  setValue: (nextDoc: string) => void
  focus: () => void
  gotoLine: (line: number) => void
}

export interface YamlEditorProps {
  value: string
  onChange?: (nextValue: string) => void
  onSave?: () => void
  diagnostics?: YamlDiagnosticInput[]
  readOnly?: boolean
  minHeight?: number
  ariaLabel?: string
  testId?: string
}

const tramYamlHighlight = HighlightStyle.define([
  { tag: tags.propertyName, color: 'var(--yaml-key)', fontWeight: '600' },
  { tag: tags.string, color: 'var(--yaml-str)' },
  { tag: tags.number, color: 'var(--yaml-num)' },
  { tag: tags.bool, color: 'var(--yaml-bool)', fontWeight: '500' },
  { tag: tags.null, color: 'var(--yaml-bool)' },
  { tag: tags.comment, color: 'var(--yaml-comment)', fontStyle: 'italic' },
  { tag: tags.punctuation, color: 'var(--muted)' },
  { tag: tags.atom, color: 'var(--yaml-bool)' },
])

function buildEditorTheme(minHeight: number) {
  return EditorView.theme({
    '&': {
      height: '100%',
      minHeight: `${minHeight}px`,
      fontSize: '13px',
      fontFamily: 'var(--tui-font-mono)',
      backgroundColor: 'var(--tui-bg-terminal)',
      color: 'var(--text)',
      border: '1px solid var(--border)',
      borderRadius: 'var(--tui-radius-sm)',
      overflow: 'hidden',
    },
    '&.cm-focused': {
      outline: '2px solid var(--accent)',
      outlineOffset: '1px',
    },
    '.cm-scroller': {
      overflow: 'auto',
      lineHeight: '1.55',
      fontFamily: 'var(--tui-font-mono)',
    },
    '.cm-content': {
      caretColor: 'var(--accent)',
      padding: '8px 0',
    },
    '.cm-cursor, .cm-dropCursor': {
      borderLeftColor: 'var(--accent)',
      borderLeftWidth: '2px',
    },
    '.cm-gutters': {
      backgroundColor: 'var(--bg-2)',
      color: 'var(--cm-gutter-fg)',
      borderRight: '1px solid var(--border)',
      fontSize: '12px',
    },
    '.cm-lineNumbers .cm-gutterElement': {
      padding: '0 8px 0 10px',
      color: 'var(--cm-gutter-fg)',
    },
    '.cm-activeLine': {
      backgroundColor: 'var(--cm-active-line)',
    },
    '.cm-activeLineGutter': {
      backgroundColor: 'var(--cm-active-line)',
      color: 'var(--text)',
      fontWeight: '600',
    },
    '.cm-selectionBackground, &.cm-focused .cm-selectionBackground, ::selection': {
      backgroundColor: 'var(--cm-selection) !important',
    },
    '.cm-lintRange-error': {
      backgroundImage: 'none',
      textDecoration: 'underline wavy var(--danger)',
      textUnderlineOffset: '3px',
    },
    '.cm-lintRange-warning': {
      backgroundImage: 'none',
      textDecoration: 'underline wavy var(--warning)',
      textUnderlineOffset: '3px',
    },
    '.cm-gutter-lint': {
      width: '1.4em',
    },
    '.cm-gutter-lint .cm-gutterElement': {
      display: 'flex',
      alignItems: 'center',
      justifyContent: 'center',
      padding: '0 2px',
    },
    '.cm-lint-marker-error': {
      content: 'none',
      backgroundImage: 'none',
      width: '9px',
      height: '9px',
      borderRadius: '9999px',
      backgroundColor: 'var(--danger)',
      boxShadow: '0 0 0 2px var(--danger-bg)',
      display: 'inline-block',
    },
    '.cm-lint-marker-warning': {
      content: 'none',
      backgroundImage: 'none',
      width: '9px',
      height: '9px',
      borderRadius: '9999px',
      backgroundColor: 'var(--warning)',
      boxShadow: '0 0 0 2px var(--warning-bg)',
      display: 'inline-block',
    },
    '.cm-tooltip': {
      backgroundColor: 'var(--cm-lint-bg)',
      color: 'var(--cm-lint-fg)',
      border: '1px solid var(--border-control)',
      borderRadius: 'var(--tui-radius-sm)',
      boxShadow: 'var(--tui-shadow-md)',
      fontSize: '12px',
    },
    '.cm-tooltip-lint': {
      backgroundColor: 'var(--cm-lint-bg)',
      color: 'var(--cm-lint-fg)',
    },
    '.cm-diagnostic': {
      padding: '6px 10px',
      color: 'var(--cm-lint-fg)',
      fontSize: '12px',
    },
    '.cm-diagnostic-error': {
      borderLeft: '3px solid var(--danger)',
    },
    '.cm-diagnostic-warning': {
      borderLeft: '3px solid var(--warning)',
    },
  })
}

/**
 * Resolve a backend dry-run or Pydantic validation issue string to a 1-based YAML line number.
 * 1. Explicit "line N" hints (PyYAML parse errors), then
 * 2. First line defining a key named in the issue (longest key match first).
 */
export function resolveIssueLine(issue: string, yamlText: string): number | null {
  const lines = String(yamlText || '').split('\n')
  const text = String(issue || '')
  const lineHint = text.match(/line\s+(\d+)/i)
  if (lineHint) {
    const n = Number.parseInt(lineHint[1], 10)
    if (n >= 1 && n <= lines.length) return n
  }
  const keys = Array.from(text.matchAll(/[A-Za-z_][A-Za-z0-9_.-]*/g), (m) => m[0])
  const unique = [...new Set(keys)].sort((a, b) => b.length - a.length)
  for (const key of unique) {
    const candidates = [key, key.split('.').pop(), key.split('.')[0]].filter(Boolean) as string[]
    for (const candidate of candidates) {
      const escaped = candidate.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')
      const pattern = new RegExp(`^(\\s*)(-\\s+)?${escaped}\\s*:`)
      const idx = lines.findIndex((l) => pattern.test(l))
      if (idx >= 0) return idx + 1
    }
  }
  return null
}

export function mapIssuesToDiagnostics(
  issues: string[],
  yamlText: string,
  severity: 'error' | 'warning' = 'error',
): YamlDiagnosticInput[] {
  const out: YamlDiagnosticInput[] = []
  for (const issue of issues || []) {
    const msg = String(issue || '').trim()
    if (!msg) continue
    const line = resolveIssueLine(msg, yamlText) ?? 1
    out.push({ line, message: msg, severity })
  }
  return out
}

export const YamlEditor = forwardRef<YamlEditorHandle, YamlEditorProps>(function YamlEditor(
  {
    value,
    onChange,
    onSave,
    diagnostics = [],
    readOnly = false,
    minHeight = 460,
    ariaLabel = 'Pipeline YAML editor',
    testId = 'yaml-editor',
  }: YamlEditorProps,
  ref,
) {
  const hostRef = useRef<HTMLDivElement | null>(null)
  const viewRef = useRef<EditorView | null>(null)
  const readOnlyCompRef = useRef<Compartment>(new Compartment())
  const suppressChangeRef = useRef(false)
  const onChangeRef = useRef(onChange)
  const onSaveRef = useRef(onSave)
  const hintId = useId()

  onChangeRef.current = onChange
  onSaveRef.current = onSave

  useEffect(() => {
    const host = hostRef.current
    if (!host) return

    const saveBinding = {
      key: 'Mod-s',
      preventDefault: true,
      run: () => {
        onSaveRef.current?.()
        return true
      },
    }

    const escapeBlurBinding = {
      key: 'Escape',
      run: (view: EditorView) => {
        view.contentDOM.blur()
        return true
      },
    }

    const state = EditorState.create({
      doc: String(value ?? ''),
      extensions: [
        lineNumbers(),
        highlightActiveLineGutter(),
        highlightActiveLine(),
        history(),
        foldGutter(),
        drawSelection(),
        bracketMatching(),
        lintGutter(),
        yaml(),
        syntaxHighlighting(tramYamlHighlight),
        buildEditorTheme(minHeight),
        readOnlyCompRef.current.of([
          EditorState.readOnly.of(readOnly),
          EditorView.editable.of(!readOnly),
        ]),
        EditorView.contentAttributes.of({
          'aria-label': ariaLabel,
          'aria-describedby': hintId,
        }),
        // Omit indentWithTab so Tab moves focus naturally out of the editor (WCAG 2.1.2).
        // Users can still indent/dedent with Mod-] / Mod-[ or exit via Escape.
        keymap.of([saveBinding, escapeBlurBinding, ...defaultKeymap, ...historyKeymap]),
        EditorView.updateListener.of((update) => {
          if (!update.docChanged || suppressChangeRef.current) return
          onChangeRef.current?.(update.state.doc.toString())
        }),
      ],
    })

    const view = new EditorView({ state, parent: host })
    viewRef.current = view

    return () => {
      view.destroy()
      viewRef.current = null
    }
    // Mount CM6 once per host/minHeight/ariaLabel
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [minHeight, ariaLabel, hintId])

  useEffect(() => {
    const view = viewRef.current
    if (!view) return
    view.dispatch({
      effects: readOnlyCompRef.current.reconfigure([
        EditorState.readOnly.of(readOnly),
        EditorView.editable.of(!readOnly),
      ]),
    })
  }, [readOnly])

  useEffect(() => {
    const view = viewRef.current
    if (!view) return
    const nextDoc = String(value ?? '')
    if (nextDoc === view.state.doc.toString()) return
    suppressChangeRef.current = true
    try {
      view.dispatch({
        changes: { from: 0, to: view.state.doc.length, insert: nextDoc },
      })
    } finally {
      suppressChangeRef.current = false
    }
  }, [value])

  useEffect(() => {
    const view = viewRef.current
    if (!view) return
    const doc = view.state.doc
    const cmDiagnostics: Diagnostic[] = diagnostics.map((item) => {
      const clampedLine = Math.max(1, Math.min(item.line, doc.lines))
      const lineObj = doc.line(clampedLine)
      const from = lineObj.from
      const to = Math.max(lineObj.to, Math.min(lineObj.from + 1, doc.length))
      return {
        from,
        to,
        severity: item.severity || 'error',
        message: item.message,
      }
    })
    view.dispatch(setDiagnostics(view.state, cmDiagnostics))
  }, [diagnostics])

  useImperativeHandle(
    ref,
    () => ({
      getValue: () => viewRef.current?.state.doc.toString() ?? value,
      setValue: (nextDoc: string) => {
        const view = viewRef.current
        if (!view) return
        const str = String(nextDoc ?? '')
        if (str === view.state.doc.toString()) return
        suppressChangeRef.current = true
        try {
          view.dispatch({
            changes: { from: 0, to: view.state.doc.length, insert: str },
          })
        } finally {
          suppressChangeRef.current = false
        }
      },
      focus: () => viewRef.current?.focus(),
      gotoLine: (line: number) => {
        const view = viewRef.current
        if (!view) return
        const clamped = Math.max(1, Math.min(line, view.state.doc.lines))
        const lineObj = view.state.doc.line(clamped)
        view.dispatch({
          selection: { anchor: lineObj.from },
          effects: EditorView.scrollIntoView(lineObj.from, { y: 'center' }),
        })
        view.focus()
      },
    }),
    [value],
  )

  return (
    <div style={{ width: '100%' }}>
      <div ref={hostRef} data-testid={testId} style={{ width: '100%' }} />
      <div
        id={hintId}
        style={{
          marginTop: 4,
          fontSize: 11,
          color: 'var(--muted)',
        }}
      >
        Tab moves focus out of editor · Ctrl/Cmd+] or [ to indent/dedent · Esc to blur
      </div>
    </div>
  )
})
