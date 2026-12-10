// Dependency-free static file server for the built UI (tram/ui/dist and tram/ui-next/dist).
// Started and stopped by run.mjs — no manual steps, no python, no extra deps.
import http from 'node:http'
import { createReadStream } from 'node:fs'
import { stat } from 'node:fs/promises'
import { extname, join, normalize, resolve } from 'node:path'

// Exact Content-Security-Policy string from tram/api/middleware.py:540-550
export const TRAM_CSP =
  "default-src 'self'; " +
  "script-src 'self'; " +
  "style-src 'self' 'unsafe-inline'; " +
  "img-src 'self' data:; " +
  "font-src 'self' data:; " +
  "connect-src 'self' http: https: ws: wss:; " +
  "frame-ancestors 'none'; " +
  "base-uri 'self'; " +
  "form-action 'self'"

const MIME = {
  '.html': 'text/html; charset=utf-8',
  '.js': 'text/javascript; charset=utf-8',
  '.mjs': 'text/javascript; charset=utf-8',
  '.css': 'text/css; charset=utf-8',
  '.json': 'application/json; charset=utf-8',
  '.woff2': 'font/woff2',
  '.woff': 'font/woff',
  '.ttf': 'font/ttf',
  '.svg': 'image/svg+xml',
  '.png': 'image/png',
  '.jpg': 'image/jpeg',
  '.ico': 'image/x-icon',
  '.map': 'application/json',
  '.txt': 'text/plain; charset=utf-8',
  '.wasm': 'application/wasm',
}

const STATIC_ASSET_EXTENSIONS = new Set([
  '.js',
  '.mjs',
  '.css',
  '.map',
  '.svg',
  '.png',
  '.jpg',
  '.ico',
  '.woff',
  '.woff2',
  '.ttf',
  '.json',
  '.txt',
  '.wasm',
])

function isStaticAssetPath(relPath) {
  const clean = relPath.replace(/^\/+/, '')
  if (clean.startsWith('assets/')) return true
  const ext = extname(clean).toLowerCase()
  return STATIC_ASSET_EXTENSIONS.has(ext)
}

function buildSecurityHeaders(csp) {
  if (!csp) return {}
  return {
    'X-Content-Type-Options': 'nosniff',
    'X-Frame-Options': 'DENY',
    'Content-Security-Policy': typeof csp === 'string' ? csp : TRAM_CSP,
  }
}

export async function startStaticServer({
  root,
  port = 0,
  basePath = '',
  spaFallback = false,
  csp = true,
}) {
  const resolvedRoot = resolve(root)
  const normBase = basePath ? '/' + basePath.replace(/^\/+|\/+$/g, '') : ''
  const secHeaders = buildSecurityHeaders(csp)

  const server = http.createServer(async (req, res) => {
    try {
      const url = new URL(req.url, 'http://127.0.0.1')
      let pathname = decodeURIComponent(url.pathname)

      if (normBase) {
        if (pathname === '/' || pathname === normBase) {
          res.writeHead(302, { Location: `${normBase}/`, ...secHeaders })
          res.end()
          return
        }
        if (!pathname.startsWith(`${normBase}/`)) {
          res.writeHead(404, secHeaders)
          res.end('not found')
          return
        }
        pathname = pathname.slice(normBase.length)
      }

      if (pathname === '/' || pathname === '') pathname = '/index.html'

      // Reject path traversal segments before resolving
      if (pathname.includes('\0') || pathname.split('/').includes('..')) {
        res.writeHead(403, secHeaders)
        res.end('forbidden')
        return
      }

      const filePath = resolve(normalize(join(resolvedRoot, pathname)))
      // Keep the server rooted at dist — never serve anything above it.
      if (filePath !== resolvedRoot && !filePath.startsWith(resolvedRoot + '/')) {
        res.writeHead(403, secHeaders)
        res.end('forbidden')
        return
      }

      let targetPath = filePath
      let st
      try {
        st = await stat(targetPath)
        if (st.isDirectory()) {
          st = null
        }
      } catch {
        st = null
      }

      if (!st) {
        if (spaFallback && !isStaticAssetPath(pathname)) {
          const indexPath = join(resolvedRoot, 'index.html')
          try {
            const idxStat = await stat(indexPath)
            if (idxStat.isFile()) {
              targetPath = indexPath
              st = idxStat
            }
          } catch {
            st = null
          }
        }
      }

      if (!st) {
        res.writeHead(404, secHeaders)
        res.end('not found')
        return
      }

      res.writeHead(200, {
        'Content-Type': MIME[extname(targetPath)] || 'application/octet-stream',
        ...secHeaders,
      })
      createReadStream(targetPath).pipe(res)
    } catch (e) {
      res.writeHead(500, secHeaders)
      res.end(String(e))
    }
  })

  await new Promise((resolveListen) => server.listen(port, '127.0.0.1', resolveListen))
  const { port: boundPort } = server.address()
  const origin = `http://127.0.0.1:${boundPort}`
  return {
    base: normBase ? `${origin}${normBase}` : origin,
    origin,
    close: () => new Promise((resolveClose) => server.close(resolveClose)),
  }
}