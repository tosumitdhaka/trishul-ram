/* Legacy bookmark hash redirect shim:
 * Handles legacy tram/ui/ hashes (e.g. #detail/:name, #wizard, #templates, #dashboard)
 * while preserving query strings (?return=, ?tab=, ?template=, ?pipeline=, ?status=, ?from=). */

export function resolveLegacyHash(rawHash: string): string | null {
  if (!rawHash || rawHash === '#' || rawHash === '#/') return null
  const stripped = rawHash.replace(/^#\/?/, '')
  const qIdx = stripped.indexOf('?')
  const pathPart = qIdx === -1 ? stripped : stripped.slice(0, qIdx)
  const queryPart = qIdx === -1 ? '' : stripped.slice(qIdx)

  if (pathPart.startsWith('detail/')) {
    const rest = pathPart.slice('detail/'.length)
    return `#/pipelines/${rest}${queryPart}`
  }
  if (pathPart === 'wizard' || pathPart.startsWith('wizard/')) {
    const rest = pathPart.slice('wizard'.length)
    return `#/create${rest}${queryPart}`
  }
  if (pathPart === 'templates') {
    return `#/pipelines/templates${queryPart}`
  }
  // Normalize non-slash legacy hashes like #runs?status=failed -> #/runs?status=failed
  if (!rawHash.startsWith('#/')) {
    return `#/${pathPart}${queryPart}`
  }
  return null
}

export function applyLegacyHashRedirect(): void {
  const next = resolveLegacyHash(window.location.hash)
  if (next && next !== window.location.hash) {
    window.history.replaceState(null, '', `${window.location.pathname}${window.location.search}${next}`)
  }
}
