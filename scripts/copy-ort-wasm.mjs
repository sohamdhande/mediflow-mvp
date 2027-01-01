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
