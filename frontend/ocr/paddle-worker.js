import { PaddleOCR } from '@paddleocr/paddleocr-js';
import { ORT_WASM_PATHS } from './model-manifest.js';

let ocrInstance = null;
let detBlobUrl = null;
let recBlobUrl = null;

function revokeUrls() {
  if (detBlobUrl) {
    URL.revokeObjectURL(detBlobUrl);
    detBlobUrl = null;
  }
  if (recBlobUrl) {
    URL.revokeObjectURL(recBlobUrl);
    recBlobUrl = null;
  }
}

async function disposeInstance() {
  if (ocrInstance) {
    try {
      await ocrInstance.dispose();
    } catch {
      // Ignore dispose errors
    }
    ocrInstance = null;
  }
  revokeUrls();
}

// PaddleOCR.js 0.4.2 uses document for bitmap inputs. Its Mat input
// path clones the source, so we retain and release our own Mat here.
async function predict(canvas, params = {}) {
  const ctx = canvas.getContext('2d', { willReadFrequently: true });
  const image = ctx.getImageData(0, 0, canvas.width, canvas.height);
  const mat = ocrInstance.cv.matFromImageData(image);
  try {
    const results = await ocrInstance.predict(mat, params);
    return Array.isArray(results) ? results[0] : results;
  } finally {
    mat.delete();
  }
}

function reportStage(id, stage, detail) {
  self.postMessage({ id, stage, detail });
}

// Keep the worker asset and failing line available without logging invoice data.
function reportFailure(kind, reason) {
  const location = String(reason?.stack || '').match(/[\w.-]+\.m?js:\d+:\d+/)?.[0];
  const detail = reason?.message || String(reason || 'Unknown worker error');
  const source = location || self.location.pathname.split('/').pop();
  console.error(`OCR ${kind} in ${source} (${reason?.name || 'Error'})`);
  self.postMessage({id:null, ok:false, error:`Worker ${kind} in ${source}: ${detail}`});
}

self.addEventListener('error', (event) => {
  reportFailure('error', event.error || event.message);
});

self.addEventListener('unhandledrejection', (event) => {
  reportFailure('rejection', event.reason);
});

self.addEventListener('message', async (event) => {
  const { id, type, payload } = event.data || {};
  try {
    if (type === 'init') {
      reportStage(id, 'initializing', 'Preparing local model URLs…');
      await disposeInstance();
      const { detBytes, recBytes, detModelName, recModelName, numThreads = 1 } = payload;
      detBlobUrl = URL.createObjectURL(new Blob([detBytes], { type: 'application/x-tar' }));
      recBlobUrl = URL.createObjectURL(new Blob([recBytes], { type: 'application/x-tar' }));

      const wasmPaths = new URL(payload.wasmPaths || ORT_WASM_PATHS, self.location.origin).href;
      reportStage(id, 'initializing', 'Loading OpenCV & ONNX Runtime WASM…');

      ocrInstance = await PaddleOCR.create({
        textDetectionModelName: detModelName || 'PP-OCRv5_mobile_det',
        textDetectionModelAsset: { url: detBlobUrl },
        textRecognitionModelName: recModelName || 'en_PP-OCRv5_mobile_rec',
        textRecognitionModelAsset: { url: recBlobUrl },
        textDetectionBatchSize: 1,
        textRecognitionBatchSize: 4,
        worker: false, // We are already inside a dedicated Web Worker
        ortOptions: {
          backend: 'wasm',
          wasmPaths,
          numThreads,
          simd: true,
          proxy: false,
        },
      });

      revokeUrls();
      reportStage(id, 'initializing', 'Testing local text recognition…');
      const sample = new OffscreenCanvas(640, 128);
      const ctx = sample.getContext('2d');
      ctx.fillStyle = 'white';
      ctx.fillRect(0, 0, sample.width, sample.height);
      ctx.fillStyle = 'black';
      ctx.font = 'bold 54px sans-serif';
      ctx.fillText('INVOICE 12345', 30, 84);
      const test = await predict(sample, { textDetLimitSideLen: 640 });
      if (!test?.items?.some(item => item.text?.trim())) {
        throw new Error('Local test image returned no text. Retry initialization or use server OCR.');
      }
      self.postMessage({ id, ok: true, result: { initialized: true } });
      return;
    }

    if (type === 'predict') {
      if (!ocrInstance) {
        throw new Error('PaddleOCR worker is not initialized.');
      }
      const { imageBitmap, params } = payload;
      try {
        const canvas = new OffscreenCanvas(imageBitmap.width, imageBitmap.height);
        const ctx = canvas.getContext('2d', { willReadFrequently: true });
        ctx.fillStyle = 'white';
        ctx.fillRect(0, 0, canvas.width, canvas.height);
        ctx.drawImage(imageBitmap, 0, 0);
        self.postMessage({ id, ok: true, result: await predict(canvas, params) });
      } finally {
        imageBitmap.close();
      }
      return;
    }

    if (type === 'dispose') {
      await disposeInstance();
      self.postMessage({ id, ok: true, result: { disposed: true } });
      return;
    }

    throw new Error(`Unknown OCR worker message type: ${type}`);
  } catch (err) {
    self.postMessage({
      id,
      ok: false,
      error: err?.message || String(err),
    });
  }
});
