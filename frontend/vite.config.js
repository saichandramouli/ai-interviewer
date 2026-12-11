/// <reference types="vitest" />
import fs from 'fs';
import path from 'path';
import { defineConfig } from 'vite';
import react from '@vitejs/plugin-react';

function serveVadAssets() {
  const vadWebDist = path.resolve(__dirname, 'node_modules/@ricky0123/vad-web/dist');
  const ortDist = path.resolve(__dirname, 'node_modules/onnxruntime-web/dist');

  const resolveAsset = (fileName) => {
    const cleanName = path.basename(fileName);
    const inVad = path.join(vadWebDist, cleanName);
    if (fs.existsSync(inVad)) return inVad;
    const inOrt = path.join(ortDist, cleanName);
    if (fs.existsSync(inOrt)) return inOrt;
    return null;
  };

  const getMimeType = (fileName) => {
    if (fileName.endsWith('.wasm')) return 'application/wasm';
    if (fileName.endsWith('.mjs') || fileName.endsWith('.js')) return 'application/javascript';
    if (fileName.endsWith('.onnx')) return 'application/octet-stream';
    return 'application/octet-stream';
  };

  return {
    name: 'serve-vad-assets',
    configureServer(server) {
      server.middlewares.use('/vad', (req, res, next) => {
        const reqPath = (req.url || '/').split('?')[0];
        const filePath = resolveAsset(reqPath);
        if (!filePath) return next();
        res.setHeader('Content-Type', getMimeType(filePath));
        res.setHeader('Cross-Origin-Resource-Policy', 'same-origin');
        fs.createReadStream(filePath).pipe(res);
      });
    },
    writeBundle(options) {
      const outDir = options.dir ? path.join(options.dir, 'vad') : path.resolve(__dirname, 'dist/vad');
      fs.mkdirSync(outDir, { recursive: true });
      const copyMatching = (srcDir, matcher) => {
        if (!fs.existsSync(srcDir)) return;
        for (const entry of fs.readdirSync(srcDir)) {
          if (matcher(entry)) {
            fs.copyFileSync(path.join(srcDir, entry), path.join(outDir, entry));
          }
        }
      };
      copyMatching(vadWebDist, (f) => f.endsWith('.onnx') || f === 'vad.worklet.bundle.min.js');
      copyMatching(ortDist, (f) => f.startsWith('ort-wasm') && (f.endsWith('.wasm') || f.endsWith('.mjs')));
    },
  };
}

export default defineConfig({
  plugins: [react(), serveVadAssets()],
  test: {
    globals: true,
    environment: 'jsdom',
    setupFiles: './src/setupTests.js',
    css: true,
  },
  server: {
    port: 5173,
    host: '127.0.0.1',
    proxy: {
      '/api': {
        target: 'http://127.0.0.1:8001',
        changeOrigin: true,
      },
    },
  },
});
