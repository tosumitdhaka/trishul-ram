// Settings page — load saved config + daemon status
import { api, getConfig, saveConfig } from '../api.js'
import { setStatusMessage } from '../utils.js'

export async function init() {
  const { baseUrl, apiKey } = getConfig()
  const url = document.getElementById('cfg-url')
  const key = document.getElementById('cfg-key')
  const poll = document.getElementById('cfg-poll')
  if (url) url.value = baseUrl
  if (key) key.value = apiKey
  if (poll) poll.value = localStorage.getItem('tram_poll_interval') || '10'

  document.getElementById('cfg-reset-btn')?.addEventListener('click', () => {
    localStorage.removeItem('tram_base_url')
    if (url) url.value = window.location.origin
    setStatusMessage('cfg-status', 'Reset to default', 'muted')
  })

  document.getElementById('cfg-save-btn')?.addEventListener('click', () => {
    saveConfig(url?.value?.trim() || window.location.origin, key?.value?.trim() || '')
    localStorage.setItem('tram_poll_interval', poll?.value || '10')
    setStatusMessage('cfg-status', 'Saved', 'success')
  })

  document.getElementById('cfg-test-btn')?.addEventListener('click', async () => {
    try {
      setStatusMessage('cfg-status', 'Testing…', 'muted')
      await api.ready()
      const meta = await api.meta()
      setStatusMessage('cfg-status', `Connected · v${meta.version}`, 'success')
    } catch (e) {
      setStatusMessage('cfg-status', e.message, 'error')
    }
  })

  // Show password change card if user is logged in
  const authUser = localStorage.getItem('tram_auth_user')
  if (authUser) {
    const col = document.getElementById('pwd-col')
    if (col) col.classList.remove('d-none')
  }

  document.getElementById('pwd-change-btn')?.addEventListener('click', async () => {
    const current = document.getElementById('pwd-current')?.value || ''
    const newPwd  = document.getElementById('pwd-new')?.value     || ''
    const confirm = document.getElementById('pwd-confirm')?.value  || ''
    if (!current) { setStatusMessage('pwd-status', 'Enter current password', 'error'); return }
    if (newPwd.length < 6) { setStatusMessage('pwd-status', 'New password must be at least 6 characters', 'error'); return }
    if (newPwd !== confirm) { setStatusMessage('pwd-status', 'Passwords do not match', 'error'); return }
    try {
      setStatusMessage('pwd-status', 'Saving…', 'muted')
      await api.auth.changePassword(current, newPwd)
      setStatusMessage('pwd-status', 'Password changed', 'success')
      document.getElementById('pwd-current').value = ''
      document.getElementById('pwd-new').value     = ''
      document.getElementById('pwd-confirm').value  = ''
    } catch (e) {
      setStatusMessage('pwd-status', e.message, 'error')
    }
  })

  const clearedAiFields = new Set()
  let loadedAiCfg = { model: '', base_url: '', api_key_set: false }

  const applyAiConfigToUi = (aiCfg) => {
    loadedAiCfg = aiCfg || { model: '', base_url: '', api_key_set: false }
    const provEl  = document.getElementById('ai-provider')
    const modelEl = document.getElementById('ai-model')
    const baseEl  = document.getElementById('ai-base-url')
    const hintEl  = document.getElementById('ai-key-hint')
    const badge   = document.getElementById('ai-status-badge')
    if (provEl) provEl.value = aiCfg.provider || 'anthropic'
    if (modelEl) modelEl.value = aiCfg.model || ''
    if (baseEl)  baseEl.value  = aiCfg.base_url || ''
    if (hintEl)  hintEl.textContent = aiCfg.api_key_set
      ? `Current key: ${aiCfg.api_key_hint} (${aiCfg.source})`
      : 'No API key configured'
    updateAiBadge(badge, aiCfg.enabled ?? aiCfg.api_key_set)
  }

  const attachAiClearButton = (inputId, fieldName, label) => {
    const input = document.getElementById(inputId)
    if (!input) return
    const btnId = `${inputId}-clear-btn`
    let btn = document.getElementById(btnId)
    if (!btn) {
      const group = document.createElement('div')
      group.className = 'input-group input-group-sm'
      input.parentNode.insertBefore(group, input)
      group.appendChild(input)
      btn = document.createElement('button')
      btn.type = 'button'
      btn.id = btnId
      btn.className = 'btn btn-outline-secondary'
      btn.title = `Clear ${label}`
      btn.setAttribute('aria-label', `Clear ${label}`)
      btn.textContent = 'Clear'
      group.appendChild(btn)
    }
    input.addEventListener('input', () => {
      if (input.value.trim()) clearedAiFields.delete(fieldName)
    })
    btn.addEventListener('click', () => {
      input.value = ''
      clearedAiFields.add(fieldName)
      setStatusMessage('ai-cfg-status', `${label} marked to clear — click Save AI Config`, 'muted')
    })
  }

  attachAiClearButton('ai-api-key', 'api_key', 'API key')
  attachAiClearButton('ai-model', 'model', 'Model')
  attachAiClearButton('ai-base-url', 'base_url', 'Base URL')

  // Load AI config
  try {
    applyAiConfigToUi(await api.ai.getConfig())
  } catch { /* AI not available */ }

  document.getElementById('ai-save-btn')?.addEventListener('click', async () => {
    // Omit untouched blank fields so an empty API-key box keeps the existing key,
    // while explicitly cleared fields (via Clear button or emptying a loaded value)
    // send JSON null so the server deletes the stored override.
    const payload = {}
    const provEl  = document.getElementById('ai-provider')
    const keyEl   = document.getElementById('ai-api-key')
    const modelEl = document.getElementById('ai-model')
    const baseEl  = document.getElementById('ai-base-url')
    if (provEl?.value) payload.provider = provEl.value
    if (keyEl?.value) payload.api_key = keyEl.value
    else if (clearedAiFields.has('api_key')) payload.api_key = null

    const modelVal = modelEl?.value?.trim() || ''
    if (modelVal) payload.model = modelVal
    else if (clearedAiFields.has('model') || loadedAiCfg.model) payload.model = null

    const baseVal = baseEl?.value?.trim() || ''
    if (baseVal) payload.base_url = baseVal
    else if (clearedAiFields.has('base_url') || loadedAiCfg.base_url) payload.base_url = null

    try {
      setStatusMessage('ai-cfg-status', 'Saving…', 'muted')
      await api.ai.saveConfig(payload)
      clearedAiFields.clear()
      if (keyEl) keyEl.value = ''
      applyAiConfigToUi(await api.ai.getConfig())
      setStatusMessage('ai-cfg-status', 'Saved', 'success')
    } catch (e) {
      setStatusMessage('ai-cfg-status', e.message, 'error')
    }
  })

  document.getElementById('ai-test-btn')?.addEventListener('click', async () => {
    try {
      setStatusMessage('ai-cfg-status', 'Testing…', 'muted')
      const r = await api.ai.test()
      setStatusMessage('ai-cfg-status', `Connected · ${r.provider} / ${r.model}`, 'success')
    } catch (e) {
      setStatusMessage('ai-cfg-status', e.message, 'error')
    }
  })
}

function updateAiBadge(badge, enabled) {
  if (!badge) return
  setStatusMessage(badge, enabled ? '● enabled' : '○ disabled', enabled ? 'success' : 'muted')
}
