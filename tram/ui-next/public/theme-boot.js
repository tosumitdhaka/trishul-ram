/* Synchronous CSP-safe anti-FOUC bootstrap for TRAM UI Next. */
(function () {
  try {
    var stored = window.localStorage.getItem('tram_theme')
    var theme = stored === 'light' || stored === 'dark' ? stored : 'dark'
    var root = document.documentElement
    root.setAttribute('data-theme', theme)
    root.setAttribute('data-profile', 'application')
    root.setAttribute('data-density', 'compact')
  } catch (_err) {
    document.documentElement.setAttribute('data-theme', 'dark')
    document.documentElement.setAttribute('data-profile', 'application')
    document.documentElement.setAttribute('data-density', 'compact')
  }
})()
