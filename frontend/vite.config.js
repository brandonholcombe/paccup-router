import { defineConfig } from 'vite'
// base './' so the build works when served by FastAPI at any path.
// dev proxy sends /api to the uvicorn backend on :8000.
export default defineConfig({
  base: './',
  server: { proxy: { '/api': 'http://127.0.0.1:8000' } },
  build: { outDir: 'dist', emptyOutDir: true },
})
