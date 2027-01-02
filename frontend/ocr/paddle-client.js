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
const INIT_TIMEOUT_MS = 45000;
const PREDICT_TIMEOUT_MS = 90000; // Single-threaded mobile WASM can exceed 45s on dense full-page bills

let worker = null;
let workerReady = false;
let initializing = null;
let lastInitError = null;
let lastInitStage = 'starting worker';
let failureStage = 'init_failed';
let reqSeq = 0;
const pending = new Map();

function resetWorker(err = null) {
  if (worker) {
    try {
      worker.terminate();
    } catch {
      // Ignore terminate errors
    }
    worker = null;
  }
  if (workerReady && err && err.message !== 'OCR worker closed.') {
    failureStage = 'prediction_failed';
    lastInitError = err.message;
  }
  workerReady = false;
  if (err) {
    for (const entry of pending.values()) {
      clearTimeout(entry.timer);
      entry.reject(err);
    }
    pending.clear();
  }
}

function createWorker() {
  if (worker) return worker;
  worker = new Worker(new URL('./paddle-worker.js', import.meta.url), { type: 'module' });
  const current = worker;
  worker.addEventListener('message', (event) => {
    if (worker !== current) return;
    const { id, ok, result, error, stage, detail } = event.data || {};
    if (stage) {
      if (!pending.has(id)) return;
      lastInitStage = detail || stage;
      const entry = pending.get(id);
      entry?.onStage?.({ phase: stage, detail: lastInitStage, percent: 100 });
      return;
    }
    if (id == null && !ok) {
      const err = new Error(error || 'OCR worker failed.');
      resetWorker(err);
      return;
    }
    const entry = pending.get(id);
    if (!entry) return;
    pending.delete(id);
    clearTimeout(entry.timer);
    if (ok) entry.resolve(result);
    else entry.reject(new Error(error || 'OCR worker error.'));
  });
  worker.addEventListener('messageerror', () => {
    if (worker === current) resetWorker(new Error('Unreadable OCR worker response.'));
  });
  worker.addEventListener('error', (event) => {
    if (worker !== current) return;
    const err = new Error(event?.error?.message || event.message || 'OCR worker crashed.');
    resetWorker(err);
  });
  return worker;
}

function callWorker(type, payload, transfer = [], { timeoutMs = 0, onStage = null } = {}) {
  const w = createWorker();
  const id = ++reqSeq;
  return new Promise((resolve, reject) => {
    const timer = setTimeout(() => {
      if (pending.has(id)) {
        // resetWorker must still see this request so its promise rejects too.
        resetWorker(new Error('OCR ' + type + ' timed out at ' + lastInitStage + '. Retry or use server OCR.'));
      }
    }, timeoutMs || 45000);
    pending.set(id, { resolve, reject, timer, onStage });
    try {
      w.postMessage({ id, type, payload }, transfer);
    } catch (err) {
      resetWorker(err);
    }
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
    state = failureStage;
  } else {
    state = 'models_installed';
  }
  return { ...status, workerReady, state, initError: lastInitError };
}

function checkSupport() {
  if (!globalThis.crypto?.subtle) throw Error('Open MediFlow over HTTPS or localhost for local OCR.');
  if (!globalThis.Worker || !globalThis.OffscreenCanvas || !globalThis.createImageBitmap || !globalThis.WebAssembly) {
    throw Error('Device OCR needs WebAssembly, workers and OffscreenCanvas. Server scanning is available.');
  }
}

export async function installOcrEngine({ onProgress, signal } = {}) {
  lastInitError = null;
  checkSupport();
  await downloadAndInstallModels({ onProgress, signal });
  await disposeOcrWorker();
  signal?.throwIfAborted();
  onProgress?.({ phase: 'initializing', percent: 100 });
  await ensureWorkerInitialized({ onProgress, signal });
  return getOcrEngineStatus();
}

export function ensureWorkerInitialized(options = {}) {
  if (workerReady && worker) return Promise.resolve(true);
  if (!initializing) initializing = initialize(options).finally(() => { initializing = null; });
  return initializing;
}

async function initialize({ onProgress, signal }) {
  const cancel = () => resetWorker(new Error('Initialization cancelled.'));
  signal?.addEventListener('abort', cancel, { once: true });
  lastInitStage = 'starting worker';
  lastInitError = null;
  try {
    checkSupport();
    onProgress?.({ phase: 'verifying', percent: 100 });
    const { detBytes, recBytes } = await loadModelBlobs();
    onProgress?.({ phase: 'initializing', percent: 100 });
    signal?.throwIfAborted();
    await callWorker(
      'init',
      {
        detBytes,
        recBytes,
        detModelName: MODEL_ASSETS[0].name,
        recModelName: MODEL_ASSETS[1].name,
        wasmPaths: ORT_WASM_PATHS,
        numThreads: 1, // Conservative mobile-safe WASM thread count (no COOP/COEP required)
      },
      [detBytes, recBytes],
      {
        timeoutMs: INIT_TIMEOUT_MS,
        onStage: (info) => onProgress?.(info),
      }
    );
    signal?.throwIfAborted();
    workerReady = true;
    lastInitError = null;
    void recordLastInit().catch(() => {});
    return true;
  } catch (err) {
    resetWorker(err);
    failureStage = 'init_failed';
    lastInitError = err?.message || String(err);
    throw err;
  } finally {
    signal?.removeEventListener('abort', cancel);
  }
}

export async function runLocalOcrOnQueue(files, { onPageProgress, signal, photos = [] } = {}) {
  const status = await getInstalledStatus();
  if (!status.installed) {
    return null;
  }
  await ensureWorkerInitialized({signal});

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
      // Use the same upright pixels as Vision, while retaining the uploaded original.
      const photo = photos[i];
      const enhanced = photo?.preprocess_notes?.some(note => /^(Rotated|Deskewed)/.test(note));
      let input = file;
      if (enhanced) {
        const response = await fetch(photo.enhanced_url, {signal: signal || AbortSignal.timeout(30000)});
        if (!response.ok) continue;
        input = await response.blob();
      }
      const arrayBuf = await input.arrayBuffer();
      const imageSha256 = await sha256Hex(arrayBuf);
      const prepared = await prepareBitmapForOcr(new Blob([arrayBuf], { type: input.type || 'image/jpeg' }));

      lastInitStage = 'page ' + uploadOrder;
      const rawResult = await callWorker(
        'predict',
        {
          imageBitmap: prepared.bitmap,
          params: {
            textDetLimitSideLen: 960,
            textDetMaxSideLimit: 1920,
          },
        },
        [prepared.bitmap],
        { timeoutMs: PREDICT_TIMEOUT_MS }
      );

      if (!rawResult?.items?.some(i => i.text?.trim())) continue;
      const result = normalizePaddleResult({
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
      });
      if (enhanced) result.variant = "enhanced";
      if (result.lines.length) results.push(result);
    } catch (pageErr) {
      if (!workerReady) {
        failureStage = 'prediction_failed';
        lastInitError = 'Prediction failed. ' + (pageErr?.message || 'Local OCR stopped.');
        break;
      }
      console.warn(`Local OCR skipped page ${uploadOrder}:`, pageErr?.message || pageErr);
    }
  }
  if (!results.length && files.length && workerReady) {
    failureStage = 'prediction_failed';
    lastInitError = 'No usable local text on these pages. Check image quality and retry.';
    resetWorker(new Error(lastInitError));
  }
  return results.length > 0 ? results : null;
}

export async function disposeOcrWorker() {
  const current = worker;
  if (!current) return;
  try {
    await callWorker('dispose', {}, [], {timeoutMs: 2000});
  } catch {
    // A failed worker is terminated below.
  } finally {
    if (worker === current) resetWorker(new Error('OCR worker closed.'));
  }
}

export async function removeOcrEngine() {
  await disposeOcrWorker();
  lastInitError = null;
  await deleteInstalledModels();
  return getOcrEngineStatus();
}

export { MODEL_MANIFEST, verifyStoredModels, normalizePaddleResult };

