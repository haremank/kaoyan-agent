import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'
import { compression } from 'vite-plugin-compression2'
import { resolve } from 'node:path'
import { realpathSync } from 'node:fs'

const ROOT_DIR = realpathSync(resolve(__dirname))

export default defineConfig(({ mode }) => {
  const buildTarget = process.env.VITE_BUILD_TARGET || (mode === 'public' || mode === 'admin' ? mode : 'all')
  const inputMap = buildTarget === 'public'
    ? { main: resolve(ROOT_DIR, 'index.html') }
    : buildTarget === 'admin'
      ? { admin: resolve(ROOT_DIR, 'admin.html') }
      : { main: resolve(ROOT_DIR, 'index.html'), admin: resolve(ROOT_DIR, 'admin.html') }
  const outDir = buildTarget === 'public' ? 'dist-public' : buildTarget === 'admin' ? 'dist-admin' : 'dist'
  return {
  root: ROOT_DIR,
  plugins: [
    react(),
    ...(buildTarget === 'public' && process.env.CF_WORKERS === '1' ? [] : [
      compression({
        // 同时生成 gzip 与 brotli 预压缩产物（edge-node Caddy 已启用 precompressed br gzip，零实时 CPU）
        algorithms: ['gzip', 'brotliCompress'],
        include: /\.(js|css|svg|json)$/i,
        threshold: 1024,
        deleteOriginalAssets: false,
      }),
    ]),
  ],
  build: {
    outDir,
    emptyOutDir: true,
    // R21：vendor 分包 + hash 文件名 → 配合 nginx 强缓存，回访用户零流量
    rollupOptions: {
      // R42 + KY-SEP-P0：public 构建剥离 admin.html，杜绝管理台产物进入公网 CF Workers 边缘
      input: inputMap,
      output: {
        // R51+v6：只固定 markdown/react/query 稳定块；echarts 交给 Rollup 按入口（main/admin）拆分，
        // 避免强制合并 admin 的 HeatmapChart + VisualMapComponent 进公网首屏。
        manualChunks(id) {
          if (!id.includes('node_modules')) return undefined
          if (id.includes('react-markdown') || id.includes('remark') ||
              id.includes('rehype') || id.includes('micromark') ||
              id.includes('mdast') || id.includes('unified') ||
              id.includes('hast')) return 'markdown'
          if (id.includes('/node_modules/react/') || id.includes('/node_modules/react-dom/') ||
              id.includes('\\node_modules\\react\\') || id.includes('\\node_modules\\react-dom\\') ||
              id.includes('scheduler')) return 'react'
          if (id.includes('@tanstack/react-query') || id.includes('openapi-fetch')) return 'query'
          return undefined
        },
      },
    },
  },
  server: {
    proxy: {
      // R43：本地联调可用 VITE_API 指向任意后端端口（默认 8790）
      '/api': process.env.VITE_API || 'http://127.0.0.1:8790',
    },
  },
  }
})
