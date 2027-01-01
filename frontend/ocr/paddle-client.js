import { MODEL_ASSETS, MODEL_MANIFEST, ORT_WASM_PATHS } from './model-manifest.js';
import {
  deleteInstalledModels,
  downloadAndInstallModels,
  getInstalledStatus,
  loadModelBlobs,
  recordLastInit,
  sha256Hex,
  verifyStoredModels,
} from './model-store.js';
import { normalizePaddleResult } from './paddle-engine.js';

const MAX_INFERENCE_DIM = 1920; // Memory-conscious mobile cap while preserving small text

let worker = null;
let workerReady = false;
let lastInitError = null;
let reqSeq = 0;
const pending = new Map();

function createWorker() {
  if (worker) return worker;
  worker = new Worker(new URL('./paddle-worker.js', import.meta.url), { type: 'module' });
  worker.addEventListener('message', (event) => {
    const { id, ok, result, error } = event.data || {};
    const entry = pending.get(id);
    if (!entry) return;
    pending.delete(id);
    if (ok) entry.resolve(result);
    else entry.reject(new Error(error || 'OCR worker error.'));
  });
  worker.addEventListener('error', (event) => {
    const err = new Error(event.message || 'OCR worker crashed.');
    for (const entry of pending.values()) entry.reject(err);
    pending.clear();
    workerReady = false;
  });
  return worker;
}

function callWorker(type, payload, transfer = []) {
  const w = createWorker();
  const id = ++reqSeq;
  return new Promise((resolve, reject) => {
    pending.set(id, { resolve, reject });
    w.postMessage({ id, type, payload }, transfer);
  });
}

async function prepareBitmapForOcr(file) {
  // createImageBitmap applies EXIF orientation in modern browsers (imageOrientation: 'from-image').
  const fullBitmap = await createImageBitmap(file, { imageOrientation: 'from-image' });
  const origWidth = fullBitmap.width;
  const origHeight = fullBitmap.height;
  const longest = Math.max(origWidth, origHeight);

  if (longest <= MAX_INFERENCE_DIM) {
    return { bitmap: fullBitmap, origWidth, origHeight, procWidth: origWidth, procHeight: origHeight };
  }

  const scale = MAX_INFERENCE_DIM / longest;
  const procWidth = Math.max(1, Math.round(origWidth * scale));
  const procHeight = Math.max(1, Math.round(origHeight * scale));
  let resized;
  if (typeof OffscreenCanvas !== 'undefined') {
    const canvas = new OffscreenCanvas(procWidth, procHeight);
    const ctx = canvas.getContext('2d');
    ctx.drawImage(fullBitmap, 0, 0, procWidth, procHeight);
    resized = canvas.transferToImageBitmap();
  } else {
    const canvas = document.createElement('canvas');
    canvas.width = procWidth;
    canvas.height = procHeight;
    canvas.getContext('2d').drawImage(fullBitmap, 0, 0, procWidth, procHeight);
    resized = await createImageBitmap(canvas);
  }
  fullBitmap.close();
  return { bitmap: resized, origWidth, origHeight, procWidth, procHeight };
}

export async function getOcrEngineStatus() {
  const status = await getInstalledStatus();
  let state = 'not_downloaded';
  if (!status.installed) {
    state = status.corrupted ? 'corrupted' : 'not_downloaded';
  } else if (workerReady) {
    state = 'ready';
  } else if (lastInitError) {
    state = 'init_failed';
  } else {
    state = 'models_installed';
  }
  return { ...status, workerReady, state, initError: lastInitError };
}

export async function installOcrEngine({ onProgress, signal } = {}) {
  lastInitError = null;
  await downloadAndInstallModels({ onProgress, signal });
  onProgress?.({ phase: 'initializing', percent: 100 });
  await ensureWorkerInitialized({ onProgress });
  return getOcrEngineStatus();
}

export async function ensureWorkerInitialized({ onProgress } = {}) {
  if (workerReady && worker) return true;
  lastInitError = null;
  try {
    onProgress?.({ phase: 'verifying', percent: 100 });
    const { detBytes, recBytes } = await loadModelBlobs();
    onProgress?.({ phase: 'initializing', percent: 100 });
    const detCopy = detBytes.slice(0);
    const recCopy = recBytes.slice(0);
    await callWorker(
      'init',
      {
        detBytes: detCopy,
        recBytes: recCopy,
        detModelName: MODEL_ASSETS[0].name,
        recModelName: MODEL_ASSETS[1].name,
        wasmPaths: ORT_WASM_PATHS,
        numThreads: 1, // Conservative mobile-safe WASM thread count (no COOP/COEP required)
      },
      [detCopy, recCopy]
    );
    workerReady = true;
    lastInitError = null;
    await recordLastInit();
    return true;
  } catch (err) {
    workerReady = false;
    lastInitError = err?.message || String(err);
    throw err;
  }
}

export async function runLocalOcrOnQueue(files, { onPageProgress, signal } = {}) {
  const status = await getInstalledStatus();
  if (!status.installed) {
    return null;
  }
  await ensureWorkerInitialized();

  const results = [];
  for (let i = 0; i < files.length; i++) {
    if (signal?.aborted) {
      throw new Error('Local OCR cancelled.');
    }
    const file = files[i];
    const uploadOrder = i + 1;
    onPageProgress?.({ current: uploadOrder, total: files.length, filename: file.name || `page-${uploadOrder}.jpg` });

    // Isolate per-page failures so one bad page falls back to server OCR without discarding other pages.
    try {
      const arrayBuf = await file.arrayBuffer();
      const imageSha256 = await sha256Hex(arrayBuf);
      const prepared = await prepareBitmapForOcr(new Blob([arrayBuf], { type: file.type || 'image/jpeg' }));

      const rawResult = await callWorker(
        'predict',
        {
          imageBitmap: prepared.bitmap,
          params: {
            textDetLimitSideLen: 960,
            textDetMaxSideLimit: 1920,
          },
        },
        [prepared.bitmap]
      );

      results.push(
        normalizePaddleResult({
          rawResult,
          uploadOrder,
          imageSha256,
          origWidth: prepared.origWidth,
          origHeight: prepared.origHeight,
          procWidth: prepared.procWidth,
          procHeight: prepared.procHeight,
          modelVersion: MODEL_MANIFEST.modelVersion,
          detModelName: MODEL_ASSETS[0].name,
          recModelName: MODEL_ASSETS[1].name,
        })
      );
    } catch (pageErr) {
      console.warn(`Local OCR skipped page ${uploadOrder}:`, pageErr?.message || pageErr);
    }
  }
  return results.length > 0 ? results : null;
}

export async function disposeOcrWorker() {
  if (!worker) return;
  try {
    await callWorker('dispose', {});
  } catch {
    // Ignore errors during teardown
  }
  worker.terminate();
  worker = null;
  workerReady = false;
}

export async function removeOcrEngine() {
  await disposeOcrWorker();
  await deleteInstalledModels();
  return getOcrEngineStatus();
}

export { MODEL_MANIFEST, verifyStoredModels, normalizePaddleResult };

