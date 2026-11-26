import { defineConfig } from 'vite';
import react from '@vitejs/plugin-react';

export default defineConfig({
  // Vite inlines env variables with this prefix into the public bundle. Not the
  // default VITE_: frontend/.env files from the old setup.sh hold an API key under it.
  envPrefix: 'JAVIS_PUBLIC_',
  plugins: [
    react(),
    {
      name: 'sse-timeout',
      configureServer(server) {
        // Node HTTP server idle timeout — SSE streams can be idle for minutes
        // during long bash executions without any data being sent.
        server.httpServer?.on('connection', (socket) => {
          socket.setTimeout(0); // disable idle timeout for SSE
        });
      },
    },
  ],
  server: {
    // Javis ports: start.sh exports them from .env (defaults 7333 / 6333).
    port: Number(process.env.JAVIS_FRONTEND_PORT || 7333),
    // Loopback only: the dev server proxies /api, so a LAN listener puts the
    // whole backend on the network. JAVIS_FRONTEND_HOST=0.0.0.0 opts in.
    host: process.env.JAVIS_FRONTEND_HOST || '127.0.0.1',
    strictPort: true, // a taken port is an error, not another port start.sh knows nothing of
    // Host names the dev server answers to beside localhost and IP addresses.
    allowedHosts: (process.env.JAVIS_ALLOWED_HOSTS || '').split(',').map((h) => h.trim()).filter(Boolean),
    proxy: {
      '/api': {
        target: `http://127.0.0.1:${process.env.BIND_PORT || 6333}`,
        changeOrigin: true,
        rewrite: (path) => path.replace(/^\/api/, ''),
        proxyTimeout: 1800000, // 30 min — allow long sub-agent executions
      },
    },
  },
  build: {
    rollupOptions: {
      output: {
        // Libraries in their own files, which change far less often than the
        // app: an upgrade of Javis re-downloads only its own code. KaTeX (a
        // quarter of a megabyte) apart, as it depends on nothing. Never split
        // React from the libraries that use it: two library chunks importing
        // each other ran in the wrong order, and the built app was a blank
        // page ("Cannot set properties of undefined (setting 'Children')").
        manualChunks(id) {
          if (!id.includes('/node_modules/')) return undefined;
          return id.includes('/node_modules/katex/') ? 'katex' : 'vendor';
        },
      },
    },
  },
});
