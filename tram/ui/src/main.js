import 'bootstrap/dist/css/bootstrap.min.css'
import 'bootstrap-icons/font/bootstrap-icons.css'
import 'bootstrap/dist/js/bootstrap.bundle.min.js'
import './style.css'

import { router, navigate } from './router.js'
import { pollHealthNow, startHealthPoller } from './health.js'
import { api } from './api.js'
import { isAuthPending, setAuthPending } from './auth_state.js'
import loginHtml from './pages/login.html?raw'

function applyTheme(theme) {
  document.documentElement.setAttribute('data-bs-theme', theme)
  localStorage.setItem('tram_theme', theme)
  const btn = document.getElementById('theme-btn')
  if (btn) btn.innerHTML = theme === 'dark'
    ? '<i class="bi bi-moon-stars-fill"></i>'
    : '<i class="bi bi-sun-fill"></i>'
}

function toggleTheme() {
  const current = document.documentElement.getAttribute('data-bs-theme') || 'dark'
  applyTheme(current === 'dark' ? 'light' : 'dark')
}

function logout() {
  localStorage.removeItem('tram_auth_token')
  localStorage.removeItem('tram_auth_user')
  const logoutBtn = document.getElementById('logout-btn')
  if (logoutBtn) logoutBtn.hidden = true
  showLogin()
}

function showLogin() {
  setAuthPending(true)
  const overlay = document.getElementById('login-overlay')
  const shell   = document.getElementById('app-shell')
  const logoutBtn = document.getElementById('logout-btn')
  if (overlay) { overlay.hidden = false; overlay.querySelector('#login-content').innerHTML = loginHtml }
  if (shell) shell.hidden = true
  if (logoutBtn) logoutBtn.hidden = true
  import('./pages/login.js').then(m => m.init?.())
}

// Session expired mid-session (401 from any API call — see api.js): clear the
// stale token and return to the login overlay.
window.addEventListener('tram:unauthorized', () => {
  localStorage.removeItem('tram_auth_token')
  localStorage.removeItem('tram_auth_user')
  showLogin()
})

function resumeRequestedRoute({ showLogout = false } = {}) {
  setAuthPending(false)
  void pollHealthNow()
  const overlay = document.getElementById('login-overlay')
  const shell = document.getElementById('app-shell')
  const logoutBtn = document.getElementById('logout-btn')
  if (overlay) overlay.hidden = true
  if (shell) shell.hidden = false
  if (logoutBtn) logoutBtn.hidden = !showLogout
  navigate(window.location.hash.slice(1) || 'dashboard')
}

function wireShellActions() {
  document.getElementById('topbar-settings-btn')?.addEventListener('click', () => {
    navigate('settings')
  })

  // Mobile off-canvas sidebar drawer (<992px)
  const sidebar = document.getElementById('sidebar')
  const sidebarToggle = document.getElementById('sidebar-toggle-btn')
  const sidebarBackdrop = document.getElementById('sidebar-backdrop')
  const mobileSidebar = window.matchMedia('(max-width: 991.98px)')
  const setSidebarOpen = (open) => {
    if (!sidebar) return
    if (!open && mobileSidebar.matches && sidebar.contains(document.activeElement)) sidebarToggle?.focus()
    sidebar.inert = mobileSidebar.matches && !open
    sidebar.classList.toggle('open', open)
    sidebarBackdrop?.classList.toggle('open', open)
    if (sidebarBackdrop) sidebarBackdrop.hidden = !open
    sidebarToggle?.setAttribute('aria-expanded', String(open))
  }
  setSidebarOpen(false)
  mobileSidebar.addEventListener('change', () => setSidebarOpen(false))
  sidebarToggle?.addEventListener('click', () => {
    setSidebarOpen(!sidebar?.classList.contains('open'))
  })
  sidebarBackdrop?.addEventListener('click', () => setSidebarOpen(false))
  sidebar?.querySelectorAll('.nav-link').forEach((link) => {
    link.addEventListener('click', () => setSidebarOpen(false))
  })
  window.addEventListener('hashchange', () => setSidebarOpen(false))

  // Health card: hover/focus reveal it, click pins it open (touch and
  // keyboard), Escape or clicking elsewhere unpins.
  const healthPopover = document.getElementById('health-popover')
  const healthBtn = document.getElementById('health-btn')
  const setHealthOpen = (open) => {
    healthPopover?.classList.toggle('open', open)
    healthBtn?.setAttribute('aria-expanded', String(open))
  }
  healthBtn?.addEventListener('click', () => {
    setHealthOpen(!healthPopover?.classList.contains('open'))
  })
  document.addEventListener('click', (event) => {
    if (healthPopover && !healthPopover.contains(event.target) && healthPopover.classList.contains('open')) {
      setHealthOpen(false)
    }
  })
  document.addEventListener('keydown', (event) => {
    if (event.key === 'Escape') {
      if (healthPopover?.classList.contains('open')) setHealthOpen(false)
      if (sidebar?.classList.contains('open')) setSidebarOpen(false)
    }
  })
  document.getElementById('theme-btn')?.addEventListener('click', toggleTheme)
  document.getElementById('logout-btn')?.addEventListener('click', logout)
}

async function checkAuth() {
  // Check if auth is required by calling /api/auth/me
  // If 403 (not configured), auth is disabled — proceed normally
  // If 401, show login; if 200, proceed
  try {
    await api.auth.me()
    // Token valid — show logout button
    resumeRequestedRoute({ showLogout: true })
  } catch (e) {
    if (e.status === 401) { showLogin(); return false }
    // 403 = auth not configured, or other error — proceed without login
    resumeRequestedRoute()
  }
  return true
}

// Boot — always init router and health poller so hashchange listener is registered
// even when auth is required (login overlay covers the shell with z-index:9999)
applyTheme(localStorage.getItem('tram_theme') || 'dark')
wireShellActions()
router.init()
startHealthPoller()
checkAuth()
