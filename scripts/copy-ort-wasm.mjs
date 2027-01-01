import { createHash } from 'node:crypto';
import fs from 'node:fs';
import path from 'node:path';

const ortDist = path.resolve('node_modules/onnxruntime-web/dist');
const outDir = path.resolve('frontend/ocr-dist/ort');
fs.mkdirSync(outDir, { recursive: true });

// Keep only the standard CPU SIMD WASM runtime (~12 MB) — no WebGPU/asyncify bloat.
const required = ['ort-wasm-simd-threaded.wasm', 'ort-wasm-simd-threaded.mjs'];
for (const file of required) {
  const src = path.join(ortDist, file);
  if (!fs.existsSync(src)) {
    throw new Error(`Missing required ORT runtime file: ${src}`);
  }
  const dest = path.join(outDir, file);
  fs.copyFileSync(src, dest);
  console.log(`copied ort asset: ${file} (${(fs.statSync(dest).size / 1024 / 1024).toFixed(2)} MB)`);
}

// Keep the original entry for older tabs. New pages always resolve a fresh
// manifest, then import a URL bound to this build and its exact worker URL.
const dist = path.dirname(outDir);
const entry = fs.readFileSync(path.join(dist, 'paddle-client.js'));
const worker = entry.toString().match(/\/static\/ocr-dist\/assets\/(paddle-worker-[\w-]+\.js)/)?.[1];
if (!worker || !fs.existsSync(path.join(dist, 'assets', worker))) {
  throw Error('OCR entry does not refer to an emitted worker.');
}
const version = createHash('sha256').update(entry).digest('hex').slice(0, 16);
fs.writeFileSync(path.join(dist, `paddle-client-${version}.js`), entry);
fs.writeFileSync(path.join(dist, 'runtime.json'), JSON.stringify({version, worker}));
