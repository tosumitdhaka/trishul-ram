import { defineConfig } from 'vite'

export default defineConfig({
  base: './',
  server: {
    proxy: {
      '/api': 'http://localhost:8765',
    },
  },
  build: {
    outDir: 'dist',
    assetsDir: 'assets',
  },
})
