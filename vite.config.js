import { defineConfig } from 'vite';
import path from 'node:path';

/**
 * Remove the two Emscripten embind `new Function(...)` calls inside
 * @techstark/opencv-js/dist/opencv.js so the bundled OCR Web Worker runs
 * cleanly under strict CSP (`script-src 'self' 'wasm-unsafe-eval'`) with
 * ZERO `'unsafe-eval'` anywhere in the app or worker.
 */
function stripOpencvNewFunction() {
  const re1 = /function createNamedFunction\(name,body\)\{name=makeLegalFunctionName\(name\);return new Function\([\s\S]*?\)\(body\)\}/;
  const replacement1 =
    'function createNamedFunction(name,body){name=makeLegalFunctionName(name);var fn=function(){"use strict";return body.apply(this,arguments);};Object.defineProperty(fn,"name",{value:name});return fn}';

  const re2 = /function makeDynCaller\(dynCall\)\{var args=\[\];for\(var i=1;i<signature\.length;\+\+i\)\{args\.push\("a"\+i\)\}var name="dynCall_"\+signature\+"_"\+rawFunction;[\s\S]*?return new Function\("dynCall","rawFunction",body\)\(dynCall,rawFunction\)\}/;
  const replacement2 =
    'function makeDynCaller(dynCall){var name="dynCall_"+signature+"_"+rawFunction;var fn=function(){return dynCall.apply(null,[rawFunction].concat(Array.prototype.slice.call(arguments)));};Object.defineProperty(fn,"name",{value:name});Object.defineProperty(fn,"length",{value:Math.max(0,signature.length-1)});return fn}';

  return {
    name: 'strip-opencv-new-function',
    enforce: 'pre',
    transform(code, id) {
      const normId = id.replace(/\\/g, '/');
      if (!normId.endsWith('@techstark/opencv-js/dist/opencv.js')) {
        return null;
      }
      if (!re1.test(code)) {
        throw new Error('strip-opencv-new-function: createNamedFunction pattern not found in opencv.js');
      }
      let out = code.replace(re1, replacement1);
      if (!re2.test(out)) {
        throw new Error('strip-opencv-new-function: makeDynCaller pattern not found in opencv.js');
      }
      out = out.replace(re2, replacement2);
      if (/new\s+Function\s*\(/.test(out)) {
        throw new Error('strip-opencv-new-function: unexpected remaining `new Function(` in opencv.js');
      }
      return { code: out, map: null };
    },
  };
}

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
    plugins: () => [stripOpencvNewFunction()],
  },
});
