import { useRequestWait } from '../lib/useRequestWait'
import {
  BookOpen,
  Check,
  Copy,
  FileDiff,
  PlayCircle,
  Plug,
  RotateCcw,
  Save,
  Sparkles,
  Square,
  Undo2,
  Wrench,
  X,
} from 'lucide-react'
import { useQueryClient } from '@tanstack/react-query'
import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { Link, useLocation, useNavigate, useParams, useSearchParams } from 'react-router-dom'
import { api, ApiError } from '../api/client'
import { queryKeys, usePluginsQuery } from '../api/queries'
import type {
  AiStatusResponse,
  AiSuggestResponse,
  ConnectorTestPipelineResult,
  DryRunResult,
} from '../api/types'
import { ConfirmDialog } from '../components/ConfirmDialog'
import { SlideDrawer } from '../components/SlideDrawer'
import { YamlDiff } from '../components/YamlDiff'
import {
  mapIssuesToDiagnostics,
  YamlEditor,
  type YamlDiagnosticInput,
  type YamlEditorHandle,
} from '../components/YamlEditor'
import { useAuth } from '../context/AuthContext'
import { useClusterRole } from '../context/ClusterRoleContext'
import { useToast } from '../context/ToastContext'
import { safeGetItem, safeRemoveItem, safeSetItem, STORAGE_KEYS } from '../lib/storage'

const DEFAULT_TEMPLATE = `name: my-pipeline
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

const LEGACY_DRAFT_KEY = 'tram_editor_draft'
const WIZARD_PREFILL_KEY = 'tram_wizard_prefill'
const DRAFT_DEBOUNCE_MS = 500

const SSE_PHASE_LABELS: Record<string, string> = {
  calling_ai: 'Calling AI provider…',
  generating: 'Generating pipeline YAML…',
  modifying: 'Modifying pipeline YAML…',
  validating: 'Validating generated YAML…',
  retrying: 'Validation failed — retrying with AI…',
  done: 'Finalizing proposal…',
}

interface StoredDraft {
  name: string | null
  yaml: string
  savedAt: number
}

function readEditorDraft(): StoredDraft | null {
  const rawV2 = safeGetItem(STORAGE_KEYS.EDITOR_DRAFT)
  const raw = rawV2 ?? safeGetItem(LEGACY_DRAFT_KEY)
  if (!raw) return null
  try {
    const parsed = JSON.parse(raw) as Partial<StoredDraft>
    if (parsed && typeof parsed.yaml === 'string') {
      const normalized: StoredDraft = {
        name: typeof parsed.name === 'string' ? parsed.name : null,
        yaml: parsed.yaml,
        savedAt: typeof parsed.savedAt === 'number' ? parsed.savedAt : Date.now(),
      }
      // One-way migration from legacy key into tram_v2_editor_draft
      if (!rawV2) {
        safeSetItem(STORAGE_KEYS.EDITOR_DRAFT, JSON.stringify(normalized))
      }
      return normalized
    }
  } catch {
    /* ignore malformed JSON */
  }
  return null
}

function writeEditorDraft(name: string | null, yaml: string): void {
  safeSetItem(
    STORAGE_KEYS.EDITOR_DRAFT,
    JSON.stringify({ name, yaml, savedAt: Date.now() }),
  )
}

function clearEditorDraft(): void {
  safeRemoveItem(STORAGE_KEYS.EDITOR_DRAFT)
  safeRemoveItem(LEGACY_DRAFT_KEY)
}

interface StagedProposal {
  baseline: string
  proposal: AiSuggestResponse
}

export function EditorPage() {
  const location = useLocation()
  return <EditorDocument key={location.pathname + location.search} />
}

function EditorDocument() {
  const { name: rawParamName } = useParams()
  const editName = rawParamName ? decodeURIComponent(rawParamName) : null
  const isEdit = Boolean(editName)

  const [searchParams] = useSearchParams()
  const navigate = useNavigate()
  const qc = useQueryClient()
  const { toast } = useToast()
  const { hasRole, allowsPipeline } = useAuth()
  const { isStandby, standbyReason } = useClusterRole()
  const pluginsQuery = usePluginsQuery(true)

  const fromParam = searchParams.get('from') || ''
  const templateParam = searchParams.get('template') || ''
  const returnParam = searchParams.get('return') || 'pipelines'
  const returnTo = ['detail', 'dashboard', 'pipelines'].includes(returnParam)
    ? returnParam
    : 'pipelines'

  const editorRef = useRef<YamlEditorHandle | null>(null)
  const draftTimerRef = useRef<number | null>(null)
  const aiAbortRef = useRef<AbortController | null>(null)

  const [loading, setLoading] = useState(true)
  const [loadError, setLoadError] = useState('')
  const [loadAttempt, setLoadAttempt] = useState(0)
  const documentAlive = useRef(false)
  const savePending = useRef(false)
  const [yaml, setYaml] = useState('')
  const [originalYaml, setOriginalYaml] = useState<string | null>(null)
  const [diagnostics, setDiagnostics] = useState<YamlDiagnosticInput[]>([])

  // Draft recovery banner
  const [pendingDraft, setPendingDraft] = useState<StoredDraft | null>(null)

  // Diff vs saved panel
  const [showSavedDiff, setShowSavedDiff] = useState(false)

  // Dry run & connector test
  const [dryRunning, setDryRunning] = useState(false)
  const [dryRunResult, setDryRunResult] = useState<DryRunResult | null>(null)
  const [testingConnectors, setTestingConnectors] = useState(false)
  const [connectorResult, setConnectorResult] = useState<ConnectorTestPipelineResult | null>(null)
  const [saving, setSaving] = useState(false)
  const [saveUnconfirmed, setSaveUnconfirmed] = useState(false)
  const [copied, setCopied] = useState(false)

  // AI Workbench
  const [aiStatus, setAiStatus] = useState<AiStatusResponse>({ enabled: false })
  const [aiPrompt, setAiPrompt] = useState('')
  const [aiInstruction, setAiInstruction] = useState('')
  const [aiStreaming, setAiStreaming] = useState(false)
  const [aiStreamStatus, setAiStreamStatus] = useState('')
  const [aiStreamPreview, setAiStreamPreview] = useState('')
  const [stagedProposal, setStagedProposal] = useState<StagedProposal | null>(null)
  const [aiUndoSnapshot, setAiUndoSnapshot] = useState<string | null>(null)
  const [aiValidation, setAiValidation] = useState<AiSuggestResponse | null>(null)
  const [aiExplainText, setAiExplainText] = useState('')
  const [aiExplainBusy, setAiExplainBusy] = useState(false)
  const diagnosticWait = useRequestWait()

  // Plugins drawer
  const [pluginsDrawerOpen, setPluginsDrawerOpen] = useState(false)

  // In-app unsaved navigation guard (U13)
  const [pendingLeaveAction, setPendingLeaveAction] = useState<(() => void) | null>(null)

  // Refs for unmount flush & beforeunload
  const yamlRef = useRef(yaml)
  const baselineRef = useRef<string | null>(null)
  const editNameRef = useRef(editName)
  const loadingRef = useRef(loading)
  const pendingDraftRef = useRef<StoredDraft | null>(pendingDraft)
  const dirtyRef = useRef(false)
  yamlRef.current = yaml
  editNameRef.current = editName
  loadingRef.current = loading
  pendingDraftRef.current = pendingDraft

  const flushDraftNow = useCallback(() => {
    if (draftTimerRef.current !== null) {
      window.clearTimeout(draftTimerRef.current)
      draftTimerRef.current = null
    }
    if (loadingRef.current || pendingDraftRef.current !== null || !dirtyRef.current) {
      return
    }
    if (yamlRef.current === baselineRef.current) {
      clearEditorDraft()
    } else {
      writeEditorDraft(editNameRef.current, yamlRef.current)
    }
  }, [])

  // Load initial document + AI status
  useEffect(() => {
    let active = true
    documentAlive.current = true
    const controller = new AbortController()
    setLoadError('')
    dirtyRef.current = false
    setLoading(true)
    setDiagnostics([])
    setDryRunResult(null)
    setConnectorResult(null)
    setShowSavedDiff(false)
    setStagedProposal(null)
    setAiUndoSnapshot(null)
    setAiValidation(null)
    setAiExplainText('')
    setPendingDraft(null)

    const load = async () => {
      const aiPromise = api.ai.status().catch(() => ({ enabled: false }))
      let loadedYaml = DEFAULT_TEMPLATE
      let loadedOriginal: string | null = null

      if (isEdit && editName) {
        try {
          const p = await api.pipelines.get(editName, { revealSecrets: true, signal: controller.signal })
          const doc = p?.yaml || p?.raw
          if (typeof doc !== 'string' || !doc.trim() || (p.name && p.name !== editName)) {
            throw new Error('The server did not return the requested pipeline document.')
          }
          loadedYaml = doc
          loadedOriginal = loadedYaml
        } catch (err) {
          if (active) {
            setLoadError((err as Error).message || 'No document received')
            setLoading(false)
          }
          return
        }
      } else {
        if (fromParam === 'wizard') {
          let prefill: string | null = null
          try {
            prefill = sessionStorage.getItem(WIZARD_PREFILL_KEY)
          } catch {
            prefill = null
          }
          if (prefill) {
            loadedYaml = prefill
            toast('Wizard YAML loaded — dry-run, then save', 'info')
          }
        }
        if (templateParam) {
          try {
            const list = await api.templates.list()
            const tpl = (list || []).find((t) => t.name === templateParam)
            if (tpl?.yaml) {
              loadedYaml = tpl.yaml
              toast(`Template "${tpl.name}" loaded — edit name and connection details, then save`, 'info')
            } else {
              toast(`Template "${templateParam}" not found — started from default template`, 'warning')
            }
          } catch (err) {
            toast(`Could not load template: ${(err as Error).message}`, 'error')
          }
        }
      }

      const aiStat = await aiPromise
      if (!active) return

      setYaml(loadedYaml)
      setOriginalYaml(loadedOriginal)
      baselineRef.current = loadedYaml
      setAiStatus(aiStat || { enabled: false })
      setLoading(false)

      // Check for matching unsaved draft
      const draft = readEditorDraft()
      if (draft && draft.name === (editName ?? null) && draft.yaml !== loadedYaml) {
        setPendingDraft(draft)
      }
    }

    void load()

    return () => {
      active = false
      documentAlive.current = false
      controller.abort()
      aiAbortRef.current?.abort()
      aiAbortRef.current = null
      flushDraftNow()
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [editName, isEdit, fromParam, templateParam, loadAttempt])

  // beforeunload + in-app navigation guard when unsaved changes exist (U13)
  useEffect(() => {
    const onBeforeUnload = (event: BeforeUnloadEvent) => {
      if (!dirtyRef.current || yamlRef.current === baselineRef.current) return
      flushDraftNow()
      event.preventDefault()
      event.returnValue = ''
    }
    const onDocumentClick = (event: MouseEvent) => {
      if (!dirtyRef.current || yamlRef.current === baselineRef.current) return
      if (event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) {
        return
      }
      const target = event.target as HTMLElement | null
      const anchor = target?.closest?.('a[href]') as HTMLAnchorElement | null
      if (!anchor || anchor.target === '_blank' || anchor.hasAttribute('download')) return
      const href = anchor.getAttribute('href') || ''
      if (!href.startsWith('#/')) return
      const nextRoute = href.slice(1)
      if (!nextRoute || nextRoute === window.location.hash.slice(1)) return
      event.preventDefault()
      event.stopPropagation()
      setPendingLeaveAction(() => () => {
        flushDraftNow()
        navigate(nextRoute)
      })
    }
    window.addEventListener('beforeunload', onBeforeUnload)
    document.addEventListener('click', onDocumentClick, true)
    return () => {
      window.removeEventListener('beforeunload', onBeforeUnload)
      document.removeEventListener('click', onDocumentClick, true)
    }
  }, [flushDraftNow, navigate])

  const scheduleDraftSave = useCallback((nextValue: string) => {
    if (draftTimerRef.current !== null) {
      window.clearTimeout(draftTimerRef.current)
    }
    draftTimerRef.current = window.setTimeout(() => {
      draftTimerRef.current = null
      if (nextValue === baselineRef.current) {
        clearEditorDraft()
      } else {
        writeEditorDraft(editNameRef.current, nextValue)
      }
    }, DRAFT_DEBOUNCE_MS)
  }, [])

  const handleEditorChange = useCallback(
    (nextValue: string) => {
      dirtyRef.current = true
      yamlRef.current = nextValue
      setYaml(nextValue)
      setDryRunResult(null)
      setConnectorResult(null)
      setAiExplainText('')
      setAiValidation(null)
      if (diagnostics.length) setDiagnostics([])
      if (aiUndoSnapshot !== null) setAiUndoSnapshot(null)
      if (pendingDraft) setPendingDraft(null)
      try {
        sessionStorage.removeItem(WIZARD_PREFILL_KEY)
      } catch {
        /* ignore */
      }
      scheduleDraftSave(nextValue)
    },
    [aiUndoSnapshot, diagnostics.length, pendingDraft, scheduleDraftSave],
  )

  const leaveEditor = useCallback(
    (pipelineName: string | null) => {
      setAiUndoSnapshot(null)
      if (returnTo === 'detail' && pipelineName) {
        navigate(`/pipelines/${encodeURIComponent(pipelineName)}`)
        return
      }
      navigate(returnTo === 'dashboard' ? '/dashboard' : '/pipelines')
    },
    [navigate, returnTo],
  )

  const handleSave = useCallback(async () => {
    if (loading || loadError || saveUnconfirmed || savePending.current || (isEdit && !originalYaml)) return
    if (isStandby) {
      toast(standbyReason, 'warning')
      return
    }
    if (!hasRole('admin')) {
      toast('Admin role required to save pipelines', 'error')
      return
    }
    if (editName && !allowsPipeline(editName)) {
      toast(`You do not have permission to edit pipeline "${editName}"`, 'error')
      return
    }
    const submitted = yamlRef.current
    const trimmed = submitted.trim()
    if (!trimmed) {
      toast('Nothing to save', 'error')
      return
    }
    // Hard-block saving literal ***redacted*** placeholders
    if (trimmed.includes('***redacted***')) {
      toast(
        'Cannot save: replace "***redacted***" placeholders with real credentials or ${ENV_VAR} references first',
        'error',
      )
      return
    }
    if (isEdit && editName && baselineRef.current !== null && trimmed === baselineRef.current.trim()) {
      toast('No changes — pipeline is already up to date', 'info')
      baselineRef.current = yamlRef.current
      clearEditorDraft()
      leaveEditor(editName)
      return
    }

    // The server can already have changed before a receipt arrives. Null is
    // intentionally distinct from the last YAML loaded for display. User
    // acknowledgement unlocks Save, but cannot certify a server baseline.
    const priorBaseline = baselineRef.current
    baselineRef.current = null
    savePending.current = true
    dirtyRef.current = true
    flushDraftNow()
    setShowSavedDiff(false)
    setSaving(true)
    try {
      let savedName = editName
      if (isEdit && editName) {
        const receipt = await api.pipelines.update(editName, trimmed)
        if (receipt?.name !== editName) throw new Error('Pipeline update receipt did not match the document')
      } else {
        const created = await api.pipelines.create(trimmed)
        if (typeof created?.name !== 'string' || !created.name.trim()) throw new Error('Missing pipeline creation receipt')
        savedName = created.name
      }
      const invalidations: Promise<unknown>[] = [
        qc.invalidateQueries({ queryKey: queryKeys.pipelines }),
        qc.invalidateQueries({ queryKey: ['stats'] }),
      ]
      if (savedName) {
        invalidations.push(
          qc.invalidateQueries({ queryKey: queryKeys.pipeline(savedName) }),
          qc.invalidateQueries({ queryKey: queryKeys.pipelineVersions(savedName) }),
        )
      }
      await Promise.all(invalidations)
      if (!documentAlive.current) return
      setOriginalYaml(submitted)
      baselineRef.current = submitted
      if (yamlRef.current !== submitted) {
        toast('Earlier version saved. Your newer edits are still unsaved.', 'info')
        flushDraftNow()
        if (!editName && savedName) {
          // Continue as an edit, not a second create. Carry the current draft
          // under the new document key; do not let unmount overwrite its name.
          writeEditorDraft(savedName, yamlRef.current)
          dirtyRef.current = false
          navigate(`/editor/${encodeURIComponent(savedName)}?return=${encodeURIComponent(returnTo)}`, { replace: true })
        }
        return
      }
      toast(isEdit ? `Saved ${editName}` : 'Pipeline created', 'success')
      clearEditorDraft()
      leaveEditor(savedName)
    } catch (err) {
      if (!documentAlive.current) return
      const msg = (err as Error).message || 'Save failed'
      const newer = yamlRef.current !== submitted
      // A missing response is not a rejected write. Never silently discard a
      // receipt/error, mark a newer draft as saved, or retry automatically.
      const rejected = err instanceof ApiError && err.status >= 400 && err.status < 500 && err.status !== 408
      if (!rejected) {
        flushDraftNow()
        setSaveUnconfirmed(true)
        toast('Save not confirmed. Your draft is still here; check the saved state before retrying.', 'warning')
        return
      }
      baselineRef.current = priorBaseline
      if (newer) {
        flushDraftNow()
        const status = yamlRef.current !== priorBaseline ? 'Your newer edits are still unsaved.' : 'Your current YAML matches the saved version.'
        toast(`The earlier version was not saved: ${msg}. ${status}`, 'error')
        return
      }
      toast(msg, 'error')
      const diags = mapIssuesToDiagnostics([msg], yamlRef.current, 'error')
      setDiagnostics(diags)
      if (diags.length) editorRef.current?.gotoLine(diags[0].line)
    } finally {
      savePending.current = false
      if (documentAlive.current) setSaving(false)
    }
  }, [loading, loadError, saveUnconfirmed, flushDraftNow, navigate, returnTo, allowsPipeline, editName, hasRole, isEdit, isStandby, leaveEditor, originalYaml, qc, standbyReason, toast])

  const handleDryRun = async () => {
    if (!hasRole('operator')) return
    const trimmed = yaml.trim()
    if (!trimmed) {
      toast('Nothing to dry-run', 'error')
      return
    }
    setDryRunning(true)
    setAiExplainText('')
    try {
      const res = await api.pipelines.dryRun(trimmed)
      if (!documentAlive.current || yamlRef.current !== yaml) return
      setDryRunResult(res)
      if (res.valid) {
        setDiagnostics([])
      } else {
        const diags = mapIssuesToDiagnostics(res.issues, yaml, 'error')
        setDiagnostics(diags)
        if (diags.length) editorRef.current?.gotoLine(diags[0].line)
      }
    } catch (err) {
      if (!documentAlive.current || yamlRef.current !== yaml) return
      const msg = (err as Error).message || 'Dry run failed'
      setDryRunResult({ valid: false, issues: [msg], errors: [msg], warnings: [] })
      const diags = mapIssuesToDiagnostics([msg], yaml, 'error')
      setDiagnostics(diags)
      toast(`Dry run: ${msg}`, 'error')
    } finally {
      setDryRunning(false)
    }
  }

  const handleTestConnectors = async () => {
    if (!hasRole('operator')) return
    const trimmed = yaml.trim()
    if (!trimmed) {
      toast('Nothing to test', 'error')
      return
    }
    setTestingConnectors(true)
    try {
      const res = await api.connectors.testPipeline(trimmed)
      if (!documentAlive.current || yamlRef.current !== yaml) return
      setConnectorResult(res)
    } catch (err) {
      toast(`Test error: ${(err as Error).message}`, 'error')
    } finally {
      setTestingConnectors(false)
    }
  }

  const handleCopy = async () => {
    try {
      await navigator.clipboard.writeText(yaml)
      setCopied(true)
      window.setTimeout(() => setCopied(false), 1500)
    } catch {
      toast('Copy failed — use Ctrl+A / Ctrl+C', 'error')
    }
  }

  const handleRestoreDraft = () => {
    if (!pendingDraft) return
    dirtyRef.current = true
    setDryRunResult(null)
    setConnectorResult(null)
    setYaml(pendingDraft.yaml)
    editorRef.current?.setValue(pendingDraft.yaml)
    setAiUndoSnapshot(null)
    setPendingDraft(null)
    writeEditorDraft(editName, pendingDraft.yaml)
    toast('Draft restored', 'info')
  }

  const handleDiscardDraft = () => {
    dirtyRef.current = true
    clearEditorDraft()
    setPendingDraft(null)
  }

  const applyAiYaml = useCallback(
    (result: AiSuggestResponse) => {
      if (!result.yaml) return
      dirtyRef.current = true
      const prevYaml = yamlRef.current
      setAiUndoSnapshot(prevYaml)
      setDryRunResult(null)
      setConnectorResult(null)
      setYaml(result.yaml)
      editorRef.current?.setValue(result.yaml)
      setAiValidation(result)
      setDiagnostics([])
      if (Array.isArray(result.redacted_fields) && result.redacted_fields.length > 0) {
        toast(
          `Some secret fields still contain "***redacted***" (${result.redacted_fields.join(', ')}) — restore or replace before saving`,
          'error',
        )
      }
      writeEditorDraft(editNameRef.current, result.yaml)
    },
    [toast],
  )

  const handleAcceptProposal = () => {
    if (!stagedProposal) return
    const proposal = stagedProposal.proposal
    setStagedProposal(null)
    applyAiYaml(proposal)
    toast('AI proposal accepted — review and save', 'success')
  }

  const handleRejectProposal = () => {
    setStagedProposal(null)
    setAiValidation(null)
    toast('AI proposal rejected', 'info')
  }

  const handleUndoAi = () => {
    if (aiUndoSnapshot === null) return
    dirtyRef.current = true
    const restored = aiUndoSnapshot
    setDryRunResult(null)
    setConnectorResult(null)
    setYaml(restored)
    editorRef.current?.setValue(restored)
    setAiUndoSnapshot(null)
    setAiValidation(null)
    if (restored === baselineRef.current) clearEditorDraft()
    else writeEditorDraft(editNameRef.current, restored)
    toast('AI change undone', 'info')
  }

  const runAiStream = async (mode: 'generate' | 'modify') => {
    if (!hasRole('operator')) return
    const promptText = mode === 'generate' ? aiPrompt.trim() : aiInstruction.trim()
    if (!promptText) {
      toast(mode === 'generate' ? 'Enter a description first' : 'Enter an instruction first', 'error')
      return
    }
    if (mode === 'modify' && !yaml.trim()) {
      toast('Editor is empty', 'error')
      return
    }

    aiAbortRef.current?.abort()
    const controller = new AbortController()
    aiAbortRef.current = controller
    setAiStreaming(true)
    setAiStreamStatus(mode === 'generate' ? 'Generating (streaming)…' : 'Modifying (streaming)…')
    setAiStreamPreview('')
    setStagedProposal(null)

    const baselineSnapshot = yaml
    const payload =
      mode === 'generate'
        ? { mode: 'generate', prompt: promptText, plugins: pluginsQuery.data || {} }
        : { mode: 'modify', yaml: baselineSnapshot, instruction: promptText, plugins: pluginsQuery.data || {} }

    try {
      const res = await api.ai.suggestStream(payload, {
        signal: controller.signal,
        onStatus: (data) => {
          const rec = data as Record<string, unknown> | null
          const msg = rec?.message
          if (typeof msg === 'string' && msg) {
            setAiStreamStatus(msg)
            return
          }
          const phase = rec?.phase
          if (typeof phase === 'string' && phase) {
            setAiStreamStatus(SSE_PHASE_LABELS[phase] || phase.replace(/_/g, ' '))
          }
        },
        onChunk: (chunk) => {
          setAiStreamPreview((prev) => prev + chunk)
        },
      })
      if (!res?.yaml) throw new Error('No YAML returned')
      // Stage proposal with explicit baseline snapshot so diff ALWAYS compares candidate vs baseline
      setStagedProposal({ baseline: baselineSnapshot, proposal: res })
      setAiValidation(res)
      setAiStreamPreview(res.yaml)
      if (Array.isArray(res.redacted_fields) && res.redacted_fields.length > 0) {
        toast(
          `Some secret fields still contain "***redacted***" (${res.redacted_fields.join(', ')}) — restore or replace before saving`,
          'warning',
        )
      }
      toast(
        mode === 'generate'
          ? 'YAML generated — review staged diff and Accept or Reject'
          : 'Pipeline proposal ready — Accept or Reject staged diff',
        'info',
      )
    } catch (err) {
      if ((err as Error).name === 'AbortError') {
        toast(mode === 'generate' ? 'AI generation cancelled' : 'AI modification cancelled', 'info')
      } else {
        toast(`AI error: ${(err as Error).message}`, 'error')
      }
    } finally {
      aiAbortRef.current = null
      setAiStreaming(false)
      setAiStreamStatus('')
    }
  }

  const handleAiExplain = async () => {
    if (!hasRole('operator')) return
    const firstIssue = dryRunResult?.issues?.[0]
    if (!firstIssue) return
    const controller = diagnosticWait.start()
    setAiExplainBusy(true)
    setAiExplainText('Explaining…')
    try {
      const r = await api.ai.suggest({ mode: 'explain', error: firstIssue, yaml }, controller.signal)
      if (controller.signal.aborted) return
      if (yamlRef.current !== yaml) return
      setAiExplainText(r.explanation || 'No explanation returned.')
    } catch (err) {
      if (controller.signal.aborted) return
      setAiExplainText(`Could not explain: ${(err as Error).message}`)
    } finally {
      if (diagnosticWait.finish(controller)) setAiExplainBusy(false)
    }
  }

  const handleAiFix = async () => {
    if (!hasRole('admin') || (editName && !allowsPipeline(editName))) {
      toast('Admin permission required to apply AI fixes', 'error')
      return
    }
    const firstIssue = dryRunResult?.issues?.[0]
    if (!firstIssue) return
    const baselineSnapshot = yaml
    const controller = diagnosticWait.start()
    setAiExplainBusy(true)
    setAiExplainText('Generating AI fix proposal…')
    try {
      const r = await api.ai.suggest({
        mode: 'fix',
        error: firstIssue,
        yaml: baselineSnapshot,
        plugins: pluginsQuery.data || {},
      }, controller.signal)
      if (controller.signal.aborted) return
      if (yamlRef.current !== baselineSnapshot) return
      if (!r?.yaml) throw new Error('No YAML returned')
      setStagedProposal({ baseline: baselineSnapshot, proposal: r })
      setAiValidation(r)
      setAiStreamPreview(r.yaml)
      setAiExplainText('')
      toast('AI fix proposal ready — review staged diff and Accept or Reject', 'info')
    } catch (err) {
      if (controller.signal.aborted) return
      setAiExplainText(`Could not fix: ${(err as Error).message}`)
    } finally {
      if (diagnosticWait.finish(controller)) setAiExplainBusy(false)
    }
  }

  const canOperate = hasRole('operator')
  const canSave = hasRole('admin') && (!editName || allowsPipeline(editName))
  const pluginGroups = useMemo(() => {
    const data = pluginsQuery.data
    return [
      { label: 'Sources', items: data?.sources || [] },
      { label: 'Sinks', items: data?.sinks || [] },
      { label: 'Serializers', items: data?.serializers || [] },
      { label: 'Transforms', items: data?.transforms || [] },
    ]
  }, [pluginsQuery.data])

  if (loading || loadError) return (
    <section className="tui-card" style={{ padding: 24 }}>
      <h1>{editName || 'New Pipeline'}</h1>
      {loadError ? <><p role="alert">Could not load pipeline: {loadError}</p>
        <button type="button" className="tui-btn" onClick={() => setLoadAttempt(n => n + 1)}>Retry</button>
      </> : <p role="status">Loading pipeline YAML…</p>}
      <button type="button" className="tui-btn" disabled>Save</button>
    </section>
  )
  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 14 }}>
      {/* Header & Toolbar */}
      <div
        style={{
          display: 'flex',
          alignItems: 'center',
          justifyContent: 'space-between',
          flexWrap: 'wrap',
          gap: 10,
        }}
      >
        <div>
          <h1 style={{ margin: 0, fontSize: 22, fontWeight: 700, color: 'var(--text)' }} data-testid="editor-title">
            {isEdit ? editName : 'New Pipeline'}
          </h1>
          <p style={{ margin: '2px 0 0', fontSize: 13, color: 'var(--muted)' }}>
            CodeMirror 6 YAML workbench · Press <kbd className="mono">Ctrl/⌘+S</kbd> to save.
          </p>
        </div>

        <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
          <button
            type="button"
            className="tui-btn tui-btn-sm"
            onClick={() => setPluginsDrawerOpen(true)}
            data-testid="editor-plugins-btn"
          >
            <BookOpen size={14} /> Plugins
          </button>

          <button
            type="button"
            className="tui-btn tui-btn-sm"
            onClick={() => void handleCopy()}
            data-testid="editor-copy-btn"
          >
            {copied ? <Check size={14} /> : <Copy size={14} />} {copied ? 'Copied' : 'Copy'}
          </button>

          {isEdit ? (
            <button
              type="button"
              className="tui-btn tui-btn-sm"
              disabled={baselineRef.current === null}
              onClick={() => setShowSavedDiff((v) => !v)}
              data-testid="editor-diff-btn"
            >
              <FileDiff size={14} /> Diff vs saved
            </button>
          ) : null}

          {canOperate ? (
            <>
              <button
                type="button"
                className="tui-btn tui-btn-sm"
                disabled={testingConnectors}
                onClick={() => void handleTestConnectors()}
                data-testid="editor-test-btn"
              >
                <Plug size={14} /> {testingConnectors ? 'Testing…' : 'Test Connectors'}
              </button>

              <button
                type="button"
                className="tui-btn tui-btn-sm"
                disabled={dryRunning}
                onClick={() => void handleDryRun()}
                data-testid="editor-dry-run-btn"
              >
                <PlayCircle size={14} /> {dryRunning ? 'Running…' : 'Dry Run'}
              </button>
            </>
          ) : null}

          <button
            type="button"
            className="tui-btn tui-btn-sm"
            onClick={() => {
              if (yamlRef.current !== baselineRef.current) {
                setPendingLeaveAction(() => () => {
                  flushDraftNow()
                  leaveEditor(editName)
                })
                return
              }
              flushDraftNow()
              leaveEditor(editName)
            }}
            data-testid="editor-cancel-btn"
          >
            Cancel
          </button>

          <button
            type="button"
            className="tui-btn tui-btn-primary tui-btn-sm"
            disabled={saving || saveUnconfirmed || !canSave || isStandby}
            title={isStandby ? standbyReason : !canSave ? 'Admin permission required to save' : undefined}
            onClick={() => void handleSave()}
            data-testid="editor-save-btn"
          >
            <Save size={14} /> {saving ? 'Saving…' : isEdit ? 'Save' : 'Create'}
          </button>
        </div>
      </div>

      {saveUnconfirmed && <section className="tui-card" role="alert" style={{ padding: 14 }}>
        <p>The server may have saved the earlier version. Your current edits have not been resent.</p>
        <Link to={editName ? `/pipelines/${encodeURIComponent(editName)}` : '/pipelines'}
          target="_blank" rel="noopener noreferrer">Check saved pipeline in a new tab</Link>{' '}
        <button type="button" className="tui-btn" onClick={() => setSaveUnconfirmed(false)}>
          I checked the saved state; enable Save
        </button>
      </section>}
      {/* Read-only permission banner (U7) */}
      {!canSave ? (
        <div
          className="tui-card"
          role="status"
          data-testid="editor-readonly-banner"
          style={{
            padding: '10px 14px',
            borderColor: 'var(--warning-border)',
            backgroundColor: 'var(--warning-bg)',
            color: 'var(--warning)',
            fontSize: 13,
            fontWeight: 600,
          }}
        >
          Read-only mode: {hasRole('admin') ? `your API key is not scoped to edit "${editName}".` : 'admin role is required to create or save pipelines.'}
        </div>
      ) : null}

      {/* Draft recovery banner */}
      {pendingDraft ? (
        <div
          className="tui-card"
          data-testid="editor-draft-bar"
          style={{
            padding: '10px 14px',
            borderColor: 'var(--info-border)',
            backgroundColor: 'var(--info-bg)',
            display: 'flex',
            alignItems: 'center',
            justifyContent: 'space-between',
            flexWrap: 'wrap',
            gap: 10,
          }}
        >
          <span style={{ fontSize: 13, fontWeight: 600, color: 'var(--info)' }}>
            Unsaved draft from{' '}
            {new Date(pendingDraft.savedAt).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })}{' '}
            found
          </span>
          <div style={{ display: 'flex', gap: 8 }}>
            <button
              type="button"
              className="tui-btn tui-btn-primary tui-btn-sm"
              onClick={handleRestoreDraft}
              data-testid="editor-draft-restore"
            >
              <RotateCcw size={13} /> Restore draft
            </button>
            <button
              type="button"
              className="tui-btn tui-btn-sm"
              onClick={handleDiscardDraft}
              data-testid="editor-draft-discard"
            >
              Discard
            </button>
          </div>
        </div>
      ) : null}

      {/* Main two-column workbench */}
      <div className="grid grid-cols-1 lg:grid-cols-[minmax(0,1fr)_320px] gap-4 items-start">
        {/* Left: CM6 Editor + Diffs + Results */}
        <div style={{ display: 'flex', flexDirection: 'column', gap: 14, minWidth: 0 }}>
            <YamlEditor
              ref={editorRef}
              value={yaml}
              onChange={handleEditorChange}
              onSave={() => void handleSave()}
              diagnostics={diagnostics}
              readOnly={!canSave}
              minHeight={460}
              testId="editor-cm"
            />


          {/* Staged AI Proposal Diff (diffing candidate vs baseline, never stale editor!) */}
          {stagedProposal ? (
            <div style={{ display: 'flex', flexDirection: 'column', gap: 10 }} data-testid="editor-ai-staged-panel">
              <YamlDiff
                oldYaml={stagedProposal.baseline}
                newYaml={stagedProposal.proposal.yaml || ''}
                title="Staged AI proposal (Accept or Reject)"
                leftLabel="Current"
                rightLabel="Proposed"
                maxHeight={300}
                testId="editor-staged-diff"
              />
              <div style={{ display: 'flex', justifyContent: 'flex-end', gap: 8 }}>
                <button
                  type="button"
                  className="tui-btn tui-btn-sm"
                  onClick={handleRejectProposal}
                  data-testid="editor-ai-reject-btn"
                >
                  <X size={14} /> Reject
                </button>
                <button
                  type="button"
                  className="tui-btn tui-btn-primary tui-btn-sm"
                  onClick={handleAcceptProposal}
                  data-testid="editor-ai-accept-btn"
                >
                  <Check size={14} /> Accept proposal
                </button>
              </div>
            </div>
          ) : null}

          {/* Diff vs saved */}
          {showSavedDiff && isEdit ? (
            <YamlDiff
              oldYaml={originalYaml ?? ''}
              newYaml={yaml}
              title="Changes vs saved"
              leftLabel="Saved"
              rightLabel="Current"
              maxHeight={300}
              onClose={() => setShowSavedDiff(false)}
              testId="editor-saved-diff"
            />
          ) : null}

          {/* Dry Run results */}
          {dryRunResult ? (
            <div className="tui-card" style={{ padding: 14 }} data-testid="editor-dryrun-result">
              <h2 style={{ margin: '0 0 8px', fontSize: 14, fontWeight: 600 }}>Dry Run</h2>
              <div
                style={{
                  fontWeight: 600,
                  fontSize: 13,
                  color: dryRunResult.valid ? 'var(--success)' : 'var(--danger)',
                  marginBottom: 6,
                }}
              >
                {dryRunResult.valid ? '✓ Dry run passed' : '✗ Dry run failed'}
              </div>
              {dryRunResult.records_out !== undefined ? (
                <div style={{ fontSize: 12, color: 'var(--muted)', marginBottom: 6 }}>
                  Records out: {dryRunResult.records_out}
                </div>
              ) : null}

              {dryRunResult.issues.length > 0 ? (
                <ul style={{ margin: '6px 0', paddingLeft: 18, display: 'flex', flexDirection: 'column', gap: 4 }}>
                  {dryRunResult.issues.map((issue, idx) => {
                    const diag = diagnostics[idx]
                    return (
                      <li key={idx} className="mono" style={{ fontSize: 12, color: 'var(--danger)' }}>
                        {diag ? (
                          <button
                            type="button"
                            className="tui-btn tui-btn-ghost tui-btn-sm"
                            style={{
                              padding: '0 4px',
                              minHeight: 'auto',
                              color: 'var(--danger)',
                              textDecoration: 'underline',
                              marginRight: 6,
                            }}
                            onClick={() => editorRef.current?.gotoLine(diag.line)}
                            data-testid={`editor-diag-jump-${idx}`}
                          >
                            Line {diag.line}
                          </button>
                        ) : null}
                        <span>{issue}</span>
                      </li>
                    )
                  })}
                </ul>
              ) : null}

              {dryRunResult.warnings.map((w, idx) => (
                <div key={idx} className="mono" style={{ fontSize: 12, color: 'var(--warning)' }}>
                  {w}
                </div>
              ))}

              {!dryRunResult.valid && dryRunResult.issues.length > 0 && aiStatus.enabled && canOperate ? (
                <div style={{ display: 'flex', alignItems: 'center', gap: 8, marginTop: 10 }}>
                  <button
                    type="button"
                    className="tui-btn tui-btn-sm"
                    disabled={aiExplainBusy}
                    onClick={() => void handleAiExplain()}
                    data-testid="editor-ai-explain-btn"
                  >
                    <Sparkles size={13} /> Explain
                  </button>
                  {canSave ? (
                    <button
                      type="button"
                      className="tui-btn tui-btn-sm"
                      disabled={aiExplainBusy}
                      onClick={() => void handleAiFix()}
                      data-testid="editor-ai-fix-btn"
                    >
                      <Wrench size={13} /> AI Fix
                    </button>
                  ) : null}
                </div>
              ) : null}

              {aiExplainText ? (
                <div
                  data-testid="editor-ai-explain-result"
                  style={{ marginTop: 8, fontSize: 13, color: 'var(--text)', fontStyle: 'italic' }}
                >
                  {aiExplainText}
                </div>
              ) : null}
            </div>
          ) : null}

          {/* Editing YAML or rerunning validation may remove the dry-run panel
              during an explanation/fix. Keep its stop control independent. */}
          {aiExplainBusy && (
            <button type="button" className="tui-btn tui-btn-sm"
              data-testid="editor-diagnostic-stop-btn" onClick={() => {
                diagnosticWait.stop()
                setAiExplainText('Stopped waiting for the provider')
              }}>
              Stop waiting
            </button>
          )}

          {/* Connector test results */}
          {connectorResult ? (
            <div className="tui-card" style={{ padding: 14 }} data-testid="editor-connector-result">
              <h2 style={{ margin: '0 0 8px', fontSize: 14, fontWeight: 600 }}>Connector Test</h2>
              <div style={{ display: 'flex', flexDirection: 'column', gap: 4, fontSize: 13 }}>
                {connectorResult.source ? (
                  <div style={{ color: connectorResult.source.ok ? 'var(--success)' : 'var(--danger)' }}>
                    {connectorResult.source.ok ? '✓' : '✗'} source ({connectorResult.source.type}) —{' '}
                    {connectorResult.source.ok
                      ? connectorResult.source.detail || 'OK'
                      : connectorResult.source.error || 'failed'}
                    {connectorResult.source.latency_ms != null ? ` (${connectorResult.source.latency_ms}ms)` : ''}
                  </div>
                ) : null}
                {(connectorResult.sinks || []).map((s, idx) => (
                  <div key={idx} style={{ color: s.ok ? 'var(--success)' : 'var(--danger)' }}>
                    {s.ok ? '✓' : '✗'} sink ({s.type}) — {s.ok ? s.detail || 'OK' : s.error || 'failed'}
                    {s.latency_ms != null ? ` (${s.latency_ms}ms)` : ''}
                  </div>
                ))}
                {connectorResult.error ? (
                  <div style={{ color: 'var(--danger)' }}>{connectorResult.error}</div>
                ) : null}
              </div>
            </div>
          ) : null}
        </div>

        {/* Right: AI Workbench sidebar */}
        <aside className="tui-card" style={{ padding: 16, display: 'flex', flexDirection: 'column', gap: 12 }}>
          <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 8 }}>
            <h2 style={{ margin: 0, fontSize: 15, fontWeight: 600, display: 'inline-flex', alignItems: 'center', gap: 6 }}>
              <Sparkles size={15} style={{ color: 'var(--accent)' }} /> AI Workbench
            </h2>
            {aiStatus.enabled && aiStatus.provider ? (
              <span className="tui-badge tui-badge-info mono" style={{ fontSize: 12 }}>
                {aiStatus.provider}
              </span>
            ) : null}
          </div>

          {!aiStatus.enabled ? (
            <div style={{ fontSize: 13, color: 'var(--muted)' }} data-testid="editor-ai-unconfigured">
              AI Assist is not configured.{' '}
              <Link to="/settings" style={{ color: 'var(--accent)', fontWeight: 600 }}>
                Configure in Settings
              </Link>
            </div>
          ) : null}

          {!isEdit ? (
            <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
              <label htmlFor="editor-ai-prompt" style={{ fontSize: 12, fontWeight: 600 }}>
                Generate pipeline YAML
              </label>
              <textarea
                id="editor-ai-prompt"
                rows={4}
                className="tui-textarea"
                style={{ fontFamily: 'var(--tui-font-sans)' }}
                placeholder="Describe the pipeline you want to generate…"
                value={aiPrompt}
                onChange={(e) => setAiPrompt(e.target.value)}
                disabled={!aiStatus.enabled || !canOperate || aiStreaming}
                data-testid="editor-ai-prompt"
              />
              <div style={{ display: 'flex', gap: 8 }}>
                <button
                  type="button"
                  className="tui-btn tui-btn-primary tui-btn-sm"
                  style={{ flex: 1 }}
                  disabled={!aiStatus.enabled || !canOperate || aiStreaming}
                  onClick={() => void runAiStream('generate')}
                  data-testid="editor-ai-gen-btn"
                >
                  <Sparkles size={14} /> {aiStreaming ? 'Streaming…' : 'Generate'}
                </button>
                {aiStreaming ? (
                  <button
                    type="button"
                    className="tui-btn tui-btn-danger tui-btn-sm"
                    onClick={() => aiAbortRef.current?.abort()}
                    data-testid="editor-ai-cancel-btn"
                  >
                    <Square size={13} /> Cancel
                  </button>
                ) : null}
              </div>
            </div>
          ) : (
            <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
              <label htmlFor="editor-ai-instruction" style={{ fontSize: 12, fontWeight: 600 }}>
                Modify current pipeline
              </label>
              <textarea
                id="editor-ai-instruction"
                rows={4}
                className="tui-textarea"
                style={{ fontFamily: 'var(--tui-font-sans)' }}
                placeholder="Describe the change to apply (e.g., add a rename transform or change interval to 60s)…"
                value={aiInstruction}
                onChange={(e) => setAiInstruction(e.target.value)}
                disabled={!aiStatus.enabled || !canOperate || aiStreaming}
                data-testid="editor-ai-instruction"
              />
              <div style={{ display: 'flex', gap: 8 }}>
                <button
                  type="button"
                  className="tui-btn tui-btn-primary tui-btn-sm"
                  style={{ flex: 1 }}
                  disabled={!aiStatus.enabled || !canOperate || aiStreaming}
                  onClick={() => void runAiStream('modify')}
                  data-testid="editor-ai-mod-btn"
                >
                  <Sparkles size={14} /> {aiStreaming ? 'Streaming…' : 'Modify'}
                </button>
                {aiStreaming ? (
                  <button
                    type="button"
                    className="tui-btn tui-btn-danger tui-btn-sm"
                    onClick={() => aiAbortRef.current?.abort()}
                    data-testid="editor-ai-cancel-btn"
                  >
                    <Square size={13} /> Cancel
                  </button>
                ) : null}
              </div>
            </div>
          )}

          {aiStreamStatus ? (
            <div style={{ fontSize: 12, color: 'var(--info)', fontWeight: 600 }} aria-live="polite">
              {aiStreamStatus}
            </div>
          ) : null}

          {aiUndoSnapshot !== null ? (
            <button
              type="button"
              className="tui-btn tui-btn-sm"
              onClick={handleUndoAi}
              data-testid="editor-ai-undo-btn"
            >
              <Undo2 size={14} /> Undo AI change
            </button>
          ) : null}

          {aiValidation && aiValidation.valid !== undefined ? (
            <div
              data-testid="editor-ai-validation"
              style={{
                padding: 10,
                borderRadius: 'var(--tui-radius-sm)',
                backgroundColor: aiValidation.valid ? 'var(--success-bg)' : 'var(--warning-bg)',
                border: `1px solid ${aiValidation.valid ? 'var(--success-border)' : 'var(--warning-border)'}`,
                color: aiValidation.valid ? 'var(--success)' : 'var(--warning)',
                fontSize: 12,
              }}
            >
              <div style={{ fontWeight: 600 }}>
                {aiValidation.valid
                  ? '✓ AI YAML passed validation'
                  : '⚠ AI YAML failed validation — fix before saving'}
              </div>
              {Array.isArray(aiValidation.issues) && aiValidation.issues.length > 0 ? (
                <ul style={{ margin: '6px 0 0', paddingLeft: 16 }}>
                  {aiValidation.issues.map((i, idx) => (
                    <li key={idx}>{i}</li>
                  ))}
                </ul>
              ) : null}
            </div>
          ) : null}

          {aiStreamPreview ? (
            <pre
              className="tui-terminal"
              data-testid="editor-ai-stream-preview"
              style={{ margin: 0, padding: 10, maxHeight: 220, overflowY: 'auto', fontSize: 12 }}
            >
              {aiStreamPreview}
            </pre>
          ) : null}
        </aside>
      </div>

      {/* Live Plugins Reference Drawer */}
      <SlideDrawer
        open={pluginsDrawerOpen}
        onOpenChange={setPluginsDrawerOpen}
        title="Registered Plugins Reference"
        description="Live connector, serializer, and transform types registered on this TRAM daemon."
      >
        <div style={{ display: 'flex', flexDirection: 'column', gap: 16 }} data-testid="editor-plugins-drawer">
          {pluginGroups.map((group) => (
            <div key={group.label}>
              <h3 style={{ margin: '0 0 8px', fontSize: 13, fontWeight: 700, color: 'var(--text)' }}>
                {group.label} ({group.items.length})
              </h3>
              <div style={{ display: 'flex', flexWrap: 'wrap', gap: 6 }}>
                {group.items.length === 0 ? (
                  <span style={{ fontSize: 12, color: 'var(--muted)' }}>None registered</span>
                ) : (
                  group.items.map((item) => (
                    <span key={item} className="tui-badge tui-badge-neutral mono">
                      {item}
                    </span>
                  ))
                )}
              </div>
            </div>
          ))}
        </div>
      </SlideDrawer>

      <ConfirmDialog
        open={pendingLeaveAction !== null}
        onOpenChange={(open) => {
          if (!open) setPendingLeaveAction(null)
        }}
        title="Leave with unsaved changes?"
        description="You have unsaved YAML edits in the editor. Your draft is saved locally, or you can stay to save your pipeline now."
        confirmLabel="Leave editor"
        cancelLabel="Stay"
        onConfirm={() => {
          const action = pendingLeaveAction
          setPendingLeaveAction(null)
          action?.()
        }}
      />
    </div>
  )
}
