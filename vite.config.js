import { defineConfig } from 'vite';
import path from 'node:path';

export default defineConfig({
  base: '/static/ocr-dist/',
  resolve: {
    alias: {
      // Use the lean 49 KB WASM-only ORT entrypoint; WASM binary is served from /static/ocr-dist/ort/
      'onnxruntime-web': path.resolve('node_modules/onnxruntime-web/dist/ort.wasm.min.mjs'),
    },
  },
  build: {
    outDir: path.resolve('frontend/ocr-dist'),
    emptyOutDir: true,
    assetsInlineLimit: 0,
    lib: {
      entry: path.resolve('frontend/ocr/paddle-client.js'),
      formats: ['es'],
      fileName: () => 'paddle-client.js',
    },
    target: 'es2022',
    minify: 'esbuild',
    sourcemap: false,
    rollupOptions: {
      output: {
        assetFileNames: 'assets/[name]-[hash][extname]',
        chunkFileNames: 'chunks/[name]-[hash].js',
      },
    },
  },
  worker: {
    format: 'es',
  },
});
