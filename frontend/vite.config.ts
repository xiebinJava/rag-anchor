import { fileURLToPath, URL } from 'node:url'
import { defineConfig, loadEnv } from 'vite'
import react from '@vitejs/plugin-react'

export default defineConfig(({ mode }) => {
  const env = loadEnv(mode, process.cwd(), '')
  const target = env.API_PROXY_TARGET || 'http://127.0.0.1:8000'
  return {
    base: '/console/',
    plugins: [react()],
    resolve: {
      alias: { '@': fileURLToPath(new URL('./src', import.meta.url)) },
    },
    server: {
      host: '127.0.0.1',
      port: Number(env.VITE_DEV_PORT || 5173),
      strictPort: true,
      proxy: Object.fromEntries(
        ['/api', '/health', '/ready'].map((path) => [path, { target }]),
      ),
    },
    preview: { host: '127.0.0.1', port: 4173, strictPort: true },
    build: {
      assetsDir: 'static',
      assetsInlineLimit: 0,
      sourcemap: false,
    },
  }
})
