import { StrictMode } from 'react'
import { createRoot } from 'react-dom/client'
import { applyLegacyHashRedirect } from './lib/hashRedirect'
import './styles/trishul-tokens.css'
import './styles/app.css'
import { App } from './App'

// Normalize legacy hash bookmarks (e.g. #detail/:name, #wizard, #templates) before React Router boots
applyLegacyHashRedirect()

const rootEl = document.getElementById('root')
if (rootEl) {
  createRoot(rootEl).render(
    <StrictMode>
      <App />
    </StrictMode>,
  )
}
